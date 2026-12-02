"""Incremental reader for Antigravity Desktop & agy CLI transcripts (~/.gemini/antigravity/brain)."""

from __future__ import annotations

import json
import posixpath
import re
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import Any

from memory_mcp.db import MemoryDB
from memory_mcp.models import (
    FileRecord,
    MessageRecord,
    SessionRecord,
    SyncStats,
    WatermarkRecord,
)
from memory_mcp.readers._resume import plan_jsonl_resume
from memory_mcp.readers.claude_code import parse_timestamp

SOURCE_NAME = "antigravity"

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>"
)


def _clean_user_input(raw: str) -> str:
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    return _META_BLOCK_RE.sub("", raw).strip()

_TOOL_ACTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "write_file": ("write", ("Path", "TargetFile", "file_path", "path")),
    "write_to_file": ("write", ("TargetFile", "Path", "file_path", "path")),
    "edit_file": ("edit", ("Path", "TargetFile", "file_path", "path")),
    "replace_file_content": ("edit", ("TargetFile", "Path", "file_path", "path")),
    "multi_replace_file_content": ("edit", ("TargetFile", "Path", "file_path", "path")),
    "read_file": ("read", ("Path", "AbsolutePath", "File", "file_path", "path")),
    "view_file": ("read", ("AbsolutePath", "Path", "File", "file_path", "path")),
    "view_file_outline": ("read", ("AbsolutePath", "Path", "file_path", "path")),
    "view_code_item": ("read", ("File", "AbsolutePath", "Path", "file_path", "path")),
    "grep_search": ("reference", ("SearchPath", "path")),
    "find_by_name": ("reference", ("SearchDirectory", "path")),
    "list_dir": ("reference", ("DirectoryPath", "path")),
}

_SHALLOW_ROOTS = frozenset(
    {"/", "/home", "/mnt", "/tmp", "/var", "/usr", "/etc", "/opt", "/private", "/Users"}
)
_SYSTEM_PREFIXES = (
    "/var/",
    "/etc/",
    "/usr/",
    "/proc/",
    "/sys/",
    "/dev/",
    "/tmp/",
    "/private/tmp/",
    "/private/var/",
)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:/")


# Antigravity's own state: conversation logs (brain), MCP tool definitions it reads
# to learn its tools (mcp) and its bundled skill docs (builtin). Reads of these are
# the agent inspecting itself, not work on a project.
_INTERNAL_SUBDIRS = ("brain", "mcp", "builtin")


def _is_internal_antigravity_file(raw_path: str, antigravity_dir: Path) -> bool:
    normalized = raw_path.replace("\\", "/")
    root = str(antigravity_dir).replace("\\", "/").rstrip("/")
    for subdir in _INTERNAL_SUBDIRS:
        if normalized.startswith(f"{root}/{subdir}/"):
            return True
        if f"/.gemini/antigravity/{subdir}/" in normalized:
            return True
    if "/.system_generated/" in normalized:
        return True
    if normalized.startswith(("/tmp/", "/private/tmp/")):
        return True
    if "/appdata/local/temp/" in normalized.lower():
        return True
    return False


def _derive_fallback_title(text: str, max_len: int = 100) -> str | None:
    single_line = " ".join(text.split())
    if not single_line:
        return None
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3].rstrip() + "..."


def _is_shallow_root(path_str: str) -> bool:
    if not path_str or path_str in _SHALLOW_ROOTS:
        return True
    parts = [p for p in path_str.split("/") if p]
    if not parts:
        return True
    if parts[0].endswith(":"):
        # Reject C:/, C:/Users, C:/Users/<name>
        if len(parts) <= 1:
            return True
        if len(parts) <= 3 and parts[1].lower() == "users":
            return True
        return False
    if len(parts) < 3 and parts[0] in ("home", "mnt", "Users"):
        return True
    return False


def _infer_cwd(files: list[FileRecord]) -> str | None:
    """Pick the project folder a session worked in from the files it touched.

    Each distinct (path, action) counts once, so the result is the same whether the
    files come from one full read of the transcript or from stored rows plus an
    appended chunk.
    """
    candidates: list[tuple[str, int]] = []
    unique = {(rec.path, rec.action): rec for rec in files}
    for rec in unique.values():
        norm = rec.path.replace("\\", "/")
        is_posix_abs = norm.startswith("/")
        is_win_abs = bool(_WIN_DRIVE_RE.match(norm))
        if not (is_posix_abs or is_win_abs):
            continue
        if is_posix_abs and norm.startswith(_SYSTEM_PREFIXES):
            continue
        if is_win_abs and "/appdata/local/temp/" in norm.lower():
            continue
        parent = str(PurePosixPath(norm).parent)
        if not _is_shallow_root(parent):
            weight = 3 if rec.action in ("write", "edit") else 1
            candidates.append((parent, weight))
    if not candidates:
        return None

    # Group by top-3 POSIX segments (e.g. /workspace/projects/app) or top-4 Windows
    # segments (e.g. C:/Users/alice/projects) so an occasional external read does not
    # collapse commonpath to the root.
    clusters: dict[tuple[str, ...], list[tuple[str, int]]] = {}
    for parent, weight in candidates:
        parts = tuple(p for p in parent.split("/") if p)
        depth = 4 if (parts and parts[0].endswith(":")) else 3
        key = parts[:depth] if len(parts) >= depth else parts
        clusters.setdefault(key, []).append((parent, weight))

    best_cluster = max(
        clusters.values(),
        key=lambda items: (sum(w for _, w in items), len(items)),
    )
    try:
        common = posixpath.commonpath([parent for parent, _ in best_cluster])
    except ValueError:
        return None
    if _is_shallow_root(common):
        return None
    return common


def _extract_tool_files(tool_calls: Any, antigravity_dir: Path) -> list[FileRecord]:
    if not isinstance(tool_calls, list):
        return []
    files: list[FileRecord] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "")
        if name not in _TOOL_ACTIONS:
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            args = tc.get("arguments")
        if not isinstance(args, dict):
            continue
        action, keys = _TOOL_ACTIONS[name]
        for key in keys:
            raw_path = args.get(key)
            if isinstance(raw_path, str) and raw_path.strip():
                cleaned = raw_path.strip()
                if not _is_internal_antigravity_file(cleaned, antigravity_dir):
                    files.append(FileRecord(path=cleaned, action=action))
                break
    return files


def _iter_transcript_files(antigravity_dir: Path) -> list[tuple[str, Path]]:
    brain_dir = antigravity_dir / "brain"
    if not brain_dir.is_dir():
        return []

    found: list[tuple[str, Path]] = []
    for conv_dir in sorted(brain_dir.iterdir()):
        if not conv_dir.is_dir() or conv_dir.name.startswith("."):
            continue
        logs_dir = conv_dir / ".system_generated" / "logs"
        full_path = logs_dir / "transcript_full.jsonl"
        compact_path = logs_dir / "transcript.jsonl"
        if full_path.is_file():
            found.append((conv_dir.name, full_path))
        elif compact_path.is_file():
            found.append((conv_dir.name, compact_path))
    return found


def sync_antigravity(
    db: MemoryDB, antigravity_dir: Path, *, rebuild: bool = False
) -> SyncStats:
    """Incrementally index Antigravity transcript JSONL files into MemoryDB."""
    stats = SyncStats(source=SOURCE_NAME)
    entries = _iter_transcript_files(antigravity_dir)
    now = int(time.time())

    for conversation_id, path in entries:
        stats.scanned += 1
        source_key = f"{SOURCE_NAME}:{path}"
        try:
            st = path.stat()
        except OSError as exc:
            stats.errors.append(f"stat failed for {path}: {exc}")
            continue

        if not rebuild and plan_jsonl_resume(db.get_watermark(source_key), st) is None:
            stats.skipped += 1
            continue

        start_offset = 0
        try:
            # Re-check under the write lock: another memory-mcp process (one per agent,
            # plus the CLI) may have indexed these bytes since the check above, and
            # appending them again would duplicate turns.
            with db.write_transaction():
                st = path.stat()
                plan = (0, True) if rebuild else plan_jsonl_resume(db.get_watermark(source_key), st)
                if plan is None:
                    written, new_offset = 0, st.st_size
                    start_offset = st.st_size
                else:
                    start_offset, replace_messages = plan
                    written, new_offset = _ingest_transcript(
                        db=db,
                        conversation_id=conversation_id,
                        path=path,
                        antigravity_dir=antigravity_dir,
                        start_offset=start_offset,
                        replace_messages=replace_messages,
                        mtime_sec=int(st.st_mtime),
                    )
                    db.set_watermark(
                        WatermarkRecord(
                            source_key=source_key,
                            cursor_type="jsonl_offset",
                            inode=st.st_ino,
                            file_size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            byte_offset=new_offset,
                            last_error=None,
                            updated_at=now,
                        )
                    )
            if written > 0 or new_offset != start_offset:
                stats.updated += 1
                stats.messages_added += written
            else:
                stats.skipped += 1
        except Exception as exc:  # noqa: BLE001
            stats.errors.append(f"{path}: {exc}")
            try:
                db.record_sync_error(source_key, "jsonl_offset", str(exc))
            except sqlite3.Error as db_exc:
                stats.errors.append(f"{path}: could not record sync error: {db_exc}")

    return stats


def _ingest_transcript(
    *,
    db: MemoryDB,
    conversation_id: str,
    path: Path,
    antigravity_dir: Path,
    start_offset: int,
    replace_messages: bool,
    mtime_sec: int,
) -> tuple[int, int]:
    fallback_title: str | None = None
    created_at: int | None = None
    updated_at: int | None = None
    messages: list[MessageRecord] = []
    files_touched: list[FileRecord] = []

    current_offset = start_offset
    with path.open("rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)

        while True:
            line_start = fh.tell()
            raw_line = fh.readline()
            if not raw_line:
                break

            has_newline = raw_line.endswith(b"\n")
            stripped = raw_line.strip()
            if not stripped:
                current_offset = fh.tell()
                continue

            try:
                entry = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                if not has_newline:
                    current_offset = line_start
                    break
                current_offset = fh.tell()
                continue

            current_offset = fh.tell()
            if not isinstance(entry, dict):
                continue

            ts = parse_timestamp(entry.get("created_at"))
            if ts is not None:
                if created_at is None or ts < created_at:
                    created_at = ts
                if updated_at is None or ts > updated_at:
                    updated_at = ts

            step_type = entry.get("type")
            source = str(entry.get("source") or "")

            if step_type == "USER_INPUT" and source != "SYSTEM":
                content = entry.get("content")
                if isinstance(content, str):
                    text = _clean_user_input(content)
                    if text:
                        messages.append(MessageRecord(role="user", content=text, created_at=ts))
                        if fallback_title is None:
                            fallback_title = _derive_fallback_title(text)

            elif step_type == "PLANNER_RESPONSE":
                extracted_files = _extract_tool_files(entry.get("tool_calls"), antigravity_dir)
                if extracted_files:
                    files_touched.extend(extracted_files)
                content = entry.get("content")
                if isinstance(content, str) and content.strip():
                    messages.append(
                        MessageRecord(role="assistant", content=content.strip(), created_at=ts)
                    )

    if not messages and not files_touched:
        return 0, current_offset

    session_key = f"{SOURCE_NAME}:{conversation_id}"
    # An appended chunk only shows the latest turns' files (say, one look at an
    # unrelated config), so infer the folder from everything the session touched.
    cwd_basis = (
        files_touched
        if replace_messages
        else [*db.get_session_files(session_key), *files_touched]
    )
    session = SessionRecord(
        session_key=session_key,
        source=SOURCE_NAME,
        external_id=conversation_id,
        title=fallback_title,
        cwd=_infer_cwd(cwd_basis),
        git_branch=None,
        url=f"conversation://{conversation_id}",
        resume_cmd=None,
        source_path=str(path),
        created_at=created_at or mtime_sec,
        updated_at=updated_at or mtime_sec,
    )

    written = db.upsert_session(
        session,
        messages,
        files_touched,
        replace_messages=replace_messages,
        overwrite_title=replace_messages,
        overwrite_cwd=replace_messages,
    )
    return written, current_offset

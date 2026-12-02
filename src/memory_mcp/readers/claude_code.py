"""Incremental reader for Claude Code JSONL transcripts (~/.claude/projects)."""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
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

SOURCE_NAME = "claude_code"

_TOOL_ACTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "Edit": ("edit", ("file_path", "path")),
    "MultiEdit": ("edit", ("file_path", "path")),
    "NotebookEdit": ("edit", ("notebook_path", "file_path")),
    "Write": ("write", ("file_path", "path")),
    "Read": ("read", ("file_path", "path")),
    "Grep": ("reference", ("path",)),
    "Glob": ("reference", ("path",)),
}

_NOISE_TAG_ONLY = re.compile(
    r"^\s*(?:<(?:local-command-stdout|local-command-caveat|command-name|command-message|command-args|system-reminder)[^>]*>[\s\S]*?</(?:local-command-stdout|local-command-caveat|command-name|command-message|command-args|system-reminder)>\s*)+$"
)

_COMPACTION_PREFIX = "this session is being continued from a previous conversation"


def _is_internal_claude_file(raw_path: str, claude_dir: Path) -> bool:
    normalized = raw_path.replace("\\", "/")
    claude_root = str(claude_dir).replace("\\", "/").rstrip("/")
    if normalized.startswith(f"{claude_root}/plans/"):
        return True
    if normalized.startswith(f"{claude_root}/projects/") and "/memory/" in normalized:
        return True
    if "/.claude/plans/" in normalized:
        return True
    if "/.claude/projects/" in normalized and "/memory/" in normalized:
        return True
    if normalized.startswith(("/tmp/claude-", "/private/tmp/claude-")):
        return True
    if "/appdata/local/temp/claude-" in normalized.lower():
        return True
    return False


def parse_timestamp(value: Any) -> int | None:
    """Parse an ISO-8601 string or Unix timestamp (s or ms) into integer Unix seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return int(ts)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            try:
                ts = float(raw)
                return int(ts / 1000.0 if ts > 1e12 else ts)
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return None


def _build_resume_cmd(external_id: str, cwd: str | None) -> str:
    quoted_id = shlex.quote(external_id)
    if cwd:
        return f"cd {shlex.quote(cwd)} && claude --resume {quoted_id}"
    return f"claude --resume {quoted_id}"


def _derive_fallback_title(text: str, max_len: int = 100) -> str | None:
    single_line = " ".join(text.split())
    if not single_line:
        return None
    if single_line.lower().startswith(_COMPACTION_PREFIX):
        return None
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3].rstrip() + "..."


def _extract_user_text(content: Any) -> str:
    if isinstance(content, str):
        text = content.strip()
        if not text or _NOISE_TAG_ONLY.match(text):
            return ""
        return text
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = str(block.get("text") or "").strip()
                if text and not _NOISE_TAG_ONLY.match(text):
                    parts.append(text)
        return "\n\n".join(parts)
    return ""


def _extract_assistant_content(content: Any, claude_dir: Path) -> tuple[str, list[FileRecord]]:
    files: list[FileRecord] = []
    if isinstance(content, str):
        return content.strip(), files
    if not isinstance(content, list):
        return "", files

    text_parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = str(block.get("text") or "").strip()
            if text:
                text_parts.append(text)
        elif block_type == "tool_use":
            tool_name = str(block.get("name") or "")
            tool_input = block.get("input")
            if tool_name in _TOOL_ACTIONS and isinstance(tool_input, dict):
                action, keys = _TOOL_ACTIONS[tool_name]
                for key in keys:
                    raw_path = tool_input.get(key)
                    if isinstance(raw_path, str) and raw_path.strip():
                        cleaned = raw_path.strip()
                        if not _is_internal_claude_file(cleaned, claude_dir):
                            files.append(FileRecord(path=cleaned, action=action))
                        break

    return "\n\n".join(text_parts), files


def _iter_session_files(claude_dir: Path) -> list[Path]:
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir():
        return []

    found: list[Path] = []
    for path in sorted(projects_dir.rglob("*.jsonl")):
        if not path.is_file():
            continue
        # Skip subagent logs so they do not collide with parent sessionId turn indices
        if "subagents" in path.parts:
            continue
        if path.name.startswith("."):
            continue
        found.append(path)
    return found


def sync_claude_code(db: MemoryDB, claude_dir: Path, *, rebuild: bool = False) -> SyncStats:
    """Incrementally index Claude Code session JSONL files into MemoryDB."""
    stats = SyncStats(source=SOURCE_NAME)
    files = _iter_session_files(claude_dir)
    now = int(time.time())

    for path in files:
        stats.scanned += 1
        source_key = f"{SOURCE_NAME}:{path}"
        try:
            st = path.stat()
        except OSError as exc:
            msg = f"stat failed for {path}: {exc}"
            stats.errors.append(msg)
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
                    written, new_offset = _ingest_file(
                        db=db,
                        path=path,
                        claude_dir=claude_dir,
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


def _ingest_file(
    *,
    db: MemoryDB,
    path: Path,
    claude_dir: Path,
    start_offset: int,
    replace_messages: bool,
    mtime_sec: int,
) -> tuple[int, int]:
    external_id = path.stem
    cwd: str | None = None
    git_branch: str | None = None
    explicit_title: str | None = None
    fallback_title: str | None = None
    compaction_title: str | None = None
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
                    # Likely a partial trailing line while Claude Code is mid-write
                    current_offset = line_start
                    break
                # Skip corrupted mid-file line and keep advancing
                current_offset = fh.tell()
                continue

            current_offset = fh.tell()
            if not isinstance(entry, dict):
                continue

            entry_session_id = entry.get("sessionId")
            if isinstance(entry_session_id, str) and entry_session_id.strip():
                external_id = entry_session_id.strip()

            entry_cwd = entry.get("cwd")
            if isinstance(entry_cwd, str) and entry_cwd.strip():
                cwd = entry_cwd.strip()

            entry_branch = entry.get("gitBranch")
            if isinstance(entry_branch, str) and entry_branch.strip():
                git_branch = entry_branch.strip()

            ts = parse_timestamp(entry.get("timestamp"))
            if ts is not None:
                if created_at is None or ts < created_at:
                    created_at = ts
                if updated_at is None or ts > updated_at:
                    updated_at = ts

            entry_type = entry.get("type")
            if entry_type == "summary":
                summary = entry.get("summary")
                if isinstance(summary, str) and summary.strip():
                    explicit_title = summary.strip()
                continue

            if entry_type == "custom-title":
                custom = entry.get("customTitle")
                if isinstance(custom, str) and custom.strip():
                    explicit_title = custom.strip()
                continue

            if entry.get("isMeta") is True:
                continue

            if entry_type == "user":
                msg_obj = entry.get("message")
                content = msg_obj.get("content") if isinstance(msg_obj, dict) else entry.get("content")
                text = _extract_user_text(content)
                if text:
                    messages.append(MessageRecord(role="user", content=text, created_at=ts))
                    if fallback_title is None:
                        candidate = _derive_fallback_title(text)
                        if candidate is not None:
                            fallback_title = candidate
                        elif compaction_title is None:
                            single = " ".join(text.split())
                            compaction_title = (
                                single if len(single) <= 100 else single[:97].rstrip() + "..."
                            )

            elif entry_type == "assistant":
                msg_obj = entry.get("message")
                content = msg_obj.get("content") if isinstance(msg_obj, dict) else entry.get("content")
                text, extracted_files = _extract_assistant_content(content, claude_dir)
                if extracted_files:
                    files_touched.extend(extracted_files)
                if text:
                    messages.append(MessageRecord(role="assistant", content=text, created_at=ts))

    if not messages and not files_touched and explicit_title is None:
        return 0, current_offset

    title = (
        explicit_title
        if explicit_title is not None
        else (fallback_title if fallback_title is not None else compaction_title)
    )
    overwrite_title = explicit_title is not None or replace_messages
    session_key = f"{SOURCE_NAME}:{external_id}"

    session = SessionRecord(
        session_key=session_key,
        source=SOURCE_NAME,
        external_id=external_id,
        title=title,
        cwd=cwd,
        git_branch=git_branch,
        url=None,
        resume_cmd=_build_resume_cmd(external_id, cwd),
        source_path=str(path),
        created_at=created_at or mtime_sec,
        updated_at=updated_at or mtime_sec,
    )

    written = db.upsert_session(
        session,
        messages,
        files_touched,
        replace_messages=replace_messages,
        overwrite_title=overwrite_title,
    )
    return written, current_offset

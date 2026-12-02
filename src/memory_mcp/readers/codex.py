"""Incremental reader for Codex CLI & Codex Desktop (~/.codex)."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator

from memory_mcp.db import MemoryDB
from memory_mcp.models import (
    FileRecord,
    MessageRecord,
    SessionRecord,
    SyncStats,
    WatermarkRecord,
)
from memory_mcp.readers.claude_code import parse_timestamp

SOURCE_NAME = "codex"

_VERSIONED_DB_RE = re.compile(r"^([a-zA-Z0-9_]+?)_(\d+)\.sqlite$")
_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\)")
_PATCH_FILE_RE = re.compile(
    r"^\*\*\* (Add|Update|Delete) File:\s*(.+?)\s*$", re.MULTILINE
)
_PATCH_MOVE_RE = re.compile(r"^\*\*\* Move to:\s*(.+?)\s*$", re.MULTILINE)


def find_latest_versioned_db(codex_dir: Path, prefix: str) -> Path | None:
    """Locate the highest-versioned <prefix>_<N>.sqlite (or <prefix>.sqlite)."""
    if not codex_dir.is_dir():
        return None

    best_num = -1
    best_path: Path | None = None
    for path in codex_dir.glob(f"{prefix}_*.sqlite"):
        if not path.is_file():
            continue
        match = _VERSIONED_DB_RE.match(path.name)
        if not match or match.group(1) != prefix:
            continue
        ver = int(match.group(2))
        if ver > best_num:
            best_num = ver
            best_path = path

    if best_path is not None:
        return best_path

    plain = codex_dir / f"{prefix}.sqlite"
    return plain if plain.is_file() else None


@contextmanager
def open_readonly_sqlite(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a live SQLite database read-only, falling back to a temp snapshot if WAL-locked."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None

    try:
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            if conn is not None:
                conn.close()
                conn = None
            tmp_dir = tempfile.TemporaryDirectory(prefix="memory_mcp_codex_")
            snap_dir = Path(tmp_dir.name)
            snap_db = snap_dir / db_path.name
            shutil.copy2(db_path, snap_db)
            for suffix in ("-wal", "-shm"):
                sibling = db_path.with_name(db_path.name + suffix)
                if sibling.is_file():
                    try:
                        shutil.copy2(sibling, snap_dir / sibling.name)
                    except OSError:
                        pass
            conn = sqlite3.connect(str(snap_db), timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 2000")

        yield conn
    finally:
        if conn is not None:
            conn.close()
        if tmp_dir is not None:
            tmp_dir.cleanup()


def _build_resume_cmd(external_id: str, cwd: str | None) -> str:
    quoted_id = shlex.quote(external_id)
    if cwd:
        return f"cd {shlex.quote(cwd)} && codex resume {quoted_id}"
    return f"codex resume {quoted_id}"


def _derive_title(raw: str | None, max_len: int = 100) -> str | None:
    if not raw:
        return None
    single = " ".join(raw.split())
    if not single:
        return None
    if len(single) <= max_len:
        return single
    return single[: max_len - 3].rstrip() + "..."


def _resolve_file_path(raw_path: str, cwd: str | None) -> str:
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("/") or _WIN_ABS_RE.match(cleaned) or not cwd:
        return cleaned
    if _WIN_ABS_RE.match(cwd):
        return str(PureWindowsPath(cwd) / cleaned)
    return str(PurePosixPath(cwd) / cleaned)


def _extract_patch_files(patch_text: str, cwd: str | None) -> list[FileRecord]:
    files: list[FileRecord] = []
    for match in _PATCH_FILE_RE.finditer(patch_text):
        kind = match.group(1).lower()
        raw_path = match.group(2).strip()
        resolved = _resolve_file_path(raw_path, cwd)
        if not resolved:
            continue
        action = "write" if kind == "add" else "edit"
        files.append(FileRecord(path=resolved, action=action))
    for match in _PATCH_MOVE_RE.finditer(patch_text):
        resolved = _resolve_file_path(match.group(1).strip(), cwd)
        if resolved:
            files.append(FileRecord(path=resolved, action="edit"))
    return files


def _extract_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block.strip())
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype in ("", "text", "input_text", "output_text"):
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n\n".join(parts)
    if isinstance(content, dict):
        for key in ("text", "message", "content"):
            val = content.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                extracted = _extract_text_blocks(val)
                if extracted:
                    return extracted
    return ""


def _parse_codex_item(
    item_type: str, payload: Any, ts: int | None, cwd: str | None
) -> tuple[MessageRecord | None, list[FileRecord]]:
    """Extract a user/assistant message or touched files from a Codex item payload."""
    if not isinstance(payload, dict):
        return None, []

    kind = (item_type or str(payload.get("type") or "")).lower()
    role = str(payload.get("role") or "").lower()
    files: list[FileRecord] = []

    # File change items
    if kind in ("file_change", "filechange", "patch", "apply_patch"):
        changes = payload.get("changes")
        if isinstance(changes, list):
            for ch in changes:
                if not isinstance(ch, dict):
                    continue
                raw_path = ch.get("path") or ch.get("file_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    ch_kind = str(ch.get("kind") or ch.get("action") or "edit").lower()
                    action = "write" if ch_kind in ("add", "create", "write") else "edit"
                    resolved = _resolve_file_path(raw_path, cwd)
                    if resolved:
                        files.append(FileRecord(path=resolved, action=action))
        patch_str = payload.get("patch") or payload.get("diff") or payload.get("input")
        if isinstance(patch_str, str) and "*** " in patch_str:
            files.extend(_extract_patch_files(patch_str, cwd))
        return None, files

    # Tool calls that modify or inspect files (skip raw command outputs)
    if kind in ("function_call", "custom_tool_call", "tool_call"):
        name = str(payload.get("name") or "").lower()
        raw_args = payload.get("arguments") or payload.get("input")
        if isinstance(raw_args, str):
            if "*** " in raw_args and ("apply_patch" in name or "patch" in name):
                files.extend(_extract_patch_files(raw_args, cwd))
                return None, files
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError:
                raw_args = None
        if isinstance(raw_args, dict):
            patch_str = raw_args.get("patch") or raw_args.get("input")
            if isinstance(patch_str, str) and "*** " in patch_str:
                files.extend(_extract_patch_files(patch_str, cwd))
            for key in ("file_path", "path"):
                raw_path = raw_args.get(key)
                if isinstance(raw_path, str) and raw_path.strip():
                    action = (
                        "write"
                        if "write" in name
                        else ("edit" if "edit" in name else "read")
                    )
                    resolved = _resolve_file_path(raw_path, cwd)
                    if resolved:
                        files.append(FileRecord(path=resolved, action=action))
                    break
        return None, files

    # User messages
    if kind in ("user_message", "usermessage", "user") or (
        kind == "message" and role == "user"
    ):
        text = _extract_text_blocks(
            payload.get("content")
            if payload.get("content") is not None
            else payload.get("message") or payload.get("text")
        )
        if text:
            return MessageRecord(role="user", content=text, created_at=ts), files
        return None, files

    # Assistant / agent messages
    if kind in ("agent_message", "agentmessage", "assistant_message", "assistant") or (
        kind == "message" and role == "assistant"
    ):
        text = _extract_text_blocks(
            payload.get("content")
            if payload.get("content") is not None
            else payload.get("message") or payload.get("text")
        )
        if text:
            return MessageRecord(role="assistant", content=text, created_at=ts), files
        return None, files

    return None, files


def _read_thread_history_items(
    history_conn: sqlite3.Connection, thread_id: str, cwd: str | None
) -> tuple[list[MessageRecord], list[FileRecord]]:
    messages: list[MessageRecord] = []
    files: list[FileRecord] = []
    try:
        rows = history_conn.execute(
            """
            SELECT item_type, item_json, created_at_ms
            FROM thread_items
            WHERE thread_id = ?
            ORDER BY COALESCE(created_at_ms, 0) ASC, rowid ASC
            """,
            (thread_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return messages, files

    for row in rows:
        raw_json = row["item_json"]
        if not isinstance(raw_json, str) or not raw_json.strip():
            continue
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        ts = parse_timestamp(row["created_at_ms"])
        msg, item_files = _parse_codex_item(str(row["item_type"] or ""), payload, ts, cwd)
        if msg is not None:
            messages.append(msg)
        if item_files:
            files.extend(item_files)
    return messages, files


def _parse_rollout_jsonl(
    rollout_path: Path, cwd: str | None
) -> tuple[list[MessageRecord], list[FileRecord], dict[str, Any]]:
    """Parse a Codex rollout JSONL file as a fallback when thread_history has no rows."""
    messages: list[MessageRecord] = []
    files: list[FileRecord] = []
    meta: dict[str, Any] = {}

    if not rollout_path.is_file():
        return messages, files, meta

    with rollout_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            ts = parse_timestamp(entry.get("timestamp"))
            entry_type = str(entry.get("type") or "").lower()
            payload = entry.get("payload")

            if entry_type == "session_meta" and isinstance(payload, dict):
                if payload.get("id"):
                    meta["id"] = str(payload["id"])
                if payload.get("cwd"):
                    meta["cwd"] = str(payload["cwd"])
                    cwd = cwd or meta["cwd"]
                git_info = payload.get("git")
                if isinstance(git_info, dict) and git_info.get("branch"):
                    meta["git_branch"] = str(git_info["branch"])
                continue

            if entry_type in ("response_item", "event_msg") and isinstance(payload, dict):
                sub_type = str(payload.get("type") or "")
                msg, item_files = _parse_codex_item(sub_type, payload, ts, cwd)
                if msg is not None:
                    messages.append(msg)
                if item_files:
                    files.extend(item_files)
            else:
                msg, item_files = _parse_codex_item(entry_type, entry, ts, cwd)
                if msg is not None:
                    messages.append(msg)
                if item_files:
                    files.extend(item_files)

    return messages, files, meta


def sync_codex(db: MemoryDB, codex_dir: Path, *, rebuild: bool = False) -> SyncStats:
    """Incrementally index Codex CLI & Codex Desktop threads into MemoryDB."""
    stats = SyncStats(source=SOURCE_NAME)
    if not codex_dir.is_dir():
        return stats

    state_db = find_latest_versioned_db(codex_dir, "state")
    if state_db is not None:
        return _sync_from_sqlite(db, codex_dir, state_db, rebuild=rebuild)

    # Fallback for older Codex installations without state_*.sqlite
    sessions_dir = codex_dir / "sessions"
    if sessions_dir.is_dir():
        return _sync_from_rollout_dir(db, sessions_dir, rebuild=rebuild)

    return stats


def _sync_from_sqlite(
    db: MemoryDB, codex_dir: Path, state_db: Path, *, rebuild: bool
) -> SyncStats:
    stats = SyncStats(source=SOURCE_NAME)
    now = int(time.time())
    history_db = find_latest_versioned_db(codex_dir, "thread_history")
    wm_key = f"{SOURCE_NAME}:{state_db}"

    existing_rows = db.conn.execute(
        """
        SELECT s.external_id, s.updated_at, COUNT(m.id) AS msg_count
        FROM sessions s
        LEFT JOIN messages m ON m.session_key = s.session_key
        WHERE s.source = ?
        GROUP BY s.session_key
        """,
        (SOURCE_NAME,),
    ).fetchall()
    existing_map = {
        row["external_id"]: (row["updated_at"], int(row["msg_count"]))
        for row in existing_rows
    }

    max_updated_at = 0
    try:
        with open_readonly_sqlite(state_db) as state_conn:
            cols = {
                row["name"]
                for row in state_conn.execute("PRAGMA table_info(threads)").fetchall()
            }
            if "id" not in cols:
                raise RuntimeError(f"threads table in {state_db} is missing 'id' column")

            wanted = [
                c
                for c in (
                    "id",
                    "rollout_path",
                    "created_at",
                    "updated_at",
                    "source",
                    "cwd",
                    "title",
                    "first_user_message",
                    "preview",
                    "git_branch",
                )
                if c in cols
            ]
            thread_rows = state_conn.execute(
                f"SELECT {', '.join(wanted)} FROM threads"
            ).fetchall()

            history_ctx = (
                open_readonly_sqlite(history_db)
                if history_db is not None
                else None
            )
            history_conn = history_ctx.__enter__() if history_ctx is not None else None
            try:
                for row in thread_rows:
                    stats.scanned += 1
                    row_dict = dict(row)
                    thread_id = str(row_dict.get("id") or "").strip()
                    if not thread_id:
                        stats.skipped += 1
                        continue

                    raw_title = str(row_dict.get("title") or "").strip()
                    raw_source = str(row_dict.get("source") or "").strip().lower()
                    if raw_title.lower() == "guardian review" or "guardian" in raw_source:
                        if thread_id in existing_map:
                            db.delete_session(f"{SOURCE_NAME}:{thread_id}")
                        stats.skipped += 1
                        continue

                    created_at = parse_timestamp(row_dict.get("created_at"))
                    updated_at = parse_timestamp(row_dict.get("updated_at")) or created_at
                    if updated_at and updated_at > max_updated_at:
                        max_updated_at = updated_at

                    existing = existing_map.get(thread_id)
                    if (
                        not rebuild
                        and existing is not None
                        and updated_at is not None
                        and existing[0] == updated_at
                        and existing[1] > 0
                    ):
                        stats.skipped += 1
                        continue

                    cwd = row_dict.get("cwd") or None
                    git_branch = row_dict.get("git_branch") or None
                    rollout_raw = row_dict.get("rollout_path")

                    messages: list[MessageRecord] = []
                    files_touched: list[FileRecord] = []

                    if history_conn is not None:
                        messages, files_touched = _read_thread_history_items(
                            history_conn, thread_id, cwd
                        )

                    if not messages and isinstance(rollout_raw, str) and rollout_raw.strip():
                        r_path = Path(rollout_raw).expanduser()
                        r_msgs, r_files, r_meta = _parse_rollout_jsonl(r_path, cwd)
                        messages = r_msgs
                        files_touched.extend(r_files)
                        cwd = cwd or r_meta.get("cwd")
                        git_branch = git_branch or r_meta.get("git_branch")

                    # Fallback to preview/first_user_message if thread has no stored turns yet
                    if not messages:
                        fallback_msg = (
                            row_dict.get("first_user_message") or row_dict.get("preview")
                        )
                        if isinstance(fallback_msg, str) and fallback_msg.strip():
                            messages.append(
                                MessageRecord(
                                    role="user",
                                    content=fallback_msg.strip(),
                                    created_at=created_at,
                                )
                            )

                    if not messages and not files_touched:
                        stats.skipped += 1
                        continue

                    title = _derive_title(
                        row_dict.get("title")
                        or row_dict.get("first_user_message")
                        or row_dict.get("preview")
                        or (messages[0].content if messages else None)
                    )

                    session = SessionRecord(
                        session_key=f"{SOURCE_NAME}:{thread_id}",
                        source=SOURCE_NAME,
                        external_id=thread_id,
                        title=title,
                        cwd=cwd,
                        git_branch=git_branch,
                        url=None,
                        resume_cmd=_build_resume_cmd(thread_id, cwd),
                        source_path=str(rollout_raw) if rollout_raw else str(state_db),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    written = db.upsert_session(
                        session,
                        messages,
                        files_touched,
                        replace_messages=True,
                        overwrite_title=True,
                    )
                    stats.updated += 1
                    stats.messages_added += written
            finally:
                if history_ctx is not None:
                    history_ctx.__exit__(None, None, None)

        db.set_watermark(
            WatermarkRecord(
                source_key=wm_key,
                cursor_type="sqlite_cursor",
                cursor_value=str(max_updated_at),
                last_error=None,
                updated_at=now,
            )
        )
    except Exception as exc:  # noqa: BLE001
        stats.errors.append(f"{state_db}: {exc}")
        db.set_watermark(
            WatermarkRecord(
                source_key=wm_key,
                cursor_type="sqlite_cursor",
                cursor_value=str(max_updated_at),
                last_error=str(exc),
                updated_at=now,
            )
        )

    return stats


def _sync_from_rollout_dir(
    db: MemoryDB, sessions_dir: Path, *, rebuild: bool
) -> SyncStats:
    stats = SyncStats(source=SOURCE_NAME)
    now = int(time.time())

    for path in sorted(sessions_dir.rglob("*.jsonl")):
        if not path.is_file() or path.name.startswith("."):
            continue
        stats.scanned += 1
        wm_key = f"{SOURCE_NAME}:{path}"
        try:
            st = path.stat()
        except OSError as exc:
            stats.errors.append(f"stat failed for {path}: {exc}")
            continue

        wm = None if rebuild else db.get_watermark(wm_key)
        if (
            wm is not None
            and wm.last_error is None
            and wm.inode == st.st_ino
            and wm.file_size == st.st_size
            and wm.mtime_ns == st.st_mtime_ns
        ):
            stats.skipped += 1
            continue

        try:
            messages, files_touched, meta = _parse_rollout_jsonl(path, None)
            if not messages and not files_touched:
                stats.skipped += 1
                continue
            thread_id = meta.get("id") or path.stem
            cwd = meta.get("cwd")
            git_branch = meta.get("git_branch")
            timestamps = [m.created_at for m in messages if m.created_at is not None]
            created_at = min(timestamps) if timestamps else int(st.st_mtime)
            updated_at = max(timestamps) if timestamps else int(st.st_mtime)
            first_user = next((m.content for m in messages if m.role == "user"), None)

            session = SessionRecord(
                session_key=f"{SOURCE_NAME}:{thread_id}",
                source=SOURCE_NAME,
                external_id=thread_id,
                title=_derive_title(first_user),
                cwd=cwd,
                git_branch=git_branch,
                url=None,
                resume_cmd=_build_resume_cmd(thread_id, cwd),
                source_path=str(path),
                created_at=created_at,
                updated_at=updated_at,
            )
            written = db.upsert_session(
                session,
                messages,
                files_touched,
                replace_messages=True,
                overwrite_title=True,
            )
            db.set_watermark(
                WatermarkRecord(
                    source_key=wm_key,
                    cursor_type="jsonl_offset",
                    inode=st.st_ino,
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    byte_offset=st.st_size,
                    last_error=None,
                    updated_at=now,
                )
            )
            stats.updated += 1
            stats.messages_added += written
        except Exception as exc:  # noqa: BLE001
            stats.errors.append(f"{path}: {exc}")
            db.set_watermark(
                WatermarkRecord(
                    source_key=wm_key,
                    cursor_type="jsonl_offset",
                    inode=st.st_ino,
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    last_error=str(exc),
                    updated_at=now,
                )
            )

    return stats

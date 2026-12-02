"""Importer for Anthropic Claude Web data exports (`conversations.json` or `.zip`)."""

from __future__ import annotations

from typing import Any

from memory_mcp.db import MemoryDB
from memory_mcp.models import FileRecord, MessageRecord, SessionRecord, SyncStats
from memory_mcp.readers.claude_code import parse_timestamp

SOURCE_NAME = "claude_web"


def _derive_title(raw: str | None, max_len: int = 100) -> str | None:
    if not raw:
        return None
    single = " ".join(raw.split())
    if not single:
        return None
    if len(single) <= max_len:
        return single
    return single[: max_len - 3].rstrip() + "..."


def _extract_claude_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, list) and content:
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or "").lower() == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        if parts:
            return "\n\n".join(parts)

    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return ""


def _extract_attachments(msg: dict[str, Any]) -> list[FileRecord]:
    files: list[FileRecord] = []
    for key in ("attachments", "files"):
        items = msg.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("file_name") or item.get("name")
            if isinstance(name, str) and name.strip():
                files.append(FileRecord(path=name.strip(), action="reference"))
    return files


def import_claude_web_conversations(
    db: MemoryDB,
    conversations: list[Any],
    *,
    source_path: str | None = None,
) -> SyncStats:
    """Idempotently import Claude Web conversations from decoded conversations.json entries."""
    stats = SyncStats(source=SOURCE_NAME)

    for conv in conversations:
        if not isinstance(conv, dict):
            continue
        stats.scanned += 1

        raw_id = conv.get("uuid") or conv.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            stats.skipped += 1
            continue
        external_id = raw_id.strip()

        raw_messages = conv.get("chat_messages")
        if not isinstance(raw_messages, list):
            stats.skipped += 1
            continue

        created_at = parse_timestamp(conv.get("created_at"))
        updated_at = parse_timestamp(conv.get("updated_at"))
        messages: list[MessageRecord] = []
        files_touched: list[FileRecord] = []

        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue

            sender = str(msg.get("sender") or msg.get("role") or "").lower()
            if sender in ("human", "user"):
                role = "user"
            elif sender == "assistant":
                role = "assistant"
            else:
                continue

            files_touched.extend(_extract_attachments(msg))
            text = _extract_claude_message_text(msg)
            if not text:
                continue

            ts = parse_timestamp(msg.get("created_at")) or parse_timestamp(msg.get("updated_at"))
            if ts is not None:
                if created_at is None or ts < created_at:
                    created_at = ts
                if updated_at is None or ts > updated_at:
                    updated_at = ts

            messages.append(MessageRecord(role=role, content=text, created_at=ts))

        if not messages:
            stats.skipped += 1
            continue

        first_user = next((m.content for m in messages if m.role == "user"), None)
        raw_name = conv.get("name") if isinstance(conv.get("name"), str) else None
        title = _derive_title(raw_name) or _derive_title(first_user)

        session = SessionRecord(
            session_key=f"{SOURCE_NAME}:{external_id}",
            source=SOURCE_NAME,
            external_id=external_id,
            title=title,
            cwd=None,
            git_branch=None,
            url=f"https://claude.ai/chat/{external_id}",
            resume_cmd=None,
            source_path=source_path,
            created_at=created_at,
            updated_at=updated_at or created_at,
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

    return stats

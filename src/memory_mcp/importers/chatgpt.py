"""Importer for OpenAI ChatGPT data exports (`conversations.json` or `.zip`)."""

from __future__ import annotations

from typing import Any

from memory_mcp.db import MemoryDB
from memory_mcp.models import MessageRecord, SessionRecord, SyncStats
from memory_mcp.readers.claude_code import parse_timestamp

SOURCE_NAME = "chatgpt_web"

_SKIP_CONTENT_TYPES = frozenset(
    {
        "thoughts",
        "reasoning_recap",
        "execution_output",
        "system_error",
        "model_editable_context",
        "user_editable_context",
        "tether_browsing_display",
        "tether_quote",
    }
)


def _derive_title(raw: str | None, max_len: int = 100) -> str | None:
    if not raw:
        return None
    single = " ".join(raw.split())
    if not single:
        return None
    if len(single) <= max_len:
        return single
    return single[: max_len - 3].rstrip() + "..."


def _extract_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, dict):
        return ""

    content_type = str(content.get("content_type") or "").lower()
    if content_type in _SKIP_CONTENT_TYPES:
        return ""

    parts = content.get("parts")
    if isinstance(parts, list):
        chunks: list[str] = []
        for part in parts:
            if isinstance(part, str):
                if part.strip():
                    chunks.append(part.strip())
            elif isinstance(part, dict):
                ptype = str(part.get("content_type") or "").lower()
                if ptype in ("", "text"):
                    txt = part.get("text")
                    if isinstance(txt, str) and txt.strip():
                        chunks.append(txt.strip())
        if chunks:
            return "\n\n".join(chunks)

    text_field = content.get("text")
    if isinstance(text_field, str) and text_field.strip():
        return text_field.strip()
    return ""


def _ordered_nodes(conv: dict[str, Any]) -> list[dict[str, Any]]:
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return []

    current_id = conv.get("current_node")
    if isinstance(current_id, str) and current_id in mapping:
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        node_id: str | None = current_id
        while node_id and node_id not in seen:
            seen.add(node_id)
            node = mapping.get(node_id)
            if not isinstance(node, dict):
                break
            chain.append(node)
            parent = node.get("parent")
            node_id = parent if isinstance(parent, str) else None
        chain.reverse()
        return chain

    # Fallback when current_node is absent: sort all nodes with messages by create_time
    nodes = [n for n in mapping.values() if isinstance(n, dict) and isinstance(n.get("message"), dict)]
    nodes.sort(key=lambda n: parse_timestamp(n["message"].get("create_time")) or 0)
    return nodes


def import_chatgpt_conversations(
    db: MemoryDB,
    conversations: list[Any],
    *,
    source_path: str | None = None,
) -> SyncStats:
    """Idempotently import ChatGPT conversations from decoded conversations.json entries."""
    stats = SyncStats(source=SOURCE_NAME)

    for conv in conversations:
        if not isinstance(conv, dict):
            continue
        stats.scanned += 1

        raw_id = conv.get("id") or conv.get("conversation_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            stats.skipped += 1
            continue
        external_id = raw_id.strip()

        messages: list[MessageRecord] = []
        created_at = parse_timestamp(conv.get("create_time"))
        updated_at = parse_timestamp(conv.get("update_time"))

        for node in _ordered_nodes(conv):
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue

            metadata = msg.get("metadata")
            if isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"):
                continue

            author = msg.get("author")
            role = str(author.get("role") or "").lower() if isinstance(author, dict) else ""
            if role not in ("user", "assistant"):
                continue

            recipient = msg.get("recipient")
            if isinstance(recipient, str) and recipient.strip() and recipient.strip().lower() != "all":
                continue

            text = _extract_message_text(msg)
            if not text:
                continue

            ts = parse_timestamp(msg.get("create_time")) or parse_timestamp(msg.get("update_time"))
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
        title = _derive_title(conv.get("title") if isinstance(conv.get("title"), str) else None) or _derive_title(first_user)

        session = SessionRecord(
            session_key=f"{SOURCE_NAME}:{external_id}",
            source=SOURCE_NAME,
            external_id=external_id,
            title=title,
            cwd=None,
            git_branch=None,
            url=f"https://chatgpt.com/c/{external_id}",
            resume_cmd=None,
            source_path=source_path,
            created_at=created_at,
            updated_at=updated_at or created_at,
        )
        written = db.upsert_session(
            session,
            messages,
            replace_messages=True,
            overwrite_title=True,
        )
        stats.updated += 1
        stats.messages_added += written

    return stats

"""Importer for Google Takeout Gemini Apps exports (`MyActivity.json` or `MyActivity.html`)."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

from memory_mcp.db import MemoryDB
from memory_mcp.models import MessageRecord, SessionRecord, SyncStats
from memory_mcp.readers.claude_code import parse_timestamp

SOURCE_NAME = "gemini_web"

_THREAD_URL_RE = re.compile(
    r"https?://(?:gemini\.google\.com/app|bard\.google\.com/chat)/([A-Za-z0-9_-]+)"
)
_PROMPT_PREFIX_RE = re.compile(r"^(?:Prompted|Asked)\s+", re.IGNORECASE)
_TZ_SUFFIX_RE = re.compile(r"\s+[A-Z]{2,5}(?:[+-]\d{1,2}(?::?\d{2})?)?$")

_HTML_DATE_FORMATS = (
    "%b %d, %Y, %I:%M:%S %p",
    "%b %d, %Y, %H:%M:%S",
    "%d %b %Y, %H:%M:%S",
    "%d %b %Y, %I:%M:%S %p",
    "%B %d, %Y, %I:%M:%S %p",
    "%Y-%m-%d %H:%M:%S",
)

_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}
)


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and low in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and low in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.strip() for line in raw.splitlines()]
        cleaned: list[str] = []
        prev_blank = False
        for line in lines:
            if not line:
                if not prev_blank and cleaned:
                    cleaned.append("")
                prev_blank = True
            else:
                cleaned.append(line)
                prev_blank = False
        return "\n".join(cleaned).strip()


def html_to_text(raw_html: str) -> str:
    """Convert an HTML fragment into readable plain text."""
    if not raw_html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _parse_takeout_time(value: Any) -> int | None:
    ts = parse_timestamp(value)
    if ts is not None:
        return ts
    if not isinstance(value, str):
        return None
    cleaned = html.unescape(value).replace("\u202f", " ").replace("\u00a0", " ").strip()
    if not cleaned:
        return None
    without_tz = _TZ_SUFFIX_RE.sub("", cleaned).strip()
    for candidate in (cleaned, without_tz):
        for fmt in _HTML_DATE_FORMATS:
            try:
                dt = datetime.strptime(candidate, fmt).replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                continue
    return None


def _extract_thread_url_and_id(raw_url: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, None
    match = _THREAD_URL_RE.search(raw_url)
    if not match:
        return None, None
    return match.group(0), match.group(1)


def _derive_title(prompt: str, max_len: int = 100) -> str | None:
    single = " ".join(prompt.split())
    if not single:
        return None
    if len(single) <= max_len:
        return single
    return single[: max_len - 3].rstrip() + "..."


def _deterministic_id(ts: int | None, prompt: str) -> str:
    seed = f"{ts or 0}:{prompt.strip()}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:16]


def _upsert_gemini_entry(
    db: MemoryDB,
    *,
    prompt: str,
    response: str,
    ts: int | None,
    raw_url: str | None,
    source_path: str | None,
) -> int:
    url, url_id = _extract_thread_url_and_id(raw_url)
    external_id = url_id or _deterministic_id(ts, prompt)

    messages = [MessageRecord(role="user", content=prompt, created_at=ts)]
    if response.strip():
        messages.append(MessageRecord(role="assistant", content=response.strip(), created_at=ts))

    session = SessionRecord(
        session_key=f"{SOURCE_NAME}:{external_id}",
        source=SOURCE_NAME,
        external_id=external_id,
        title=_derive_title(prompt),
        cwd=None,
        git_branch=None,
        url=url,
        resume_cmd=None,
        source_path=source_path,
        created_at=ts,
        updated_at=ts,
    )
    return db.upsert_session(
        session,
        messages,
        replace_messages=True,
        overwrite_title=True,
    )


def import_gemini_json(
    db: MemoryDB,
    entries: list[Any],
    *,
    source_path: str | None = None,
) -> SyncStats:
    """Idempotently import Google Takeout Gemini Apps MyActivity.json entries."""
    stats = SyncStats(source=SOURCE_NAME)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        stats.scanned += 1

        raw_title = str(entry.get("title") or "").strip()
        if not raw_title or not _PROMPT_PREFIX_RE.match(raw_title):
            stats.skipped += 1
            continue

        prompt = _PROMPT_PREFIX_RE.sub("", raw_title, count=1).strip()
        if not prompt:
            stats.skipped += 1
            continue

        response_parts: list[str] = []
        safe_items = entry.get("safeHtmlItem")
        if isinstance(safe_items, list):
            for item in safe_items:
                if isinstance(item, dict) and isinstance(item.get("html"), str):
                    txt = html_to_text(item["html"])
                    if txt:
                        response_parts.append(txt)

        if not response_parts:
            subtitles = entry.get("subtitles")
            if isinstance(subtitles, list):
                for sub in subtitles:
                    if isinstance(sub, dict) and isinstance(sub.get("name"), str):
                        val = sub["name"].strip()
                        if val and not val.lower().startswith("gem "):
                            response_parts.append(val)

        ts = _parse_takeout_time(entry.get("time"))
        written = _upsert_gemini_entry(
            db,
            prompt=prompt,
            response="\n\n".join(response_parts),
            ts=ts,
            raw_url=entry.get("titleUrl"),
            source_path=source_path,
        )
        stats.updated += 1
        stats.messages_added += written

    return stats


class _TakeoutActivityHtmlParser(HTMLParser):
    """Extract outer-cell content blocks and hrefs from Google Takeout MyActivity.html."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cells: list[tuple[str, list[str]]] = []
        self._in_cell = False
        self._cell_depth = 0
        self._buf: list[str] = []
        self._hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()

        if not self._in_cell and low == "div" and "content-cell" in classes and "mdl-typography--body-1" in classes:
            self._in_cell = True
            self._cell_depth = 1
            self._buf = []
            self._hrefs = []
            return

        if self._in_cell:
            if low == "div":
                self._cell_depth += 1
            if low == "a" and attr_map.get("href"):
                self._hrefs.append(attr_map["href"])
            if low in _BLOCK_TAGS:
                self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if not self._in_cell:
            return
        low = tag.lower()
        if low == "div":
            self._cell_depth -= 1
            if self._cell_depth == 0:
                self._in_cell = False
                self.cells.append(("".join(self._buf), self._hrefs))
                self._buf = []
                self._hrefs = []
                return
        if low in _BLOCK_TAGS:
            self._buf.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._buf.append(data)


def import_gemini_html(
    db: MemoryDB,
    html_text: str,
    *,
    source_path: str | None = None,
) -> SyncStats:
    """Idempotently import Google Takeout Gemini Apps MyActivity.html entries."""
    stats = SyncStats(source=SOURCE_NAME)
    parser = _TakeoutActivityHtmlParser()
    parser.feed(html_text)
    parser.close()

    for raw_text, hrefs in parser.cells:
        stats.scanned += 1
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if not lines or not _PROMPT_PREFIX_RE.match(lines[0]):
            stats.skipped += 1
            continue

        prompt_lines: list[str] = [_PROMPT_PREFIX_RE.sub("", lines[0], count=1).strip()]
        ts: int | None = None
        response_lines: list[str] = []

        for idx, line in enumerate(lines[1:], start=1):
            parsed_ts = _parse_takeout_time(line)
            if parsed_ts is not None and ts is None:
                ts = parsed_ts
                response_lines = lines[idx + 1 :]
                break
            prompt_lines.append(line)

        prompt = "\n".join(p for p in prompt_lines if p).strip()
        if not prompt:
            stats.skipped += 1
            continue

        thread_url = next((h for h in hrefs if _THREAD_URL_RE.search(h)), None)
        written = _upsert_gemini_entry(
            db,
            prompt=prompt,
            response="\n".join(response_lines).strip(),
            ts=ts,
            raw_url=thread_url,
            source_path=source_path,
        )
        stats.updated += 1
        stats.messages_added += written

    return stats

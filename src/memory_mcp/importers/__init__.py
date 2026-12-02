"""Auto-detecting importers for ChatGPT, Claude Web and Google Takeout Gemini exports."""

from __future__ import annotations

import hashlib
import json
import time
import zipfile
from pathlib import Path
from typing import Any

from memory_mcp.db import MemoryDB
from memory_mcp.importers.chatgpt import import_chatgpt_conversations
from memory_mcp.importers.claude_web import import_claude_web_conversations
from memory_mcp.importers.gemini_takeout import import_gemini_html, import_gemini_json
from memory_mcp.models import SyncStats, WatermarkRecord

VALID_FORMATS = ("auto", "chatgpt", "claude", "gemini")


def _detect_json_format(data: Any) -> str | None:
    if not isinstance(data, list):
        return None
    for item in data:
        if not isinstance(item, dict):
            continue
        if "mapping" in item:
            return "chatgpt"
        if "chat_messages" in item or ("uuid" in item and "name" in item):
            return "claude"
        if (
            "safeHtmlItem" in item
            or str(item.get("header") or "").lower() in ("gemini apps", "bard")
            or str(item.get("title") or "").startswith(("Prompted ", "Asked "))
        ):
            return "gemini"
    return None


def _merge_stats(stats_list: list[SyncStats]) -> list[SyncStats]:
    merged: dict[str, SyncStats] = {}
    for st in stats_list:
        cur = merged.get(st.source)
        if cur is None:
            merged[st.source] = SyncStats(
                source=st.source,
                scanned=st.scanned,
                updated=st.updated,
                skipped=st.skipped,
                messages_added=st.messages_added,
                errors=list(st.errors),
            )
        else:
            cur.scanned += st.scanned
            cur.updated += st.updated
            cur.skipped += st.skipped
            cur.messages_added += st.messages_added
            cur.errors.extend(st.errors)
    return list(merged.values())


def _is_claude_manifest(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("data_files"), list)


def _import_json_bytes(
    db: MemoryDB,
    raw: bytes,
    *,
    fmt: str,
    source_path: str,
) -> SyncStats:
    data = json.loads(raw.decode("utf-8", errors="replace"))
    if _is_claude_manifest(data):
        conv_files = [
            str(item.get("filename") or item.get("category") or "")
            for item in data["data_files"]
            if isinstance(item, dict) and item.get("category") == "conversations"
        ]
        hint = ", ".join(f for f in conv_files if f) or "conversations-*.zip"
        raise ValueError(
            f"{source_path} is a Claude export manifest, not a conversations archive. "
            f"Download {hint} via its export_url in your browser and import the zip instead."
        )
    resolved = _detect_json_format(data) if fmt == "auto" else fmt
    if resolved == "chatgpt":
        if not isinstance(data, list):
            raise ValueError(f"Expected JSON array for ChatGPT export: {source_path}")
        return import_chatgpt_conversations(db, data, source_path=source_path)
    if resolved == "claude":
        if not isinstance(data, list):
            raise ValueError(f"Expected JSON array for Claude Web export: {source_path}")
        return import_claude_web_conversations(db, data, source_path=source_path)
    if resolved == "gemini":
        if not isinstance(data, list):
            raise ValueError(f"Expected JSON array for Gemini Takeout export: {source_path}")
        return import_gemini_json(db, data, source_path=source_path)
    raise ValueError(f"Unable to detect export format for JSON file: {source_path}")


def _import_zip(db: MemoryDB, zip_path: Path, *, fmt: str) -> list[SyncStats]:
    results: list[SyncStats] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = [n for n in zf.namelist() if not n.endswith("/") and "__MACOSX" not in n]

        conv_jsons = sorted(
            n
            for n in names
            if Path(n).name == "conversations.json"
            or (Path(n).name.startswith("conversations-") and n.endswith(".json"))
        )
        gemini_jsons = sorted(
            n
            for n in names
            if Path(n).name.lower() == "myactivity.json"
            and (
                "gemini" in n.lower()
                or "bard" in n.lower()
                or fmt == "gemini"
                or len([x for x in names if Path(x).name.lower() == "myactivity.json"]) == 1
            )
        )
        gemini_htmls = sorted(
            n
            for n in names
            if Path(n).name.lower() in ("myactivity.html", "myactivity.htm")
            and (
                "gemini" in n.lower()
                or "bard" in n.lower()
                or fmt == "gemini"
                or len([x for x in names if Path(x).name.lower() in ("myactivity.html", "myactivity.htm")]) == 1
            )
        )

        if fmt in ("auto", "chatgpt", "claude") and conv_jsons:
            for member in conv_jsons:
                raw = zf.read(member)
                results.append(
                    _import_json_bytes(
                        db, raw, fmt=fmt, source_path=f"{zip_path}!/{member}"
                    )
                )

        if fmt in ("auto", "gemini"):
            if gemini_jsons:
                for member in gemini_jsons:
                    raw = zf.read(member)
                    results.append(
                        _import_json_bytes(
                            db, raw, fmt="gemini", source_path=f"{zip_path}!/{member}"
                        )
                    )
            elif gemini_htmls:
                for member in gemini_htmls:
                    text = zf.read(member).decode("utf-8", errors="replace")
                    results.append(
                        import_gemini_html(
                            db, text, source_path=f"{zip_path}!/{member}"
                        )
                    )

    if not results:
        raise ValueError(
            f"No supported ChatGPT, Claude Web or Gemini Takeout export files found inside {zip_path}"
        )
    return _merge_stats(results)


def _import_directory(db: MemoryDB, dir_path: Path, *, fmt: str) -> list[SyncStats]:
    results: list[SyncStats] = []
    zip_files = sorted(p for p in dir_path.rglob("*.zip") if p.is_file())
    conv_jsons = sorted(
        p
        for p in dir_path.rglob("*.json")
        if p.name == "conversations.json" or p.name.startswith("conversations-")
    )
    gemini_jsons = sorted(
        p for p in dir_path.rglob("MyActivity.json") if p.is_file()
    )
    gemini_htmls = sorted(
        p for p in dir_path.rglob("MyActivity.html") if p.is_file()
    )

    for zpath in zip_files:
        try:
            results.extend(_import_zip(db, zpath, fmt=fmt))
        except ValueError:
            # Skip non-conversation category zips (e.g. light_metadata-000.zip)
            continue

    if fmt in ("auto", "chatgpt", "claude"):
        for path in conv_jsons:
            results.append(
                _import_json_bytes(db, path.read_bytes(), fmt=fmt, source_path=str(path))
            )

    if fmt in ("auto", "gemini"):
        if gemini_jsons:
            for path in gemini_jsons:
                results.append(
                    _import_json_bytes(db, path.read_bytes(), fmt="gemini", source_path=str(path))
                )
        elif gemini_htmls:
            for path in gemini_htmls:
                results.append(
                    import_gemini_html(
                        db,
                        path.read_text(encoding="utf-8", errors="replace"),
                        source_path=str(path),
                    )
                )

    if not results:
        raise ValueError(f"No supported export files found under directory: {dir_path}")
    return _merge_stats(results)


def import_export(
    db: MemoryDB,
    target_path: Path,
    *,
    fmt: str = "auto",
) -> list[SyncStats]:
    """Import a ChatGPT, Claude Web or Gemini Takeout export from a zip, file or directory."""
    if fmt not in VALID_FORMATS:
        raise ValueError(f"Unsupported format '{fmt}'. Expected one of: {', '.join(VALID_FORMATS)}")

    path = target_path.expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Export path not found: {target_path}")

    now = int(time.time())
    wm_key = f"import:{path}"

    try:
        if path.is_dir():
            results = _import_directory(db, path, fmt=fmt)
            digest = None
        elif path.suffix.lower() == ".zip":
            results = _import_zip(db, path, fmt=fmt)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        elif path.suffix.lower() == ".json":
            raw = path.read_bytes()
            results = [_import_json_bytes(db, raw, fmt=fmt, source_path=str(path))]
            digest = hashlib.sha256(raw).hexdigest()[:16]
        elif path.suffix.lower() in (".html", ".htm"):
            if fmt not in ("auto", "gemini"):
                raise ValueError(f"HTML imports are only supported for Gemini Takeout, got format '{fmt}'")
            raw = path.read_bytes()
            results = [
                import_gemini_html(
                    db, raw.decode("utf-8", errors="replace"), source_path=str(path)
                )
            ]
            digest = hashlib.sha256(raw).hexdigest()[:16]
        else:
            raise ValueError(
                f"Unsupported file extension '{path.suffix}'. Expected .zip, .json, .html or a directory."
            )

        db.set_watermark(
            WatermarkRecord(
                source_key=wm_key,
                cursor_type="import_hash",
                cursor_value=digest,
                last_error=None,
                updated_at=now,
            )
        )
        return results
    except Exception as exc:
        db.set_watermark(
            WatermarkRecord(
                source_key=wm_key,
                cursor_type="import_hash",
                last_error=str(exc),
                updated_at=now,
            )
        )
        raise


__all__ = ["VALID_FORMATS", "import_export"]

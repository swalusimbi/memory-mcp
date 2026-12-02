"""Zero-dependency stdio JSON-RPC 2.0 MCP server (`memory-mcp`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence, TextIO

from memory_mcp import __version__
from memory_mcp.config import Config
from memory_mcp.db import MemoryDB
from memory_mcp.sync import sync_all

DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
    }
)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_sessions",
        "description": (
            "Search or browse past AI coding and chat sessions. "
            "Provide query for ranked SQLite FTS5 full-text search, or omit query and pass "
            "date/metadata filters (month, since, until, source, cwd_filter, file_filter, days_ago) "
            "to list matching sessions newest-first with title, date, snippet, cwd, files, url and resume_cmd."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional search terms or quoted phrases to match across session turns and titles.",
                },
                "source": {
                    "type": "string",
                    "description": "Optional source filter (claude_code, codex, antigravity, chatgpt_web, claude_web, gemini_web).",
                },
                "cwd_filter": {
                    "type": "string",
                    "description": "Optional substring filter on session working directory.",
                },
                "file_filter": {
                    "type": "string",
                    "description": "Optional touched file path, filename or extension filter (e.g. .php or auth.php).",
                },
                "days_ago": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Only return sessions updated within the last N days.",
                },
                "month": {
                    "type": "string",
                    "description": "Filter sessions active in a specific month (YYYY-MM, e.g. 2025-06).",
                },
                "since": {
                    "type": "string",
                    "description": "Start of date range (YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601).",
                },
                "until": {
                    "type": "string",
                    "description": "End of date range (YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 10,
                    "description": "Maximum number of sessions to return.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_session_transcript",
        "description": (
            "Load structured conversation turns for a specific session_key. "
            "Use tail=true for recent turns, offset (a turn_index) for pagination via next_offset "
            "or around_query to jump to the turn matching the most terms (check around_query_matched). "
            "For a long session, first pass roles=['user'] with a large max_turns to get a compact "
            "outline of what was asked, then fetch the answer with offset=<turn_index> and max_turns=2 or 3. "
            "Content is capped at max_chars: long turns come back shortened with truncated=true and "
            "full_chars, so request that turn alone (max_turns=1) with a higher max_chars to read it whole."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_key": {
                    "type": "string",
                    "description": "Session key returned by search_sessions or find_by_file_or_folder.",
                },
                "max_turns": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 30,
                    "description": "Maximum number of turns to return.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "First turn_index to return (0-based). Use next_offset from a previous call to page.",
                },
                "tail": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, return the last max_turns turns of the session.",
                },
                "around_query": {
                    "type": "string",
                    "description": (
                        "Optional search terms to center the slice on the turn matching the most of them. "
                        "When nothing matches, around_query_matched is false and the slice falls back to "
                        "tail, offset or the start."
                    ),
                },
                "roles": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["user", "assistant"]},
                    "description": "Only return turns with these roles. ['user'] gives a compact outline.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 200000,
                    "default": 20000,
                    "description": "Approximate cap on total turn content returned.",
                },
            },
            "required": ["session_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_by_file_or_folder",
        "description": (
            "Find sessions across local coding agents that edited, wrote or read a matching "
            "file path, filename, folder or extension."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_fragment": {
                    "type": "string",
                    "description": "File extension (e.g. .php), filename (e.g. auth.php) or folder substring.",
                },
                "action": {
                    "type": "string",
                    "enum": ["read", "edit", "write", "reference"],
                    "description": "Optional filter on file action.",
                },
                "source": {
                    "type": "string",
                    "description": "Optional source filter (claude_code, codex, antigravity).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "Maximum number of sessions to return.",
                },
            },
            "required": ["path_fragment"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_index_status",
        "description": (
            "Return per-source session, message and file counts, database size, "
            "last sync time and any recorded sync errors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, indent=2, ensure_ascii=False)
    )
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def _as_optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Parameter '{name}' must be an integer")
    return value


_TRANSCRIPT_ROLES = frozenset({"user", "assistant"})
DEFAULT_TRANSCRIPT_MAX_CHARS = 20000
DEFAULT_TRANSCRIPT_MAX_FILES = 25


def _as_optional_roles(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("Parameter 'roles' must be a list of strings")
    invalid = sorted(set(value) - _TRANSCRIPT_ROLES)
    if invalid:
        raise ValueError(f"Parameter 'roles' has unknown roles: {', '.join(invalid)}")
    return value or None


def _as_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{name}' must be a string")
    stripped = value.strip()
    return stripped or None


class McpServer:
    """Stateful stdio MCP server backed by MemoryDB."""

    def __init__(
        self,
        db: MemoryDB,
        config: Config,
        *,
        auto_sync: bool = True,
    ) -> None:
        self.db = db
        self.config = config
        self.auto_sync = auto_sync

    def _maybe_sync(self) -> None:
        if self.auto_sync:
            sync_all(self.db, self.config, force=False)

    def handle_message(self, raw_message: Any) -> dict[str, Any] | None:
        """Process a decoded JSON-RPC message and return a response dict (or None for notifications)."""
        if not isinstance(raw_message, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request")

        req_id = raw_message.get("id")
        method = raw_message.get("method")
        params = raw_message.get("params") or {}

        if not isinstance(method, str):
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        # Notifications do not carry an id and must not receive a response
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_version = (
                params.get("protocolVersion") if isinstance(params, dict) else None
            )
            negotiated = (
                client_version
                if isinstance(client_version, str)
                and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "memory-mcp",
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params")
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid tool call parameters")
            return _jsonrpc_result(req_id, self._dispatch_tool(tool_name, arguments))

        if req_id is None:
            return None

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "search_sessions":
                query = _as_optional_str(args.get("query"), "query")
                limit = _as_optional_int(args.get("limit"), "limit")
                days_ago = _as_optional_int(args.get("days_ago"), "days_ago")
                self._maybe_sync()
                hits = self.db.search_sessions(
                    query,
                    source=_as_optional_str(args.get("source"), "source"),
                    cwd_filter=_as_optional_str(args.get("cwd_filter"), "cwd_filter"),
                    file_filter=_as_optional_str(args.get("file_filter"), "file_filter"),
                    days_ago=days_ago,
                    since=_as_optional_str(args.get("since"), "since"),
                    until=_as_optional_str(args.get("until"), "until"),
                    month=_as_optional_str(args.get("month"), "month"),
                    limit=max(1, min(limit if limit is not None else 10, 100)),
                )
                return _tool_text_result(
                    {"count": len(hits), "results": [h.to_dict() for h in hits]}
                )

            if name == "get_session_transcript":
                session_key = _as_optional_str(args.get("session_key"), "session_key")
                if not session_key:
                    return _tool_text_result("Parameter 'session_key' is required", is_error=True)
                max_turns = _as_optional_int(args.get("max_turns"), "max_turns")
                offset = _as_optional_int(args.get("offset"), "offset")
                tail = bool(args.get("tail", False))
                around_query = _as_optional_str(args.get("around_query"), "around_query")
                roles = _as_optional_roles(args.get("roles"))
                max_chars = _as_optional_int(args.get("max_chars"), "max_chars")
                self._maybe_sync()
                transcript = self.db.get_session_transcript(
                    session_key,
                    max_turns=max(1, min(max_turns if max_turns is not None else 30, 200)),
                    offset=offset,
                    tail=tail,
                    around_query=around_query,
                    roles=roles,
                    max_chars=max(
                        1000,
                        min(max_chars if max_chars is not None else DEFAULT_TRANSCRIPT_MAX_CHARS, 200000),
                    ),
                    max_files=DEFAULT_TRANSCRIPT_MAX_FILES,
                )
                if transcript is None:
                    return _tool_text_result(f"Session not found: {session_key}", is_error=True)
                return _tool_text_result(transcript.to_dict())

            if name == "find_by_file_or_folder":
                path_fragment = _as_optional_str(args.get("path_fragment"), "path_fragment")
                if not path_fragment:
                    return _tool_text_result(
                        "Parameter 'path_fragment' is required", is_error=True
                    )
                limit = _as_optional_int(args.get("limit"), "limit")
                self._maybe_sync()
                matches = self.db.find_by_file_or_folder(
                    path_fragment,
                    action=_as_optional_str(args.get("action"), "action"),
                    source=_as_optional_str(args.get("source"), "source"),
                    limit=max(1, min(limit if limit is not None else 10, 50)),
                )
                return _tool_text_result(
                    {"count": len(matches), "results": [m.to_dict() for m in matches]}
                )

            if name == "get_index_status":
                return _tool_text_result(self.db.get_index_status())

            return _tool_text_result(f"Unknown tool: {name}", is_error=True)
        except ValueError as exc:
            return _tool_text_result(str(exc), is_error=True)
        except Exception as exc:  # noqa: BLE001
            return _tool_text_result(f"Tool execution failed: {exc}", is_error=True)

    def serve_stdio(self, in_stream: TextIO, out_stream: TextIO) -> None:
        """Read newline-delimited JSON-RPC messages from in_stream and write replies to out_stream."""
        for raw_line in in_stream:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                message = json.loads(stripped)
            except json.JSONDecodeError:
                err_resp = _jsonrpc_error(None, -32700, "Parse error")
                out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue

            response = self.handle_message(message)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
                out_stream.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="memory-mcp",
        description="Stdio MCP server exposing local AI session search tools.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to memory.sqlite (overrides MEMORY_MCP_DB)",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Disable automatic incremental sync on tool calls",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    config = Config.from_env(db_path=args.db)
    with MemoryDB(config.db_path) as db:
        server = McpServer(db, config, auto_sync=not args.no_sync)
        server.serve_stdio(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

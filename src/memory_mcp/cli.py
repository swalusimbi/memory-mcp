"""Terminal CLI (`aisearch`) for indexing, importing and searching AI sessions."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from memory_mcp.config import Config
from memory_mcp.db import MemoryDB
from memory_mcp.importers import VALID_FORMATS, import_export
from memory_mcp.models import SearchHit
from memory_mcp.sync import LOCAL_READERS, sync_all

_SUBCOMMANDS = frozenset({"search", "list", "import", "files", "show", "sync", "status"})
_GLOBAL_VALUE_FLAGS = frozenset({"--db"})
_GLOBAL_BOOL_FLAGS = frozenset({"--json", "--no-sync"})


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Insert implicit 'search' when the first positional arg is a search query."""
    args = list(argv)
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("-h", "--help"):
            return args
        if tok in _GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if any(tok.startswith(f"{flag}=") for flag in _GLOBAL_VALUE_FLAGS):
            idx += 1
            continue
        if tok in _GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if tok.startswith("-"):
            # Unknown leading flag before any subcommand: treat as search flag
            args.insert(idx, "search")
            return args
        if tok not in _SUBCOMMANDS:
            args.insert(idx, "search")
        return args
    return args


def _format_ts(ts: int | None) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _display_path(path: str, cwd: str | None) -> str:
    if cwd:
        norm_path = path.replace("\\", "/")
        prefix = cwd.replace("\\", "/").rstrip("/") + "/"
        if norm_path.startswith(prefix):
            return norm_path[len(prefix) :]
    return path


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to memory.sqlite (overrides MEMORY_MCP_DB)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output JSON",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip incremental sync before querying",
    )


def _add_session_filter_flags(parser: argparse.ArgumentParser, *, default_limit: int) -> None:
    parser.add_argument("--source", default=None, help="Filter by source name")
    parser.add_argument("--cwd", default=None, help="Filter by working directory substring")
    parser.add_argument(
        "--file",
        dest="file_filter",
        default=None,
        help="Filter by touched file path, filename or extension (e.g. .php)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Only include sessions updated within the last N days",
    )
    parser.add_argument(
        "--month",
        default=None,
        help="Filter sessions active in a month (YYYY-MM, e.g. 2025-06)",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Start of date range (YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601)",
    )
    parser.add_argument(
        "--until",
        default=None,
        help="End of date range (YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601)",
    )
    parser.add_argument("--limit", type=int, default=default_limit, help="Maximum results to return")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aisearch",
        description="Search past AI coding and chat sessions indexed in memory.sqlite.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to memory.sqlite (overrides MEMORY_MCP_DB)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip incremental sync before querying",
    )

    subparsers = parser.add_subparsers(dest="command")

    p_search = subparsers.add_parser("search", help="Full-text search across sessions")
    p_search.add_argument("query", nargs="+", help="Search query terms")
    _add_session_filter_flags(p_search, default_limit=10)
    _add_common_flags(p_search)

    p_list = subparsers.add_parser(
        "list", help="Browse sessions by month, date range or source without a keyword"
    )
    _add_session_filter_flags(p_list, default_limit=20)
    _add_common_flags(p_list)

    p_import = subparsers.add_parser(
        "import", help="Import ChatGPT, Claude Web or Gemini Takeout export archives"
    )
    p_import.add_argument(
        "path",
        type=Path,
        help="Path to a .zip archive, conversations.json, MyActivity.json/html or directory",
    )
    p_import.add_argument(
        "--format",
        dest="fmt",
        choices=VALID_FORMATS,
        default="auto",
        help="Export format (default: auto)",
    )
    _add_common_flags(p_import)

    p_files = subparsers.add_parser(
        "files", help="Find sessions that edited, wrote or read a file or folder"
    )
    p_files.add_argument("path_fragment", help="Path substring, filename or extension (e.g. .php)")
    p_files.add_argument(
        "--action",
        choices=("read", "edit", "write", "reference"),
        default=None,
        help="Filter by file action",
    )
    p_files.add_argument("--source", default=None, help="Filter by source name")
    p_files.add_argument("--limit", type=int, default=10, help="Maximum sessions to return")
    _add_common_flags(p_files)

    p_show = subparsers.add_parser("show", help="Display transcript turns for a session")
    p_show.add_argument("session_key", help="Session key (e.g. claude_code:<id>)")
    p_show.add_argument("--max-turns", type=int, default=30, help="Maximum turns to show")
    p_show.add_argument("--offset", type=int, default=None, help="Starting turn offset")
    p_show.add_argument("--tail", action="store_true", help="Show the most recent turns")
    p_show.add_argument(
        "--role",
        dest="roles",
        action="append",
        choices=["user", "assistant"],
        default=None,
        help="Only show turns with this role (repeatable); --role user gives an outline",
    )
    p_show.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="Cap total turn content, shortening long turns (default: no cap)",
    )
    p_show.add_argument(
        "--around",
        dest="around_query",
        default=None,
        help="Center transcript slice around a matching query",
    )
    _add_common_flags(p_show)

    p_sync = subparsers.add_parser("sync", help="Run incremental sync for local sources")
    p_sync.add_argument(
        "--source",
        action="append",
        choices=sorted(LOCAL_READERS.keys()),
        default=None,
        help="Limit sync to one or more sources",
    )
    p_sync.add_argument(
        "--rebuild",
        action="store_true",
        help="Ignore watermarks and re-index all files for the selected sources",
    )
    _add_common_flags(p_sync)

    p_status = subparsers.add_parser("status", help="Show index counts, DB size and sync errors")
    _add_common_flags(p_status)

    return parser


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _print_hits(hits: list[SearchHit], *, snippet_label: str) -> None:
    for idx, hit in enumerate(hits, start=1):
        title = hit.title or "(untitled)"
        print(f"{idx}. [{hit.source}] {title}")
        print(f"   key: {hit.session_key} | updated: {_format_ts(hit.updated_at)}")
        if hit.cwd:
            branch = f" ({hit.git_branch})" if hit.git_branch else ""
            print(f"   cwd: {hit.cwd}{branch}")
        if hit.snippet:
            clean_snippet = " ".join(hit.snippet.split())
            print(f"   {snippet_label}: {clean_snippet}")
        if hit.files_touched:
            shown = ", ".join(_display_path(p, hit.cwd) for p in hit.files_touched[:5])
            extra = f" (+{len(hit.files_touched) - 5} more)" if len(hit.files_touched) > 5 else ""
            print(f"   files: {shown}{extra}")
        if hit.resume_cmd:
            print(f"   resume: {hit.resume_cmd}")
        if hit.url:
            print(f"   url: {hit.url}")
        if idx < len(hits):
            print()


def _cmd_search_or_list(
    db: MemoryDB, config: Config, args: argparse.Namespace, *, query: str | None
) -> int:
    if not args.no_sync:
        sync_all(db, config, force=False)

    try:
        hits = db.search_sessions(
            query,
            source=args.source,
            cwd_filter=args.cwd,
            file_filter=args.file_filter,
            days_ago=args.days,
            since=args.since,
            until=args.until,
            month=args.month,
            limit=args.limit,
        )
    except ValueError as exc:
        if args.json:
            _print_json({"error": str(exc)})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        _print_json([hit.to_dict() for hit in hits])
        return 0

    if not hits:
        if query:
            print(f"No sessions matched: {query}")
        else:
            print("No sessions matched the given filters.")
        return 0

    _print_hits(hits, snippet_label="match" if query else "preview")
    return 0


def _cmd_import(db: MemoryDB, args: argparse.Namespace) -> int:
    try:
        results = import_export(db, args.path, fmt=args.fmt)
    except (OSError, ValueError) as exc:
        if args.json:
            _print_json({"error": str(exc)})
        else:
            print(f"Import failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        _print_json([r.to_dict() for r in results])
        return 0

    for stats in results:
        print(
            f"[{stats.source}] scanned={stats.scanned} updated={stats.updated} "
            f"skipped={stats.skipped} messages_added={stats.messages_added} "
            f"errors={len(stats.errors)}"
        )
        for err in stats.errors:
            print(f"  error: {err}", file=sys.stderr)

    return 0


def _cmd_files(db: MemoryDB, config: Config, args: argparse.Namespace) -> int:
    if not args.no_sync:
        sync_all(db, config, force=False)

    matches = db.find_by_file_or_folder(
        args.path_fragment,
        action=args.action,
        source=args.source,
        limit=args.limit,
    )

    if args.json:
        _print_json([m.to_dict() for m in matches])
        return 0

    if not matches:
        print(f"No sessions touched files matching: {args.path_fragment}")
        return 0

    for idx, match in enumerate(matches, start=1):
        title = match.title or "(untitled)"
        print(f"{idx}. [{match.source}] {title}")
        print(f"   key: {match.session_key} | updated: {_format_ts(match.updated_at)}")
        if match.cwd:
            print(f"   cwd: {match.cwd}")
        for f in match.matched_files[:8]:
            print(f"   - [{f['action']}] {_display_path(f['path'], match.cwd)}")
        if len(match.matched_files) > 8:
            print(f"   ... (+{len(match.matched_files) - 8} more)")
        if match.resume_cmd:
            print(f"   resume: {match.resume_cmd}")
        if match.url:
            print(f"   url: {match.url}")
        if idx < len(matches):
            print()

    return 0


def _cmd_show(db: MemoryDB, config: Config, args: argparse.Namespace) -> int:
    if not args.no_sync:
        sync_all(db, config, force=False)

    transcript = db.get_session_transcript(
        args.session_key,
        max_turns=args.max_turns,
        offset=args.offset,
        tail=args.tail,
        around_query=args.around_query,
        roles=args.roles,
        max_chars=args.max_chars,
    )
    if transcript is None:
        if args.json:
            _print_json({"error": f"Session not found: {args.session_key}"})
        else:
            print(f"Session not found: {args.session_key}", file=sys.stderr)
        return 1

    if args.json:
        _print_json(transcript.to_dict())
        return 0

    s = transcript.session
    print(f"[{s.source}] {s.title or '(untitled)'}")
    print(f"key: {s.session_key} | turns: {len(transcript.turns)}/{transcript.total_turns}")
    if s.cwd:
        print(f"cwd: {s.cwd}")
    if s.resume_cmd:
        print(f"resume: {s.resume_cmd}")
    if s.url:
        print(f"url: {s.url}")
    if transcript.around_query_matched is False:
        print(f"around: no turn matches '{args.around_query}', showing the default slice")
    print("-" * 60)

    for turn in transcript.turns:
        ts = _format_ts(turn.created_at) if turn.created_at else ""
        header = f"#{turn.turn_index} {turn.role.upper()}"
        if ts:
            header += f" ({ts})"
        print(header)
        print(turn.content)
        print()

    if transcript.next_offset is not None:
        print(f"more: --offset {transcript.next_offset}")
    return 0


def _cmd_sync(db: MemoryDB, config: Config, args: argparse.Namespace) -> int:
    results = sync_all(db, config, sources=args.source, force=True, rebuild=args.rebuild)

    if args.json:
        _print_json([r.to_dict() for r in results])
        return 0

    for stats in results:
        print(
            f"[{stats.source}] scanned={stats.scanned} updated={stats.updated} "
            f"skipped={stats.skipped} messages_added={stats.messages_added} "
            f"errors={len(stats.errors)}"
        )
        for err in stats.errors:
            print(f"  error: {err}", file=sys.stderr)

    return 0


def _cmd_status(db: MemoryDB, args: argparse.Namespace) -> int:
    status = db.get_index_status()

    if args.json:
        _print_json(status)
        return 0

    print(f"Database: {status['db_path']} ({_format_bytes(status['db_size_bytes'])})")
    print(f"Schema version: {status['schema_version']}")
    print(f"Last sync: {_format_ts(status['last_sync_at'])}")
    print()

    if not status["sources"]:
        print("No sessions indexed yet. Run 'aisearch sync' to index local history.")
    else:
        print("Sources:")
        for src in status["sources"]:
            print(
                f"  - {src['source']}: {src['sessions']} sessions, "
                f"{src['messages']} messages, {src['files']} file refs "
                f"(latest: {_format_ts(src['latest_activity'])})"
            )

    if status["errors"]:
        print()
        print("Recent sync errors:")
        for err in status["errors"]:
            print(f"  - {err['source_key']}: {err['error']} ({_format_ts(err['updated_at'])})")

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    normalized = _normalize_argv(raw_argv)

    if not normalized:
        parser.print_help()
        return 0

    args = parser.parse_args(normalized)
    if not args.command:
        parser.print_help()
        return 0

    config = Config.from_env(db_path=args.db)
    with MemoryDB(config.db_path) as db:
        if args.command == "search":
            return _cmd_search_or_list(db, config, args, query=" ".join(args.query).strip())
        if args.command == "list":
            return _cmd_search_or_list(db, config, args, query=None)
        if args.command == "import":
            return _cmd_import(db, args)
        if args.command == "files":
            return _cmd_files(db, config, args)
        if args.command == "show":
            return _cmd_show(db, config, args)
        if args.command == "sync":
            return _cmd_sync(db, config, args)
        if args.command == "status":
            return _cmd_status(db, args)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

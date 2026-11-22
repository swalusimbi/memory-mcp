# memory-mcp

Local-first session indexer, CLI searcher (`aisearch`) and stdio MCP server (`memory-mcp`) for searching past conversations across coding agents and web AI chats.

Implemented in Python 3.12+ with zero third-party runtime dependencies.

## Supported Sources

- **Local disk (automatic incremental indexing):** Claude Code (implemented), Codex CLI/Desktop (Phase 2) and Antigravity CLI/Desktop (Phase 2)
- **Web exports & browser sync:** ChatGPT, Claude Web and Gemini Web (Phases 3 & 4)

## Quick Start

Run directly with Python 3.12+ (no install required):

```bash
PYTHONPATH=src python3 -m memory_mcp sync
PYTHONPATH=src python3 -m memory_mcp "php-fpm timeout" --file .php
PYTHONPATH=src python3 -m memory_mcp files auth.php
PYTHONPATH=src python3 -m memory_mcp show claude_code:<session-id> --tail
PYTHONPATH=src python3 -m memory_mcp status
```

Or install the `aisearch` CLI entrypoint in editable mode:

```bash
pip install --no-build-isolation -e .
aisearch sync
aisearch "php-fpm timeout"
```

## Environment Variables

- `MEMORY_MCP_DB`: Override SQLite path (default: `~/.local/share/memory-mcp/memory.sqlite`)
- `CLAUDE_DIR`: Override Claude Code root (default: `~/.claude`)
- `MEMORY_MCP_SYNC_TTL`: Minimum seconds between automatic query-time syncs (default: `15`)

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

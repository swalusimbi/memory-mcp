# memory-mcp

Local-first session indexer, CLI searcher (`aisearch`) and stdio MCP server (`memory-mcp`) for searching past conversations across coding agents and web AI chats.

Implemented in Python 3.12+ with zero third-party runtime dependencies.

## Supported Sources

- **Local disk (automatic incremental indexing):** Claude Code, Codex CLI/Desktop and Antigravity CLI/Desktop
- **Web exports (`aisearch import`):** ChatGPT (`conversations.json` / `.zip`), Claude Web (`conversations.json` / `.zip`) and Google Takeout Gemini Apps (`MyActivity.json` / `MyActivity.html` / `.zip`)

## Quick Start

Run directly with Python 3.12+ (no install required):

```bash
PYTHONPATH=src python3 -m memory_mcp sync
PYTHONPATH=src python3 -m memory_mcp "php-fpm timeout" --file .php
PYTHONPATH=src python3 -m memory_mcp list --month 2025-06
PYTHONPATH=src python3 -m memory_mcp import ~/Downloads/chatgpt-export.zip
PYTHONPATH=src python3 -m memory_mcp files auth.php
PYTHONPATH=src python3 -m memory_mcp show claude_code:<session-id> --tail
PYTHONPATH=src python3 -m memory_mcp show claude_code:<session-id> --role user --max-turns 200
PYTHONPATH=src python3 -m memory_mcp status
```

Or install both entrypoints (`aisearch` and `memory-mcp`) in editable mode:

```bash
pip install --no-build-isolation -e .
aisearch sync
aisearch "php-fpm timeout"
aisearch list --month 2025-06
aisearch import ~/Downloads/claude-export.zip
```

## MCP Server Setup (`memory-mcp`)

The stdio MCP server exposes four tools: `search_sessions` (supports keyword search and date/month browsing), `get_session_transcript`, `find_by_file_or_folder` and `get_index_status`.

### Claude Code

```bash
claude mcp add --scope user memory-mcp -- env PYTHONPATH=/path/to/memory-mcp/src python3 -m memory_mcp.mcp_server
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.memory-mcp]
command = "python3"
args = ["-m", "memory_mcp.mcp_server"]

[mcp_servers.memory-mcp.env]
PYTHONPATH = "/path/to/memory-mcp/src"
```

### Antigravity (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "memory-mcp": {
      "command": "python3",
      "args": ["-m", "memory_mcp.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/memory-mcp/src"
      }
    }
  }
}
```

If you installed wrapper scripts in `~/.local/bin`, point `"command"` directly at `/home/<user>/.local/bin/memory-mcp` with `"args": []`.

## Environment Variables

- `MEMORY_MCP_DB`: Override SQLite path (default: `~/.local/share/memory-mcp/memory.sqlite`)
- `CLAUDE_DIR`: Override Claude Code root (default: `~/.claude`)
- `CODEX_DIR`: Override Codex root (default: `~/.codex`)
- `ANTIGRAVITY_DIR`: Override Antigravity root (default: `~/.gemini/antigravity`)
- `MEMORY_MCP_SYNC_TTL`: Minimum seconds between automatic query-time syncs (default: `15`)

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

# memory-mcp

Local-first AI session history search across coding agents and web chat exports, backed by a single SQLite FTS5 file with **zero third-party runtime dependencies**.

`memory-mcp` gives you two frontends over the same local database:
- **`aisearch`** for instant terminal lookups, month browsing and export imports
- **`memory-mcp`** as a stdio JSON-RPC MCP server so Claude Code, Codex and Antigravity can search and read past sessions from each other

## Supported Sources

| Source | Type | What it indexes | Actionable output |
| --- | --- | --- | --- |
| **Claude Code** (`claude_code`) | Automatic local sync (`~/.claude`) | CLI, IDE extension and Claude Desktop Code tab JSONL transcripts plus edited/read files | `cd <cwd> && claude --resume <id>` |
| **Codex** (`codex`) | Automatic local sync (`~/.codex`) | Codex CLI & Desktop SQLite threads/history and rollout JSONL logs plus patched files | `cd <cwd> && codex resume <id>` |
| **Antigravity** (`antigravity`) | Automatic local sync (`~/.gemini/antigravity`) | Antigravity Desktop & `agy` CLI transcripts plus touched project files | `conversation://<id>` |
| **ChatGPT** (`chatgpt_web`) | Export import (`aisearch import`) | Single or sharded `conversations*.json` / `.zip` exports (active branch) | `https://chatgpt.com/c/<id>` |
| **Claude Web** (`claude_web`) | Export import (`aisearch import`) | `conversations*.json` / `.zip` exports (also covers Claude Desktop Chat tab) | `https://claude.ai/chat/<uuid>` |
| **Gemini Web** (`gemini_web`) | Export import (`aisearch import`) | Google Takeout `MyActivity.json` or `MyActivity.html` / `.zip` | Thread URL where present in Takeout |

## Features

- **Zero dependencies:** Runs directly on Python 3.12+ standard library (`sqlite3` FTS5, `zipfile`, `html.parser` and stdio JSON-RPC 2.0). No virtualenv, Node runtime or background daemon required.
- **Cross-turn BM25 search:** Multi-term queries match sessions where terms appear across different turns or the title, while ranking same-turn matches highest.
- **Date and month browsing:** List sessions by month (`--month 2025-06`) or date range (`--since` / `--until`) with or without a keyword.
- **Agent-safe transcript slicing:** `get_session_transcript` supports `roles=["user"]` outlines, `turn_index`-based pagination (`next_offset`), `around_query` with match reporting and `max_chars` / `max_files` caps so long sessions do not blow past tool output limits.
- **Concurrent sync safety:** Incremental watermarks commit atomically with turns under SQLite `BEGIN IMMEDIATE` locks so multiple MCP clients and the CLI can sync safely in parallel.

## Quick Start

Requires Python 3.12+ (with SQLite FTS5, standard on Linux, macOS and Windows).

### Run directly without installing

```bash
git clone https://github.com/swalusimbi/memory-mcp.git
cd memory-mcp

PYTHONPATH=src python3 -m memory_mcp sync
PYTHONPATH=src python3 -m memory_mcp "php-fpm timeout" --file .php
PYTHONPATH=src python3 -m memory_mcp list --month 2025-06
PYTHONPATH=src python3 -m memory_mcp files auth.php
PYTHONPATH=src python3 -m memory_mcp show claude_code:<session-id> --role user --max-turns 200
PYTHONPATH=src python3 -m memory_mcp status
```

### Example output

```text
$ aisearch "php-fpm gc_maxlifetime" --file .php
1. [claude_code] Fix PHP session timeout in auth middleware
   key: claude_code:sess-php-001 | updated: 2026-10-12 09:03 UTC
   cwd: /workspace/php-app (fix/session-timeout)
   match: Users are getting logged out after 15 minutes on [php-fpm]. Can you inspect src/auth.php?
   files: tests/AuthTest.php, src/auth.php
   resume: cd /workspace/php-app && claude --resume sess-php-001
```

### Install `aisearch` and `memory-mcp` onto `PATH`

With `pip`:

```bash
pip install --no-build-isolation -e .
```

Or on Linux/macOS with zero packaging tools (wrapper scripts in `~/.local/bin` pointing straight at `src/`):

```bash
mkdir -p ~/.local/bin

cat <<'EOF' > ~/.local/bin/aisearch
#!/usr/bin/env bash
exec env PYTHONPATH=/path/to/memory-mcp/src /usr/bin/python3 -m memory_mcp "$@"
EOF

cat <<'EOF' > ~/.local/bin/memory-mcp
#!/usr/bin/env bash
exec env PYTHONPATH=/path/to/memory-mcp/src /usr/bin/python3 -m memory_mcp.mcp_server "$@"
EOF

chmod +x ~/.local/bin/aisearch ~/.local/bin/memory-mcp
```

## Importing Web Chat Exports

Imports are idempotent: re-importing an updated export archive later updates sessions in place without creating duplicate turns.

- **ChatGPT:** Settings -> Data controls -> Export data -> download `.zip`, then run `aisearch import ~/Downloads/chatgpt-export.zip`.
- **Claude Web:** Settings -> Privacy -> Export Data. If Anthropic gives you a `manifest-*.json` file, download the `conversations-000.zip` archive from its `export_url` in your browser, then run `aisearch import ~/Downloads/conversations-000.zip` (or point `aisearch import` at a folder containing multiple batch zips).
- **Gemini Web (Google Takeout):** Open https://takeout.google.com, select only **My Activity -> Gemini Apps** (JSON format recommended, HTML also supported), download the `.zip` and run `aisearch import ~/Downloads/takeout-*.zip`.

## MCP Server Setup (`memory-mcp`)

The stdio MCP server exposes four tools:
- `search_sessions`: Full-text search or keyword-free browsing by `month`, `since`, `until`, `source`, `cwd_filter`, `file_filter` or `days_ago`
- `get_session_transcript`: Bounded transcript reader with `roles`, `max_chars`, `max_turns`, `offset`/`next_offset`, `tail` and `around_query`
- `find_by_file_or_folder`: Lookup sessions that edited, wrote or read a file, extension or folder
- `get_index_status`: Per-source counts, DB size, last sync time and any sync errors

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

If `memory-mcp` is installed on your `PATH` (or via `~/.local/bin/memory-mcp`), set `"command"` directly to `memory-mcp` with `"args": []`.

## Platform Support

Tested in CI on Linux, macOS and Windows (Python 3.12 and 3.13).

- Default database location:
  - Linux/macOS: `$XDG_DATA_HOME/memory-mcp/memory.sqlite` (falls back to `~/.local/share/memory-mcp/memory.sqlite`)
  - Windows: `%LOCALAPPDATA%\memory-mcp\memory.sqlite`
- Local agent directories default to `~/.claude`, `~/.codex` and `~/.gemini/antigravity` on all OSes.

## Privacy & Security

- **100% local:** No external APIs, telemetry or cloud storage. All indexed history stays in `memory.sqlite`.
- **Restricted file permissions:** On POSIX systems, the data directory is created as `0700` and `memory.sqlite` (plus `-wal` and `-shm`) is restricted to `0600`.
- **Read-only access to agent directories:** Source files are never modified; live WAL SQLite databases are opened read-only with a temporary snapshot fallback if locked.
- **Best-effort secret redaction:** Common tokens, API keys, JWTs, private key blocks, URL credentials and sensitive `.env`/YAML/JSON fields are redacted before storage. Pattern-based redaction is best-effort rather than a guarantee, so treat `memory.sqlite` with the same care as your local agent history folders.

## Environment Variables

- `MEMORY_MCP_DB`: Override SQLite path
- `CLAUDE_DIR`: Override Claude Code root (default: `~/.claude`)
- `CODEX_DIR`: Override Codex root (default: `~/.codex`)
- `ANTIGRAVITY_DIR`: Override Antigravity root (default: `~/.gemini/antigravity`)
- `MEMORY_MCP_SYNC_TTL`: Minimum seconds between automatic query-time syncs (default: `15`)

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).

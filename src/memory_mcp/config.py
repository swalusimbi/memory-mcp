"""Runtime path and sync configuration resolved from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def default_db_path() -> Path:
    env_db = os.environ.get("MEMORY_MCP_DB")
    if env_db:
        return Path(env_db).expanduser()

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = (
            Path(local_app_data).expanduser()
            if local_app_data
            else Path.home() / "AppData" / "Local"
        )
        return base / "memory-mcp" / "memory.sqlite"

    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
    return base / "memory-mcp" / "memory.sqlite"


def default_claude_dir() -> Path:
    env_dir = os.environ.get("CLAUDE_DIR")
    return Path(env_dir).expanduser() if env_dir else Path.home() / ".claude"


def default_codex_dir() -> Path:
    env_dir = os.environ.get("CODEX_DIR")
    return Path(env_dir).expanduser() if env_dir else Path.home() / ".codex"


def default_antigravity_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def default_sync_ttl_seconds() -> int:
    raw = os.environ.get("MEMORY_MCP_SYNC_TTL", "15")
    try:
        return max(0, int(raw))
    except ValueError:
        return 15


@dataclass(frozen=True)
class Config:
    db_path: Path
    claude_dir: Path
    codex_dir: Path
    antigravity_dir: Path
    sync_ttl_seconds: int = 15

    @classmethod
    def from_env(cls, db_path: Path | None = None) -> Config:
        return cls(
            db_path=db_path.expanduser() if db_path is not None else default_db_path(),
            claude_dir=default_claude_dir(),
            codex_dir=default_codex_dir(),
            antigravity_dir=default_antigravity_dir(),
            sync_ttl_seconds=default_sync_ttl_seconds(),
        )

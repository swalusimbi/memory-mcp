"""Sync orchestrator across local session readers."""

from __future__ import annotations

import time
from typing import Callable

from memory_mcp.config import Config
from memory_mcp.db import MemoryDB
from memory_mcp.models import SyncStats
from memory_mcp.readers.antigravity import SOURCE_NAME as ANTIGRAVITY_SOURCE
from memory_mcp.readers.antigravity import sync_antigravity
from memory_mcp.readers.claude_code import SOURCE_NAME as CLAUDE_CODE_SOURCE
from memory_mcp.readers.claude_code import sync_claude_code
from memory_mcp.readers.codex import SOURCE_NAME as CODEX_SOURCE
from memory_mcp.readers.codex import sync_codex

ReaderFunc = Callable[[MemoryDB, Config, bool], SyncStats]


def _run_claude_code(db: MemoryDB, config: Config, rebuild: bool) -> SyncStats:
    return sync_claude_code(db, config.claude_dir, rebuild=rebuild)


def _run_codex(db: MemoryDB, config: Config, rebuild: bool) -> SyncStats:
    return sync_codex(db, config.codex_dir, rebuild=rebuild)


def _run_antigravity(db: MemoryDB, config: Config, rebuild: bool) -> SyncStats:
    return sync_antigravity(db, config.antigravity_dir, rebuild=rebuild)


LOCAL_READERS: dict[str, ReaderFunc] = {
    CLAUDE_CODE_SOURCE: _run_claude_code,
    CODEX_SOURCE: _run_codex,
    ANTIGRAVITY_SOURCE: _run_antigravity,
}


def sync_all(
    db: MemoryDB,
    config: Config,
    *,
    sources: list[str] | None = None,
    force: bool = True,
    rebuild: bool = False,
) -> list[SyncStats]:
    """Run incremental sync for enabled local readers, honoring staleness TTL unless forced."""
    now = int(time.time())
    if not force and not rebuild and config.sync_ttl_seconds > 0:
        last_sync_raw = db.get_meta("last_sync_at")
        if last_sync_raw and last_sync_raw.isdigit():
            if now - int(last_sync_raw) < config.sync_ttl_seconds:
                return []

    selected = (
        list(LOCAL_READERS.keys())
        if not sources
        else [s for s in sources if s in LOCAL_READERS]
    )

    results: list[SyncStats] = []
    for name in selected:
        results.append(LOCAL_READERS[name](db, config, rebuild))

    if not sources or len(selected) == len(LOCAL_READERS):
        db.set_meta("last_sync_at", str(int(time.time())))

    return results

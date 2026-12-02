"""SQLite storage, schema migrations, FTS5 search and transcript queries."""

from __future__ import annotations

import calendar
import os
import re
import sqlite3
import time
from bisect import bisect_left
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memory_mcp.models import (
    FileMatch,
    FileRecord,
    MessageRecord,
    SearchHit,
    SessionRecord,
    TranscriptSlice,
    WatermarkRecord,
)
from memory_mcp.redact import redact_secrets

SCHEMA_VERSION = 1

_SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT,
    cwd TEXT,
    git_branch TEXT,
    url TEXT,
    resume_cmd TEXT,
    source_path TEXT,
    created_at INTEGER,
    updated_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_sessions_source_updated
    ON sessions(source, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_cwd
    ON sessions(cwd);

CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
    title,
    cwd,
    content='sessions',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS sessions_ai AFTER INSERT ON sessions BEGIN
    INSERT INTO sessions_fts(rowid, title, cwd)
    VALUES (new.id, COALESCE(new.title, ''), COALESCE(new.cwd, ''));
END;

CREATE TRIGGER IF NOT EXISTS sessions_ad AFTER DELETE ON sessions BEGIN
    INSERT INTO sessions_fts(sessions_fts, rowid, title, cwd)
    VALUES ('delete', old.id, COALESCE(old.title, ''), COALESCE(old.cwd, ''));
END;

CREATE TRIGGER IF NOT EXISTS sessions_au AFTER UPDATE ON sessions BEGIN
    INSERT INTO sessions_fts(sessions_fts, rowid, title, cwd)
    VALUES ('delete', old.id, COALESCE(old.title, ''), COALESCE(old.cwd, ''));
    INSERT INTO sessions_fts(rowid, title, cwd)
    VALUES (new.id, COALESCE(new.title, ''), COALESCE(new.cwd, ''));
END;

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL REFERENCES sessions(session_key) ON DELETE CASCADE,
    turn_index INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at INTEGER,
    UNIQUE(session_key, turn_index)
);

CREATE INDEX IF NOT EXISTS idx_messages_session_turn
    ON messages(session_key, turn_index);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    content='messages',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TABLE IF NOT EXISTS session_files (
    session_key TEXT NOT NULL REFERENCES sessions(session_key) ON DELETE CASCADE,
    path TEXT NOT NULL,
    basename TEXT NOT NULL,
    ext TEXT NOT NULL,
    action TEXT NOT NULL,
    PRIMARY KEY (session_key, path, action)
);

CREATE INDEX IF NOT EXISTS idx_session_files_path
    ON session_files(path);
CREATE INDEX IF NOT EXISTS idx_session_files_basename
    ON session_files(basename);
CREATE INDEX IF NOT EXISTS idx_session_files_ext
    ON session_files(ext);

CREATE TABLE IF NOT EXISTS sync_watermarks (
    source_key TEXT PRIMARY KEY,
    cursor_type TEXT NOT NULL,
    inode INTEGER,
    file_size INTEGER,
    mtime_ns INTEGER,
    byte_offset INTEGER,
    cursor_value TEXT,
    last_error TEXT,
    updated_at INTEGER NOT NULL
);
"""

_TOKEN_PATTERN = re.compile(r'"([^"]+)"|(\S+)')
_HAS_ALNUM = re.compile(r"[0-9A-Za-z\u0080-\uffff]")


def tokenize_fts_query(raw_query: str) -> list[str]:
    """Split raw user search text into safe quoted FTS5 terms/phrases."""
    if not raw_query or not raw_query.strip():
        return []

    parts: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_PATTERN.finditer(raw_query):
        token = match.group(1) if match.group(1) is not None else match.group(2)
        if not token:
            continue
        cleaned = token.strip().replace("\x00", "")
        if not cleaned or not _HAS_ALNUM.search(cleaned):
            continue
        escaped = cleaned.replace('"', '""')
        quoted = f'"{escaped}"'
        lower_key = quoted.lower()
        if lower_key not in seen:
            seen.add(lower_key)
            parts.append(quoted)
    return parts[:12]


def build_fts_query(raw_query: str) -> str | None:
    """Convert raw user search text into a safe FTS5 MATCH expression."""
    parts = tokenize_fts_query(raw_query)
    if not parts:
        return None
    return " ".join(parts)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_YEAR_RE = re.compile(r"^(\d{4})$")
_MONTH_RE = re.compile(r"^(\d{4})-(\d{1,2})$")
_DAY_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def parse_date_bound(value: str, *, is_end: bool = False) -> int:
    """Parse YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601 into UTC Unix seconds."""
    raw = value.strip()
    if not raw:
        raise ValueError("Date filter cannot be empty")

    m_year = _YEAR_RE.match(raw)
    if m_year:
        year = int(m_year.group(1))
        if is_end:
            return int(datetime(year, 12, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        return int(datetime(year, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    m_month = _MONTH_RE.match(raw)
    if m_month:
        year = int(m_month.group(1))
        month = int(m_month.group(2))
        if not (1 <= month <= 12):
            raise ValueError(f"Invalid month in date filter: {value}")
        if is_end:
            last_day = calendar.monthrange(year, month)[1]
            return int(datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        return int(datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    m_day = _DAY_RE.match(raw)
    if m_day:
        year, month, day = int(m_day.group(1)), int(m_day.group(2)), int(m_day.group(3))
        if is_end:
            return int(datetime(year, month, day, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        return int(datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"Invalid date '{value}'. Expected YYYY, YYYY-MM, YYYY-MM-DD or ISO-8601."
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


class MemoryDB:
    """SQLite database handle for session indexing and retrieval."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else None
        created_parent = False
        if self.db_path is not None:
            if not self.db_path.parent.exists():
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                created_parent = True
            conn_target = str(self.db_path)
        else:
            conn_target = ":memory:"

        self.conn = sqlite3.connect(conn_target, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        self._configure_pragmas()
        self._migrate()
        self._restrict_permissions(created_parent=created_parent)

    def _restrict_permissions(self, *, created_parent: bool) -> None:
        if self.db_path is None or os.name == "nt":
            return
        if created_parent:
            try:
                os.chmod(self.db_path.parent, 0o700)
            except OSError:
                pass
        for candidate in (
            self.db_path,
            self.db_path.with_name(self.db_path.name + "-wal"),
            self.db_path.with_name(self.db_path.name + "-shm"),
        ):
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _configure_pragmas(self) -> None:
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA recursive_triggers = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        if self.db_path is not None:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")

    def _migrate(self) -> None:
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}"
            )
        if version == 0:
            self.conn.executescript(_SCHEMA_V1_SQL)
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def write_transaction(self) -> Generator[None, None, None]:
        """Run the enclosed writes as one transaction holding SQLite's write lock.

        BEGIN IMMEDIATE takes the lock up front, so another process syncing the same
        database waits (up to busy_timeout) instead of interleaving its writes. Nested
        calls join the outermost transaction, which commits or rolls back as a whole.
        """
        if self._tx_depth > 0:
            self._tx_depth += 1
            try:
                yield
            finally:
                self._tx_depth -= 1
            return

        self.conn.execute("BEGIN IMMEDIATE")
        self._tx_depth = 1
        try:
            yield
        except BaseException:
            self._tx_depth = 0
            self.conn.rollback()
            raise
        self._tx_depth = 0
        self.conn.commit()

    def __enter__(self) -> MemoryDB:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Metadata & watermarks
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def get_watermark(self, source_key: str) -> WatermarkRecord | None:
        row = self.conn.execute(
            "SELECT * FROM sync_watermarks WHERE source_key = ?",
            (source_key,),
        ).fetchone()
        if row is None:
            return None
        return WatermarkRecord(
            source_key=row["source_key"],
            cursor_type=row["cursor_type"],
            inode=row["inode"],
            file_size=row["file_size"],
            mtime_ns=row["mtime_ns"],
            byte_offset=row["byte_offset"],
            cursor_value=row["cursor_value"],
            last_error=row["last_error"],
            updated_at=row["updated_at"],
        )

    def set_watermark(self, record: WatermarkRecord) -> None:
        updated_at = record.updated_at or int(time.time())
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO sync_watermarks (
                    source_key, cursor_type, inode, file_size, mtime_ns,
                    byte_offset, cursor_value, last_error, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    cursor_type = excluded.cursor_type,
                    inode = excluded.inode,
                    file_size = excluded.file_size,
                    mtime_ns = excluded.mtime_ns,
                    byte_offset = excluded.byte_offset,
                    cursor_value = excluded.cursor_value,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    record.source_key,
                    record.cursor_type,
                    record.inode,
                    record.file_size,
                    record.mtime_ns,
                    record.byte_offset,
                    record.cursor_value,
                    record.last_error,
                    updated_at,
                ),
            )

    def record_sync_error(self, source_key: str, cursor_type: str, error: str) -> None:
        """Flag a source as failed while keeping its saved cursor.

        The failed ingest rolled back, so the next sync must resume from the last good
        cursor. A source with no watermark yet gets one with no cursor, which makes the
        next sync read it from the start.
        """
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO sync_watermarks (source_key, cursor_type, last_error, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (source_key, cursor_type, error, int(time.time())),
            )

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    def upsert_session(
        self,
        session: SessionRecord,
        messages: list[MessageRecord],
        files: list[FileRecord] | None = None,
        *,
        replace_messages: bool = False,
        overwrite_title: bool = True,
        overwrite_cwd: bool = False,
    ) -> int:
        """Idempotently upsert a session plus its messages and touched files."""
        clean_title = redact_secrets(session.title) if session.title else None
        title_sql = (
            "COALESCE(excluded.title, sessions.title)"
            if overwrite_title
            else "COALESCE(sessions.title, excluded.title)"
        )
        cwd_sql = "excluded.cwd" if overwrite_cwd else "COALESCE(excluded.cwd, sessions.cwd)"

        with self.write_transaction():
            self.conn.execute(
                f"""
                INSERT INTO sessions (
                    session_key, source, external_id, title, cwd, git_branch,
                    url, resume_cmd, source_path, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    source = excluded.source,
                    external_id = excluded.external_id,
                    title = {title_sql},
                    cwd = {cwd_sql},
                    git_branch = COALESCE(excluded.git_branch, sessions.git_branch),
                    url = COALESCE(excluded.url, sessions.url),
                    resume_cmd = COALESCE(excluded.resume_cmd, sessions.resume_cmd),
                    source_path = COALESCE(excluded.source_path, sessions.source_path),
                    created_at = CASE
                        WHEN sessions.created_at IS NULL THEN excluded.created_at
                        WHEN excluded.created_at IS NULL THEN sessions.created_at
                        ELSE MIN(sessions.created_at, excluded.created_at)
                    END,
                    updated_at = CASE
                        WHEN sessions.updated_at IS NULL THEN excluded.updated_at
                        WHEN excluded.updated_at IS NULL THEN sessions.updated_at
                        ELSE MAX(sessions.updated_at, excluded.updated_at)
                    END
                """,
                (
                    session.session_key,
                    session.source,
                    session.external_id,
                    clean_title,
                    session.cwd,
                    session.git_branch,
                    session.url,
                    session.resume_cmd,
                    session.source_path,
                    session.created_at,
                    session.updated_at,
                ),
            )

            if replace_messages:
                self.conn.execute(
                    "DELETE FROM messages WHERE session_key = ?",
                    (session.session_key,),
                )
                self.conn.execute(
                    "DELETE FROM session_files WHERE session_key = ?",
                    (session.session_key,),
                )
                next_turn = 0
            else:
                row = self.conn.execute(
                    "SELECT COALESCE(MAX(turn_index), -1) + 1 FROM messages WHERE session_key = ?",
                    (session.session_key,),
                ).fetchone()
                next_turn = int(row[0])

            written = 0
            for message in messages:
                content = redact_secrets(message.content).strip()
                if not content:
                    continue
                if message.turn_index is not None:
                    turn_index = message.turn_index
                    if turn_index >= next_turn:
                        next_turn = turn_index + 1
                else:
                    turn_index = next_turn
                    next_turn += 1

                self.conn.execute(
                    """
                    INSERT INTO messages (session_key, turn_index, role, content, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(session_key, turn_index) DO UPDATE SET
                        role = excluded.role,
                        content = excluded.content,
                        created_at = COALESCE(excluded.created_at, messages.created_at)
                    """,
                    (
                        session.session_key,
                        turn_index,
                        message.role,
                        content,
                        message.created_at,
                    ),
                )
                written += 1

            if files:
                self.conn.executemany(
                    """
                    INSERT OR IGNORE INTO session_files (
                        session_key, path, basename, ext, action
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            session.session_key,
                            file_rec.path,
                            file_rec.basename,
                            file_rec.ext,
                            file_rec.action,
                        )
                        for file_rec in files
                        if file_rec.path
                    ],
                )

        return written

    def get_session_files(self, session_key: str) -> list[FileRecord]:
        """Return every stored (path, action) file record for a session."""
        return [
            FileRecord(path=row["path"], action=row["action"])
            for row in self.conn.execute(
                "SELECT path, action FROM session_files WHERE session_key = ? ORDER BY path, action",
                (session_key,),
            ).fetchall()
        ]

    def delete_session(self, session_key: str) -> None:
        with self.write_transaction():
            self.conn.execute("DELETE FROM messages WHERE session_key = ?", (session_key,))
            self.conn.execute("DELETE FROM session_files WHERE session_key = ?", (session_key,))
            self.conn.execute("DELETE FROM sessions WHERE session_key = ?", (session_key,))

    # ------------------------------------------------------------------
    # Read / query path
    # ------------------------------------------------------------------

    def search_sessions(
        self,
        query: str | None = None,
        *,
        source: str | None = None,
        cwd_filter: str | None = None,
        file_filter: str | None = None,
        days_ago: int | None = None,
        since: str | None = None,
        until: str | None = None,
        month: str | None = None,
        limit: int = 10,
    ) -> list[SearchHit]:
        """Ranked BM25 full-text search or date/metadata browse across sessions.

        When query is provided, multi-term queries match sessions containing all terms
        across any combination of turns, title or working directory while ranking
        same-turn matches highest. When query is omitted or empty, matching sessions
        are returned newest-first.
        """
        if limit <= 0:
            return []

        if month:
            if not since:
                since = month
            if not until:
                until = month

        start_ts = parse_date_bound(since, is_end=False) if since else None
        end_ts = parse_date_bound(until, is_end=True) if until else None
        if start_ts is not None and end_ts is not None and start_ts > end_ts:
            raise ValueError(f"Date range start '{since}' is after end '{until}'")

        filters: list[str] = []
        filter_params: list[Any] = []

        if source:
            filters.append("s.source = ?")
            filter_params.append(source)
        if cwd_filter:
            filters.append("LOWER(COALESCE(s.cwd, '')) LIKE ? ESCAPE '\\'")
            filter_params.append(f"%{_escape_like(cwd_filter.lower())}%")
        if days_ago is not None and days_ago >= 0:
            cutoff = int(time.time()) - days_ago * 86400
            filters.append("COALESCE(s.updated_at, s.created_at, 0) >= ?")
            filter_params.append(cutoff)
        if start_ts is not None and end_ts is not None:
            filters.append(
                "(COALESCE(s.updated_at, s.created_at, 0) BETWEEN ? AND ? "
                "OR COALESCE(s.created_at, s.updated_at, 0) BETWEEN ? AND ? "
                "OR EXISTS (SELECT 1 FROM messages m WHERE m.session_key = s.session_key "
                "AND m.created_at BETWEEN ? AND ?))"
            )
            filter_params.extend([start_ts, end_ts, start_ts, end_ts, start_ts, end_ts])
        elif start_ts is not None:
            filters.append("COALESCE(s.updated_at, s.created_at, 0) >= ?")
            filter_params.append(start_ts)
        elif end_ts is not None:
            filters.append("COALESCE(s.created_at, s.updated_at, 0) <= ?")
            filter_params.append(end_ts)
        if file_filter:
            clause, params = _file_filter_clause("sf", file_filter)
            filters.append(
                f"EXISTS (SELECT 1 FROM session_files sf WHERE sf.session_key = s.session_key AND {clause})"
            )
            filter_params.extend(params)

        # Browse mode when no query string is supplied
        if query is None or not query.strip():
            where_browse = f"WHERE {' AND '.join(filters)}" if filters else ""
            rows = self.conn.execute(
                f"""
                SELECT
                    s.session_key,
                    s.source,
                    s.external_id,
                    s.title,
                    s.cwd,
                    s.git_branch,
                    s.url,
                    s.resume_cmd,
                    s.created_at,
                    s.updated_at
                FROM sessions s
                {where_browse}
                ORDER BY COALESCE(s.updated_at, s.created_at, 0) DESC, s.id DESC
                LIMIT ?
                """,
                [*filter_params, limit],
            ).fetchall()
            session_keys = [row["session_key"] for row in rows]
            files_map = self._files_for_sessions(session_keys, max_per_session=10)
            previews_map = self._first_turn_previews(session_keys, max_len=160)
            return [
                SearchHit(
                    session_key=row["session_key"],
                    source=row["source"],
                    external_id=row["external_id"],
                    title=row["title"],
                    cwd=row["cwd"],
                    git_branch=row["git_branch"],
                    url=row["url"],
                    resume_cmd=row["resume_cmd"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    score=0.0,
                    snippet=previews_map.get(row["session_key"], ""),
                    matched_turn=None,
                    files_touched=files_map.get(row["session_key"], []),
                )
                for row in rows
            ]

        terms = tokenize_fts_query(query)
        if not terms:
            return []

        and_query = " ".join(terms)
        or_query = " OR ".join(terms)
        where_sql = f" AND {' AND '.join(filters)}" if filters else ""
        candidate_limit = max(limit * 8, 50)

        # Build CTE of sessions matching ALL query terms (across turns + title/cwd)
        cte_parts: list[str] = []
        cte_params: list[Any] = []
        for idx, term in enumerate(terms):
            cte_parts.append(
                f"""
                t{idx} AS (
                    SELECT m.session_key
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                    UNION
                    SELECT s.session_key
                    FROM sessions_fts
                    JOIN sessions s ON s.id = sessions_fts.rowid
                    WHERE sessions_fts MATCH ?
                )
                """
            )
            cte_params.extend([term, term])

        intersect_sql = " INTERSECT ".join(
            f"SELECT session_key FROM t{idx}" for idx in range(len(terms))
        )
        cte_sql = f"WITH {', '.join(cte_parts)}, matched_sessions AS ({intersect_sql})"

        # Track sessions with all terms in a single turn or title so they rank first
        same_turn_keys: set[str] = set()
        if len(terms) > 1:
            exact_msg_rows = self.conn.execute(
                f"""
                SELECT DISTINCT m.session_key
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN sessions s ON s.session_key = m.session_key
                WHERE messages_fts MATCH ?{where_sql}
                LIMIT ?
                """,
                [and_query, *filter_params, candidate_limit],
            ).fetchall()
            exact_title_rows = self.conn.execute(
                f"""
                SELECT DISTINCT s.session_key
                FROM sessions_fts
                JOIN sessions s ON s.id = sessions_fts.rowid
                WHERE sessions_fts MATCH ?{where_sql}
                LIMIT ?
                """,
                [and_query, *filter_params, candidate_limit],
            ).fetchall()
            same_turn_keys.update(r["session_key"] for r in exact_msg_rows)
            same_turn_keys.update(r["session_key"] for r in exact_title_rows)

        # Fetch best-matching message snippets for sessions satisfying all terms
        msg_sql = f"""
            {cte_sql}
            SELECT
                s.session_key,
                s.source,
                s.external_id,
                s.title,
                s.cwd,
                s.git_branch,
                s.url,
                s.resume_cmd,
                s.created_at,
                s.updated_at,
                m.turn_index AS matched_turn,
                bm25(messages_fts) AS score,
                snippet(messages_fts, 0, '[', ']', '...', 20) AS snippet
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            JOIN matched_sessions ms ON ms.session_key = m.session_key
            JOIN sessions s ON s.session_key = m.session_key
            WHERE messages_fts MATCH ?{where_sql}
            ORDER BY score ASC
            LIMIT ?
        """
        msg_rows = self.conn.execute(
            msg_sql, [*cte_params, or_query, *filter_params, candidate_limit]
        ).fetchall()

        # Also fetch title/cwd matches for sessions satisfying all terms
        title_sql = f"""
            {cte_sql}
            SELECT
                s.session_key,
                s.source,
                s.external_id,
                s.title,
                s.cwd,
                s.git_branch,
                s.url,
                s.resume_cmd,
                s.created_at,
                s.updated_at,
                NULL AS matched_turn,
                bm25(sessions_fts) AS score,
                COALESCE(s.title, s.cwd, '') AS snippet
            FROM sessions_fts
            JOIN sessions s ON s.id = sessions_fts.rowid
            JOIN matched_sessions ms ON ms.session_key = s.session_key
            WHERE sessions_fts MATCH ?{where_sql}
            ORDER BY score ASC
            LIMIT ?
        """
        title_rows = self.conn.execute(
            title_sql, [*cte_params, or_query, *filter_params, limit * 2]
        ).fetchall()

        best_by_session: dict[str, sqlite3.Row] = {}
        for row in (*msg_rows, *title_rows):
            key = row["session_key"]
            existing = best_by_session.get(key)
            if existing is None or float(row["score"]) < float(existing["score"]):
                best_by_session[key] = row

        ranked = sorted(
            best_by_session.values(),
            key=lambda r: (
                0 if (len(terms) == 1 or r["session_key"] in same_turn_keys) else 1,
                float(r["score"]),
                -(r["updated_at"] or 0),
            ),
        )[:limit]

        session_keys = [row["session_key"] for row in ranked]
        files_map = self._files_for_sessions(session_keys, max_per_session=10)

        hits: list[SearchHit] = []
        for row in ranked:
            hits.append(
                SearchHit(
                    session_key=row["session_key"],
                    source=row["source"],
                    external_id=row["external_id"],
                    title=row["title"],
                    cwd=row["cwd"],
                    git_branch=row["git_branch"],
                    url=row["url"],
                    resume_cmd=row["resume_cmd"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    score=float(row["score"]),
                    snippet=row["snippet"] or "",
                    matched_turn=row["matched_turn"],
                    files_touched=files_map.get(row["session_key"], []),
                )
            )
        return hits

    def find_by_file_or_folder(
        self,
        path_fragment: str,
        *,
        action: str | None = None,
        source: str | None = None,
        limit: int = 10,
    ) -> list[FileMatch]:
        """Find sessions that edited, wrote or read a file, extension or folder."""
        cleaned = path_fragment.strip()
        if not cleaned or limit <= 0:
            return []

        clause, params = _file_filter_clause("sf", cleaned)
        conditions = [clause]
        if action:
            conditions.append("sf.action = ?")
            params.append(action)
        if source:
            conditions.append("s.source = ?")
            params.append(source)

        where_sql = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""
            SELECT
                s.session_key,
                s.source,
                s.title,
                s.cwd,
                s.url,
                s.resume_cmd,
                s.updated_at,
                sf.path,
                sf.action
            FROM session_files sf
            JOIN sessions s ON s.session_key = sf.session_key
            WHERE {where_sql}
            ORDER BY COALESCE(s.updated_at, s.created_at, 0) DESC, sf.path ASC
            """,
            params,
        ).fetchall()

        grouped: dict[str, FileMatch] = {}
        for row in rows:
            key = row["session_key"]
            if key not in grouped:
                if len(grouped) >= limit:
                    continue
                grouped[key] = FileMatch(
                    session_key=key,
                    source=row["source"],
                    title=row["title"],
                    cwd=row["cwd"],
                    url=row["url"],
                    resume_cmd=row["resume_cmd"],
                    updated_at=row["updated_at"],
                    matched_files=[],
                )
            grouped[key].matched_files.append({"path": row["path"], "action": row["action"]})

        return list(grouped.values())

    def get_session_transcript(
        self,
        session_key: str,
        *,
        max_turns: int = 30,
        offset: int | None = None,
        tail: bool = False,
        around_query: str | None = None,
        roles: Sequence[str] | None = None,
        max_chars: int | None = None,
        max_files: int | None = None,
    ) -> TranscriptSlice | None:
        """Load a slice of a session's turns.

        The slice starts at the best around_query match when there is one, otherwise
        at the last max_turns turns (tail), at the first turn whose turn_index is at
        least offset, or at the start of the session. roles restricts turns to the
        given roles (["user"] gives a compact outline of what was asked). max_chars
        caps the total content size: turns farthest from the slice's anchor are
        dropped first, then long turns are shortened to a fair share.
        """
        srow = self.conn.execute(
            "SELECT * FROM sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if srow is None:
            return None

        session = SessionRecord(
            session_key=srow["session_key"],
            source=srow["source"],
            external_id=srow["external_id"],
            title=srow["title"],
            cwd=srow["cwd"],
            git_branch=srow["git_branch"],
            url=srow["url"],
            resume_cmd=srow["resume_cmd"],
            source_path=srow["source_path"],
            created_at=srow["created_at"],
            updated_at=srow["updated_at"],
        )

        total_turns = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_key = ?",
                (session_key,),
            ).fetchone()[0]
        )

        role_list = list(dict.fromkeys(r for r in (roles or []) if r))
        role_sql = ""
        if role_list:
            role_sql = f" AND m.role IN ({','.join('?' for _ in role_list)})"

        indices = [
            int(r[0])
            for r in self.conn.execute(
                f"""
                SELECT m.turn_index FROM messages m
                WHERE m.session_key = ?{role_sql}
                ORDER BY m.turn_index ASC
                """,
                [session_key, *role_list],
            ).fetchall()
        ]

        limit = max(1, max_turns)
        focus_terms = [t[1:-1].replace('""', '"').lower() for t in tokenize_fts_query(around_query or "")]
        matched_turn = (
            self._best_matching_turn(session_key, focus_terms, role_sql, role_list)
            if focus_terms
            else None
        )

        if matched_turn is not None:
            center = bisect_left(indices, matched_turn)
            start_pos = max(0, min(center - limit // 2, len(indices) - limit))
        elif tail:
            start_pos = max(0, len(indices) - limit)
        elif offset is not None:
            start_pos = bisect_left(indices, max(0, offset))
        else:
            start_pos = 0
        selected = indices[start_pos : start_pos + limit]

        turns: list[MessageRecord] = []
        if selected:
            turns = [
                MessageRecord(
                    role=r["role"],
                    content=r["content"],
                    created_at=r["created_at"],
                    turn_index=r["turn_index"],
                )
                for r in self.conn.execute(
                    f"""
                    SELECT m.turn_index, m.role, m.content, m.created_at
                    FROM messages m
                    WHERE m.session_key = ? AND m.turn_index BETWEEN ? AND ?{role_sql}
                    ORDER BY m.turn_index ASC
                    """,
                    [session_key, selected[0], selected[-1], *role_list],
                ).fetchall()
            ]

        if matched_turn is not None:
            anchor = next(
                (i for i, t in enumerate(turns) if t.turn_index == matched_turn), 0
            )
        elif tail:
            anchor = len(turns) - 1
        else:
            anchor = 0
        turns, truncated = _fit_turns_to_budget(turns, max_chars, anchor, focus_terms)

        next_offset: int | None = None
        if turns and turns[-1].turn_index is not None:
            after = bisect_left(indices, turns[-1].turn_index + 1)
            if after < len(indices):
                next_offset = indices[after]

        file_rows = self.conn.execute(
            """
            SELECT sf.path, sf.action
            FROM session_files sf
            JOIN sessions s ON s.session_key = sf.session_key
            WHERE sf.session_key = ?
            ORDER BY
                CASE
                    WHEN s.cwd IS NOT NULL AND s.cwd != ''
                         AND (
                             REPLACE(sf.path, '\\', '/') = RTRIM(REPLACE(s.cwd, '\\', '/'), '/')
                             OR REPLACE(sf.path, '\\', '/') LIKE RTRIM(REPLACE(s.cwd, '\\', '/'), '/') || '/%'
                         ) THEN 0
                    ELSE 1
                END,
                CASE sf.action
                    WHEN 'write' THEN 1
                    WHEN 'edit' THEN 2
                    WHEN 'read' THEN 3
                    ELSE 4
                END,
                sf.path ASC
            """,
            (session_key,),
        ).fetchall()
        total_files_touched = len(file_rows)
        if max_files is not None:
            file_rows = file_rows[: max(0, max_files)]
        files_touched = [{"path": r["path"], "action": r["action"]} for r in file_rows]

        return TranscriptSlice(
            session=session,
            total_turns=total_turns,
            start_turn=turns[0].turn_index if turns and turns[0].turn_index is not None else start_pos,
            turns=turns,
            files_touched=files_touched,
            total_files_touched=total_files_touched,
            matched_turn=matched_turn,
            around_query_matched=(matched_turn is not None) if focus_terms else None,
            next_offset=next_offset,
            truncated=truncated,
        )

    def _best_matching_turn(
        self,
        session_key: str,
        terms: list[str],
        role_sql: str,
        role_params: list[str],
    ) -> int | None:
        """Return the turn matching the most query terms, ties broken by BM25.

        Terms are ORed so a match does not need every term in a single turn (a question
        in one turn and the URL that answered it in the next still finds the question).
        """
        or_query = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        rows = self.conn.execute(
            f"""
            SELECT m.turn_index, m.content
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            WHERE messages_fts MATCH ? AND m.session_key = ?{role_sql}
            ORDER BY bm25(messages_fts) ASC, m.turn_index ASC
            LIMIT 50
            """,
            [or_query, session_key, *role_params],
        ).fetchall()
        if not rows:
            return None
        best = max(
            enumerate(rows),
            key=lambda item: (
                sum(1 for t in terms if t in str(item[1]["content"]).lower()),
                -item[0],
            ),
        )
        return int(best[1]["turn_index"])

    def get_index_status(self) -> dict[str, Any]:
        """Return per-source counts, DB stats and recorded sync errors."""
        source_rows = self.conn.execute(
            """
            SELECT
                s.source,
                COUNT(DISTINCT s.session_key) AS sessions,
                COUNT(m.id) AS messages,
                MAX(COALESCE(s.updated_at, s.created_at)) AS latest_activity
            FROM sessions s
            LEFT JOIN messages m ON m.session_key = s.session_key
            GROUP BY s.source
            ORDER BY s.source ASC
            """
        ).fetchall()

        file_counts = {
            row["source"]: int(row["files"])
            for row in self.conn.execute(
                """
                SELECT s.source, COUNT(*) AS files
                FROM session_files sf
                JOIN sessions s ON s.session_key = sf.session_key
                GROUP BY s.source
                """
            ).fetchall()
        }

        sources: list[dict[str, Any]] = []
        for row in source_rows:
            src = row["source"]
            sources.append(
                {
                    "source": src,
                    "sessions": int(row["sessions"]),
                    "messages": int(row["messages"]),
                    "files": file_counts.get(src, 0),
                    "latest_activity": row["latest_activity"],
                }
            )

        error_rows = self.conn.execute(
            """
            SELECT source_key, last_error, updated_at
            FROM sync_watermarks
            WHERE last_error IS NOT NULL AND last_error != ''
            ORDER BY updated_at DESC
            LIMIT 20
            """
        ).fetchall()

        last_sync_raw = self.get_meta("last_sync_at")
        last_sync_at = int(last_sync_raw) if last_sync_raw and last_sync_raw.isdigit() else None
        db_size = self.db_path.stat().st_size if self.db_path and self.db_path.exists() else 0

        return {
            "db_path": str(self.db_path) if self.db_path else ":memory:",
            "db_size_bytes": db_size,
            "schema_version": SCHEMA_VERSION,
            "last_sync_at": last_sync_at,
            "sources": sources,
            "errors": [
                {
                    "source_key": r["source_key"],
                    "error": r["last_error"],
                    "updated_at": r["updated_at"],
                }
                for r in error_rows
            ],
        }

    def check_fts_integrity(self) -> None:
        """Raise sqlite3.DatabaseError if either FTS5 index is out of sync."""
        # The check is phrased as an INSERT, so it must run in a closed transaction
        # rather than leave an implicit one open.
        with self.write_transaction():
            self.conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('integrity-check')")
            self.conn.execute("INSERT INTO sessions_fts(sessions_fts) VALUES ('integrity-check')")

    def _files_for_sessions(
        self, session_keys: list[str], *, max_per_session: int = 10
    ) -> dict[str, list[str]]:
        if not session_keys:
            return {}
        placeholders = ",".join("?" for _ in session_keys)
        rows = self.conn.execute(
            f"""
            SELECT sf.session_key, sf.path
            FROM session_files sf
            JOIN sessions s ON s.session_key = sf.session_key
            WHERE sf.session_key IN ({placeholders})
            ORDER BY
                CASE
                    WHEN s.cwd IS NOT NULL AND s.cwd != ''
                         AND (
                             REPLACE(sf.path, '\\', '/') = RTRIM(REPLACE(s.cwd, '\\', '/'), '/')
                             OR REPLACE(sf.path, '\\', '/') LIKE RTRIM(REPLACE(s.cwd, '\\', '/'), '/') || '/%'
                         ) THEN 0
                    ELSE 1
                END,
                CASE sf.action
                    WHEN 'write' THEN 1
                    WHEN 'edit' THEN 2
                    WHEN 'read' THEN 3
                    ELSE 4
                END,
                sf.path ASC
            """,
            session_keys,
        ).fetchall()

        result: dict[str, list[str]] = {}
        for row in rows:
            bucket = result.setdefault(row["session_key"], [])
            path = row["path"]
            if path not in bucket and len(bucket) < max_per_session:
                bucket.append(path)
        return result

    def _first_turn_previews(
        self, session_keys: list[str], *, max_len: int = 160
    ) -> dict[str, str]:
        if not session_keys:
            return {}
        placeholders = ",".join("?" for _ in session_keys)
        rows = self.conn.execute(
            f"""
            SELECT m.session_key, m.content
            FROM messages m
            WHERE m.session_key IN ({placeholders})
              AND m.turn_index = (
                  SELECT MIN(m2.turn_index)
                  FROM messages m2
                  WHERE m2.session_key = m.session_key
              )
            """,
            session_keys,
        ).fetchall()

        previews: dict[str, str] = {}
        for row in rows:
            single = " ".join(str(row["content"] or "").split())
            if len(single) > max_len:
                single = single[: max_len - 3].rstrip() + "..."
            previews[row["session_key"]] = single
        return previews


def _file_filter_clause(alias: str, fragment: str) -> tuple[str, list[Any]]:
    normalized = fragment.strip().replace("\\", "/").lower()
    if normalized.startswith(".") and "/" not in normalized:
        escaped = _escape_like(normalized)
        return (
            f"({alias}.ext = ? OR LOWER({alias}.basename) LIKE ? ESCAPE '\\')",
            [normalized, f"%{escaped}%"],
        )
    escaped = _escape_like(normalized)
    return (
        f"(LOWER({alias}.path) LIKE ? ESCAPE '\\' OR LOWER({alias}.basename) LIKE ? ESCAPE '\\')",
        [f"%{escaped}%", f"%{escaped}%"],
    )


# Smallest share of the character budget a turn is cut down to before whole turns are dropped.
_MIN_TURN_CHARS = 400
# Room reserved inside a shortened turn for the "[... N chars omitted ...]" markers.
_MARKER_ALLOWANCE = 80


def _fit_turns_to_budget(
    turns: list[MessageRecord],
    max_chars: int | None,
    anchor: int,
    focus_terms: list[str],
) -> tuple[list[MessageRecord], dict[int, int]]:
    """Fit turns into max_chars of content, returning kept turns and {turn_index: full length}.

    Drops the turn farthest from anchor until every remaining turn can keep at least
    _MIN_TURN_CHARS, then shortens only the longest turns to an equal share so short
    turns stay whole.
    """
    if max_chars is None or not turns:
        return turns, {}
    budget = max(max_chars, _MIN_TURN_CHARS)

    lo, hi = 0, len(turns)
    anchor = min(max(anchor, 0), len(turns) - 1)
    while hi - lo > 1 and sum(min(len(t.content), _MIN_TURN_CHARS) for t in turns[lo:hi]) > budget:
        if hi - 1 - anchor >= anchor - lo:
            hi -= 1
        else:
            lo += 1
    kept = turns[lo:hi]

    lengths = [len(t.content) for t in kept]
    if sum(lengths) <= budget:
        return kept, {}
    cap = _water_fill_cap(lengths, budget)

    fitted: list[MessageRecord] = []
    truncated: dict[int, int] = {}
    for turn in kept:
        if len(turn.content) <= cap:
            fitted.append(turn)
            continue
        fitted.append(
            MessageRecord(
                role=turn.role,
                content=_shorten(turn.content, cap, focus_terms),
                created_at=turn.created_at,
                turn_index=turn.turn_index,
            )
        )
        if turn.turn_index is not None:
            truncated[turn.turn_index] = len(turn.content)
    return fitted, truncated


def _water_fill_cap(lengths: list[int], budget: int) -> int:
    """Largest per-turn cap c such that sum(min(length, c)) stays within budget."""
    remaining = budget
    ordered = sorted(lengths)
    for i, length in enumerate(ordered):
        share = remaining // (len(ordered) - i)
        if length > share:
            return share
        remaining -= length
    return ordered[-1]


def _shorten(content: str, cap: int, focus_terms: list[str]) -> str:
    """Cut content to about cap chars, keeping a window around the first focus term.

    Without a focus term in the text it keeps the head and the tail, where long
    answers usually state what they will do and what the result or next step is.
    """
    keep = max(cap - _MARKER_ALLOWANCE, 1)
    if len(content) <= keep:
        return content

    lowered = content.lower()
    hits = [pos for pos in (lowered.find(t) for t in focus_terms) if pos >= 0]
    head_len = keep * 2 // 3
    if hits and min(hits) >= head_len:
        start = max(0, min(min(hits) - keep // 3, len(content) - keep))
        end = start + keep
        parts = []
        if start > 0:
            parts.append(f"[... {start} chars omitted ...]\n")
        parts.append(content[start:end])
        if end < len(content):
            parts.append(f"\n[... {len(content) - end} chars omitted ...]")
        return "".join(parts)

    tail_len = keep - head_len
    omitted = len(content) - head_len - tail_len
    return f"{content[:head_len]}\n[... {omitted} chars omitted ...]\n{content[len(content) - tail_len:]}"

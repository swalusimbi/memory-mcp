"""Unit tests for the incremental Codex CLI & Desktop reader."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from memory_mcp.db import MemoryDB
from memory_mcp.readers.codex import find_latest_versioned_db, sync_codex


class CodexReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.codex_dir = self.tmp_path / "codex"
        self.codex_dir.mkdir(parents=True)
        self.db = MemoryDB(self.tmp_path / "memory.sqlite")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _create_state_db(self, filename: str, rows: list[tuple]) -> Path:
        path = self.codex_dir / filename
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT,
                created_at INTEGER,
                updated_at INTEGER,
                cwd TEXT,
                title TEXT,
                first_user_message TEXT,
                preview TEXT,
                git_branch TEXT
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO threads (
                id, rollout_path, created_at, updated_at, cwd,
                title, first_user_message, preview, git_branch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        conn.close()
        return path

    def _create_history_db(self, filename: str, items: list[tuple]) -> Path:
        path = self.codex_dir / filename
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE thread_items (
                thread_id TEXT,
                turn_id TEXT,
                item_type TEXT,
                item_json TEXT,
                created_at_ms INTEGER
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO thread_items (thread_id, turn_id, item_type, item_json, created_at_ms)
            VALUES (?, ?, ?, ?, ?)
            """,
            items,
        )
        conn.commit()
        conn.close()
        return path

    def test_finds_highest_numeric_versioned_db(self) -> None:
        for name in ("state_2.sqlite", "state_5.sqlite", "state_10.sqlite"):
            (self.codex_dir / name).write_bytes(b"")
        latest = find_latest_versioned_db(self.codex_dir, "state")
        assert latest is not None
        self.assertEqual(latest.name, "state_10.sqlite")

    def test_syncs_threads_history_rollout_and_skips_unchanged(self) -> None:
        rollout_file = self.codex_dir / "rollout-t2.jsonl"
        rollout_lines = [
            {
                "timestamp": "2026-11-19T12:00:00Z",
                "type": "session_meta",
                "payload": {"id": "t2", "cwd": "/mnt/d/work/api", "git": {"branch": "feat/rate-limit"}},
            },
            {
                "timestamp": "2026-11-19T12:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Add token bucket middleware"}],
                },
            },
            {
                "timestamp": "2026-11-19T12:00:05Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "apply_patch",
                    "input": "*** Begin Patch\n*** Update File: src/ratelimit.go\n*** End Patch",
                },
            },
            {
                "timestamp": "2026-11-19T12:00:08Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Implemented token bucket in src/ratelimit.go."}],
                },
            },
        ]
        rollout_file.write_text(
            "\n".join(json.dumps(x) for x in rollout_lines) + "\n", encoding="utf-8"
        )

        self._create_state_db(
            "state_5.sqlite",
            [
                (
                    "t1",
                    "",
                    1795000000,
                    1795000100,
                    "/mnt/d/work/billing app",
                    "Fix Stripe webhook retry",
                    "Handle duplicate Stripe events",
                    "Handle duplicate Stripe events",
                    "main",
                ),
                (
                    "t2",
                    str(rollout_file),
                    1795001000,
                    1795001200,
                    "/mnt/d/work/api",
                    "Token bucket middleware",
                    "Add token bucket middleware",
                    "Add token bucket middleware",
                    "feat/rate-limit",
                ),
                (
                    "t-guardian",
                    "",
                    1795002000,
                    1795002001,
                    "/mnt/d/work/api",
                    "Guardian review",
                    "Evaluate command safety",
                    "Evaluate command safety",
                    "main",
                ),
            ],
        )

        self._create_history_db(
            "thread_history_1.sqlite",
            [
                (
                    "t1",
                    "turn-1",
                    "user_message",
                    json.dumps({"content": [{"type": "input_text", "text": "Deduplicate Stripe webhook retries"}]}),
                    1795000010000,
                ),
                (
                    "t1",
                    "turn-1",
                    "command_execution",
                    json.dumps({"command": "pytest", "output": "RAW_SHELL_OUTPUT_NOISE_555"}),
                    1795000020000,
                ),
                (
                    "t1",
                    "turn-1",
                    "file_change",
                    json.dumps({"changes": [{"path": "webhooks/stripe.py", "kind": "update"}]}),
                    1795000030000,
                ),
                (
                    "t1",
                    "turn-1",
                    "agent_message",
                    json.dumps({"text": "Stored event_id in idempotency_keys table."}),
                    1795000040000,
                ),
            ],
        )

        stats = sync_codex(self.db, self.codex_dir)
        self.assertEqual(stats.scanned, 3)
        self.assertEqual(stats.updated, 2)
        self.assertEqual(stats.skipped, 1)
        self.assertEqual(stats.messages_added, 4)
        self.assertEqual(stats.errors, [])
        self.assertIsNone(self.db.get_session_transcript("codex:t-guardian"))
        self.db.check_fts_integrity()

        # Verify thread 1 (from thread_history_1.sqlite)
        t1 = self.db.get_session_transcript("codex:t1")
        assert t1 is not None
        self.assertEqual(t1.session.title, "Fix Stripe webhook retry")
        self.assertEqual(
            t1.session.resume_cmd,
            "cd '/mnt/d/work/billing app' && codex resume t1",
        )
        self.assertEqual(
            t1.files_touched,
            [{"path": "/mnt/d/work/billing app/webhooks/stripe.py", "action": "edit"}],
        )
        self.assertEqual(self.db.search_sessions("RAW_SHELL_OUTPUT_NOISE_555"), [])

        # Verify thread 2 (fell back to rollout JSONL + apply_patch file extraction)
        t2 = self.db.get_session_transcript("codex:t2")
        assert t2 is not None
        self.assertEqual(t2.total_turns, 2)
        self.assertEqual(
            t2.files_touched,
            [{"path": "/mnt/d/work/api/src/ratelimit.go", "action": "edit"}],
        )

        # Second sync skips all unchanged threads + guardian thread
        stats2 = sync_codex(self.db, self.codex_dir)
        self.assertEqual(stats2.updated, 0)
        self.assertEqual(stats2.skipped, 3)

        # Updating thread t1 timestamp + adding a new turn triggers re-sync for t1 only
        conn = sqlite3.connect(str(self.codex_dir / "state_5.sqlite"))
        conn.execute("UPDATE threads SET updated_at = 1795000999 WHERE id = 't1'")
        conn.commit()
        conn.close()

        hconn = sqlite3.connect(str(self.codex_dir / "thread_history_1.sqlite"))
        hconn.execute(
            "INSERT INTO thread_items VALUES (?, ?, ?, ?, ?)",
            (
                "t1",
                "turn-2",
                "user_message",
                json.dumps({"text": "Also add dead-letter alerting"}),
                1795000999000,
            ),
        )
        hconn.commit()
        hconn.close()

        stats3 = sync_codex(self.db, self.codex_dir)
        self.assertEqual(stats3.updated, 1)
        self.assertEqual(stats3.skipped, 2)
        self.assertEqual(len(self.db.search_sessions("dead-letter")), 1)
        self.db.check_fts_integrity()

    def test_falls_back_to_sessions_jsonl_dir_without_state_sqlite(self) -> None:
        sessions_dir = self.codex_dir / "sessions" / "2026" / "11"
        sessions_dir.mkdir(parents=True)
        rollout = sessions_dir / "rollout-legacy.jsonl"
        rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"id": "legacy-1", "cwd": "/mnt/d/work/legacy"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "Migrate cron script"}],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        stats = sync_codex(self.db, self.codex_dir)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(len(self.db.search_sessions("cron script")), 1)

    def test_resolves_windows_absolute_and_relative_paths(self) -> None:
        from memory_mcp.readers.codex import _resolve_file_path

        self.assertEqual(
            _resolve_file_path(r"C:\Users\alice\repo\src\app.py", r"C:\Users\alice\repo"),
            r"C:\Users\alice\repo\src\app.py",
        )
        self.assertEqual(
            _resolve_file_path(r"src\app.py", r"C:\Users\alice\repo"),
            r"C:\Users\alice\repo\src\app.py",
        )


if __name__ == "__main__":
    unittest.main()

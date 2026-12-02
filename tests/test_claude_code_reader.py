"""Unit tests for the incremental Claude Code JSONL reader."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from memory_mcp.db import MemoryDB
from memory_mcp.models import WatermarkRecord
from memory_mcp.readers.claude_code import sync_claude_code

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "claude_code"


class ClaudeCodeReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.claude_dir = self.tmp_path / "claude"
        shutil.copytree(FIXTURE_ROOT, self.claude_dir)
        self.db = MemoryDB(self.tmp_path / "memory.sqlite")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_initial_sync_extracts_turns_files_and_skips_noise(self) -> None:
        stats = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.skipped, 0)
        self.assertEqual(stats.messages_added, 4)
        self.assertEqual(stats.errors, [])
        self.db.check_fts_integrity()

        transcript = self.db.get_session_transcript("claude_code:sess-php-001")
        assert transcript is not None
        self.assertEqual(transcript.session.title, "Fix PHP session timeout in auth middleware")
        self.assertEqual(transcript.session.cwd, "/mnt/d/work/php app")
        self.assertEqual(transcript.session.git_branch, "fix/session-timeout")
        self.assertEqual(
            transcript.session.resume_cmd,
            "cd '/mnt/d/work/php app' && claude --resume sess-php-001",
        )
        self.assertEqual(transcript.total_turns, 4)
        self.assertEqual([t.role for t in transcript.turns], ["user", "assistant", "assistant", "user"])

        # Raw tool output and thinking text were excluded
        self.assertEqual(self.db.search_sessions("RAW_TOOL_OUTPUT_SHOULD_NOT_BE_INDEXED_XYZ987"), [])
        self.assertEqual(self.db.search_sessions("internal metadata"), [])

        # Touched files captured with exact actions
        file_pairs = {(f["path"], f["action"]) for f in transcript.files_touched}
        self.assertIn(("/mnt/d/work/php app/src/auth.php", "read"), file_pairs)
        self.assertIn(("/mnt/d/work/php app/src/auth.php", "edit"), file_pairs)
        self.assertIn(("/mnt/d/work/php app/tests/AuthTest.php", "write"), file_pairs)

        # Second sync with unchanged file skips cleanly
        stats2 = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats2.scanned, 1)
        self.assertEqual(stats2.updated, 0)
        self.assertEqual(stats2.skipped, 1)

    def _append_reply(self, text: str) -> None:
        jsonl_path = self.claude_dir / "projects" / "-mnt-d-work-php-app" / "sess-php-001.jsonl"
        line = json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess-php-001",
                "timestamp": "2026-10-12T09:06:00Z",
                "message": {"role": "assistant", "content": text},
            }
        )
        with jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def test_concurrent_sync_does_not_duplicate_appended_turns(self) -> None:
        sync_claude_code(self.db, self.claude_dir)
        self._append_reply("Concurrent append marker reply")
        # Closed in finally, not addCleanup: cleanups run after tearDown deletes the
        # temp directory, and Windows cannot delete a SQLite file that is still open.
        other = MemoryDB(self.tmp_path / "memory.sqlite")

        # Another process reads the old watermark, then this process indexes the new
        # line before the other one gets the write lock.
        real_get = other.get_watermark
        calls = {"n": 0}

        def stale_then_real(source_key: str) -> WatermarkRecord | None:
            calls["n"] += 1
            wm = real_get(source_key)
            if calls["n"] == 1:
                sync_claude_code(self.db, self.claude_dir)
            return wm

        other.get_watermark = stale_then_real  # type: ignore[method-assign]
        try:
            stats = sync_claude_code(other, self.claude_dir)
        finally:
            other.close()

        self.assertEqual(stats.errors, [])
        self.assertEqual(stats.messages_added, 0)
        transcript = self.db.get_session_transcript("claude_code:sess-php-001")
        assert transcript is not None
        self.assertEqual(transcript.total_turns, 5)
        self.db.check_fts_integrity()

    def test_failed_ingest_keeps_cursor_and_retries_without_duplicates(self) -> None:
        import memory_mcp.readers.claude_code as reader

        sync_claude_code(self.db, self.claude_dir)
        source_key = next(
            row["source_key"]
            for row in self.db.conn.execute("SELECT source_key FROM sync_watermarks").fetchall()
        )
        before = self.db.get_watermark(source_key)
        assert before is not None
        self._append_reply("Retry marker reply")

        original = reader._ingest_file

        def boom(**kwargs: object) -> tuple[int, int]:
            raise RuntimeError("disk hiccup")

        reader._ingest_file = boom  # type: ignore[assignment]
        try:
            failed = sync_claude_code(self.db, self.claude_dir)
        finally:
            reader._ingest_file = original
        self.assertEqual(len(failed.errors), 1)
        after_error = self.db.get_watermark(source_key)
        assert after_error is not None
        self.assertEqual(after_error.byte_offset, before.byte_offset)
        self.assertEqual(after_error.last_error, "disk hiccup")

        retried = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(retried.errors, [])
        self.assertEqual(retried.messages_added, 1)
        transcript = self.db.get_session_transcript("claude_code:sess-php-001")
        assert transcript is not None
        self.assertEqual(transcript.total_turns, 5)
        cleared = self.db.get_watermark(source_key)
        assert cleared is not None
        self.assertIsNone(cleared.last_error)

    def test_incremental_append_and_partial_trailing_line(self) -> None:
        sync_claude_code(self.db, self.claude_dir)
        jsonl_path = (
            self.claude_dir / "projects" / "-mnt-d-work-php-app" / "sess-php-001.jsonl"
        )

        # Simulate a live partial line being flushed without newline
        partial = (
            '{"type":"user","sessionId":"sess-php-001","timestamp":"2026-10-12T09:05:00Z",'
            '"message":{"role":"user","content":"Follow up on redis'
        )
        with jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(partial)

        stats_partial = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats_partial.errors, [])
        self.assertEqual(self.db.search_sessions("redis"), [])

        # Complete the line and add an assistant reply
        rest = ' session store"}}\n'
        reply = json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess-php-001",
                "timestamp": "2026-10-12T09:05:10Z",
                "message": {"role": "assistant", "content": "Switched handler to redis cluster."},
            }
        )
        with jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(rest + reply + "\n")

        stats_final = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats_final.updated, 1)
        self.assertEqual(stats_final.messages_added, 2)
        self.db.check_fts_integrity()

        transcript = self.db.get_session_transcript("claude_code:sess-php-001")
        assert transcript is not None
        self.assertEqual(transcript.total_turns, 6)
        self.assertEqual(transcript.session.title, "Fix PHP session timeout in auth middleware")
        self.assertEqual(len(self.db.search_sessions("redis cluster")), 1)

    def test_file_truncation_replaces_messages_cleanly(self) -> None:
        sync_claude_code(self.db, self.claude_dir)
        jsonl_path = (
            self.claude_dir / "projects" / "-mnt-d-work-php-app" / "sess-php-001.jsonl"
        )

        # Rewrite file with shorter content than previous byte offset
        rewritten = json.dumps(
            {
                "type": "user",
                "sessionId": "sess-php-001",
                "cwd": "/mnt/d/work/php app",
                "timestamp": "2026-10-12T10:00:00Z",
                "message": {"role": "user", "content": "Fresh rewritten turn only"},
            }
        )
        jsonl_path.write_text(rewritten + "\n", encoding="utf-8")

        stats = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.messages_added, 1)
        self.db.check_fts_integrity()

        self.assertEqual(self.db.search_sessions("gc_maxlifetime"), [])
        self.assertEqual(len(self.db.search_sessions("rewritten")), 1)

    def test_skips_subagents_directory(self) -> None:
        sub_dir = (
            self.claude_dir
            / "projects"
            / "-mnt-d-work-php-app"
            / "sess-php-001"
            / "subagents"
        )
        sub_dir.mkdir(parents=True)
        (sub_dir / "agent-1.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": "sess-php-001",
                    "message": {"role": "user", "content": "SUBAGENT_SHOULD_BE_SKIPPED"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        stats = sync_claude_code(self.db, self.claude_dir)
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(self.db.search_sessions("SUBAGENT_SHOULD_BE_SKIPPED"), [])

    def test_skips_internal_claude_files_and_compaction_title(self) -> None:
        proj_dir = self.claude_dir / "projects" / "-mnt-d-work-demo"
        proj_dir.mkdir(parents=True)
        session_file = proj_dir / "sess-compact.jsonl"
        lines = [
            {
                "type": "user",
                "sessionId": "sess-compact",
                "cwd": "/mnt/d/work/demo",
                "timestamp": "2026-11-01T10:00:00Z",
                "message": {
                    "role": "user",
                    "content": "This session is being continued from a previous conversation that ran out of context. The summary...",
                },
            },
            {
                "type": "user",
                "sessionId": "sess-compact",
                "cwd": "/mnt/d/work/demo",
                "timestamp": "2026-11-01T10:01:00Z",
                "message": {
                    "role": "user",
                    "content": "Check why the badge icon is missing on team cards",
                },
            },
            {
                "type": "assistant",
                "sessionId": "sess-compact",
                "cwd": "/mnt/d/work/demo",
                "timestamp": "2026-11-01T10:01:10Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Updated badge fallback in TeamBadge.tsx."},
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "input": {"file_path": "/home/user/.claude/projects/-mnt-d-work-demo/memory/MEMORY.md"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "input": {"file_path": "/home/user/.claude/plans/snappy-plan.md"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "input": {"file_path": "/tmp/claude-1000/scratchpad/debug.sh"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Write",
                            "input": {"file_path": "/private/tmp/claude-501/scratchpad/run.sh"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Edit",
                            "input": {"file_path": "/mnt/d/work/demo/src/TeamBadge.tsx"},
                        },
                    ],
                },
            },
        ]
        session_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        sync_claude_code(self.db, self.claude_dir)
        transcript = self.db.get_session_transcript("claude_code:sess-compact")
        assert transcript is not None
        self.assertEqual(
            transcript.session.title,
            "Check why the badge icon is missing on team cards",
        )
        self.assertEqual(
            transcript.files_touched,
            [{"path": "/mnt/d/work/demo/src/TeamBadge.tsx", "action": "edit"}],
        )

        # Rebuild flag re-indexes even when files are unchanged
        rebuild_stats = sync_claude_code(self.db, self.claude_dir, rebuild=True)
        self.assertEqual(rebuild_stats.updated, 2)
        self.assertEqual(rebuild_stats.skipped, 0)


if __name__ == "__main__":
    unittest.main()

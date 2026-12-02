"""Unit tests for SQLite schema, FTS5 search, file lookup and transcript slicing."""

from __future__ import annotations

import time
import unittest

from memory_mcp.db import SCHEMA_VERSION, MemoryDB, build_fts_query
from memory_mcp.models import FileRecord, MessageRecord, SessionRecord


class FtsQuerySanitizerTests(unittest.TestCase):
    def test_sanitizes_code_and_operators(self) -> None:
        self.assertEqual(build_fts_query("php-fpm auth.php"), '"php-fpm" "auth.php"')
        self.assertEqual(build_fts_query('"session timeout" OR NOT'), '"session timeout" "OR" "NOT"')
        self.assertEqual(build_fts_query("foo:bar*"), '"foo:bar*"')
        self.assertIsNone(build_fts_query("   "))
        self.assertIsNone(build_fts_query("--- ... :::"))


class MemoryDBTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = MemoryDB(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def test_schema_version_and_empty_status(self) -> None:
        status = self.db.get_index_status()
        self.assertEqual(status["schema_version"], SCHEMA_VERSION)
        self.assertEqual(status["sources"], [])
        self.db.check_fts_integrity()

    def test_upsert_search_redaction_and_fts_integrity(self) -> None:
        now = int(time.time())
        secret = "sk-" + "ant-" + "api03_secretvalue1234567890"
        session = SessionRecord(
            session_key="claude_code:s1",
            source="claude_code",
            external_id="s1",
            title="PHP session timeout patch",
            cwd="/mnt/d/work/php app",
            git_branch="main",
            resume_cmd="cd '/mnt/d/work/php app' && claude --resume s1",
            created_at=now - 100,
            updated_at=now,
        )
        messages = [
            MessageRecord(role="user", content=f"Fix php-fpm timeout using key {secret}"),
            MessageRecord(role="assistant", content="Increased gc_maxlifetime in src/auth.php."),
        ]
        files = [
            FileRecord(path="/mnt/d/work/php app/src/auth.php", action="edit"),
            FileRecord(path="/mnt/d/work/php app/tests/AuthTest.php", action="write"),
        ]
        written = self.db.upsert_session(session, messages, files, replace_messages=True)
        self.assertEqual(written, 2)
        self.db.check_fts_integrity()

        # Code/hyphenated query works without FTS syntax error
        hits = self.db.search_sessions("php-fpm gc_maxlifetime")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].session_key, "claude_code:s1")
        self.assertIn("/mnt/d/work/php app/src/auth.php", hits[0].files_touched)

        # Secret was redacted before indexing
        self.assertEqual(self.db.search_sessions(secret), [])
        transcript = self.db.get_session_transcript("claude_code:s1")
        assert transcript is not None
        self.assertNotIn(secret, transcript.turns[0].content)
        self.assertIn("[REDACTED]", transcript.turns[0].content)

        # Title-only search finds session even when term is absent from message text
        title_hits = self.db.search_sessions("patch")
        self.assertEqual(len(title_hits), 1)
        self.assertEqual(title_hits[0].session_key, "claude_code:s1")

        # File filter and cwd filter narrow results
        self.assertEqual(
            len(self.db.search_sessions("gc_maxlifetime", file_filter=".php", cwd_filter="php app")),
            1,
        )
        self.assertEqual(
            len(self.db.search_sessions("gc_maxlifetime", file_filter=".py")),
            0,
        )

    def test_idempotent_upsert_preserves_existing_url_and_supports_replace(self) -> None:
        now = int(time.time())
        s_web = SessionRecord(
            session_key="gemini_web:g1",
            source="gemini_web",
            external_id="g1",
            title="Original live title",
            url="https://gemini.google.com/app/g1",
            created_at=now - 50,
            updated_at=now - 10,
        )
        self.db.upsert_session(
            s_web,
            [MessageRecord(role="user", content="initial turn")],
            replace_messages=True,
        )

        # Re-importing Takeout without URL must preserve captured URL and replace messages cleanly
        s_takeout = SessionRecord(
            session_key="gemini_web:g1",
            source="gemini_web",
            external_id="g1",
            title=None,
            url=None,
            created_at=now - 60,
            updated_at=now,
        )
        self.db.upsert_session(
            s_takeout,
            [
                MessageRecord(role="user", content="initial turn"),
                MessageRecord(role="assistant", content="reimported answer"),
            ],
            replace_messages=True,
        )
        self.db.check_fts_integrity()

        transcript = self.db.get_session_transcript("gemini_web:g1")
        assert transcript is not None
        self.assertEqual(transcript.session.url, "https://gemini.google.com/app/g1")
        self.assertEqual(transcript.session.title, "Original live title")
        self.assertEqual(transcript.total_turns, 2)
        self.assertEqual(transcript.turns[1].content, "reimported answer")

        # Delete keeps FTS5 indexes consistent
        self.db.delete_session("gemini_web:g1")
        self.db.check_fts_integrity()
        self.assertIsNone(self.db.get_session_transcript("gemini_web:g1"))
        self.assertEqual(self.db.search_sessions("reimported"), [])

    def test_find_by_file_or_folder_and_transcript_slicing(self) -> None:
        now = int(time.time())
        turns = [
            MessageRecord(role="user" if i % 2 == 0 else "assistant", content=f"Turn {i} content")
            for i in range(12)
        ]
        turns[7] = MessageRecord(role="assistant", content="Applied needle_keyword fix here")
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:long",
                source="claude_code",
                external_id="long",
                title="Long debugging session",
                cwd="/repo",
                created_at=now - 200,
                updated_at=now,
            ),
            turns,
            [
                FileRecord(path="/repo/src/billing/invoice.php", action="edit"),
                FileRecord(path="/repo/README.md", action="read"),
            ],
            replace_messages=True,
        )

        # Extension, basename and folder queries
        ext_matches = self.db.find_by_file_or_folder(".php")
        self.assertEqual(len(ext_matches), 1)
        self.assertEqual(ext_matches[0].matched_files[0]["action"], "edit")

        folder_matches = self.db.find_by_file_or_folder("src/billing")
        self.assertEqual(len(folder_matches), 1)

        # Action filter excludes read when filtering for edit
        self.assertEqual(len(self.db.find_by_file_or_folder("README.md", action="edit")), 0)
        self.assertEqual(len(self.db.find_by_file_or_folder("README.md", action="read")), 1)

        # Tail slicing
        tail = self.db.get_session_transcript("claude_code:long", max_turns=3, tail=True)
        assert tail is not None
        self.assertEqual([t.turn_index for t in tail.turns], [9, 10, 11])

        # Offset slicing
        mid = self.db.get_session_transcript("claude_code:long", max_turns=3, offset=4)
        assert mid is not None
        self.assertEqual([t.turn_index for t in mid.turns], [4, 5, 6])

        # Around-query slicing centers on turn 7
        around = self.db.get_session_transcript(
            "claude_code:long", max_turns=4, around_query="needle_keyword"
        )
        assert around is not None
        indices = [t.turn_index for t in around.turns]
        self.assertIn(7, indices)
        self.assertEqual(len(indices), 4)

    def test_cross_turn_and_same_turn_ranking(self) -> None:
        now = int(time.time())
        # Session 1: terms split across turns
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:split",
                source="claude_code",
                external_id="split",
                title="Split session",
                created_at=now - 10,
                updated_at=now,
            ),
            [
                MessageRecord(role="user", content="Investigating nginx upstream error"),
                MessageRecord(role="assistant", content="Fixed keepalive timeout config"),
            ],
            replace_messages=True,
        )
        # Session 2: both terms in the same turn (must rank ahead of split)
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:same",
                source="claude_code",
                external_id="same",
                title="Same turn session",
                created_at=now - 20,
                updated_at=now - 5,
            ),
            [
                MessageRecord(role="assistant", content="Adjusted nginx keepalive settings"),
            ],
            replace_messages=True,
        )
        # Session 3: only one of the two terms (must not match)
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:partial",
                source="claude_code",
                external_id="partial",
                title="Partial session",
                created_at=now,
                updated_at=now,
            ),
            [
                MessageRecord(role="user", content="Only mentions nginx here"),
            ],
            replace_messages=True,
        )

        hits = self.db.search_sessions("nginx keepalive")
        self.assertEqual([h.session_key for h in hits], ["claude_code:same", "claude_code:split"])

    def test_date_range_and_month_browsing_without_query(self) -> None:
        # 2025-05-15, 2025-06-12, 2025-07-05 UTC
        may_ts = 1747267200
        june_ts = 1749686400
        july_ts = 1751673600

        for key, ts, title, url in (
            ("chatgpt_web:may", may_ts, "May chat", "https://chatgpt.com/c/may"),
            ("chatgpt_web:jun", june_ts, "June chat", "https://chatgpt.com/c/jun"),
            ("claude_web:jul", july_ts, "July chat", "https://claude.ai/chat/jul"),
        ):
            src, ext_id = key.split(":", 1)
            self.db.upsert_session(
                SessionRecord(
                    session_key=key,
                    source=src,
                    external_id=ext_id,
                    title=title,
                    url=url,
                    created_at=ts,
                    updated_at=ts,
                ),
                [MessageRecord(role="user", content=f"Content for {title}")],
                replace_messages=True,
            )

        june_only = self.db.search_sessions(month="2025-06")
        self.assertEqual([h.session_key for h in june_only], ["chatgpt_web:jun"])
        self.assertEqual(june_only[0].url, "https://chatgpt.com/c/jun")
        self.assertIn("Content for June chat", june_only[0].snippet)

        range_hits = self.db.search_sessions(since="2025-06-01", until="2025-07-31")
        self.assertEqual(
            [h.session_key for h in range_hits],
            ["claude_web:jul", "chatgpt_web:jun"],
        )

        with self.assertRaises(ValueError):
            self.db.search_sessions(month="2025-13")

        with self.assertRaises(ValueError):
            self.db.search_sessions(since="2025-07-01", until="2025-06-01")


if __name__ == "__main__":
    unittest.main()


class WriteTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = MemoryDB(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def test_failure_rolls_back_nested_writes(self) -> None:
        session = SessionRecord(session_key="codex:t", source="codex", external_id="t")
        with self.assertRaises(RuntimeError):
            with self.db.write_transaction():
                self.db.upsert_session(session, [MessageRecord(role="user", content="hello")])
                self.db.set_meta("k", "v")
                raise RuntimeError("boom")
        self.assertIsNone(self.db.get_session_transcript("codex:t"))
        self.assertIsNone(self.db.get_meta("k"))
        self.assertFalse(self.db.conn.in_transaction)

        with self.db.write_transaction():
            self.db.upsert_session(session, [MessageRecord(role="user", content="hello")])
        self.assertIsNotNone(self.db.get_session_transcript("codex:t"))
        self.db.check_fts_integrity()
        self.assertFalse(self.db.conn.in_transaction)

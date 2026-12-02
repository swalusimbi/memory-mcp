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

    def test_spanning_session_matches_middle_month_only_when_messages_exist(self) -> None:
        oct_ts = 1760486400   # 2025-10-15 UTC
        nov_ts = 1763164800   # 2025-11-15 UTC
        dec_ts = 1765756800   # 2025-12-15 UTC

        # Active in Oct, Nov and Dec
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:active_nov",
                source="claude_code",
                external_id="active_nov",
                title="Active across three months",
                created_at=oct_ts,
                updated_at=dec_ts,
            ),
            [
                MessageRecord(role="user", content="Oct start", created_at=oct_ts),
                MessageRecord(role="user", content="Nov progress", created_at=nov_ts),
                MessageRecord(role="user", content="Dec wrapup", created_at=dec_ts),
            ],
            replace_messages=True,
        )
        # Started in Oct, idle all of Nov, resumed in Dec
        self.db.upsert_session(
            SessionRecord(
                session_key="claude_code:idle_nov",
                source="claude_code",
                external_id="idle_nov",
                title="Idle during November",
                created_at=oct_ts,
                updated_at=dec_ts,
            ),
            [
                MessageRecord(role="user", content="Oct start", created_at=oct_ts),
                MessageRecord(role="user", content="Dec resume", created_at=dec_ts),
            ],
            replace_messages=True,
        )

        nov_hits = self.db.search_sessions(month="2025-11")
        self.assertEqual([h.session_key for h in nov_hits], ["claude_code:active_nov"])

    def test_restricts_database_permissions_on_posix(self) -> None:
        import os
        import stat
        import tempfile
        from pathlib import Path

        if os.name == "nt":
            self.skipTest("POSIX permissions check only applies on non-Windows")
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "sub" / "memory.sqlite"
            with MemoryDB(db_path):
                pass
            dir_mode = stat.S_IMODE(db_path.parent.stat().st_mode)
            file_mode = stat.S_IMODE(db_path.stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)


if __name__ == "__main__":
    unittest.main()


class TranscriptAgentFeaturesTests(unittest.TestCase):
    """Role outlines, character budgets and around_query matching for agent callers."""

    def setUp(self) -> None:
        self.db = MemoryDB(":memory:")
        self.key = "claude_code:debug"
        turns: list[MessageRecord] = []
        for i in range(20):
            if i % 2 == 0:
                turns.append(MessageRecord(role="user", content=f"Question {i} about the deploy"))
            else:
                turns.append(MessageRecord(role="assistant", content=f"Answer {i} " + "x" * 3000))
        turns[6] = MessageRecord(role="user", content="How do I open the cloud firewall for port 443?")
        turns[7] = MessageRecord(
            role="assistant",
            content="Long preamble " + "y" * 4000 + " see https://docs.example.com/firewall for the rule syntax",
        )
        self.db.upsert_session(
            SessionRecord(session_key=self.key, source="claude_code", external_id="debug"),
            turns,
            replace_messages=True,
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_user_outline_then_offset_fetch(self) -> None:
        outline = self.db.get_session_transcript(self.key, roles=["user"], max_turns=200)
        assert outline is not None
        self.assertEqual([t.turn_index for t in outline.turns], list(range(0, 20, 2)))
        self.assertTrue(all(t.role == "user" for t in outline.turns))
        self.assertEqual(outline.total_turns, 20)
        self.assertIsNone(outline.next_offset)

        answer = self.db.get_session_transcript(self.key, offset=6, max_turns=2)
        assert answer is not None
        self.assertEqual([t.turn_index for t in answer.turns], [6, 7])
        self.assertEqual(answer.next_offset, 8)

        # offset is a turn_index, so it lands on the next turn of the requested role
        user_page = self.db.get_session_transcript(self.key, roles=["user"], offset=7, max_turns=2)
        assert user_page is not None
        self.assertEqual([t.turn_index for t in user_page.turns], [8, 10])
        self.assertEqual(user_page.next_offset, 12)

    def test_max_chars_shortens_long_turns_and_keeps_short_ones(self) -> None:
        full = self.db.get_session_transcript(self.key, max_turns=20)
        assert full is not None
        self.assertGreater(sum(len(t.content) for t in full.turns), 30000)
        self.assertEqual(full.truncated, {})

        fitted = self.db.get_session_transcript(self.key, max_turns=20, max_chars=12000)
        assert fitted is not None
        self.assertEqual(len(fitted.turns), 20)
        self.assertLessEqual(sum(len(t.content) for t in fitted.turns), 12000)
        # Short user turns are untouched and every long assistant turn reports its full length
        for turn in fitted.turns:
            if turn.role == "user":
                self.assertNotIn(turn.turn_index, fitted.truncated)
            else:
                self.assertIn("chars omitted", turn.content)
        self.assertEqual(fitted.truncated[7], len(full.turns[7].content))
        as_dict = fitted.to_dict()
        self.assertEqual(as_dict["truncated_turns"], 10)
        self.assertTrue(as_dict["turns"][1]["truncated"])
        self.assertNotIn("truncated", as_dict["turns"][0])

    def test_tiny_budget_drops_turns_farthest_from_the_anchor(self) -> None:
        tail = self.db.get_session_transcript(self.key, max_turns=20, tail=True, max_chars=2000)
        assert tail is not None
        indices = [t.turn_index for t in tail.turns if t.turn_index is not None]
        self.assertEqual(indices[-1], 19)
        self.assertLess(len(indices), 20)
        self.assertEqual(indices, sorted(indices))

        head = self.db.get_session_transcript(self.key, max_turns=20, max_chars=2000)
        assert head is not None
        self.assertEqual(head.turns[0].turn_index, 0)

    def test_around_query_matches_terms_split_across_turns(self) -> None:
        # "cloud" is only in the question and "https" only in the answer
        hit = self.db.get_session_transcript(self.key, around_query="cloud https", max_turns=4)
        assert hit is not None
        self.assertTrue(hit.around_query_matched)
        self.assertIn(hit.matched_turn, (6, 7))
        indices = [t.turn_index for t in hit.turns]
        self.assertEqual(len(indices), 4)
        self.assertIn(6, indices)
        self.assertIn(7, indices)

    def test_around_query_prefers_turn_matching_more_terms(self) -> None:
        hit = self.db.get_session_transcript(
            self.key, around_query="firewall rule syntax", max_turns=1
        )
        assert hit is not None
        self.assertEqual(hit.matched_turn, 7)

    def test_shortened_matched_turn_keeps_the_matching_text(self) -> None:
        hit = self.db.get_session_transcript(
            self.key, around_query="docs.example.com", max_turns=1, max_chars=1000
        )
        assert hit is not None
        self.assertEqual(hit.matched_turn, 7)
        self.assertIn(7, hit.truncated)
        self.assertIn("https://docs.example.com/firewall", hit.turns[0].content)

    def test_around_query_without_match_reports_it_and_falls_back(self) -> None:
        miss = self.db.get_session_transcript(
            self.key, around_query="kubernetes", max_turns=3, tail=True
        )
        assert miss is not None
        self.assertFalse(miss.around_query_matched)
        self.assertIsNone(miss.matched_turn)
        self.assertEqual([t.turn_index for t in miss.turns], [17, 18, 19])

        plain = self.db.get_session_transcript(self.key, max_turns=1)
        assert plain is not None
        self.assertIsNone(plain.around_query_matched)

    def test_max_files_caps_returned_files_and_reports_total(self) -> None:
        files = [FileRecord(path=f"/repo/src/file_{i:02d}.py", action="edit") for i in range(30)]
        self.db.upsert_session(
            SessionRecord(
                session_key=self.key,
                source="antigravity",
                external_id="long",
                cwd="/repo",
            ),
            [],
            files,
            replace_messages=False,
        )
        capped = self.db.get_session_transcript(self.key, max_turns=1, max_files=5)
        assert capped is not None
        self.assertEqual(len(capped.files_touched), 5)
        self.assertEqual(capped.total_files_touched, 30)
        payload = capped.to_dict()
        self.assertEqual(payload["total_files_touched"], 30)
        self.assertEqual(len(payload["files_touched"]), 5)

    def test_windows_paths_inside_cwd_are_listed_first(self) -> None:
        # The outside file sorts first on action (edit before read) and path, so only
        # backslash-aware folder matching can put the inside file ahead of it.
        self.db.upsert_session(
            SessionRecord(
                session_key="codex:win",
                source="codex",
                external_id="win",
                cwd="C:\\work\\app\\",
            ),
            [MessageRecord(role="user", content="windows session")],
            [
                FileRecord(path="A:\\other\\outside.py", action="edit"),
                FileRecord(path="C:\\work\\app\\src\\main.py", action="read"),
            ],
            replace_messages=True,
        )
        expected = ["C:\\work\\app\\src\\main.py", "A:\\other\\outside.py"]

        hits = self.db.search_sessions(None, source="codex")
        self.assertEqual(hits[0].files_touched, expected)

        transcript = self.db.get_session_transcript("codex:win")
        assert transcript is not None
        self.assertEqual([f["path"] for f in transcript.files_touched], expected)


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

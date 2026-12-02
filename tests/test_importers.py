"""Unit tests for ChatGPT, Claude Web and Gemini Takeout export importers."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from memory_mcp.db import MemoryDB
from memory_mcp.importers import import_export
from memory_mcp.models import MessageRecord, SessionRecord


class ImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db = MemoryDB(self.tmp_path / "memory.sqlite")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_chatgpt_zip_active_branch_sharded_and_idempotent(self) -> None:
        conv1 = {
            "id": "679a-chatgpt-001",
            "title": "PostgreSQL index tuning",
            "create_time": 1749900000.0,  # 2025-06-14
            "update_time": 1749900300.0,
            "current_node": "n4",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["n1"], "message": None},
                "n1": {
                    "id": "n1",
                    "parent": "root",
                    "children": ["n2", "n2_abandoned"],
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1749900010.0,
                        "content": {"content_type": "text", "parts": ["Why is my GIN index slow?"]},
                    },
                },
                "n2_abandoned": {
                    "id": "n2_abandoned",
                    "parent": "n1",
                    "children": [],
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1749900020.0,
                        "content": {"content_type": "text", "parts": ["ABANDONED_BRANCH_TEXT"]},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": ["n3"],
                    "message": {
                        "author": {"role": "assistant"},
                        "recipient": "python",
                        "create_time": 1749900030.0,
                        "content": {"content_type": "code", "text": "INTERNAL_PYTHON_TOOL_CALL"},
                    },
                },
                "n3": {
                    "id": "n3",
                    "parent": "n2",
                    "children": ["n4"],
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1749900040.0,
                        "content": {"content_type": "thoughts", "parts": ["INTERNAL_THOUGHT_NOISE"]},
                    },
                },
                "n4": {
                    "id": "n4",
                    "parent": "n3",
                    "children": [],
                    "message": {
                        "author": {"role": "assistant"},
                        "recipient": "all",
                        "create_time": 1749900050.0,
                        "content": {
                            "content_type": "text",
                            "parts": ["Check fastupdate and gin_pending_list_limit in PostgreSQL."],
                        },
                    },
                },
            },
        }
        conv2 = {
            "conversation_id": "679a-chatgpt-002",
            "title": None,
            "create_time": 1752500000.0,  # 2025-07-14
            "update_time": 1752500060.0,
            "current_node": "m1",
            "mapping": {
                "m1": {
                    "id": "m1",
                    "parent": None,
                    "children": [],
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1752500010.0,
                        "content": {"content_type": "text", "parts": ["Draft Nginx TLS 1.3 cipher list"]},
                    },
                }
            },
        }

        zip_path = self.tmp_path / "chatgpt-export.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("conversations-000.json", json.dumps([conv1]))
            zf.writestr("conversations-001.json", json.dumps([conv2]))

        results = import_export(self.db, zip_path)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].source, "chatgpt_web")
        self.assertEqual(results[0].updated, 2)
        self.assertEqual(results[0].messages_added, 3)
        self.db.check_fts_integrity()

        tx = self.db.get_session_transcript("chatgpt_web:679a-chatgpt-001")
        assert tx is not None
        self.assertEqual(tx.session.url, "https://chatgpt.com/c/679a-chatgpt-001")
        self.assertEqual(tx.total_turns, 2)
        self.assertEqual(self.db.search_sessions("ABANDONED_BRANCH_TEXT"), [])
        self.assertEqual(self.db.search_sessions("INTERNAL_PYTHON_TOOL_CALL"), [])
        self.assertEqual(self.db.search_sessions("INTERNAL_THOUGHT_NOISE"), [])

        # Re-importing the exact same archive is idempotent (no duplicate turns)
        import_export(self.db, zip_path)
        tx_again = self.db.get_session_transcript("chatgpt_web:679a-chatgpt-001")
        assert tx_again is not None
        self.assertEqual(tx_again.total_turns, 2)
        self.db.check_fts_integrity()

        # Month browsing returns only the June 2025 chat with its ChatGPT URL
        june_hits = self.db.search_sessions(month="2025-06")
        self.assertEqual([h.session_key for h in june_hits], ["chatgpt_web:679a-chatgpt-001"])
        self.assertEqual(june_hits[0].url, "https://chatgpt.com/c/679a-chatgpt-001")

    def test_claude_web_json_and_attachments(self) -> None:
        payload = [
            {
                "uuid": "c1a0-uuid-001",
                "name": "Hetzner firewall rules",
                "created_at": "2025-06-20T08:00:00Z",
                "updated_at": "2025-06-20T08:15:00Z",
                "chat_messages": [
                    {
                        "sender": "human",
                        "text": "Review my ufw config",
                        "created_at": "2025-06-20T08:00:05Z",
                        "attachments": [{"file_name": "ufw-rules.conf", "extracted_content": "HUGE_BLOB"}],
                    },
                    {
                        "sender": "assistant",
                        "created_at": "2025-06-20T08:00:20Z",
                        "content": [
                            {"type": "thinking", "thinking": "INTERNAL_CLAUDE_THINKING"},
                            {"type": "text", "text": "Lock port 5432 to the WireGuard subnet only."},
                        ],
                    },
                ],
            }
        ]
        json_path = self.tmp_path / "conversations.json"
        json_path.write_text(json.dumps(payload), encoding="utf-8")

        results = import_export(self.db, json_path)
        self.assertEqual(results[0].source, "claude_web")
        self.assertEqual(results[0].updated, 1)
        self.assertEqual(results[0].messages_added, 2)
        self.db.check_fts_integrity()

        tx = self.db.get_session_transcript("claude_web:c1a0-uuid-001")
        assert tx is not None
        self.assertEqual(tx.session.url, "https://claude.ai/chat/c1a0-uuid-001")
        self.assertEqual(tx.files_touched, [{"path": "ufw-rules.conf", "action": "reference"}])
        self.assertEqual(self.db.search_sessions("INTERNAL_CLAUDE_THINKING"), [])
        self.assertEqual(len(self.db.search_sessions("WireGuard", month="2025-06")), 1)

    def test_gemini_takeout_json_and_html_and_url_preservation(self) -> None:
        takeout_json = [
            {
                "header": "Gemini Apps",
                "title": "Prompted Explain SQLite WAL checkpointing",
                "time": "2025-06-10T14:30:00Z",
                "safeHtmlItem": [
                    {"html": "<p>SQLite WAL appends pages to <code>-wal</code>.</p><p>PASSIVE checkpoints avoid blocking readers.</p>"}
                ],
            },
            {
                "header": "Gemini Apps",
                "title": "Prompted Compare Caddy and Nginx",
                "titleUrl": "https://gemini.google.com/app/abc123thread",
                "time": "2025-06-11T10:00:00Z",
                "safeHtmlItem": [{"html": "<p>Caddy automates ACME TLS certificates.</p>"}],
            },
            {
                "header": "Gemini Apps",
                "title": "Gave feedback on response",
                "time": "2025-06-11T10:01:00Z",
            },
        ]
        zip_path = self.tmp_path / "takeout-gemini.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "Takeout/My Activity/Gemini Apps/MyActivity.json",
                json.dumps(takeout_json),
            )

        # Pre-seed live-captured URL for the first entry? No, verify idempotent deterministic ID
        res1 = import_export(self.db, zip_path)
        self.assertEqual(res1[0].source, "gemini_web")
        self.assertEqual(res1[0].updated, 2)
        self.assertEqual(res1[0].skipped, 1)

        hits = self.db.search_sessions("PASSIVE checkpoints")
        self.assertEqual(len(hits), 1)
        self.assertIsNone(hits[0].url)
        first_key = hits[0].session_key

        # Simulate Phase 4 later capturing a live URL for that same session_key,
        # then re-importing Takeout must preserve the captured URL without duplicating turns
        self.db.upsert_session(
            SessionRecord(
                session_key=first_key,
                source="gemini_web",
                external_id=hits[0].external_id,
                url="https://gemini.google.com/app/live-captured-id",
            ),
            [],
            replace_messages=False,
        )
        import_export(self.db, zip_path)
        tx = self.db.get_session_transcript(first_key)
        assert tx is not None
        self.assertEqual(tx.session.url, "https://gemini.google.com/app/live-captured-id")
        self.assertEqual(tx.total_turns, 2)

        # Second entry kept its real thread URL from titleUrl
        tx2 = self.db.get_session_transcript("gemini_web:abc123thread")
        assert tx2 is not None
        self.assertEqual(tx2.session.url, "https://gemini.google.com/app/abc123thread")

        # Also test MyActivity.html importer
        html_doc = """
        <html><body>
        <div class="outer-cell">
          <div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">
            Prompted Write a systemd timer for backups<br>
            Jun 18, 2025, 09:15:00 AM UTC<br>
            <p>Create backup.service and backup.timer with OnCalendar=daily.</p>
          </div>
        </div>
        </body></html>
        """
        html_path = self.tmp_path / "MyActivity.html"
        html_path.write_text(html_doc, encoding="utf-8")

        res_html = import_export(self.db, html_path)
        self.assertEqual(res_html[0].source, "gemini_web")
        self.assertEqual(res_html[0].updated, 1)
        html_hits = self.db.search_sessions("OnCalendar", month="2025-06")
        self.assertEqual(len(html_hits), 1)
        self.db.check_fts_integrity()

    def test_unknown_file_raises_and_records_error(self) -> None:
        bad = self.tmp_path / "unknown.json"
        bad.write_text(json.dumps({"hello": "world"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            import_export(self.db, bad)
        status = self.db.get_index_status()
        self.assertEqual(len(status["errors"]), 1)

    def test_claude_manifest_error_hint_and_directory_of_zips(self) -> None:
        batch_dir = self.tmp_path / "claude_batches"
        batch_dir.mkdir()
        manifest = batch_dir / "manifest-123.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": "1.0",
                    "data_files": [
                        {
                            "category": "conversations",
                            "filename": "conversations-000.zip",
                            "export_url": "https://claude.ai/export/example",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "conversations-000.zip"):
            import_export(self.db, manifest)

        # Importing a directory containing multiple batch zips (plus an unrelated metadata zip)
        with zipfile.ZipFile(batch_dir / "light_metadata-000.zip", "w") as zf:
            zf.writestr("users.json", json.dumps([{"id": "u1"}]))
        with zipfile.ZipFile(batch_dir / "conversations-000.zip", "w") as zf:
            zf.writestr(
                "conversations.json",
                json.dumps(
                    [
                        {
                            "uuid": "batch-conv-1",
                            "name": "Batch zip chat",
                            "created_at": "2025-06-22T12:00:00Z",
                            "updated_at": "2025-06-22T12:05:00Z",
                            "chat_messages": [
                                {"sender": "human", "text": "Imported from directory batch zip"}
                            ],
                        }
                    ]
                ),
            )

        res = import_export(self.db, batch_dir)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].source, "claude_web")
        self.assertEqual(res[0].updated, 1)
        self.assertEqual(len(self.db.search_sessions("directory batch zip")), 1)


if __name__ == "__main__":
    unittest.main()

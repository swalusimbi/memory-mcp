"""End-to-end CLI tests for aisearch."""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from memory_mcp.cli import main

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "claude_code"


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.claude_dir = self.tmp_path / "claude"
        shutil.copytree(FIXTURE_ROOT, self.claude_dir)
        self.db_path = self.tmp_path / "memory.sqlite"
        self.env = {
            "MEMORY_MCP_DB": str(self.db_path),
            "CLAUDE_DIR": str(self.claude_dir),
            "CODEX_DIR": str(self.tmp_path / "codex"),
            "ANTIGRAVITY_DIR": str(self.tmp_path / "antigravity"),
            "MEMORY_MCP_SYNC_TTL": "60",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, self.env, clear=False):
            with redirect_stdout(out), redirect_stderr(err):
                code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_sync_search_files_show_and_status(self) -> None:
        code, out, err = self._run("sync", "--json")
        self.assertEqual(code, 0, err)
        sync_payload = json.loads(out)
        self.assertEqual(sync_payload[0]["source"], "claude_code")
        self.assertEqual(sync_payload[0]["updated"], 1)

        # Bare query automatically dispatches to search
        code, out, err = self._run("gc_maxlifetime", "--file", ".php", "--json")
        self.assertEqual(code, 0, err)
        hits = json.loads(out)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["session_key"], "claude_code:sess-php-001")

        # Human-readable search output includes resume command and cwd-relative file paths
        code, out, err = self._run("php-fpm")
        self.assertEqual(code, 0, err)
        self.assertIn("claude --resume sess-php-001", out)
        self.assertIn("src/auth.php", out)
        self.assertNotIn("/mnt/d/work/php app/src/auth.php", out)

        # Rebuild re-indexes unchanged files
        code, out, err = self._run("sync", "--rebuild", "--json")
        self.assertEqual(code, 0, err)
        rebuild_payload = json.loads(out)
        self.assertEqual(rebuild_payload[0]["updated"], 1)
        self.assertEqual(rebuild_payload[0]["skipped"], 0)

        # Files lookup
        code, out, err = self._run("files", "auth.php", "--action", "edit", "--json")
        self.assertEqual(code, 0, err)
        file_hits = json.loads(out)
        self.assertEqual(len(file_hits), 1)
        self.assertEqual(file_hits[0]["matched_files"][0]["action"], "edit")

        # Show transcript with --tail
        code, out, err = self._run("show", "claude_code:sess-php-001", "--tail", "--max-turns", "2", "--json")
        self.assertEqual(code, 0, err)
        transcript = json.loads(out)
        self.assertEqual(transcript["total_turns"], 4)
        self.assertEqual([t["turn_index"] for t in transcript["turns"]], [2, 3])

        # Missing session returns exit code 1
        code, _, err = self._run("show", "claude_code:does-not-exist")
        self.assertEqual(code, 1)
        self.assertIn("Session not found", err)

        # Status reports indexed counts
        code, out, err = self._run("status", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertEqual(status["sources"][0]["sessions"], 1)
        self.assertEqual(status["sources"][0]["messages"], 4)

    def test_global_flags_before_bare_query(self) -> None:
        code, out, err = self._run("--db", str(self.db_path), "cookie expiry", "--json")
        self.assertEqual(code, 0, err)
        hits = json.loads(out)
        self.assertEqual(len(hits), 1)

    def test_import_and_list_by_month(self) -> None:
        export_file = self.tmp_path / "conversations.json"
        export_file.write_text(
            json.dumps(
                [
                    {
                        "uuid": "claude-june-1",
                        "name": "June deployment checklist",
                        "created_at": "2025-06-15T10:00:00Z",
                        "updated_at": "2025-06-15T10:05:00Z",
                        "chat_messages": [
                            {"sender": "human", "text": "Prepare June deployment checklist"}
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )

        code, out, err = self._run("import", str(export_file), "--json")
        self.assertEqual(code, 0, err)
        imported = json.loads(out)
        self.assertEqual(imported[0]["source"], "claude_web")
        self.assertEqual(imported[0]["updated"], 1)

        code, out, err = self._run("list", "--month", "2025-06", "--no-sync", "--json")
        self.assertEqual(code, 0, err)
        listed = json.loads(out)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["url"], "https://claude.ai/chat/claude-june-1")

        # Invalid month returns exit code 1 cleanly
        code, _, err = self._run("list", "--month", "not-a-date", "--no-sync")
        self.assertEqual(code, 1)
        self.assertIn("Invalid date", err)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the incremental Antigravity transcript reader."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from memory_mcp.db import MemoryDB
from memory_mcp.readers.antigravity import sync_antigravity


class AntigravityReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.ag_dir = self.tmp_path / "antigravity"
        self.db = MemoryDB(self.tmp_path / "memory.sqlite")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _write_conv(
        self, conv_id: str, lines: list[dict], *, filename: str = "transcript_full.jsonl"
    ) -> Path:
        logs_dir = self.ag_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        path = logs_dir / filename
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        return path

    def test_prefers_full_transcript_extracts_files_and_infers_cwd(self) -> None:
        conv_id = "conv-uuid-001"
        # Compact file has truncated content; full file should win
        self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-20T10:00:00Z",
                    "content": "TRUNCATED_COMPACT_ONLY",
                }
            ],
            filename="transcript.jsonl",
        )
        self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-20T10:00:00Z",
                    "content": (
                        "<USER_REQUEST>\nDebug the webhook signature verification in payments.py\n"
                        "</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-20\n"
                        "</ADDITIONAL_METADATA>"
                    ),
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-20T10:00:05Z",
                    "tool_calls": [
                        {
                            "name": "read_file",
                            "args": {"Path": "/mnt/d/work/shop/src/payments.py"},
                        },
                        {
                            "name": "read_file",
                            "args": {"Path": "/var/lib/dpkg/info/google-chrome-stable.list"},
                        },
                        {
                            "name": "read_file",
                            "args": {"Path": "/home/user/Desktop/notes.txt"},
                        },
                        {
                            "name": "write_file",
                            "args": {
                                "Path": f"{self.ag_dir}/brain/{conv_id}/plan.md"
                            },
                        },
                        {
                            "name": "write_file",
                            "args": {"Path": "/tmp/scratch.txt"},
                        },
                    ],
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-11-20T10:00:06Z",
                    "content": "RAW_TOOL_RESULT_NOISE_999",
                },
                {
                    "step_index": 3,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-11-20T10:00:07Z",
                    "content": "SYSTEM_NOISE_888",
                },
                {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-20T10:00:15Z",
                    "content": "Fixed HMAC digest comparison using hmac.compare_digest.",
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {"Path": "/mnt/d/work/shop/src/payments.py"},
                        },
                        {
                            "name": "write_file",
                            "args": {"Path": "/mnt/d/work/shop/tests/test_payments.py"},
                        },
                    ],
                },
            ],
            filename="transcript_full.jsonl",
        )

        stats = sync_antigravity(self.db, self.ag_dir)
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.messages_added, 2)
        self.assertEqual(stats.errors, [])
        self.db.check_fts_integrity()

        # Compact file was not used; generic/system noise excluded
        self.assertEqual(self.db.search_sessions("TRUNCATED_COMPACT_ONLY"), [])
        self.assertEqual(self.db.search_sessions("RAW_TOOL_RESULT_NOISE_999"), [])
        self.assertEqual(self.db.search_sessions("SYSTEM_NOISE_888"), [])

        transcript = self.db.get_session_transcript(f"antigravity:{conv_id}")
        assert transcript is not None
        self.assertEqual(transcript.session.url, f"conversation://{conv_id}")
        self.assertIsNone(transcript.session.resume_cmd)
        self.assertEqual(transcript.session.cwd, "/mnt/d/work/shop")
        self.assertEqual(
            transcript.session.title,
            "Debug the webhook signature verification in payments.py",
        )
        file_pairs = {(f["path"], f["action"]) for f in transcript.files_touched}
        self.assertIn(("/mnt/d/work/shop/src/payments.py", "read"), file_pairs)
        self.assertIn(("/mnt/d/work/shop/src/payments.py", "edit"), file_pairs)
        self.assertIn(("/mnt/d/work/shop/tests/test_payments.py", "write"), file_pairs)

        # Second sync skips unchanged transcript
        stats2 = sync_antigravity(self.db, self.ag_dir)
        self.assertEqual(stats2.updated, 0)
        self.assertEqual(stats2.skipped, 1)

    def test_falls_back_to_compact_and_handles_incremental_append(self) -> None:
        conv_id = "conv-uuid-002"
        path = self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-21T08:00:00Z",
                    "content": "Set up nginx gzip rules",
                }
            ],
            filename="transcript.jsonl",
        )
        stats = sync_antigravity(self.db, self.ag_dir)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.messages_added, 1)

        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-11-21T08:00:10Z",
                        "content": "Enabled brotli and gzip_comp_level 6.",
                    }
                )
                + "\n"
            )

        stats2 = sync_antigravity(self.db, self.ag_dir)
        self.assertEqual(stats2.updated, 1)
        self.assertEqual(stats2.messages_added, 1)
        self.db.check_fts_integrity()
        self.assertEqual(len(self.db.search_sessions("brotli")), 1)


    def _project_session(self, conv_id: str) -> Path:
        return self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-22T08:00:00Z",
                    "content": "Build the importer",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-22T08:00:10Z",
                    "content": "Wrote the importer and its tests.",
                    "tool_calls": [
                        {"name": "write_file", "args": {"Path": "/mnt/d/work/shop/src/importer.py"}},
                        {"name": "write_file", "args": {"Path": "/mnt/d/work/shop/tests/test_importer.py"}},
                        {"name": "edit_file", "args": {"Path": "/mnt/d/work/shop/README.md"}},
                    ],
                },
            ],
        )

    def _append_step(self, path: Path, step_index: int, tool_paths: list[str]) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": step_index,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-02T09:00:00Z",
                        "content": "Checked a reference file.",
                        "tool_calls": [
                            {"name": "view_file", "args": {"AbsolutePath": p}} for p in tool_paths
                        ],
                    }
                )
                + "\n"
            )

    def test_appended_chunk_does_not_replace_inferred_cwd(self) -> None:
        conv_id = "conv-uuid-003"
        path = self._project_session(conv_id)
        sync_antigravity(self.db, self.ag_dir)

        # The latest turns only read an unrelated notes file
        self._append_step(path, 2, ["/home/user/notes/cheatsheet.md", "/home/user/notes/servers.md"])
        stats = sync_antigravity(self.db, self.ag_dir)
        self.assertEqual(stats.errors, [])

        transcript = self.db.get_session_transcript(f"antigravity:{conv_id}")
        assert transcript is not None
        self.assertEqual(transcript.session.cwd, "/mnt/d/work/shop")
        self.assertIn(
            ("/home/user/notes/cheatsheet.md", "read"),
            {(f["path"], f["action"]) for f in transcript.files_touched},
        )
        self.assertEqual(len(self.db.search_sessions(None, cwd_filter="work/shop")), 1)

    def test_skips_antigravity_mcp_and_builtin_files(self) -> None:
        conv_id = "conv-uuid-004"
        path = self._project_session(conv_id)
        self._append_step(
            path,
            2,
            [
                str(self.ag_dir / "mcp" / "github" / "create_pull_request.json"),
                "/home/user/.gemini/antigravity/mcp/memory-mcp/search_sessions.json",
                str(self.ag_dir / "builtin" / "skills" / "guide" / "SKILL.md"),
            ],
        )
        sync_antigravity(self.db, self.ag_dir)

        transcript = self.db.get_session_transcript(f"antigravity:{conv_id}")
        assert transcript is not None
        self.assertEqual(transcript.session.cwd, "/mnt/d/work/shop")
        paths = [f["path"] for f in transcript.files_touched]
        self.assertFalse(any("/mcp/" in p or "/builtin/" in p for p in paths), paths)

    def test_rebuild_clears_stale_cwd_when_only_internal_files_remain(self) -> None:
        conv_id = "conv-uuid-005"
        self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-22T08:00:00Z",
                    "content": "Inspect MCP config only",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-22T08:00:05Z",
                    "content": "Read tool schema.",
                    "tool_calls": [
                        {
                            "name": "read_file",
                            "args": {
                                "Path": "/home/user/.gemini/antigravity/mcp/github/create_pull_request.json"
                            },
                        }
                    ],
                },
            ],
        )
        # Seed a stale cwd left over from before mcp/ filtering
        from memory_mcp.models import SessionRecord

        self.db.upsert_session(
            SessionRecord(
                session_key=f"antigravity:{conv_id}",
                source="antigravity",
                external_id=conv_id,
                cwd="/home/user/.gemini/antigravity/mcp/github",
                url=f"conversation://{conv_id}",
            ),
            [],
            replace_messages=False,
        )

        sync_antigravity(self.db, self.ag_dir, rebuild=True)
        transcript = self.db.get_session_transcript(f"antigravity:{conv_id}")
        assert transcript is not None
        self.assertIsNone(transcript.session.cwd)
        self.assertEqual(transcript.files_touched, [])

    def test_infers_windows_cwd_and_skips_macos_private_tmp(self) -> None:
        conv_id = "conv-win-001"
        self._write_conv(
            conv_id,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-22T08:00:00Z",
                    "content": "Fix Windows checkout handler",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-22T08:00:10Z",
                    "content": "Updated checkout.py and tests.",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": r"C:\Users\alice\projects\shop\src\checkout.py"}},
                        {"name": "write_file", "args": {"Path": r"C:\Users\alice\projects\shop\tests\test_checkout.py"}},
                        {"name": "read_file", "args": {"Path": r"C:\Users\alice\Desktop\notes.txt"}},
                        {"name": "read_file", "args": {"Path": r"C:\Users\alice\AppData\Local\Temp\scratch.log"}},
                        {"name": "read_file", "args": {"Path": "/private/tmp/scratch.txt"}},
                    ],
                },
            ],
        )
        sync_antigravity(self.db, self.ag_dir)
        transcript = self.db.get_session_transcript(f"antigravity:{conv_id}")
        assert transcript is not None
        self.assertEqual(transcript.session.cwd, "C:/Users/alice/projects/shop")
        paths = [f["path"] for f in transcript.files_touched]
        self.assertFalse(any("Temp" in p or "/private/tmp/" in p for p in paths), paths)


if __name__ == "__main__":
    unittest.main()

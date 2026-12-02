"""Unit and subprocess tests for the zero-dependency stdio MCP server."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from memory_mcp.config import Config
from memory_mcp.db import MemoryDB
from memory_mcp.mcp_server import McpServer

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "claude_code"
SRC_DIR = Path(__file__).resolve().parent.parent / "src"


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.claude_dir = self.tmp_path / "claude"
        shutil.copytree(FIXTURE_ROOT, self.claude_dir)
        self.db_path = self.tmp_path / "memory.sqlite"
        self.config = Config(
            db_path=self.db_path,
            claude_dir=self.claude_dir,
            codex_dir=self.tmp_path / "codex",
            antigravity_dir=self.tmp_path / "antigravity",
            sync_ttl_seconds=60,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_stdio_protocol_and_all_four_tools(self) -> None:
        requests = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "search_sessions",
                        "arguments": {"query": "php-fpm gc_maxlifetime", "file_filter": ".php"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "get_session_transcript",
                        "arguments": {
                            "session_key": "claude_code:sess-php-001",
                            "tail": True,
                            "max_turns": 2,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "find_by_file_or_folder",
                        "arguments": {"path_fragment": "auth.php", "action": "edit"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "get_index_status", "arguments": {}},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "get_session_transcript",
                        "arguments": {"session_key": "claude_code:missing"},
                    },
                }
            ),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "nonexistent/method"}),
            "{not valid json",
        ]

        in_buf = io.StringIO("\n".join(requests) + "\n")
        out_buf = io.StringIO()

        with MemoryDB(self.db_path) as db:
            server = McpServer(db, self.config, auto_sync=True)
            server.serve_stdio(in_buf, out_buf)

        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        # 10 responses (notification produces no reply)
        self.assertEqual(len(responses), 10)

        # 1: initialize
        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "memory-mcp")

        # 2: ping
        self.assertEqual(responses[1]["id"], 2)
        self.assertEqual(responses[1]["result"], {})

        # 3: tools/list
        tools = responses[2]["result"]["tools"]
        self.assertEqual(
            [t["name"] for t in tools],
            [
                "search_sessions",
                "get_session_transcript",
                "find_by_file_or_folder",
                "get_index_status",
            ],
        )

        # 4: search_sessions
        search_payload = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertEqual(search_payload["count"], 1)
        self.assertEqual(search_payload["results"][0]["session_key"], "claude_code:sess-php-001")

        # 5: get_session_transcript (tail=True, max_turns=2)
        tx_payload = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertEqual(tx_payload["total_turns"], 4)
        self.assertEqual([t["turn_index"] for t in tx_payload["turns"]], [2, 3])

        # 6: find_by_file_or_folder
        files_payload = json.loads(responses[5]["result"]["content"][0]["text"])
        self.assertEqual(files_payload["count"], 1)
        self.assertEqual(files_payload["results"][0]["matched_files"][0]["action"], "edit")

        # 7: get_index_status
        status_payload = json.loads(responses[6]["result"]["content"][0]["text"])
        self.assertEqual(status_payload["sources"][0]["sessions"], 1)

        # 8: missing session returns isError=True
        self.assertTrue(responses[7]["result"]["isError"])

        # 9: unknown method returns -32601
        self.assertEqual(responses[8]["error"]["code"], -32601)

        # 10: malformed JSON returns -32700
        self.assertEqual(responses[9]["error"]["code"], -32700)

    def test_search_sessions_month_browse_without_query(self) -> None:
        requests = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "search_sessions",
                        "arguments": {"month": "2026-10"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "search_sessions",
                        "arguments": {"month": "2025-06"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "search_sessions",
                        "arguments": {"month": "bad-month"},
                    },
                }
            ),
        ]
        in_buf = io.StringIO("\n".join(requests) + "\n")
        out_buf = io.StringIO()
        with MemoryDB(self.db_path) as db:
            server = McpServer(db, self.config, auto_sync=True)
            server.serve_stdio(in_buf, out_buf)

        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        oct_res = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(oct_res["count"], 1)
        self.assertEqual(oct_res["results"][0]["session_key"], "claude_code:sess-php-001")

        june_res = json.loads(responses[1]["result"]["content"][0]["text"])
        self.assertEqual(june_res["count"], 0)

        self.assertTrue(responses[2]["result"]["isError"])

    def test_transcript_roles_budget_and_argument_validation(self) -> None:
        def call(server: McpServer, args: dict) -> dict:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_session_transcript", "arguments": args},
                }
            )
            assert response is not None
            return response["result"]

        with MemoryDB(self.db_path) as db:
            server = McpServer(db, self.config, auto_sync=True)
            key = "claude_code:sess-php-001"

            outline = json.loads(call(server, {"session_key": key, "roles": ["user"]})["content"][0]["text"])
            self.assertEqual({t["role"] for t in outline["turns"]}, {"user"})
            self.assertIn("next_offset", outline)
            self.assertIsNone(outline["around_query_matched"])

            missed = json.loads(
                call(server, {"session_key": key, "around_query": "kubernetes", "max_chars": 1000})[
                    "content"
                ][0]["text"]
            )
            self.assertFalse(missed["around_query_matched"])
            self.assertEqual(missed["truncated_turns"], 0)

            bad = call(server, {"session_key": key, "roles": ["system"]})
            self.assertTrue(bad["isError"])
            self.assertIn("unknown roles", bad["content"][0]["text"])

            tools = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools is not None
            schema = next(
                t for t in tools["result"]["tools"] if t["name"] == "get_session_transcript"
            )["inputSchema"]["properties"]
            self.assertEqual(schema["max_chars"]["default"], 20000)
            self.assertEqual(schema["roles"]["items"]["enum"], ["user", "assistant"])

    def test_subprocess_stdio_roundtrip(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["MEMORY_MCP_DB"] = str(self.db_path)
        env["CLAUDE_DIR"] = str(self.claude_dir)
        env["CODEX_DIR"] = str(self.tmp_path / "codex")
        env["ANTIGRAVITY_DIR"] = str(self.tmp_path / "antigravity")

        payload = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"},
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "search_sessions",
                            "arguments": {"query": "cookie expiry"},
                        },
                    }
                ),
            ]
        ) + "\n"

        proc = subprocess.run(
            [sys.executable, "-m", "memory_mcp.mcp_server"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        search_res = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(search_res["count"], 1)


if __name__ == "__main__":
    unittest.main()

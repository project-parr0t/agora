import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent


class TestMcpProtocolAndHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ)
        self.env["PLUGIN_DATA"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _run_hook(self, payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "enforce_agora.py")],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        return json.loads(proc.stdout.decode("utf-8"))

    def test_mcp_stdio_handshake_tools_and_ui_resource(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://agora/app.html"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "agora_open", "arguments": {}}},
        ]
        stdin_data = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "server" / "mcp_server.py"), "--data-dir", self.tmp.name],
            input=stdin_data,
            capture_output=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "agora")
        tools = lines[1]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        self.assertIn("agora_open", tool_names)
        self.assertIn("agora_hive_reset", tool_names)
        app_sync = next(t for t in tools if t["name"] == "agora_app_sync")
        self.assertEqual(app_sync["_meta"]["ui"]["visibility"], ["app"])
        contents = lines[2]["result"]["contents"]
        self.assertEqual(contents[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertTrue(lines[3]["result"]["structuredContent"]["hive"]["reset_epoch"] == 1)

    def test_hooks_block_tampering_app_tools_and_unapproved_reset(self):
        # 1. Anti-tampering on agora.sqlite3
        d1 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "edit_file", "args": {"Path": "/x/agora.sqlite3"}},
            }
        )
        self.assertEqual(d1["decision"], "deny")

        # 2. LLM blocked from calling app-only tool
        d2 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "agora_app_resolve_reset", "Arguments": {"scope": "session"}}},
            }
        )
        self.assertEqual(d2["decision"], "deny")

        # 3. Unapproved reset without user intent => deny
        d3 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "c1",
                "lastUserInput": "Summarize the board",
                "toolCall": {"name": "agora_hive_reset", "args": {}},
            }
        )
        self.assertEqual(d3["decision"], "deny")

        # 4. Reset with user intent but no active grant => force_ask
        d4 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "c1",
                "lastUserInput": "하이브 초기화해줘",
                "toolCall": {"name": "agora_hive_reset", "args": {}},
            }
        )
        self.assertEqual(d4["decision"], "force_ask")

        # 5. confirm_request_only ticket creation is allowed
        d5 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "c1",
                "toolCall": {"name": "agora_hive_reset", "args": {"confirm_request_only": True}},
            }
        )
        self.assertEqual(d5["decision"], "allow")


if __name__ == "__main__":
    unittest.main()

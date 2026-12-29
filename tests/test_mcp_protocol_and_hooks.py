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
        app_tools = [t for t in tools if t["name"].startswith("agora_app_")]
        self.assertGreaterEqual(len(app_tools), 6)
        for t in app_tools:
            self.assertEqual(t.get("_meta", {}).get("ui", {}).get("visibility"), ["app"], t["name"])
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

        # 6. Malformed toolCall or missing tool name MUST fail closed (deny).
        d6 = self._run_hook({"hookEventName": "PreToolUse", "toolCall": "not-a-dict"})
        self.assertEqual(d6["decision"], "deny")
        d7 = self._run_hook({"hookEventName": "PreToolUse", "toolCall": {"args": {}}})
        self.assertEqual(d7["decision"], "deny")

        # 7. Namespaced MCP wrapper calling app-only tool MUST be denied.
        d8 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "mcp__agora__agora_app_resolve_reset", "args": {"scope": "session"}},
            }
        )
        self.assertEqual(d8["decision"], "deny")

        # 8. Normal model-facing Agora tool is allowed.
        d9 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "agora_open", "args": {}},
            }
        )
        self.assertEqual(d9["decision"], "allow")

        # 9. R6-04: Non-string top-level name, non-dict args, and malformed call_mcp_tool MUST deny.
        for bad_tc in (
            {"name": 123, "args": {}},
            {"name": ["agora_open"], "args": {}},
            {"name": "agora_open", "args": "bad"},
            {"name": "call_mcp_tool"},
            {"name": "call_mcp_tool", "args": {}},
            {"name": "call_mcp_tool", "args": {"ToolName": "   "}},
            {"name": "call_mcp_tool", "args": {"ToolName": 42}},
            {"name": "call_mcp_tool", "args": {"ToolName": "agora_open", "Arguments": ["x"]}},
        ):
            out = self._run_hook({"hookEventName": "PreToolUse", "toolCall": bad_tc})
            self.assertEqual(out["decision"], "deny", f"Expected deny for malformed toolCall: {bad_tc}")

        # 10. Normal call_mcp_tool calling a model-facing tool is allowed.
        d10 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "agora_open", "Arguments": {}}},
            }
        )
        self.assertEqual(d10["decision"], "allow")

        # 11. CEO decision resolution requires explicit user confirmation (force_ask).
        d11 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "agora_expert_decision_resolve", "args": {"decision_id": "dec_1", "resolution": "approved"}},
            }
        )
        self.assertEqual(d11["decision"], "force_ask")
        d12 = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "mcp__agora__agora_expert_decision_resolve", "Arguments": {}}},
            }
        )
        self.assertEqual(d12["decision"], "force_ask")

    def test_hook_fast_path_skips_sqlite_creation(self):
        fresh_dir = Path(self.tmp.name) / "fresh_plugin_data"
        fresh_dir.mkdir()
        orig_pd = self.env["PLUGIN_DATA"]
        self.env["PLUGIN_DATA"] = str(fresh_dir)
        try:
            out = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "agora_post", "Arguments": {"body": "hi"}}},
                }
            )
            self.assertEqual(out["decision"], "allow")
            self.assertFalse((fresh_dir / "agora.sqlite3").exists(), "PreToolUse without conversationId must not create SQLite DB")

            pre_out = self._run_hook({"hookEventName": "PreInvocation", "conversationId": "c_fast", "invocationNum": 0})
            self.assertEqual(pre_out, {})
            self.assertFalse((fresh_dir / "agora.sqlite3").exists(), "PreInvocation must not create SQLite DB when absent")

            stop_out = self._run_hook({"hookEventName": "Stop", "conversationId": "c_fast"})
            self.assertEqual(stop_out["decision"], "stop")
            self.assertFalse((fresh_dir / "agora.sqlite3").exists(), "Stop hook must not create SQLite DB when absent")
        finally:
            self.env["PLUGIN_DATA"] = orig_pd


if __name__ == "__main__":
    unittest.main()

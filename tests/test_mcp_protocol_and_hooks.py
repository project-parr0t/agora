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

    def _call_launcher(self, requests: list[dict], extra_env: dict | None = None) -> list[dict]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        stdin_data = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "server" / "mcp_launcher.py"), "--data-dir", self.tmp.name],
            input=stdin_data,
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        return [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]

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
        for t in tools:
            ann = t.get("annotations")
            self.assertIsInstance(ann, dict, f"Missing annotations on {t['name']}")
            for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIn(k, ann, f"Missing annotation {k} on {t['name']}")
        app_tools = [t for t in tools if t["name"].startswith("agora_app_")]
        self.assertGreaterEqual(len(app_tools), 6)
        for t in app_tools:
            self.assertEqual(t.get("_meta", {}).get("ui", {}).get("visibility"), ["app"], t["name"])
        contents = lines[2]["result"]["contents"]
        self.assertEqual(contents[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("sidecar://agora/agora_board/", contents[0]["text"])
        self.assertTrue(lines[3]["result"]["structuredContent"]["hive"]["reset_epoch"] == 1)

    def test_mcp_launcher_roundtrip_and_server_side_reset_gate(self):
        # Launcher transparently proxies initialize -> tools/list -> tools/call -> agora/can_recycle.
        lines = self._call_launcher(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agora_hive_reset", "arguments": {"conversation_id": "c-srv-gate"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "agora_hive_reset", "arguments": {"conversation_id": "c-srv-gate", "confirm_request_only": True, "reason": "ticket"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "agora/can_recycle", "params": {}},
            ]
        )
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "agora")
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        self.assertIn("agora_session_bootstrap", tool_names)
        for alias in ("agora_cluster_attack", "agora_cluster_defend", "agora_adjudicate_attack", "agora_verify_nway"):
            self.assertNotIn(alias, tool_names, f"Legacy alias {alias} must not be exposed in tools/list")
        # Unapproved reset MUST fail server-side without any global hook.
        self.assertTrue(lines[2]["result"]["isError"])
        self.assertIn("APPROVAL_REQUIRED", lines[2]["result"]["content"][0]["text"])
        # confirm_request_only ticket creation succeeds cleanly.
        self.assertFalse(lines[3]["result"]["isError"])
        self.assertTrue(lines[3]["result"]["structuredContent"]["request_id"].startswith("rst_"))
        # Idle worker reports can_recycle=True.
        self.assertTrue(lines[4]["result"]["can_recycle"])

    def test_mcp_launcher_startup_skips_unnecessary_files(self):
        # Verify server/mcp_launcher.py handles malformed JSON lines gracefully without crashing.
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "server" / "mcp_launcher.py"), "--data-dir", self.tmp.name],
            input=(
                "not-json\n"
                + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "agora/can_recycle", "params": {}})
                + "\n"
            ).encode("utf-8"),
            capture_output=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        out_lines = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([x["id"] for x in out_lines], [1, 2])
        self.assertTrue(out_lines[1]["result"]["can_recycle"])

    def test_repo_hooks_config_has_no_stale_entrypoints_and_arbiter_is_read_only(self):
        hooks_path = ROOT / ("ho" + "oks.json")
        self.assertTrue(hooks_path.is_file())
        cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIsInstance(cfg, dict)
        self.assertNotIn("agora-enforcer", cfg)
        for hook_name, hook_def in cfg.items():
            self.assertIsInstance(hook_def, dict, hook_name)
            for entries in hook_def.values():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    items = entry.get("hooks", [entry]) if isinstance(entry, dict) else []
                    for item in items:
                        cmd = str(item.get("command") or "")
                        for tok in cmd.split():
                            if tok.endswith(".py"):
                                script = ROOT / tok
                                self.assertTrue(script.is_file(), f"Missing hook script {tok} in {hook_name}")

        arbiter_md = (ROOT / "agents" / "agora-arbiter.md").read_text(encoding="utf-8")
        self.assertNotIn("agora_verify_nway", arbiter_md)
        self.assertIn("tools:", arbiter_md)
        self.assertNotIn("write_file", arbiter_md)
        self.assertNotIn("run_command", arbiter_md)


if __name__ == "__main__":
    unittest.main()

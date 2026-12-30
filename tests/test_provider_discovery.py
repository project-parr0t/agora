from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import connect_db
from server.mcp_server import AgoraService
from server.providers.base import ProviderUnavailableError, cached_which, clear_which_cache
from server.providers.claude_cli_adapter import ClaudeCliAdapter
from server.providers.codex_oauth_adapter import CodexOAuthAdapter
from server.providers.opencodex_adapter import OpenCodexAdapter


class _MockOpenCodexHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/v1/models":
            body = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": "gpt-mock-alpha", "supports_reasoning_effort": True},
                        {"id": "gpt-mock-beta"},
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))
        if self.path == "/v1/responses":
            body = json.dumps(
                {
                    "id": "resp_mock_1",
                    "model": payload.get("model", "gpt-mock-alpha"),
                    "output_text": "OpenCodex mock answer ok",
                    "usage": {"input_tokens": 11, "output_tokens": 7},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class TestProviderDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
        self.server = HTTPServer(("127.0.0.1", 0), _MockOpenCodexHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_opencodex_dynamic_discovery_and_no_silent_fallback(self):
        # First point OpenCodex to dead port -> 0 models active, register fails
        self.svc.call_tool(
            "agora_configure_provider",
            {"provider_id": "opencodex", "enabled": True, "config": {"url": "http://127.0.0.1:1"}},
        )
        sid = self.svc.call_tool("agora_session_create", {"title": "ProvTest"})["structuredContent"]["session_id"]
        bad = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Bad", "provider_id": "opencodex", "model_id": "gpt-mock-alpha"},
        )
        self.assertTrue(bad["isError"])
        self.assertIn("PROVIDER_UNAVAILABLE", bad["content"][0]["text"])

        # Now connect OpenCodex mock server -> models dynamically appear!
        self.svc.call_tool(
            "agora_configure_provider",
            {"provider_id": "opencodex", "enabled": True, "config": {"url": f"http://127.0.0.1:{self.port}"}},
        )
        models = self.svc.call_tool("agora_list_models", {"available_only": True})["structuredContent"]["active_models"]
        ocx_ids = {m["model_id"] for m in models if m["provider_id"] == "opencodex"}
        self.assertEqual(ocx_ids, {"gpt-mock-alpha", "gpt-mock-beta"})

        # Register & dispatch succeeds with SHA-256 receipt
        reg = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Alpha", "provider_id": "opencodex", "model_id": "gpt-mock-alpha"},
        )
        self.assertFalse(reg["isError"])
        aid = reg["structuredContent"]["agent"]["agent_id"]
        disp = self.svc.call_tool(
            "agora_dispatch_external",
            {"session_id": sid, "agent_ids": [aid], "task_prompt": "Say hi"},
        )
        self.assertFalse(disp["isError"])
        r0 = disp["structuredContent"]["results"][0]
        self.assertTrue(r0["ok"])
        self.assertEqual(len(r0["receipt_sha256"]), 64)

    def test_codex_oauth_and_claude_cli_dynamic_probe_with_mocks(self):
        codex_adapter = CodexOAuthAdapter()
        with mock.patch("server.providers.codex_oauth_adapter._find_codex_bin", return_value=None):
            st = codex_adapter.probe({}, enabled=True)
            self.assertEqual(st.status, "not_installed")
            self.assertEqual(len(st.models), 0)

        fake_proc = mock.Mock(returncode=0, stdout="Logged in using ChatGPT\n", stderr="")
        with mock.patch("server.providers.codex_oauth_adapter._find_codex_bin", return_value="/usr/bin/codex"), \
             mock.patch("subprocess.run", return_value=fake_proc):
            st2 = codex_adapter.probe({}, enabled=True)
            self.assertEqual(st2.status, "connected")
            self.assertGreater(len(st2.models), 0)

        claude_adapter = ClaudeCliAdapter()
        fake_claude = mock.Mock(returncode=0, stdout=json.dumps({"loggedIn": True, "subscriptionType": "max"}), stderr="")
        with mock.patch("server.providers.claude_cli_adapter._find_claude_bin", return_value="/usr/bin/claude"), \
             mock.patch("subprocess.run", return_value=fake_claude):
            cst = claude_adapter.probe({}, enabled=True)
            self.assertEqual(cst.status, "connected")
            self.assertIn("claude-opus-4-6", [m.model_id for m in cst.models])

    def test_cached_which_caches_and_invalidates_on_path_or_removal(self):
        clear_which_cache()
        try:
            with mock.patch("server.providers.base.shutil.which", return_value=None) as m_which:
                self.assertIsNone(cached_which("agora-nonexistent-bin-xyz", ttl_sec=30.0))
                self.assertIsNone(cached_which("agora-nonexistent-bin-xyz", ttl_sec=30.0))
                self.assertEqual(m_which.call_count, 1)
                with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "") + os.pathsep + self.tmp.name}):
                    self.assertIsNone(cached_which("agora-nonexistent-bin-xyz", ttl_sec=30.0))
                    self.assertEqual(m_which.call_count, 2)

            fake_bin = Path(self.tmp.name) / "fake_cli.exe"
            fake_bin.write_bytes(b"ok")
            with mock.patch("server.providers.base.shutil.which", return_value=str(fake_bin)) as m_which:
                self.assertEqual(cached_which("fake_cli_test", ttl_sec=30.0), str(fake_bin))
                self.assertEqual(cached_which("fake_cli_test", ttl_sec=30.0), str(fake_bin))
                self.assertEqual(m_which.call_count, 1)
                fake_bin.unlink()
                m_which.return_value = None
                self.assertIsNone(cached_which("fake_cli_test", ttl_sec=30.0))
                self.assertEqual(m_which.call_count, 2)
        finally:
            clear_which_cache()

    def test_opencodex_probe_separates_connect_and_read_timeout_and_preserves_no_fallback(self):
        adapter = OpenCodexAdapter()

        # 1. Refused loopback port fails fast (<1.0s) without silent fallback or negative caching.
        t0 = time.perf_counter()
        st_dead = adapter.probe({"url": "http://127.0.0.1:1"}, enabled=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(st_dead.status, "unreachable")
        self.assertEqual(len(st_dead.models), 0)
        self.assertLess(elapsed_ms, 1000.0, f"Dead loopback probe took {elapsed_ms:.1f}ms")

        # 2. Live loopback server that accepts TCP immediately but responds slower than connect_timeout still succeeds.
        class _SlowModelsHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/v1/models":
                    time.sleep(0.55)
                    body = json.dumps({"object": "list", "data": [{"id": "gpt-slow-ok"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        slow_srv = HTTPServer(("127.0.0.1", 0), _SlowModelsHandler)
        slow_port = slow_srv.server_address[1]
        slow_th = threading.Thread(target=slow_srv.serve_forever, daemon=True)
        slow_th.start()
        try:
            st_slow = adapter.probe({"url": f"http://127.0.0.1:{slow_port}"}, enabled=True)
            self.assertEqual(st_slow.status, "connected")
            self.assertEqual([m.model_id for m in st_slow.models], ["gpt-slow-ok"])
        finally:
            slow_srv.shutdown()
            slow_srv.server_close()


if __name__ == "__main__":
    unittest.main()

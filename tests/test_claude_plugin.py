#!/usr/bin/env python3
"""Comprehensive tests for the Agora Claude Code plugin, Web Board server, and sync script."""
from __future__ import annotations

import ast
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote, urlparse

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import sync_claude_plugin  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402
from server.web_board import (  # noqa: E402
    WebBoardServer,
    ensure_web_board_running,
    get_web_board_status,
    stop_all_web_boards,
    stop_web_board_for_session,
    validate_loopback_host,
)

CLAUDE_DIR = ROOT / "claude-plugin"
CLI_SCRIPT = CLAUDE_DIR / "scripts" / "agora_cli.py"
SYNC_SCRIPT = ROOT / "scripts" / "sync_claude_plugin.py"
WEB_BOARD_SCRIPT = ROOT / "server" / "web_board.py"
REQUIRED_SKILLS = ("agora", "agora-expert", "agora-cluster", "agora-dogfight", "agora-providers")


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        req_headers = dict(headers or {})
        payload: bytes | None = None
        if isinstance(body, dict):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            payload = body
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _is_port_open(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_py(script: Path, *args: str, cwd: Path | None = None) -> tuple[int, dict, str]:
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    stdout = proc.stdout.strip()
    parsed = json.loads(stdout) if stdout else {}
    return proc.returncode, parsed, proc.stderr


def _bootstrap_fixture(
    svc: AgoraService,
    *,
    conversation_id: str,
    title: str = "Claude Plugin Test",
    preset: str = "expert_system",
) -> dict:
    res = svc.call_tool(
        "agora_session_bootstrap",
        {
            "title": title,
            "preset": preset,
            "conversation_id": conversation_id,
            "start_autonomous": False,
            "clusters": [
                {
                    "cluster_id": "eng",
                    "name": "Engineering",
                    "posture_mode": "collaborative",
                    "teams": [
                        {
                            "team_id": "core",
                            "name": "Core Team",
                            "members": [
                                {
                                    "agent_id": "worker-a",
                                    "display_name": "Worker A",
                                    "role": "worker",
                                    "provider_id": "agy-native",
                                    "model_id": "gemini-4-neon-high",
                                },
                                {
                                    "agent_id": "reviewer-a",
                                    "display_name": "Reviewer A",
                                    "role": "reviewer",
                                    "provider_id": "agy-native",
                                    "model_id": "gemini-helium-high",
                                },
                            ],
                        }
                    ],
                }
            ],
            "opening_post": "@all Kickoff test session.",
        },
    )
    assert not res.get("isError"), res
    return res["structuredContent"]


class TestClaudePluginManifestAndSkills(unittest.TestCase):
    def test_manifest_skills_and_zero_forbidden_artifacts(self):
        manifest_path = CLAUDE_DIR / ".claude-plugin" / "plugin.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("name"), "agora")
        self.assertTrue(manifest.get("version"))
        self.assertNotIn("suggestedPrompts", manifest)

        for skill in REQUIRED_SKILLS:
            skill_md = CLAUDE_DIR / "skills" / skill / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"Missing skill: {skill}")
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), f"Skill missing frontmatter: {skill}")
            self.assertIn(f"name: {skill}", text)
            self.assertIn("description:", text)
            self.assertIn("agora_cli.py", text)

        for dirpath, dirnames, filenames in os.walk(CLAUDE_DIR):
            self.assertNotIn("node_modules", dirnames)
            for fn in filenames:
                low = fn.lower()
                self.assertFalse(low.endswith((".ts", ".tsx")), f"Forbidden TS file: {fn}")
                self.assertFalse(low.startswith("vite.config."), f"Forbidden Vite file: {fn}")
                self.assertNotEqual(low, "package-lock.json")

    def test_backend_scripts_are_pure_python_stdlib(self):
        stdlib = set(sys.stdlib_module_names)
        allowed_local = {"server", "scripts"}
        targets = [
            WEB_BOARD_SCRIPT,
            SYNC_SCRIPT,
            CLAUDE_DIR / "scripts" / "agora_cli.py",
            CLAUDE_DIR / "scripts" / "web_board_cli.py",
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, stdlib | allowed_local, f"Non-stdlib import {top!r} in {path}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(top, stdlib | allowed_local, f"Non-stdlib import {top!r} in {path}")


class TestWebBoardServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(stop_all_web_boards)
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.svc = AgoraService(self.data_dir)
        self.s_host = _bootstrap_fixture(self.svc, conversation_id="conv-host", title="Host Session")
        self.s_other = _bootstrap_fixture(self.svc, conversation_id="conv-other", title="Other Session")
        self.sid_host = self.s_host.get("session_id") or self.s_host["session"]["session_id"]
        self.sid_other = self.s_other.get("session_id") or self.s_other["session"]["session_id"]

    def tearDown(self):
        pass

    def test_rejects_non_loopback_hosts(self):
        for bad in ("0.0.0.0", "::", "::1", "localhost", "192.168.1.5", "example.com"):
            with self.assertRaises(ValueError, msg=f"Expected rejection for host={bad!r}"):
                validate_loopback_host(bad)
            with self.assertRaises(ValueError):
                WebBoardServer(self.data_dir, host=bad)

    def test_static_assets_headers_health_and_traversal_blocked(self):
        with WebBoardServer(
            self.data_dir,
            conversation_id="conv-host",
            session_id=self.sid_host,
            service=self.svc,
            control_token="secret-tok-123",
        ) as board:
            port = board.port
            self.assertGreater(port, 0)
            self.assertEqual(board.host, "127.0.0.1")

            live_board_dir = ROOT / "sidecars" / "agora_board"
            status, headers, body = _http_request(port, "GET", "/")
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers["content-type"])
            self.assertEqual(headers["x-content-type-options"], "nosniff")
            self.assertEqual(headers["cache-control"], "no-store, max-age=0")
            self.assertEqual(body, (live_board_dir / "index.html").read_bytes(), "Exact byte parity required for index.html")
            self.assertIn(b"/app.js", body)

            st, hdrs, preload_data = _http_request(port, "GET", "/preload.js")
            self.assertEqual(st, 200)
            self.assertIn("application/javascript", hdrs["content-type"])
            self.assertIn(b"prefers-color-scheme", preload_data)

            for path, filename, expected_ct in (
                ("/styles.css", "styles.css", "text/css"),
                ("/hive.css", "hive.css", "text/css"),
                ("/hive.js", "hive.js", "text/javascript"),
                ("/mcp_bridge.js", "mcp_bridge.js", "text/javascript"),
                ("/app.js", "app.js", "text/javascript"),
            ):
                st, hdrs, data = _http_request(port, "GET", path)
                self.assertEqual(st, 200, path)
                self.assertIn(expected_ct, hdrs["content-type"], path)
                self.assertEqual(data, (live_board_dir / filename).read_bytes(), f"Exact byte parity required for {filename}")

            st, _, _ = _http_request(port, "GET", "/favicon.ico")
            self.assertEqual(st, 204)

            st, _, raw = _http_request(port, "GET", "/healthz")
            self.assertEqual(st, 200)
            health = json.loads(raw.decode("utf-8"))
            self.assertTrue(health["running"])
            self.assertEqual(health["host"], "127.0.0.1")
            self.assertEqual(health["port"], port)
            self.assertNotIn("control_token", health)
            self.assertNotIn("secret-tok-123", raw.decode("utf-8"))

            for bad_path in ("/../../server/hive_db.py", "/server/mcp_server.py", "/..%2fserver/auth_gate.py"):
                st, _, _ = _http_request(port, "GET", bad_path)
                self.assertEqual(st, 404, bad_path)

            st, _, raw = _http_request(port, "GET", "/api/agora", headers={"Host": "evil.example:80"})
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "HOST_DENIED")

            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={"tool": "agora_post", "args": {}},
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "ORIGIN_DENIED")

            st, _, _ = _http_request(port, "POST", "/__agora_control/stop", body={"token": "wrong"})
            self.assertEqual(st, 403)
            st, _, _ = _http_request(port, "POST", "/__agora_control/stop", body={})
            self.assertEqual(st, 403)

        self.assertFalse(_is_port_open(port))

    def test_api_snapshot_etag_action_and_isolation_enforcement(self):
        with WebBoardServer(
            self.data_dir,
            conversation_id="conv-host",
            session_id=self.sid_host,
            service=self.svc,
        ) as board:
            port = board.port

            # Live snapshot
            st, _, raw = _http_request(port, "GET", f"/api/agora?sessionId={quote(self.sid_host)}")
            self.assertEqual(st, 200)
            snap = json.loads(raw.decode("utf-8"))
            self.assertEqual(snap["conversation_id"], "conv-host")
            self.assertTrue(snap.get("etag"))
            self.assertTrue(snap.get("build_id"))
            etag1 = snap["etag"]

            # ETag cache hit
            st, _, raw = _http_request(
                port,
                "GET",
                f"/api/agora?sessionId={quote(self.sid_host)}&etag={quote(etag1)}",
            )
            self.assertEqual(st, 200)
            hit = json.loads(raw.decode("utf-8"))
            self.assertTrue(hit.get("unchanged"))
            self.assertEqual(hit["etag"], etag1)

            # Query conversation mismatch -> 403
            st, _, raw = _http_request(port, "GET", f"/api/agora?conversationId=conv-other&sessionId={quote(self.sid_host)}")
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "CONVERSATION_MISMATCH")

            # Allowed POST action invalidates cache and shows up in next snapshot
            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={
                    "tool": "agora_post",
                    "args": {
                        "session_id": self.sid_host,
                        "channel": "#public",
                        "author_agent_id": "worker-a",
                        "body": "Hello from loopback Web Board",
                    },
                    "conversation_id": "conv-host",
                },
            )
            self.assertEqual(st, 200)
            act = json.loads(raw.decode("utf-8"))
            self.assertTrue(act["ok"])

            st, _, raw = _http_request(
                port,
                "GET",
                f"/api/agora?sessionId={quote(self.sid_host)}&etag={quote(etag1)}",
            )
            self.assertEqual(st, 200)
            snap2 = json.loads(raw.decode("utf-8"))
            self.assertFalse(snap2.get("unchanged", False))
            self.assertIn("Hello from loopback Web Board", raw.decode("utf-8"))

            # Disallowed tool -> 403
            for bad_tool, bad_args in (
                ("agora_session_close", {"session_id": self.sid_host}),
                ("agora_expert_review_submit", {"session_id": self.sid_host}),
                ("agora_hive_reset", {"confirm_request_only": False}),
            ):
                st, _, raw = _http_request(
                    port,
                    "POST",
                    "/api/agora/action",
                    body={"tool": bad_tool, "args": bad_args, "conversation_id": "conv-host"},
                )
                self.assertEqual(st, 403, bad_tool)
                self.assertEqual(json.loads(raw.decode("utf-8"))["data"]["error"], "PERMISSION_DENIED")

            # Foreign session -> 403
            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={
                    "tool": "agora_post",
                    "args": {"session_id": self.sid_other, "channel": "#public", "body": "Sneak"},
                    "conversation_id": "conv-host",
                },
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["data"]["error"], "CONVERSATION_MISMATCH")

            # Top-level conversation mismatch -> 403
            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={
                    "tool": "agora_post",
                    "args": {"session_id": self.sid_host, "channel": "#public", "body": "Bad conv"},
                    "conversation_id": "conv-other",
                },
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "CONVERSATION_MISMATCH")

            # Nested args.conversation_id mismatch -> 403
            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={
                    "tool": "agora_post",
                    "args": {
                        "session_id": self.sid_host,
                        "channel": "#public",
                        "body": "Bad nested conv",
                        "conversation_id": "conv-other",
                    },
                    "conversation_id": "conv-host",
                },
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["data"]["error"], "CONVERSATION_MISMATCH")

            # Nested args.payload.conversation_id mismatch -> 403
            st, _, raw = _http_request(
                port,
                "POST",
                "/api/agora/action",
                body={
                    "tool": "agora_app_control_session",
                    "args": {
                        "action": "create",
                        "payload": {"title": "Hijack", "conversation_id": "conv-other"},
                    },
                    "conversation_id": "conv-host",
                },
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["data"]["error"], "CONVERSATION_MISMATCH")

            # Malformed body / missing tool -> 400
            st, _, _ = _http_request(port, "POST", "/api/agora/action", body={})
            self.assertEqual(st, 400)
            st, _, _ = _http_request(port, "POST", "/api/agora/action", body=b"{not-json")
            self.assertEqual(st, 400)

    def test_in_process_registry_lifecycle(self):
        info = ensure_web_board_running(
            self.data_dir,
            session_id=self.sid_host,
            conversation_id="conv-host",
            service=self.svc,
        )
        self.assertTrue(info["ok"])
        self.assertTrue(info["running"])
        port = info["port"]
        self.assertTrue(_is_port_open(port))

        st = get_web_board_status(self.data_dir)
        self.assertTrue(st["running"])
        self.assertEqual(st["mode"], "in_process")

        stopped = stop_web_board_for_session(self.sid_host, self.data_dir)
        self.assertTrue(stopped["stopped"])
        self.assertFalse(_is_port_open(port))


class TestClaudeCliAndSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "cli_data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "web-board", "stop")
        self.tmp.cleanup()

    def test_cli_bootstrap_web_board_expert_audit_status_and_close(self):
        # Providers probe
        rc, out, err = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "providers", "probe")
        self.assertEqual(rc, 0, err or out)
        self.assertTrue(out["ok"])

        # Bootstrap with --web
        payload_file = Path(self.tmp.name) / "boot.json"
        payload_file.write_text(
            json.dumps(
                {
                    "title": "CLI Web Session",
                    "preset": "expert_system",
                    "conversation_id": "conv-cli",
                    "clusters": [
                        {
                            "cluster_id": "dev",
                            "name": "Dev",
                            "teams": [
                                {
                                    "team_id": "t1",
                                    "name": "Team 1",
                                    "members": [
                                        {"agent_id": "coder1", "display_name": "Coder 1", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-4-neon-high"},
                                        {"agent_id": "rev1", "display_name": "Reviewer 1", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                                    ],
                                }
                            ],
                        }
                    ],
                    "work_items": [
                        {"work_id": "w1", "title": "Build CLI", "owner_agent_id": "coder1", "cluster_id": "dev"}
                    ],
                    "opening_post": "@all CLI kickoff",
                }
            ),
            encoding="utf-8",
        )
        rc, boot, err = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "bootstrap",
            "--input",
            str(payload_file),
            "--web",
        )
        self.assertEqual(rc, 0, err or boot)
        self.assertTrue(boot["ok"])
        sid = boot["data"].get("session_id") or boot["data"]["session"]["session_id"]
        web_url = boot["data"]["web_board_url"]
        parsed = urlparse(web_url)
        self.assertEqual(parsed.hostname, "127.0.0.1")
        port = parsed.port
        self.assertIsNotNone(port)

        # Live HTTP check against detached Web Board
        st, _, html = _http_request(port, "GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Agora", html)
        st, _, raw = _http_request(port, "GET", f"/api/agora?sessionId={quote(sid)}")
        self.assertEqual(st, 200)
        self.assertIn("CLI Web Session", raw.decode("utf-8"))

        # web-board status
        rc, wstat, err = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "web-board", "status")
        self.assertEqual(rc, 0, err or wstat)
        self.assertTrue(wstat["data"]["running"])

        # board post + read + plan + expert lease/artifact/review + status
        rc, post_out, _ = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "board",
            "post",
            "--session-id",
            sid,
            "--author",
            "coder1",
            "--channel",
            "#public",
            "--body",
            "CLI posted update",
        )
        self.assertEqual(rc, 0, post_out)
        rc, read_out, _ = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "board", "read", "--session-id", sid)
        self.assertEqual(rc, 0, read_out)
        self.assertIn("CLI posted update", read_out["summary"])

        rc, plan_out, _ = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "plan", "--session-id", sid)
        self.assertEqual(rc, 0, plan_out)
        self.assertTrue(plan_out["ok"])

        rc, lease_out, _ = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "expert",
            "lease",
            "--session-id",
            sid,
            "--work-id",
            "w1",
            "--agent-id",
            "coder1",
            "--action",
            "claim",
        )
        self.assertEqual(rc, 0, lease_out)

        rc, art_out, _ = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "expert",
            "artifact",
            "--session-id",
            sid,
            "--work-id",
            "w1",
            "--title",
            "CLI Deliverable",
            "--author",
            "coder1",
            "--revision",
            "r1",
        )
        self.assertEqual(rc, 0, art_out)
        art_id = art_out["data"].get("artifact_id") or art_out["data"]["artifact"]["artifact_id"]

        rc, rev_out, _ = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "expert",
            "review",
            "--session-id",
            sid,
            "--work-id",
            "w1",
            "--reviewer",
            "rev1",
            "--artifact-id",
            art_id,
            "--verdict",
            "approved",
            "--comments",
            "Verified via CLI review",
        )
        self.assertEqual(rc, 0, rev_out)
        review_rec = rev_out["data"].get("review") or rev_out["data"]
        self.assertEqual(review_rec.get("notes"), "Verified via CLI review")

        rc, st_out, _ = _run_py(
            CLI_SCRIPT,
            "--data-dir",
            str(self.data_dir),
            "status",
            "--session-id",
            sid,
            "--include-board",
            "--include-web",
        )
        self.assertEqual(rc, 0, st_out)
        self.assertTrue(st_out["data"]["web_board"]["running"])

        # Disallowed internal app tool via generic call
        rc, deny_out, _ = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "call", "agora_app_sync")
        self.assertEqual(rc, 1)
        self.assertEqual(deny_out["data"]["error"], "PERMISSION_DENIED")

        # Close stops session AND bound Web Board listener cleanly
        rc, close_out, err = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "close", "--session-id", sid)
        self.assertEqual(rc, 0, err or close_out)
        self.assertFalse(_is_port_open(port))

        rc, wstat2, _ = _run_py(CLI_SCRIPT, "--data-dir", str(self.data_dir), "web-board", "status")
        self.assertEqual(rc, 0)
        self.assertFalse(wstat2["data"]["running"])

    def test_web_board_standalone_cli_start_status_stop(self):
        rc, started, err = _run_py(WEB_BOARD_SCRIPT, "start", "--data-dir", str(self.data_dir))
        self.assertEqual(rc, 0, err or started)
        self.assertTrue(started["running"])
        port = started["port"]
        self.assertTrue(_is_port_open(port))

        rc, status_out, _ = _run_py(WEB_BOARD_SCRIPT, "status", "--data-dir", str(self.data_dir))
        self.assertEqual(rc, 0)
        self.assertTrue(status_out["running"])

        rc, stopped, _ = _run_py(WEB_BOARD_SCRIPT, "stop", "--data-dir", str(self.data_dir))
        self.assertEqual(rc, 0)
        self.assertTrue(stopped["stopped"])
        self.assertFalse(_is_port_open(port))

    def test_sync_script_guards_dry_run_check_and_self_contained_exec(self):
        # Refuse repo root, ancestor, subdir, AGY global plugin dir, home root
        unsafe_targets = [
            ROOT,
            ROOT.parent,
            ROOT / "server",
            Path.home(),
            Path.home() / ".gemini" / "config" / "plugins" / "agora",
        ]
        for bad in unsafe_targets:
            with self.assertRaises(ValueError, msg=f"Should refuse {bad}"):
                sync_claude_plugin.validate_destination(bad)

        # Refuse non-empty unrelated directory
        unrelated = Path(self.tmp.name) / "unrelated"
        unrelated.mkdir()
        (unrelated / "notes.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaises(ValueError):
            sync_claude_plugin.validate_destination(unrelated)

        # Source --check passes
        rc, chk_src, err = _run_py(SYNC_SCRIPT, "--check")
        self.assertEqual(rc, 0, err or chk_src)
        self.assertTrue(chk_src["ok"])

        # --dry-run creates zero files
        dest = Path(self.tmp.name) / "synced_claude_agora"
        rc, dry, err = _run_py(SYNC_SCRIPT, "--dry-run", "--dest", str(dest))
        self.assertEqual(rc, 0, err or dry)
        self.assertFalse(dest.exists())
        self.assertGreater(dry["file_count"], 10)

        # Full sync succeeds and passes --check
        rc, synced, err = _run_py(SYNC_SCRIPT, "--dest", str(dest))
        self.assertEqual(rc, 0, err or synced)
        self.assertTrue((dest / ".claude-plugin" / "plugin.json").is_file())
        self.assertTrue((dest / "server" / "web_board.py").is_file())
        self.assertTrue((dest / "sidecars" / "agora_board" / "index.html").is_file())
        self.assertFalse((dest / "sidecars" / "agora_board" / "main.mjs").exists())
        self.assertFalse((dest / "sidecars" / "agora_board" / "package.json").exists())

        rc, chk_dst, err = _run_py(SYNC_SCRIPT, "--check", "--dest", str(dest))
        self.assertEqual(rc, 0, err or chk_dst)
        self.assertTrue(chk_dst["ok"])

        # Synced CLI runs completely standalone from destination!
        rc, prov_out, err = _run_py(
            dest / "scripts" / "agora_cli.py",
            "--data-dir",
            str(self.data_dir),
            "providers",
            "probe",
            cwd=dest,
        )
        self.assertEqual(rc, 0, err or prov_out)
        self.assertTrue(prov_out["ok"])

    def test_skills_standalone_fallback_and_skills_dir_sync(self):
        fallback = "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}"
        for skill in ("agora", "agora-expert", "agora-cluster", "agora-dogfight", "agora-providers"):
            skill_md = ROOT / "claude-plugin" / "skills" / skill / "SKILL.md"
            text = skill_md.read_text(encoding="utf-8")
            self.assertIn(fallback, text, f"Missing standalone fallback in {skill_md}")
            # Ensure no bare ${CLAUDE_PLUGIN_ROOT} remains.
            self.assertNotIn("${CLAUDE_PLUGIN_ROOT}/", text, f"Bare CLAUDE_PLUGIN_ROOT found in {skill_md}")

        # Unsafe --skills-dir targets must be rejected.
        for bad in (ROOT, ROOT / "claude-plugin", Path.home(), sync_claude_plugin.AGY_PLUGIN_DIR):
            with self.assertRaises(ValueError):
                sync_claude_plugin.validate_skills_dir(bad)

        # Shared skills directory preserves unrelated skills and updates only the 5 agora* skills.
        skills_dir = Path(self.tmp.name) / "shared_claude_skills"
        other = skills_dir / "my-other-skill"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("keep unrelated skill", encoding="utf-8")

        rc, dry, err = _run_py(SYNC_SCRIPT, "--dry-run", "--skills-dir", str(skills_dir))
        self.assertEqual(rc, 0, err or dry)
        self.assertEqual(dry["mode"], "dry_run_skills")
        self.assertFalse((skills_dir / "agora" / "SKILL.md").exists())

        rc, out, err = _run_py(SYNC_SCRIPT, "--skills-dir", str(skills_dir))
        self.assertEqual(rc, 0, err or out)
        self.assertEqual(out["mode"], "sync_skills")
        for skill in ("agora", "agora-expert", "agora-cluster", "agora-dogfight", "agora-providers"):
            self.assertTrue((skills_dir / skill / "SKILL.md").is_file())
        self.assertEqual((other / "SKILL.md").read_text(encoding="utf-8"), "keep unrelated skill")


if __name__ == "__main__":
    unittest.main()

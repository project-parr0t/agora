"""Regression tests for Agora recovery, conversation isolation, launcher recycle, and strict validation."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import DEFAULT_PROVIDER_CONFIGS, connect_db, get_hive_meta, init_db
from server.mcp_server import AgoraService
from server.permissions import PermissionErrorAgora, manage_permissions
from server.sidecar_api import _compute_db_fingerprint, run_action


class TestRecoveryAndIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_conversation_isolation_and_subagent_linkage(self):
        s_a = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-conv-a",
                "conversation_id": "conv-A",
                "title": "ConvA",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "ca1", "name": "A1", "members": [{"agent_id": "aa1", "display_name": "AA1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "ca2", "name": "A2", "members": [{"agent_id": "aa2", "display_name": "AA2", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
                "opening_post": "Conv A secret opening",
            },
        )
        self.assertFalse(s_a["isError"], s_a["content"][0]["text"])

        s_b = self.svc.call_tool(
            "agora_session_create",
            {"session_id": "sess-conv-b", "conversation_id": "conv-B", "title": "ConvB"},
        )
        self.assertFalse(s_b["isError"])

        # Conv A sees only Conv A's session; Conv B sees only Conv B's session.
        snap_a = self.svc.build_hive_snapshot(conversation_id="conv-A")
        snap_b = self.svc.build_hive_snapshot(conversation_id="conv-B")
        snap_c = self.svc.build_hive_snapshot(conversation_id="conv-C-empty")

        self.assertEqual(snap_a["active_session_id"], "sess-conv-a")
        self.assertEqual([s["session_id"] for s in snap_a["sessions"]], ["sess-conv-a"])
        self.assertEqual(snap_b["active_session_id"], "sess-conv-b")
        self.assertEqual([s["session_id"] for s in snap_b["sessions"]], ["sess-conv-b"])
        # Unknown conversation must NEVER fall back to another conversation's active session.
        self.assertEqual(snap_c["active_session_id"], "")
        self.assertEqual(snap_c["sessions"], [])
        self.assertIn("build_id", snap_a["hive"])
        self.assertTrue(len(snap_a["hive"]["build_id"]) == 12)

        # Registering subagent runtime_handle links subagent conversation into session_conversations.
        upd = self.svc.call_tool(
            "agora_agent_update",
            {"agent_id": "aa1", "updates": {"runtime_handle": "conv-subagent-99"}},
        )
        self.assertFalse(upd["isError"], upd["content"][0]["text"])
        snap_sub = self.svc.build_hive_snapshot(conversation_id="conv-subagent-99")
        self.assertEqual(snap_sub["active_session_id"], "sess-conv-a")

    def test_default_provider_token_caps_zero_and_one_time_migration(self):
        for pid in ("opencodex", "codex-oauth", "claude-cli"):
            self.assertEqual(DEFAULT_PROVIDER_CONFIGS[pid]["config"]["max_total_tokens"], 0)

        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "legacy_caps.sqlite3"
            init_db(dbp)
            conn = connect_db(dbp)
            try:
                # Simulate pre-migration DB with untouched factory defaults + one custom cap.
                conn.execute("DELETE FROM hive_meta WHERE key = 'default_provider_caps_v1'")
                conn.execute(
                    "UPDATE provider_configs SET config_json = ? WHERE provider_id = 'opencodex'",
                    (json.dumps({"url": "http://127.0.0.1:10100", "max_total_tokens": 800000}),),
                )
                conn.execute(
                    "UPDATE provider_configs SET config_json = ? WHERE provider_id = 'codex-oauth'",
                    (json.dumps({"max_total_tokens": 600000}),),
                )
                conn.execute(
                    "UPDATE provider_configs SET config_json = ? WHERE provider_id = 'claude-cli'",
                    (json.dumps({"max_total_tokens": 100}),),
                )
            finally:
                conn.close()

            init_db(dbp)
            conn = connect_db(dbp)
            try:
                self.assertEqual(get_hive_meta(conn, "default_provider_caps_v1"), "1")
                oc = json.loads(conn.execute("SELECT config_json FROM provider_configs WHERE provider_id='opencodex'").fetchone()["config_json"])
                cx = json.loads(conn.execute("SELECT config_json FROM provider_configs WHERE provider_id='codex-oauth'").fetchone()["config_json"])
                cl = json.loads(conn.execute("SELECT config_json FROM provider_configs WHERE provider_id='claude-cli'").fetchone()["config_json"])
                self.assertEqual(oc["max_total_tokens"], 0)
                self.assertEqual(cx["max_total_tokens"], 0)
                self.assertEqual(cl["max_total_tokens"], 100, "Custom cap must be preserved")
            finally:
                conn.close()

    def test_configure_provider_strict_keys_and_hints(self):
        bad = self.svc.call_tool(
            "agora_configure_provider",
            {"provider_id": "opencodex", "config": {"token_budget": 1000}},
        )
        self.assertTrue(bad["isError"])
        txt = bad["content"][0]["text"]
        self.assertIn("max_total_tokens", txt)

        neg = self.svc.call_tool(
            "agora_configure_provider",
            {"provider_id": "opencodex", "config": {"max_total_tokens": -5}},
        )
        self.assertTrue(neg["isError"])

        ok = self.svc.call_tool(
            "agora_configure_provider",
            {"provider_id": "opencodex", "config": {"max_total_tokens": 0, "timeout_sec": 30}},
        )
        self.assertFalse(ok["isError"], ok["content"][0]["text"])
        eff = ok["structuredContent"]["effective_config"]
        self.assertEqual(eff["max_total_tokens"], 0)
        self.assertEqual(eff["timeout_sec"], 30)

    def test_bootstrap_native_prompts_ambiguous_cluster_batch_update_and_status(self):
        # Ambiguous cluster name in agents/relations must fail cleanly.
        amb = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-amb",
                "title": "Amb",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "c1", "name": "SameName"},
                    {"cluster_id": "c2", "name": "SameName"},
                ],
                "agents": [
                    {"agent_id": "amb-a1", "display_name": "A1", "cluster_id": "SameName", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                ],
            },
        )
        self.assertTrue(amb["isError"])
        self.assertIn("Ambiguous", amb["content"][0]["text"])

        # include_native_prompts_in_text + start_autonomous=True in one bootstrap call.
        boot = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-boot-all",
                "conversation_id": "conv-boot",
                "title": "BootAll",
                "preset": "dogfight",
                "skip_model_check": True,
                "include_native_prompts_in_text": True,
                "start_autonomous": True,
                "clusters": [
                    {"cluster_id": "ba1", "name": "Alpha", "members": [{"agent_id": "a1", "display_name": "A1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "ba2", "name": "Beta", "members": [{"agent_id": "a2", "display_name": "A2", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
                "opening_post": "Opening @all",
            },
        )
        self.addCleanup(lambda: self.svc.call_tool("agora_autonomous_stop", {"session_id": "sess-boot-all"}))
        self.assertFalse(boot["isError"], boot["content"][0]["text"])
        self.assertIn("DOGFIGHT L1", boot["content"][0]["text"])

        # Atomic batch agent update.
        bad_batch = self.svc.call_tool(
            "agora_agent_update",
            {"batch": [{"agent_id": "a1", "updates": {"unknown_field": "x"}}]},
        )
        self.assertTrue(bad_batch["isError"])

        ok_batch = self.svc.call_tool(
            "agora_agent_update",
            {
                "batch": [
                    {"agent_id": "a1", "updates": {"runtime_handle": "h-a1", "status": "working"}},
                    {"agent_id": "a2", "updates": {"runtime_handle": "h-a2", "status": "waiting"}},
                ]
            },
        )
        self.assertFalse(ok_batch["isError"], ok_batch["content"][0]["text"])
        self.assertEqual(ok_batch["structuredContent"]["count"], 2)
        self.assertEqual(len(ok_batch["structuredContent"]["agents"]), 2)
        self.svc.call_tool("agora_autonomous_stop", {"session_id": "sess-boot-all"})

        # Consolidated status works even when no runner is active.
        st = self.svc.call_tool(
            "agora_autonomous_status",
            {
                "session_id": "sess-boot-all",
                "include_dogfight": True,
                "include_wakeups": True,
                "include_board": True,
            },
        )
        self.assertFalse(st["isError"], st["content"][0]["text"])
        sc = st["structuredContent"]
        self.assertIn("dogfight", sc)
        self.assertIn("wakeup_plan", sc)
        self.assertIn("board", sc)

    def test_mcp_annotations_and_hidden_legacy_aliases(self):
        tools = self.svc.tool_definitions()
        by_name = {t["name"]: t for t in tools}
        for alias in ("agora_cluster_attack", "agora_cluster_defend", "agora_adjudicate_attack", "agora_verify_nway"):
            self.assertNotIn(alias, by_name)
        for name, spec in by_name.items():
            ann = spec.get("annotations")
            self.assertIsInstance(ann, dict, name)
            self.assertIn("readOnlyHint", ann, name)
            self.assertIn("destructiveHint", ann, name)
        self.assertTrue(by_name["agora_open"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["agora_open"]["annotations"]["openWorldHint"])
        self.assertTrue(by_name["agora_app_sync"]["annotations"]["openWorldHint"])
        self.assertTrue(by_name["agora_verify_dogfight"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["agora_autonomous_status"]["annotations"]["readOnlyHint"])
        # agora_read_board supports ack_agent_id mutation, so readOnlyHint is truthfully False.
        self.assertFalse(by_name["agora_read_board"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["agora_hive_reset"]["annotations"]["destructiveHint"])
        self.assertTrue(by_name["agora_vote_eliminate"]["annotations"]["destructiveHint"])
        self.assertTrue(by_name["agora_session_bootstrap"]["annotations"]["openWorldHint"])
        self.assertTrue(by_name["agora_configure_provider"]["annotations"]["openWorldHint"])
        self.assertFalse(by_name["agora_configure_provider"]["annotations"]["idempotentHint"])

        # Legacy alias remains routable via call_tool for backward compatibility.
        self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-alias",
                "title": "Alias",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "al1", "name": "A", "members": [{"agent_id": "al-a", "display_name": "A", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "al2", "name": "B", "members": [{"agent_id": "al-b", "display_name": "B", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
            },
        )
        leg = self.svc.call_tool("agora_verify_nway", {"session_id": "sess-alias"})
        self.assertFalse(leg["isError"], leg["content"][0]["text"])

    def test_dogfight_combat_json_recovery_and_strict_validation(self):
        self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-df-json",
                "title": "DFJson",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "dj1", "name": "Red", "members": [{"agent_id": "dr1", "display_name": "DR1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "dj2", "name": "Blue", "members": [{"agent_id": "db1", "display_name": "DB1", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
            },
        )
        # Clean JSON string recovers.
        ok = self.svc.call_tool(
            "agora_post",
            {
                "session_id": "sess-df-json",
                "channel": "#public",
                "author_agent_id": "dr1",
                "body": "Strike @agent:db1",
                "combat": '{"action": "attack", "target_agent_id": "db1"}',
            },
        )
        self.assertFalse(ok["isError"], ok["content"][0]["text"])
        self.assertEqual(ok["structuredContent"]["combat"]["action"], "attack")

        # Empty dict rejected.
        empty = self.svc.call_tool(
            "agora_post",
            {"session_id": "sess-df-json", "channel": "#public", "author_agent_id": "dr1", "body": "Bad", "combat": {}},
        )
        self.assertTrue(empty["isError"])

        # Broken JSON string returns actionable error.
        bad_str = self.svc.call_tool(
            "agora_post",
            {"session_id": "sess-df-json", "channel": "#public", "author_agent_id": "dr1", "body": "Bad", "combat": "{action:'attack'}"},
        )
        self.assertTrue(bad_str["isError"])
        self.assertIn("JSON", bad_str["content"][0]["text"])

        # Non-int reply_to_seq rejected.
        bad_seq = self.svc.call_tool(
            "agora_post",
            {
                "session_id": "sess-df-json",
                "channel": "#public",
                "author_agent_id": "db1",
                "body": "Def",
                "combat": {"action": "defense", "target_cluster_id": "dj1", "reply_to_seq": "1"},
            },
        )
        self.assertTrue(bad_seq["isError"])

    def test_permissions_benign_key_override_block_and_strict_bool(self):
        sid = self.svc.call_tool("agora_session_create", {"title": "PermStrict"})["structuredContent"]["session_id"]
        cid = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "PermCls"})["structuredContent"]["cluster_id"]
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "cluster", cid, "create_custom", {"hive_reset_audit": True})
            with self.assertRaisesRegex(PermissionErrorAgora, "immutable"):
                manage_permissions(conn, sid, "cluster", cid, "create_custom", {"override_hive_reset": True})
            with self.assertRaisesRegex(PermissionErrorAgora, "boolean"):
                manage_permissions(conn, sid, "cluster", cid, "grant", {"workspace_write": "false"})
        finally:
            conn.close()

    def test_sidecar_api_allowlist_and_serve_build_id(self):
        denied = run_action(self.tmp.name, tool="agora_session_create", args={"title": "No"}, conversation_id="c1")
        self.assertTrue(denied["isError"])
        denied_reset = run_action(self.tmp.name, tool="agora_hive_reset", args={"confirm_request_only": False}, conversation_id="c1")
        self.assertTrue(denied_reset["isError"])
        mismatch = run_action(self.tmp.name, tool="agora_hive_reset", args={"confirm_request_only": True, "conversation_id": "c2"}, conversation_id="c1")
        self.assertTrue(mismatch["isError"])
        self.assertEqual(mismatch["data"]["error"], "CONVERSATION_MISMATCH")

        # Serve loop returns build_id on ping, snapshot, and unchanged.
        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "server" / "sidecar_api.py"), "serve", "--data-dir", self.tmp.name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            proc.stdin.write(json.dumps({"id": 1, "cmd": "ping", "params": {}}) + "\n")
            proc.stdin.flush()
            r1 = json.loads(proc.stdout.readline())
            self.assertTrue(r1["result"]["build_id"])

            proc.stdin.write(json.dumps({"id": 2, "cmd": "snapshot", "params": {"conversation_id": "c1"}}) + "\n")
            proc.stdin.flush()
            r2 = json.loads(proc.stdout.readline())
            etag = r2["result"]["etag"]
            self.assertTrue(r2["result"]["build_id"])

            proc.stdin.write(json.dumps({"id": 3, "cmd": "snapshot", "params": {"conversation_id": "c1", "etag": etag}}) + "\n")
            proc.stdin.flush()
            r3 = json.loads(proc.stdout.readline())
            self.assertTrue(r3["result"]["unchanged"])
            self.assertEqual(r3["result"]["build_id"], r2["result"]["build_id"])
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
            try:
                if proc.stderr:
                    proc.stderr.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)

    def test_mcp_launcher_hot_recycles_on_server_file_change(self):
        # Copy server/ into a temp plugin dir so we never touch tracked repo files.
        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td) / "agora_copy"
            shutil.copytree(ROOT / "server", fake_root / "server", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            data_dir = Path(td) / "data"
            data_dir.mkdir()
            env = dict(os.environ)
            env["AGORA_LAUNCHER_CHECK_SEC"] = "0"
            env["PLUGIN_DATA"] = str(data_dir)
            launcher = fake_root / "server" / "mcp_launcher.py"
            stderr_path = Path(td) / "launcher.stderr.log"
            with stderr_path.open("wb") as err_fp:
                proc = subprocess.Popen(
                    [sys.executable, "-B", str(launcher), "--data-dir", str(data_dir)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=err_fp,
                    env=env,
                )
                try:
                    def send_recv(obj: dict) -> dict:
                        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                        proc.stdin.flush()
                        line = proc.stdout.readline()
                        self.assertTrue(line, stderr_path.read_text(encoding="utf-8", errors="replace"))
                        return json.loads(line.decode("utf-8"))

                    r_init = send_recv({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                    self.assertEqual(r_init["result"]["serverInfo"]["name"], "agora")
                    r_open1 = send_recv({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "agora_open", "arguments": {}}})
                    bid1 = r_open1["result"]["structuredContent"]["hive"]["build_id"]

                    # Touch a Python file inside the temp copy to simulate an edit.
                    marker = fake_root / "server" / "mcp_server.py"
                    marker.write_text(marker.read_text(encoding="utf-8") + "\n# hot-recycle-marker\n", encoding="utf-8")
                    time.sleep(0.05)

                    r_open2 = send_recv({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agora_open", "arguments": {}}})
                    bid2 = r_open2["result"]["structuredContent"]["hive"]["build_id"]
                    self.assertNotEqual(bid1, bid2, "Launcher must recycle worker and serve new build_id after server file change")
                finally:
                    try:
                        if proc.stdin:
                            proc.stdin.close()
                    except OSError:
                        pass
                    try:
                        if proc.stdout:
                            proc.stdout.close()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)

    def test_p1_isolation_no_global_fallback_and_session_membership(self):
        self.svc.call_tool("agora_session_create", {"session_id": "s-iso-a", "title": "A", "conversation_id": "c-iso-a"})
        self.svc.call_tool("agora_session_create", {"session_id": "s-iso-b", "title": "B", "conversation_id": "c-iso-b"})

        # P1-01: unscoped snapshot returns empty selection; scoped snapshot omits cross-conv all_sessions.
        unscoped = self.svc.build_hive_snapshot()
        self.assertEqual(unscoped["sessions"], [])
        self.assertEqual(unscoped["active_session_id"], "")
        self.assertNotIn("all_sessions", unscoped)

        snap_a = self.svc.build_hive_snapshot(conversation_id="c-iso-a")
        self.assertNotIn("all_sessions", snap_a)
        self.assertEqual([s["session_id"] for s in snap_a["sessions"]], ["s-iso-a"])

        # P1-02: explicit foreign session_id rejected in snapshot and sidecar action & fingerprint.
        cross = self.svc.build_hive_snapshot(conversation_id="c-iso-a", session_id="s-iso-b")
        self.assertEqual(cross.get("error"), "CONVERSATION_MISMATCH")
        self.assertEqual(cross["active_session_id"], "")
        self.assertIsNone(cross["session"])

        act_cross = run_action(
            self.tmp.name,
            tool="agora_post",
            args={"session_id": "s-iso-b", "channel": "#public", "body": "Cross"},
            conversation_id="c-iso-a",
        )
        self.assertTrue(act_cross["isError"])
        self.assertEqual(act_cross["data"]["error"], "CONVERSATION_MISMATCH")

        # Explicit "default" conversation must NOT bypass session membership checks.
        cross_default = self.svc.build_hive_snapshot(conversation_id="default", session_id="s-iso-b")
        self.assertEqual(cross_default.get("error"), "CONVERSATION_MISMATCH")
        self.assertEqual(cross_default["active_session_id"], "")
        act_default = run_action(
            self.tmp.name,
            tool="agora_post",
            args={"session_id": "s-iso-b", "channel": "#public", "body": "CrossDefault"},
            conversation_id="default",
        )
        self.assertTrue(act_default["isError"])
        self.assertEqual(act_default["data"]["error"], "CONVERSATION_MISMATCH")

        from server.sidecar_api import _compute_db_fingerprint
        conn = connect_db(self.svc.db_path)
        try:
            fp_unscoped = _compute_db_fingerprint(conn, "", "", 0, "")
            fp_cross = _compute_db_fingerprint(conn, "s-iso-b", "c-iso-a", 0, "")
            self.assertNotEqual(fp_unscoped, fp_cross)
            # Foreign session post must not change fingerprint for c-iso-a querying s-iso-b.
            self.svc.call_tool("agora_post", {"session_id": "s-iso-b", "channel": "#public", "body": "B secret"})
            fp_cross_after = _compute_db_fingerprint(conn, "s-iso-b", "c-iso-a", 0, "")
            self.assertEqual(fp_cross, fp_cross_after)
        finally:
            conn.close()

    def test_p1_bootstrap_runner_options_and_status_board_visibility(self):
        # P1-05: runner_options cannot override session_id or pass unknown keys.
        self.svc.call_tool("agora_session_create", {"session_id": "s-victim", "title": "Victim"})
        bad_opt = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "s-caller",
                "title": "Caller",
                "skip_model_check": True,
                "start_autonomous": True,
                "runner_options": {"session_id": "s-victim"},
            },
        )
        self.assertTrue(bad_opt["isError"])
        self.assertIn("INVALID_RUNNER_OPTIONS", bad_opt["content"][0]["text"])
        conn_chk = connect_db(self.svc.db_path)
        try:
            self.assertIsNone(conn_chk.execute("SELECT 1 FROM sessions WHERE session_id = 's-caller'").fetchone())
        finally:
            conn_chk.close()

        bad_key = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "s-caller2",
                "title": "Caller2",
                "skip_model_check": True,
                "runner_options": {"unexpected": 1},
            },
        )
        self.assertTrue(bad_key["isError"])

        # P1-04: agora_autonomous_status(include_board=True) must never leak private boards without viewer_agent_id.
        sid = "s-priv-status"
        self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": sid,
                "title": "PrivStatus",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "pc1", "name": "Red", "members": [{"agent_id": "pr1", "display_name": "PR1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "pc2", "name": "Blue", "members": [{"agent_id": "pb1", "display_name": "PB1", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
            },
        )
        self.svc.call_tool("agora_post", {"session_id": sid, "channel": "#cluster:pc1", "author_agent_id": "pr1", "body": "TOP SECRET RED"})
        self.svc.call_tool("agora_post", {"session_id": sid, "channel": "#public", "author_agent_id": "pr1", "body": "PUBLIC BLOW"})
        st_pub = self.svc.call_tool("agora_autonomous_status", {"session_id": sid, "include_board": True})["structuredContent"]["board"]
        bodies_pub = [p["body"] for p in st_pub["posts"]]
        self.assertIn("PUBLIC BLOW", bodies_pub)
        self.assertNotIn("TOP SECRET RED", bodies_pub)

        # Agent from pc2 must also not see pc1's private board via viewer_agent_id.
        st_b = self.svc.call_tool(
            "agora_autonomous_status",
            {"session_id": sid, "include_board": True, "viewer_agent_id": "pb1"},
        )["structuredContent"]["board"]
        bodies_b = [p["body"] for p in st_b["posts"]]
        self.assertIn("PUBLIC BLOW", bodies_b)
        self.assertNotIn("TOP SECRET RED", bodies_b)

    def test_p1_launcher_fails_closed_on_probe_error(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("mcp_launcher_mod", ROOT / "server" / "mcp_launcher.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        handle = mod._WorkerHandle([])
        fake_proc = unittest.mock.MagicMock()
        fake_proc.poll.return_value = None
        handle.proc = fake_proc
        handle.build_id = "old-build"
        stopped = []
        handle._stop = lambda: stopped.append(True)
        handle._spawn = lambda init_msg: stopped.append("spawn")
        handle.current_build_id = lambda: "new-build"

        # Transport error during probe -> MUST NOT recycle.
        handle._roundtrip = lambda msg: (_ for _ in ()).throw(RuntimeError("probe boom"))
        handle.ensure_ready(None, allow_recycle=True)
        self.assertEqual(stopped, [])

        # Missing/false can_recycle -> MUST NOT recycle.
        handle._roundtrip = lambda msg: {"result": {"can_recycle": False}}
        handle.ensure_ready(None, allow_recycle=True)
        self.assertEqual(stopped, [])

        # Explicit true -> recycles.
        handle._roundtrip = lambda msg: {"result": {"can_recycle": True}}
        handle.ensure_ready(None, allow_recycle=True)
        self.assertEqual(stopped, [True, "spawn"])

    def test_mcp_launcher_stop_closes_stdout_and_reaps_after_kill(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("mcp_launcher_stop_mod", ROOT / "server" / "mcp_launcher.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Normal exit closes both stdin and stdout.
        handle = mod._WorkerHandle([])
        proc_ok = unittest.mock.MagicMock()
        proc_ok.stdin = unittest.mock.MagicMock()
        proc_ok.stdout = unittest.mock.MagicMock()
        handle.proc = proc_ok
        handle._stop()
        proc_ok.stdin.close.assert_called_once()
        proc_ok.stdout.close.assert_called_once()

        # Timeout -> terminate -> timeout -> kill -> wait -> stdout still closed.
        proc_hang = unittest.mock.MagicMock()
        proc_hang.stdin = unittest.mock.MagicMock()
        proc_hang.stdout = unittest.mock.MagicMock()
        proc_hang.wait.side_effect = [subprocess.TimeoutExpired("x", 3.0), subprocess.TimeoutExpired("x", 2.0), 0]
        handle.proc = proc_hang
        handle._stop()
        proc_hang.terminate.assert_called_once()
        proc_hang.kill.assert_called_once()
        self.assertEqual(proc_hang.wait.call_count, 3)
        proc_hang.stdout.close.assert_called_once()

    def test_full_session_clear_resets_cluster_tokens_used(self):
        self.svc.call_tool("agora_session_create", {"session_id": "s-clr-1", "title": "Clr1"})
        self.svc.call_tool("agora_cluster_create", {"session_id": "s-clr-1", "cluster_id": "c-clr-1", "name": "C1", "token_budget": 100})
        self.svc.call_tool("agora_session_create", {"session_id": "s-clr-2", "title": "Clr2"})
        self.svc.call_tool("agora_cluster_create", {"session_id": "s-clr-2", "cluster_id": "c-clr-2", "name": "C2", "token_budget": 100})
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute("UPDATE clusters SET tokens_used = 150 WHERE session_id = 's-clr-1' AND cluster_id = 'c-clr-1'")
            conn.execute("UPDATE clusters SET tokens_used = 120 WHERE session_id = 's-clr-2' AND cluster_id = 'c-clr-2'")
        finally:
            conn.close()

        # Narrower clear (board_only) preserves cluster tokens_used.
        self.svc.call_tool("agora_session_clear", {"session_id": "s-clr-1", "scope": "board_only"})
        conn = connect_db(self.svc.db_path)
        try:
            self.assertEqual(conn.execute("SELECT tokens_used FROM clusters WHERE session_id='s-clr-1' AND cluster_id='c-clr-1'").fetchone()[0], 150)
        finally:
            conn.close()

        # Full clear resets target session's cluster tokens_used ONLY; other session untouched.
        self.svc.call_tool("agora_session_clear", {"session_id": "s-clr-1", "scope": "full_session"})
        conn = connect_db(self.svc.db_path)
        try:
            self.assertEqual(conn.execute("SELECT tokens_used FROM clusters WHERE session_id='s-clr-1' AND cluster_id='c-clr-1'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT tokens_used FROM clusters WHERE session_id='s-clr-2' AND cluster_id='c-clr-2'").fetchone()[0], 120)
            from server.providers.registry import _check_token_budget
            self.assertIsNone(_check_token_budget(conn, "s-clr-1", "c-clr-1", "opencodex", {}))
            self.assertIsNotNone(_check_token_budget(conn, "s-clr-2", "c-clr-2", "opencodex", {}))
        finally:
            conn.close()

    def test_agent_register_atomic_rollback_on_late_failure(self):
        self.svc.call_tool("agora_session_create", {"session_id": "s-reg-atom", "title": "Atom", "preset": "dogfight"})
        self.svc.call_tool("agora_cluster_create", {"session_id": "s-reg-atom", "cluster_id": "c-atom", "name": "AtomCls"})
        self.svc.call_tool("agora_team_create", {"session_id": "s-reg-atom", "team_id": "t-atom", "cluster_id": "c-atom", "name": "AtomTm"})

        # Inject failure during compile_agent_prompt -> agent row and lead updates must roll back.
        with unittest.mock.patch("server.mcp_server.compile_agent_prompt", side_effect=RuntimeError("compile boom")):
            res = self.svc.call_tool(
                "agora_agent_register",
                {
                    "session_id": "s-reg-atom",
                    "agent_id": "ag-fail",
                    "display_name": "FailLead",
                    "cluster_id": "c-atom",
                    "team_id": "t-atom",
                    "role": "cluster_lead",
                    "provider_id": "agy-native",
                    "model_id": "gemini-helium-high",
                    "skip_model_check": True,
                },
            )
        self.assertTrue(res["isError"])
        conn = connect_db(self.svc.db_path)
        try:
            self.assertIsNone(conn.execute("SELECT 1 FROM agents WHERE session_id='s-reg-atom' AND agent_id='ag-fail'").fetchone())
            self.assertEqual(conn.execute("SELECT lead_agent_id FROM clusters WHERE session_id='s-reg-atom' AND cluster_id='c-atom'").fetchone()[0], "")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dogfight_fighters WHERE session_id='s-reg-atom' AND agent_id='ag-fail'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_agent_update_probes_outside_write_lock_and_rejects_concurrent_provider_swap(self):
        self.svc.call_tool("agora_session_create", {"session_id": "s-upd-lock", "title": "UpdLock"})
        self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": "s-upd-lock",
                "agent_id": "ag-u1",
                "display_name": "U1",
                "provider_id": "agy-native",
                "model_id": "gemini-helium-high",
                "skip_model_check": True,
            },
        )
        writer_succeeded = []

        def fake_probe(conn_arg, pid, mid, **kwargs):
            # Must NOT hold SQLite write lock during probe: another connection writes immediately!
            self.assertFalse(conn_arg.in_transaction)
            other = connect_db(self.svc.db_path)
            try:
                other.execute("UPDATE agents SET provider_id = 'opencodex' WHERE session_id = 's-upd-lock' AND agent_id = 'ag-u1'")
                writer_succeeded.append(True)
            finally:
                other.close()
            return {}

        with unittest.mock.patch.object(self.svc.registry, "assert_model_available", side_effect=fake_probe):
            res = self.svc.call_tool(
                "agora_agent_update",
                {"session_id": "s-upd-lock", "agent_id": "ag-u1", "updates": {"model_id": "gemini-4-neon-high"}},
            )
        self.assertEqual(writer_succeeded, [True])
        self.assertTrue(res["isError"])
        self.assertIn("concurrently", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()

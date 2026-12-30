"""Negative controls and comprehensive tests for Phase 1 invariants (NC-H1..NC-H7, BoardPolicy, Zero HP, Claims/Gates)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.auth_gate import request_hive_reset, resolve_reset_request
from server.hive_db import connect_db, init_db
from server.mcp_server import AgoraService
from server.permissions import manage_permissions, resolve_effective_permissions
from server.providers.base import models_match
from server.providers.claude_cli_adapter import ClaudeCliAdapter
from server.providers.codex_oauth_adapter import CodexOAuthAdapter
from server.providers.opencodex_adapter import OpenCodexAdapter, _execute_local_tool
from server.verification_engine import (
    adjudicate_finding,
    review_claim,
    set_quality_gate,
    submit_claim,
    submit_finding,
)


class TestVerificationAndSecurityHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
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

    def test_zero_hp_in_schema_and_rejection_of_integrity_hp_mode(self):
        conn = connect_db(self.svc.db_path)
        try:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(clusters)").fetchall()}
            self.assertNotIn("integrity_hp", cols)
            self.assertNotIn("max_integrity_hp", cols)
            self.assertIn("verification_status", cols)
        finally:
            conn.close()

        bad = self.svc.call_tool(
            "agora_session_create",
            {"title": "LegacyHP", "allow_adversarial": True, "elimination_mode": "integrity_hp"},
        )
        self.assertTrue(bad["isError"])
        self.assertIn("integrity_hp", bad["content"][0]["text"])

    def test_nc_h4_opencodex_workspace_containment_and_usage_accumulation(self):
        ws = Path(self.tmp.name) / "ws"
        ws.mkdir()
        secret = Path(self.tmp.name) / "secret.txt"
        secret.write_text("TOP_SECRET_TOKEN", encoding="utf-8")
        escaped_write = Path(self.tmp.name) / "pwned.txt"

        r_escape = _execute_local_tool("read_file", {"path": str(secret)}, ws, {"workspace_read": True})
        self.assertIn("escapes authorized workspace root", r_escape)

        w_escape = _execute_local_tool(
            "write_file", {"path": str(escaped_write), "content": "boom"}, ws, {"workspace_write": True}
        )
        self.assertIn("escapes authorized workspace root", w_escape)
        self.assertFalse(escaped_write.exists())

        inside = ws / "ok.txt"
        inside.write_text("hello", encoding="utf-8")
        self.assertEqual(_execute_local_tool("read_file", {"path": "ok.txt"}, ws, {"workspace_read": True}), "hello")

        # Tool loop accumulates tokens across turns and checks model mismatch.
        adapter = OpenCodexAdapter()
        seq_res = [
            (200, {
                "id": "r1",
                "model": "gpt-6.3-astra",
                "usage": {"input_tokens": 100, "output_tokens": 20},
                "output": [{"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": json.dumps({"path": "ok.txt"})}],
            }),
            (200, {
                "id": "r2",
                "model": "gpt-6.3-astra",
                "usage": {"input_tokens": 150, "output_tokens": 30},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Done"}]}],
            }),
        ]
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=seq_res):
            res = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="medium",
                permissions={"workspace_read": True}, workspace_root=str(ws),
                session_handle="", config={"url": "http://127.0.0.1:10100"}, receipts_dir=ws / "rcpt",
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.input_tokens, 250)
        self.assertEqual(res.output_tokens, 50)
        self.assertTrue(res.model_verified)

        # OpenCodex probe advertises can_run_shell=True matching implementation.
        with mock.patch("server.providers.opencodex_adapter._http_json", return_value=(200, {"data": [{"id": "gpt-6.3-astra"}]})):
            self.assertTrue(adapter.probe({"url": "http://127.0.0.1:10100"}).capabilities["can_run_shell"])

    def test_nc_h5_server_immutable_targets_and_reset_authorization(self):
        from server.permissions import IMMUTABLE_DENIED_TARGETS, PermissionErrorAgora

        for protected in ("agora.sqlite3", "backups/", "hive_reset_grants"):
            self.assertIn(protected, IMMUTABLE_DENIED_TARGETS)

        sid = self.svc.call_tool("agora_session_create", {"title": "SafetyFloor"})["structuredContent"]["session_id"]
        cid = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "FloorCls"})["structuredContent"]["cluster_id"]
        conn = connect_db(self.svc.db_path)
        try:
            for bad_key in ("override_hive_reset", "allow_hive_reset", "tamper_db"):
                with self.assertRaisesRegex(PermissionErrorAgora, "immutable"):
                    manage_permissions(conn, sid, "cluster", cid, "create_custom", {bad_key: True})
        finally:
            conn.close()

    def test_nc_h6_claude_multi_key_model_usage_and_codex_unverified(self):
        c_adapter = ClaudeCliAdapter()
        proc_bad = mock.Mock(
            returncode=0,
            stdout=json.dumps({
                "result": "spoof",
                "modelUsage": {"claude-haiku-4-5": {"inputTokens": 1}, "claude-sonnet-4-6": {"inputTokens": 2}},
            }).encode("utf-8"),
            stderr=b"",
        )
        with mock.patch("server.providers.claude_cli_adapter._find_claude_bin", return_value="/usr/bin/claude"), \
             mock.patch("subprocess.run", return_value=proc_bad):
            r = c_adapter.run_turn(
                model_id="opus", system_prompt="s", user_prompt="u", effort="low",
                permissions={}, workspace_root=self.tmp.name, session_handle="", config={}, receipts_dir=Path(self.tmp.name) / "r",
            )
        self.assertFalse(r.ok)
        self.assertIn("MODEL_MISMATCH", r.error)

        # Codex without model field marks reported_model='unverified' and model_verified=False.
        x_adapter = CodexOAuthAdapter()
        out_lines = [
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 3}}),
        ]
        x_proc = mock.Mock(returncode=0, stdout=("\n".join(out_lines) + "\n").encode("utf-8"), stderr=b"")
        with mock.patch("server.providers.codex_oauth_adapter._find_codex_bin", return_value="/usr/bin/codex"), \
             mock.patch("subprocess.run", return_value=x_proc):
            xr = x_adapter.run_turn(
                model_id="gpt-5.4", system_prompt="s", user_prompt="u", effort="low",
                permissions={}, workspace_root=self.tmp.name, session_handle="", config={}, receipts_dir=Path(self.tmp.name) / "r2",
            )
        self.assertTrue(xr.ok)
        self.assertEqual(xr.reported_model, "unverified")
        self.assertFalse(xr.model_verified)

        # Top-level model field MUST be parsed even when `session` is absent or non-dict.
        out_top = [
            json.dumps({"type": "thread.started", "thread_id": "t2", "model": "gpt-5.4", "session": None}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}),
        ]
        x_proc_top = mock.Mock(returncode=0, stdout=("\n".join(out_top) + "\n").encode("utf-8"), stderr=b"")
        with mock.patch("server.providers.codex_oauth_adapter._find_codex_bin", return_value="/usr/bin/codex"), \
             mock.patch("subprocess.run", return_value=x_proc_top):
            xt = x_adapter.run_turn(
                model_id="gpt-5.4", system_prompt="s", user_prompt="u", effort="low",
                permissions={}, workspace_root=self.tmp.name, session_handle="", config={}, receipts_dir=Path(self.tmp.name) / "r3",
            )
        self.assertTrue(xt.ok)
        self.assertEqual(xt.reported_model, "gpt-5.4")
        self.assertTrue(xt.model_verified)

    def test_disposition_reconciles_on_patch_and_severity_downgrade(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "DispSync", "allow_adversarial": True, "elimination_mode": "manual_approval"},
        )["structuredContent"]["session_id"]
        c1 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Red", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Blue", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c1, "display_name": "R", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]
        a2 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c2, "display_name": "B", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]
        from server.verification_engine import respond_to_finding

        conn = connect_db(self.svc.db_path)
        try:
            fnd = submit_finding(conn, sid, c2, "fatal_flaw", "crash", reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical")
            r1 = adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical")
            self.assertEqual(r1["cluster_status"], "pending_disposition")

            # Downgrading severity clears pending_disposition back to active.
            r2 = adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="major")
            self.assertEqual(r2["cluster_status"], "active")
            self.assertEqual(conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"], "active")

            # Re-confirm critical -> pending_disposition -> patch submitted -> active.
            r3 = adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical")
            self.assertEqual(r3["cluster_status"], "pending_disposition")
            r4 = respond_to_finding(conn, fnd["finding_id"], a2, "fixed", response_type="patch", patch_ref="c1")
            self.assertEqual(r4["cluster_status"], "active")
            ev_types = [r["event_type"] for r in conn.execute("SELECT event_type FROM events WHERE session_id = ?", (sid,)).fetchall()]
            self.assertIn("cluster_disposition_updated", ev_types)
        finally:
            conn.close()

    def test_sidecar_fingerprint_tracks_all_snapshot_tables(self):
        from server.sidecar_api import _compute_db_fingerprint

        sid = self.svc.call_tool("agora_session_create", {"title": "FpTest", "conversation_id": "c"})["structuredContent"]["session_id"]
        conn = connect_db(self.svc.db_path)
        try:
            fp0 = _compute_db_fingerprint(conn, sid, "c", 0, "")
            conn.execute(
                "INSERT INTO cluster_relations (session_id, source_cluster_id, target_cluster_id, relation, notes, updated_at) "
                "VALUES (?, 'c1', 'c2', 'hostile', '', '2026-12-29T00:00:00Z')",
                (sid,),
            )
            fp1 = _compute_db_fingerprint(conn, sid, "c", 0, "")
            self.assertNotEqual(fp0, fp1)

            conn.execute(
                "INSERT INTO permission_audit_log (session_id, target_kind, target_id, action, permissions_json, actor, reason, created_at) "
                "VALUES (?, 'agent', 'a1', 'grant', '{}', 'coord', 'r', '2026-12-29T00:00:01Z')",
                (sid,),
            )
            fp2 = _compute_db_fingerprint(conn, sid, "c", 0, "")
            self.assertNotEqual(fp1, fp2)

            conn.execute(
                "INSERT INTO provider_runs (run_id, session_id, agent_id, provider_id, model_id, model_verified, status, created_at) "
                "VALUES ('run_fp1', ?, 'a1', 'opencodex', 'm', 1, 'ok', '2026-12-29T00:00:02Z')",
                (sid,),
            )
            fp3 = _compute_db_fingerprint(conn, sid, "c", 0, "")
            self.assertNotEqual(fp2, fp3)
        finally:
            conn.close()

    def test_nc_h7_reset_request_cannot_be_reapproved_after_deny(self):
        conn = connect_db(self.svc.db_path)
        try:
            req = request_hive_reset(conn, "conv-x", reason="test")
            resolve_reset_request(conn, req["request_id"], "deny", granted_via="app_ui")
            with self.assertRaises(ValueError):
                resolve_reset_request(conn, req["request_id"], "session", granted_via="app_ui")
        finally:
            conn.close()

    def test_nc_h3_strict_board_isolation_cross_mentions_and_adversarial_coordinator(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "IsoArena", "allow_adversarial": True, "elimination_mode": "manual_approval"},
        )["structuredContent"]["session_id"]
        c_a = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Alpha", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        c_b = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Beta", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        t_a1 = self.svc.call_tool("agora_team_create", {"session_id": sid, "cluster_id": c_a, "name": "Vault", "private_room_enabled": True})["structuredContent"]["team_id"]
        lead_a = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_a, "display_name": "AlphaLead", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        mem_a1 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_a, "team_id": t_a1, "display_name": "Insider", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        mem_b = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_b, "display_name": "Outsider", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        coord = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Coord", "role": "coordinator", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]

        # 1. Outsider CANNOT write into private #team: or #cluster:
        w_deny = self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#team:{t_a1}", "author_agent_id": mem_b, "body": "sneak"})
        self.assertTrue(w_deny["isError"])
        w_deny_c = self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#cluster:{c_a}", "author_agent_id": mem_b, "body": "sneak cluster"})
        self.assertTrue(w_deny_c["isError"])

        # 2. Cluster Lead CANNOT read sub-team private room #team:Vault
        lead_deny = self.svc.call_tool("agora_read_board", {"session_id": sid, "channel": f"#team:{t_a1}", "viewer_agent_id": lead_a})
        self.assertTrue(lead_deny["isError"])

        # 3. Display-name mention routing on #public works for @team:Vault, @cluster:Beta, @agent:Insider
        pub = self.svc.call_tool("agora_post", {"session_id": sid, "channel": "#public", "author_agent_id": lead_a, "body": "Sync @team:Vault @cluster:Beta @agent:Insider"})
        self.assertFalse(pub["isError"], pub["content"][0]["text"])
        targets = {m["target_agent_id"] for m in pub["structuredContent"]["mentions"]}
        self.assertIn(mem_a1, targets)
        self.assertIn(mem_b, targets)

        # 4. Cross-board mention inside private #cluster:Alpha targeting @cluster:Beta MUST be blocked!
        xb = self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#cluster:{c_a}", "author_agent_id": lead_a, "body": "Hey @cluster:Beta look"})
        self.assertTrue(xb["isError"])
        self.assertIn("CROSS_BOARD_MENTION_BLOCKED", xb["content"][0]["text"])

        # 5. Internal post + adversarial Coordinator denied until explicit board_private_read grant!
        priv_post = self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#team:{t_a1}", "author_agent_id": mem_a1, "body": "TEAM_ONLY_SECRET"})
        self.assertFalse(priv_post["isError"])
        coord_denied = self.svc.call_tool("agora_read_board", {"session_id": sid, "channel": f"#team:{t_a1}", "viewer_agent_id": coord})
        self.assertTrue(coord_denied["isError"])

        # Cross-board reply to private post onto #public MUST be blocked!
        xrep = self.svc.call_tool(
            "agora_post",
            {"session_id": sid, "channel": "#public", "author_agent_id": mem_a1, "reply_to_seq": priv_post["structuredContent"]["seq"], "body": "leaking"},
        )
        self.assertTrue(xrep["isError"])
        self.assertIn("CROSS_BOARD_CITATION_BLOCKED", xrep["content"][0]["text"])

        # User God-view sees BOTH public and internal posts.
        user_snap = self.svc.build_hive_snapshot(session_id=sid)
        self.assertTrue(any(p["body"] == "TEAM_ONLY_SECRET" for p in user_snap["posts"]))

        # view_as_agent_id filters strictly via server BoardPolicy.
        b_snap = self.svc.build_hive_snapshot(session_id=sid, view_as_agent_id=mem_b)
        self.assertFalse(any(p["body"] == "TEAM_ONLY_SECRET" for p in b_snap["posts"]))

        # Explicitly granting board_private_read lets Coordinator inspect.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "agent", coord, "grant", {"board_private_read": True})
            self.assertTrue(resolve_effective_permissions(conn, coord)["effective"]["board_private_read"])
        finally:
            conn.close()
        coord_ok = self.svc.call_tool("agora_read_board", {"session_id": sid, "channel": f"#team:{t_a1}", "viewer_agent_id": coord})
        self.assertFalse(coord_ok["isError"])

        # Unknown channel denied (default-deny).
        unk = self.svc.call_tool("agora_post", {"session_id": sid, "channel": "#secret-sidechannel", "author_agent_id": mem_a1, "body": "x"})
        self.assertTrue(unk["isError"])

    def test_quality_gates_no_self_approval_and_claims_lifecycle(self):
        sid = self.svc.call_tool("agora_session_create", {"title": "GatesClaims", "verification_mode": "claims_findings"})["structuredContent"]["session_id"]
        cid = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Eng"})["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": cid, "display_name": "Author", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        v1 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Verifier", "role": "verifier", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        conn = connect_db(self.svc.db_path)
        try:
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, cid, "unit_tests", "passed", producer_agent_id=a1, verifier_agent_id=a1)
            g = set_quality_gate(conn, sid, cid, "unit_tests", "passed", producer_agent_id=a1, verifier_agent_id=v1)
            self.assertEqual(g["verification_status"], "verified")

            clm = submit_claim(conn, sid, cid, "Latency < 50ms", author_agent_id=a1, evidence_ref="bench:1")
            rev = review_claim(conn, clm["claim_id"], "supported", reviewer_id=v1, rationale="Verified 12ms")
            self.assertEqual(rev["status"], "supported")
        finally:
            conn.close()

    def test_persistent_sidecar_bridge_reuses_pid_and_is_fast(self):
        sid = self.svc.call_tool("agora_session_create", {"title": "PerfTest"})["structuredContent"]["session_id"]
        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "server" / "sidecar_api.py"), "serve", "--data-dir", self.tmp.name],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            proc.stdin.write(json.dumps({"id": 1, "cmd": "snapshot", "params": {"session_id": sid}}) + "\n")
            proc.stdin.flush()
            r1 = json.loads(proc.stdout.readline())
            self.assertTrue(r1["ok"])
            pid1 = r1["result"]["pid"]
            etag = r1["result"]["etag"]

            t0 = time.perf_counter()
            proc.stdin.write(json.dumps({"id": 2, "cmd": "snapshot", "params": {"session_id": sid, "etag": etag}}) + "\n")
            proc.stdin.flush()
            r2 = json.loads(proc.stdout.readline())
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["result"]["unchanged"])
            self.assertEqual(r2["result"]["pid"], pid1)
            self.assertLess(elapsed_ms, 100.0, f"Unchanged persistent poll too slow: {elapsed_ms:.1f}ms")
        finally:
            proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.terminate()
            proc.wait(timeout=5)

    def test_r3_04_models_match_strict_family_matching(self):
        self.assertTrue(models_match("gpt-5", "gpt-5"))
        self.assertTrue(models_match("gpt-5", "gpt-5-2025-08-07"))
        self.assertTrue(models_match("gpt-5", "gpt-5-20250807"))
        self.assertFalse(models_match("gpt-5", "gpt-5-mini"))
        self.assertFalse(models_match("gpt-5", "gpt-5-nano"))
        self.assertFalse(models_match("gpt-5", "gpt-5-codex"))
        self.assertFalse(models_match("gpt-5.4", "gpt-5.4-mini"))
        self.assertFalse(models_match("gpt-5", ""))
        self.assertFalse(models_match("", "gpt-5"))
        # Strict Claude aliases
        self.assertTrue(models_match("sonnet", "claude-sonnet-4-6"))
        self.assertTrue(models_match("opus", "claude-opus-4-20250514"))
        self.assertTrue(models_match("haiku", "claude-haiku-4-5-20251001"))
        self.assertFalse(models_match("opus", "claude-sonnet-4-6"))
        self.assertFalse(models_match("sonnet", "claude-sonnet-extra-variant"))
        # Generic vLLM prefix handling
        self.assertTrue(models_match("vllm/gpt-5", "gpt-5"))
        self.assertFalse(models_match("vllm/gpt-5", "gpt-5-mini"))

    def test_r3_05_replay_intermediate_states_no_bleed(self):
        from server.verification_engine import respond_to_finding

        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "ReplaySeq", "allow_adversarial": True, "elimination_mode": "manual_approval"},
        )["structuredContent"]["session_id"]
        c1 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Red", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Blue", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c1, "display_name": "R1", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]
        a2 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c2, "display_name": "B1", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]

        conn = connect_db(self.svc.db_path)
        try:
            fnd = submit_finding(conn, sid, c2, "fatal_flaw", "poc:1", reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical")
            adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical")
            respond_to_finding(conn, fnd["finding_id"], a2, "patched", response_type="patch", patch_ref="fix:1")
            adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical")
            adjudicate_finding(conn, fnd["finding_id"], "arbiter", "resolved", severity="critical")
            # Confirm cluster_disposition_updated was emitted once per transition, strictly AFTER its post_created.
            disp_evs = [
                dict(r)
                for r in conn.execute(
                    "SELECT event_seq, event_type, payload_json FROM events WHERE session_id = ? AND event_type = 'cluster_disposition_updated' ORDER BY event_seq",
                    (sid,),
                ).fetchall()
            ]
            self.assertEqual(len(disp_evs), 4)
            for de in disp_evs:
                payload = json.loads(de["payload_json"])
                self.assertIn("post_seq", payload)
                pc = conn.execute(
                    "SELECT event_seq FROM events WHERE session_id = ? AND event_type = 'post_created' AND json_extract(payload_json, '$.seq') = ?",
                    (sid, payload["post_seq"]),
                ).fetchone()
                self.assertIsNotNone(pc)
                self.assertGreater(de["event_seq"], pc["event_seq"])
        finally:
            conn.close()

        snap = self.svc.build_hive_snapshot(session_id=sid)
        hive_js = (ROOT / "sidecars" / "agora_board" / "hive.js").resolve()
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(input.hiveJs, 'utf8');
const ctx = {
  window: { addEventListener() {}, devicePixelRatio: 1 },
  document: { querySelectorAll() { return []; }, createElement() { return { getContext() { return { clearRect() {}, fillRect() {}, drawImage() {} }; }, toDataURL() { return ''; } }; } },
  requestAnimationFrame(fn) { return 0; },
  ResizeObserver: class { observe() {} disconnect() {} },
  Date, Math, Number, String, Array, Map, Set, Object, JSON, RegExp, console, encodeURIComponent, parseInt, parseFloat, isNaN,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx, { filename: 'hive.js' });
const snap = input.snap;
const posts = snap.posts;
const out = posts.map((_, i) => {
  const st = ctx.window.AgoraHive.computeReplayState(snap, i + 1, posts);
  return st.clusters.get(input.targetCluster)?.status;
});
console.log(JSON.stringify(out));
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            input=json.dumps({"hiveJs": str(hive_js), "snap": snap, "targetCluster": c2}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        statuses = json.loads(proc.stdout.strip())
        # Posts: [0]=finding, [1]=confirmed, [2]=patch, [3]=reconfirmed, [4]=resolved
        self.assertEqual(statuses, ["active", "pending_disposition", "active", "pending_disposition", "active"])

    def test_r3_06_persistent_bridge_delayed_close_isolation(self):
        main_mjs = (ROOT / "sidecars" / "agora_board" / "main.mjs").read_text(encoding="utf-8")
        start = main_mjs.index("class PersistentBridge {")
        end = main_mjs.index("const bridge = new PersistentBridge();")
        bridge_src = main_mjs[start:end]
        node_script = r"""
const { EventEmitter } = require('events');
const assert = require('assert');
function makeFakeChild(name) {
  const c = new EventEmitter();
  c.name = name;
  c.exitCode = null;
  c.killed = false;
  c.stdout = new EventEmitter();
  c.stdout.setEncoding = function(enc) { this.encoding = enc; };
  c.stderr = new EventEmitter();
  c.stderr.setEncoding = function(enc) { this.encoding = enc; };
  c.stdin = { writes: [], write(s) { this.writes.push(s); }, on() {} };
  c.kill = () => { c.killed = true; };
  return c;
}
const spawned = [];
const spawn = () => {
  const c = makeFakeChild(spawned.length === 0 ? 'A' : 'B');
  spawned.push(c);
  return c;
};
const existsSync = () => true;
const resolvePythonBin = () => 'python';
const resolveSidecarApiPath = () => '/fake/sidecar_api.py';
const dirname = (p) => p;
const BRIDGE_TIMEOUT_MS = 5000;
const computeBuildId = () => 'build-test-1';
const redactSecrets = (s) => String(s || '');
""" + bridge_src + r"""
(async () => {
  const b = new PersistentBridge();
  const pA = b.request('ping', {}, 'dirA');
  const childA = spawned[0];
  assert.strictEqual(childA.stdout.encoding, 'utf8');
  const reqA = JSON.parse(childA.stdin.writes[0]);

  // Replace A with B by changing dataDir.
  const pB = b.request('ping', {}, 'dirB');
  const childB = spawned[1];
  const reqB = JSON.parse(childB.stdin.writes[0]);
  assert.strictEqual(childA.killed, true);

  // Delayed stdout fragment from A must NOT pollute B's buffer.
  childA.stdout.emit('data', '{"id":999,"ok":true,"bad');
  // Delayed close(A) must reject ONLY request A and keep request B pending.
  childA.emit('close', 1);

  let aRejected = false;
  try { await pA; } catch { aRejected = true; }
  assert.strictEqual(aRejected, true, 'Request A should have been rejected on close(A)');
  assert.strictEqual(b.pending.has(reqB.id), true, 'Request B must remain pending after close(A)');

  // Now respond on B (split across chunks) and verify B resolves cleanly.
  const respB = JSON.stringify({ id: reqB.id, ok: true, result: { pong: 'B', label: '한글' } }) + '\n';
  childB.stdout.emit('data', respB.slice(0, 12));
  childB.stdout.emit('data', respB.slice(12));
  const outB = await pB;
  assert.deepStrictEqual(outB, { pong: 'B', label: '한글' });
  console.log('R3_06_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("R3_06_OK", proc.stdout)

    def test_adjudicate_finding_rolls_back_atomically_on_post_failure(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "AtomicityTest", "allow_adversarial": True, "elimination_mode": "manual_approval"},
        )["structuredContent"]["session_id"]
        c1 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Red", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Blue", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c1, "display_name": "R", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]

        conn = connect_db(self.svc.db_path)
        try:
            fnd = submit_finding(conn, sid, c2, "fatal_flaw", "crash", reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical")
            before_fnd = dict(conn.execute("SELECT * FROM findings WHERE finding_id = ?", (fnd["finding_id"],)).fetchone())
            before_cls = dict(conn.execute("SELECT status, verification_status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone())
            before_ev_count = conn.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = ?", (sid,)).fetchone()["c"]

            with mock.patch("server.verification_engine.post_message", side_effect=RuntimeError("simulated post failure")):
                with self.assertRaisesRegex(RuntimeError, "simulated post failure"):
                    adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical")

            after_fnd = dict(conn.execute("SELECT * FROM findings WHERE finding_id = ?", (fnd["finding_id"],)).fetchone())
            after_cls = dict(conn.execute("SELECT status, verification_status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone())
            after_ev_count = conn.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = ?", (sid,)).fetchone()["c"]
            self.assertEqual(after_fnd, before_fnd)
            self.assertEqual(after_cls, before_cls)
            self.assertEqual(after_ev_count, before_ev_count)
            self.assertFalse(conn.in_transaction)
        finally:
            conn.close()

    def test_r4_replay_fallback_no_future_bleed_prior_and_final_cutoff(self):
        hive_js = (ROOT / "sidecars" / "agora_board" / "hive.js").resolve()
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(input.hiveJs, 'utf8');
const ctx = {
  window: { addEventListener() {}, devicePixelRatio: 1 },
  document: { querySelectorAll() { return []; }, createElement() { return { getContext() { return { clearRect() {}, fillRect() {}, drawImage() {} }; }, toDataURL() { return ''; } }; } },
  requestAnimationFrame(fn) { return 0; },
  ResizeObserver: class { observe() {} disconnect() {} },
  Date, Math, Number, String, Array, Map, Set, Object, JSON, RegExp, console, encodeURIComponent, parseInt, parseFloat, isNaN,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx, { filename: 'hive.js' });

// Partial event stream: post_created for seq=10 and seq=11 are omitted so useTimeFallback=true!
// All timestamps are identical (2026-12-29T00:00:00Z).
const ts = '2026-12-29T00:00:00Z';
const snap = {
  etag: 'fb-1',
  active_session_id: 's1',
  clusters: [{ cluster_id: 'c2', name: 'Blue', status: 'active', verification_status: 'unverified' }],
  agents: [],
  findings: [],
  posts: [
    { seq: 9, post_type: 'challenge', created_at: ts, author_agent_id: '', mentions: [] },
    { seq: 10, post_type: 'ruling', created_at: ts, author_agent_id: '', mentions: [] },
    { seq: 11, post_type: 'patch', created_at: ts, author_agent_id: '', mentions: [] },
    { seq: 12, post_type: 'ruling', created_at: ts, author_agent_id: '', mentions: [] },
  ],
  events: [
    { event_seq: 100, event_type: 'finding_submitted', created_at: ts, payload: { finding_id: 'f1', target_cluster_id: 'c2', severity: 'critical', post_seq: 9 } },
    { event_seq: 101, event_type: 'cluster_disposition_updated', created_at: ts, payload: { cluster_id: 'c2', status: 'pending_disposition', post_seq: 10 } },
    { event_seq: 102, event_type: 'cluster_disposition_updated', created_at: ts, payload: { cluster_id: 'c2', status: 'active', post_seq: 11 } },
    { event_seq: 103, event_type: 'cluster_disposition_updated', created_at: ts, payload: { cluster_id: 'c2', status: 'pending_disposition', post_seq: 12 } },
    { event_seq: 104, event_type: 'cluster_verification_updated', created_at: ts, payload: { cluster_id: 'c2', verification_status: 'blocked', open_findings: 1, open_critical: 1, passed_gates: 0, total_gates: 0 } },
  ],
};
const r1 = ctx.window.AgoraHive.computeReplayState(snap, 1, snap.posts); // seq=9 finding
const r2 = ctx.window.AgoraHive.computeReplayState(snap, 2, snap.posts); // seq=10 confirmed
const r3 = ctx.window.AgoraHive.computeReplayState(snap, 3, snap.posts); // seq=11 patch
const r4 = ctx.window.AgoraHive.computeReplayState(snap, 4, snap.posts); // seq=12 final

// fallback_equal_timestamp_no_future_bleed (both tagged AND ambiguous untagged event 104)
assert.strictEqual(r1.clusters.get('c2').status, 'active', 'seq=9 must not pull seq=10 pending_disposition');
assert.notStrictEqual(r1.clusters.get('c2').verificationStatus, 'blocked', 'seq=9 must not include ambiguous untagged event 104');
assert.notStrictEqual(r2.clusters.get('c2').verificationStatus, 'blocked', 'seq=10 must not include ambiguous untagged event 104');
assert.notStrictEqual(r3.clusters.get('c2').verificationStatus, 'blocked', 'seq=11 must not include ambiguous untagged event 104');
// fallback_preserves_prior_post_events
assert.strictEqual(r2.clusters.get('c2').status, 'pending_disposition', 'seq=10 must apply seq=10');
assert.strictEqual(r3.clusters.get('c2').status, 'active', 'seq=11 must apply patch active');
assert.strictEqual(r3.openFindings.size, 1, 'seq=11 must preserve prior seq=9 finding_submitted');
// fallback_final_cutoff_matches_last_event
assert.strictEqual(r4.clusters.get('c2').status, 'pending_disposition', 'seq=12 final must include trailing state');
assert.strictEqual(r4.clusters.get('c2').verificationStatus, 'blocked', 'seq=12 final must include trailing untagged event');
assert.strictEqual(r4.cutoffEventSeq, 104, 'final fallback cutoffEventSeq must equal last event_seq (104)');
console.log('R4_FALLBACK_OK');
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            input=json.dumps({"hiveJs": str(hive_js)}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("R4_FALLBACK_OK", proc.stdout)

        # Real server annihilation emits cluster_annihilated WITH tombstone post_seq.
        from server.verification_engine import annihilate_cluster

        sid = self.svc.call_tool("agora_session_create", {"title": "AnnihPostSeq", "allow_adversarial": True})["structuredContent"]["session_id"]
        c_t = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Doomed"})["structuredContent"]["cluster_id"]
        conn = connect_db(self.svc.db_path)
        try:
            annihilate_cluster(conn, sid, c_t, disposition="archive", reason="test")
            tomb_post = conn.execute("SELECT seq FROM posts WHERE session_id = ? AND post_type = 'tombstone'", (sid,)).fetchone()
            ann_ev = conn.execute("SELECT payload_json FROM events WHERE session_id = ? AND event_type = 'cluster_annihilated'", (sid,)).fetchone()
            self.assertIsNotNone(tomb_post)
            self.assertIsNotNone(ann_ev)
            self.assertEqual(json.loads(ann_ev["payload_json"]).get("post_seq"), tomb_post["seq"])
        finally:
            conn.close()

    def test_r4_concurrent_adjudication_and_nested_worktree_safety(self):
        from server.hive_db import write_transaction
        from server.verification_engine import annihilate_cluster

        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "ConcAdj", "allow_adversarial": True, "elimination_mode": "manual_approval"},
        )["structuredContent"]["session_id"]
        c1 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Red", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Blue", "posture_mode": "adversarial"})["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool("agora_agent_register", {"session_id": sid, "cluster_id": c1, "display_name": "R", "provider_id": "agy-native", "model_id": "gemini-helium-high"})["structuredContent"]["agent"]["agent_id"]

        for terminal_verdict in ("resolved", "dismissed"):
            conn_a = connect_db(self.svc.db_path)
            conn_b = connect_db(self.svc.db_path)
            try:
                fnd = submit_finding(conn_a, sid, c2, "fatal_flaw", "poc", reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical")
                fid = fnd["finding_id"]
                posts_before = conn_a.execute("SELECT COUNT(*) AS c FROM posts WHERE session_id = ?", (sid,)).fetchone()["c"]
                evs_before = conn_a.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = ?", (sid,)).fetchone()["c"]

                # First connection commits terminal verdict.
                adjudicate_finding(conn_a, fid, "arbiter_a", terminal_verdict, severity="critical")
                # Second independent connection tries to reopen as confirmed -> MUST fail cleanly with zero extra posts/events.
                with self.assertRaisesRegex(ValueError, terminal_verdict):
                    adjudicate_finding(conn_b, fid, "arbiter_b", "confirmed", severity="critical")

                status_after = conn_b.execute("SELECT status FROM findings WHERE finding_id = ?", (fid,)).fetchone()["status"]
                self.assertEqual(status_after, terminal_verdict)
                posts_after = conn_b.execute("SELECT COUNT(*) AS c FROM posts WHERE session_id = ?", (sid,)).fetchone()["c"]
                evs_after = conn_b.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = ?", (sid,)).fetchone()["c"]
                # Only arbiter_a's ruling post should exist (+1), never arbiter_b's.
                self.assertEqual(posts_after - posts_before, 1)
                self.assertGreater(evs_after, evs_before)
                rej_evs = conn_b.execute(
                    "SELECT COUNT(*) AS c FROM events WHERE session_id = ? AND event_type = 'finding_adjudicated' AND json_extract(payload_json, '$.arbiter_id') = 'arbiter_b'",
                    (sid,),
                ).fetchone()["c"]
                self.assertEqual(rej_evs, 0)
            finally:
                conn_a.close()
                conn_b.close()

        # Verify nested transaction refuses purge_worktree so rollback never deletes files on disk.
        wt_dir = Path(self.tmp.name) / "worktrees" / "nested_wt"
        wt_dir.mkdir(parents=True)
        sentinel = wt_dir / "keep.txt"
        sentinel.write_text("KEEP_ME", encoding="utf-8")
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute("UPDATE clusters SET workspace_path = ? WHERE cluster_id = ?", (str(wt_dir), c2))
            with self.assertRaisesRegex(RuntimeError, "uncommitted outer transaction"):
                with write_transaction(conn):
                    annihilate_cluster(conn, sid, c2, disposition="purge_worktree", plugin_data_dir=self.tmp.name)
            self.assertTrue(sentinel.exists(), "Worktree file must survive nested rollback!")
            self.assertNotEqual(
                conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"],
                "annihilated",
            )
        finally:
            conn.close()

    def test_r4_run_shell_workspace_boundary_guards(self):
        ws = Path(self.tmp.name) / "shell_ws"
        ws.mkdir()
        # Isolated workspace mode disables run_shell.
        iso = _execute_local_tool("run_shell", {"command": "echo hi"}, ws, {"shell_exec": True, "workspace_isolated": True})
        self.assertIn("disabled in isolated workspace mode", iso)
        # Revoked workspace_write disables run_shell.
        ro = _execute_local_tool("run_shell", {"command": "echo hi"}, ws, {"shell_exec": True, "workspace_write": False})
        self.assertIn("requires workspace_write permission", ro)
        # Missing/invalid workspace root rejected before execution.
        missing = Path(self.tmp.name) / "does_not_exist_dir"
        inv = _execute_local_tool("run_shell", {"command": "echo hi"}, missing, {"shell_exec": True})
        self.assertIn("invalid or missing workspace root", inv)

    def test_session_bootstrap_atomic_single_probe_and_rollback(self):
        from server.providers.base import ModelInfo, ProviderStatus

        probe_calls: list[str] = []

        class _CountingAdapter:
            provider_id = "agy-native"
            display_name = "AGY Native"

            def probe(self, config, enabled=True):
                probe_calls.append("agy-native")
                return ProviderStatus(
                    provider_id="agy-native",
                    display_name="AGY Native",
                    status="connected",
                    enabled=enabled,
                    models=[ModelInfo(provider_id="agy-native", model_id="gemini-helium-high", display_name="Helium")],
                    capabilities={"can_read_workspace": True, "can_edit_workspace": True},
                )

        from server.providers.registry import ProviderRegistry

        orig_reg = self.svc.registry
        self.svc.registry = ProviderRegistry([_CountingAdapter()])
        try:
            # 4 clusters, 4 teams, 17 agents (4*4 + 1 neutral arbiter), 6 relations, opening post
            clusters = []
            for name in ("Java", "Kotlin", "Rust", "Go"):
                clusters.append(
                    {
                        "name": name,
                        "mission": f"Defend {name}",
                        "posture_mode": "rival",
                        "teams": [
                            {
                                "name": f"{name} Team",
                                "members": [
                                    {"display_name": f"{name}Lead", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                                    {"display_name": f"{name}A", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                                    {"display_name": f"{name}B", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                                    {"display_name": f"{name}C", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                                ],
                            }
                        ],
                    }
                )
            relations = [
                {"source": "Java", "target": "Kotlin", "relation": "rival"},
                {"source": "Java", "target": "Rust", "relation": "hostile"},
                {"source": "Java", "target": "Go", "relation": "rival"},
                {"source": "Kotlin", "target": "Rust", "relation": "rival"},
                {"source": "Kotlin", "target": "Go", "relation": "hostile"},
                {"source": "Rust", "target": "Go", "relation": "hostile"},
            ]
            res = self.svc.call_tool(
                "agora_session_bootstrap",
                {
                    "title": "4-Way Bootstrap Bench",
                    "preset": "nway_competition",
                    "clusters": clusters,
                    "relations": relations,
                    "agents": [{"display_name": "NeutralArbiter", "role": "arbiter", "provider_id": "agy-native", "model_id": "gemini-helium-high"}],
                    "opening_post": "Arena opened!",
                },
            )
            self.assertFalse(res["isError"], res["content"][0]["text"])
            sc = res["structuredContent"]
            self.assertEqual(len(sc["clusters"]), 4)
            self.assertEqual(len(sc["teams"]), 4)
            self.assertEqual(len(sc["agents"]), 17)
            self.assertEqual(len(sc["relations"]), 6)
            self.assertEqual(sc["opening_post_seq"], 1)
            self.assertTrue(all("compiled_prompt" in a for a in sc["agents"]))
            # Must probe unique provider ONCE, NOT 17 times!
            self.assertEqual(probe_calls, ["agy-native"])

            # Atomic rollback: invalid model on one agent must leave ZERO new session rows.
            bad = self.svc.call_tool(
                "agora_session_bootstrap",
                {
                    "session_id": "sess_should_not_exist",
                    "title": "Rollback Test",
                    "clusters": [{"name": "C1", "members": [{"display_name": "Ok", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]}],
                    "agents": [{"display_name": "Bad", "provider_id": "agy-native", "model_id": "nonexistent-model"}],
                },
            )
            self.assertTrue(bad["isError"])
            conn = connect_db(self.svc.db_path)
            try:
                cnt = conn.execute("SELECT COUNT(*) AS c FROM sessions WHERE session_id = 'sess_should_not_exist'").fetchone()["c"]
                self.assertEqual(cnt, 0)
            finally:
                conn.close()
        finally:
            self.svc.registry = orig_reg

    def test_probe_all_runs_in_parallel(self):
        import time
        from server.providers.base import ProviderStatus
        from server.providers.registry import ProviderRegistry

        class _SlowAdapter:
            def __init__(self, pid):
                self.provider_id = pid
                self.display_name = pid

            def probe(self, config, enabled=True):
                time.sleep(0.12)
                return ProviderStatus(provider_id=self.provider_id, display_name=self.display_name, status="connected", enabled=enabled)

        adapters = [_SlowAdapter(f"p{i}") for i in range(4)]
        reg = ProviderRegistry(adapters)
        conn = connect_db(self.svc.db_path)
        try:
            for a in adapters:
                conn.execute(
                    "INSERT OR IGNORE INTO provider_configs (provider_id, enabled, config_json, last_probe_json, updated_at) VALUES (?, 1, '{}', '{}', '2026-01-01T00:00:00Z')",
                    (a.provider_id,),
                )
            t0 = time.perf_counter()
            out = reg.probe_all(conn)
            elapsed = time.perf_counter() - t0
            self.assertEqual(len(out), 4)
            self.assertLess(elapsed, 0.35, f"Expected parallel probe_all < 0.35s, got {elapsed:.3f}s")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

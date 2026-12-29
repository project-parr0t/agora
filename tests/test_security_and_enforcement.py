import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.auth_gate import get_active_grant_status, request_hive_reset, resolve_reset_request
from server.hive_db import connect_db, get_hive_meta
from server.mcp_server import AgoraService
from server.permissions import manage_permissions, resolve_effective_permissions
from server.providers.base import ProviderTurnResult
from server.providers.opencodex_adapter import OpenCodexAdapter


class TestSecurityAndEnforcement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
        self.env = dict(os.environ)
        self.env["PLUGIN_DATA"] = self.tmp.name
        self.env.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_hook(self, payload: dict, env: dict | None = None) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "enforce_agora.py")],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            env=env if env is not None else self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        return json.loads(proc.stdout.decode("utf-8"))

    # --- B1: conversation_id sync across hook, AgoraService, and auth_gate ---

    def test_b1_conversation_id_sync_and_strict_request_binding(self):
        hook_conv = "conv-sync-987"
        res = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": hook_conv,
                "toolCall": {"name": "read_file", "args": {"Path": "/tmp/notes.txt"}},
            }
        )
        self.assertEqual(res["decision"], "allow")

        conn = connect_db(self.svc.db_path)
        try:
            self.assertEqual(get_hive_meta(conn, "active_conversation_id", ""), hook_conv)
        finally:
            conn.close()

        # Without ANTIGRAVITY_CONVERSATION_ID env var, AgoraService resolves the hook-persisted ID.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            self.assertEqual(self.svc._default_conversation_id(), hook_conv)
            self.assertEqual(self.svc._default_conversation_id("explicit-conv"), "explicit-conv")

            # Create a reset ticket under hook_conv; approve via app UI without passing conversation_id.
            ticket = self.svc.call_tool(
                "agora_hive_reset",
                {"confirm_request_only": True, "reason": "sync test"},
            )
            self.assertFalse(ticket["isError"])
            req_id = ticket["structuredContent"]["request_id"]
            self.assertEqual(ticket["structuredContent"]["conversation_id"], hook_conv)

            approved = self.svc.call_tool(
                "agora_app_resolve_reset",
                {"request_id": req_id, "scope": "one_time"},
            )
            self.assertFalse(approved["isError"])
            self.assertEqual(approved["structuredContent"]["conversation_id"], hook_conv)

        # Hook check for the same conversation now sees the active one_time grant and allows reset.
        hook_allow = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": hook_conv,
                "lastUserInput": "summarize",
                "toolCall": {"name": "agora_hive_reset", "args": {}},
            }
        )
        self.assertEqual(hook_allow["decision"], "allow")

        # Hook check for a DIFFERENT conversation MUST still deny!
        hook_deny = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-other-000",
                "lastUserInput": "summarize",
                "toolCall": {"name": "agora_hive_reset", "args": {}},
            }
        )
        self.assertEqual(hook_deny["decision"], "deny")

        # resolve_reset_request binds strictly to req["conversation_id"] even if caller passes another conv elsewhere.
        conn = connect_db(self.svc.db_path)
        try:
            req2 = request_hive_reset(conn, "conv-bound-A", reason="strict bind")
            resolved = resolve_reset_request(conn, req2["request_id"], "session", granted_via="app_ui")
            self.assertEqual(resolved["conversation_id"], "conv-bound-A")
            self.assertEqual(get_active_grant_status(conn, "conv-bound-A")["mode"], "session")
            self.assertEqual(get_active_grant_status(conn, "conv-bound-B")["mode"], "none")

            # Empty conversation_id on a request row must be rejected.
            conn.execute(
                "INSERT INTO hive_reset_requests (request_id, conversation_id, mode, reason, requested_by, status, created_at) "
                "VALUES ('rst_empty_conv', '', 'snapshot_reset', 'bad', 'test', 'pending', '2026-01-01T00:00:00Z')"
            )
            with self.assertRaises(ValueError):
                resolve_reset_request(conn, "rst_empty_conv", "one_time", granted_via="app_ui")
        finally:
            conn.close()

    # --- B2: PreToolUse fail-closed on exception ---

    def test_b2_pretooluse_fails_closed_on_corrupt_db(self):
        bad_dir = Path(self.tmp.name) / "corrupt_data"
        bad_dir.mkdir()
        (bad_dir / "agora.sqlite3").write_bytes(b"NOT A VALID SQLITE DATABASE" * 16)
        bad_env = dict(self.env)
        bad_env["PLUGIN_DATA"] = str(bad_dir)

        decision = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-corrupt",
                "toolCall": {"name": "agora_hive_reset", "args": {}},
            },
            env=bad_env,
        )
        self.assertEqual(decision["decision"], "deny")
        self.assertIn("FAIL-CLOSED", decision.get("reason", ""))

    def test_b2_pretooluse_fails_closed_on_unwritable_db_path(self):
        # Point PLUGIN_DATA at a regular file so mkdir/sqlite init raises an exception.
        blocker = Path(self.tmp.name) / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        bad_env = dict(self.env)
        bad_env["PLUGIN_DATA"] = str(blocker)

        decision = self._run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-unwritable",
                "toolCall": {"name": "read_file", "args": {"Path": "/tmp/a.txt"}},
            },
            env=bad_env,
        )
        self.assertEqual(decision["decision"], "deny")
        self.assertIn("FAIL-CLOSED", decision.get("reason", ""))

    # --- B3: Dynamic permission enforcement ---

    def test_b3_revoke_board_and_cluster_attack_permissions(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "PermArena", "preset": "cluster_warfare", "allow_adversarial": True},
        )["structuredContent"]["session_id"]
        c_adv = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": sid, "name": "AdvRed", "posture_mode": "adversarial"},
        )["structuredContent"]["cluster_id"]
        c_def = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": sid, "name": "DefBlue", "posture_mode": "collaborative"},
        )["structuredContent"]["cluster_id"]
        t1 = self.svc.call_tool(
            "agora_team_create",
            {"session_id": sid, "cluster_id": c_adv, "name": "Strike"},
        )["structuredContent"]["team_id"]
        a_adv = self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": sid, "cluster_id": c_adv, "team_id": t1,
                "display_name": "Attacker", "provider_id": "agy-native", "model_id": "gemini-helium-high",
            },
        )["structuredContent"]["agent"]["agent_id"]
        a_def = self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": sid, "cluster_id": c_def,
                "display_name": "Defender", "provider_id": "agy-native", "model_id": "gemini-helium-high",
            },
        )["structuredContent"]["agent"]["agent_id"]

        # Adversarial cluster defaults grant cluster_attack=True before revocation; collaborative defaults False.
        conn = connect_db(self.svc.db_path)
        try:
            self.assertTrue(resolve_effective_permissions(conn, a_adv)["effective"]["cluster_attack"])
            self.assertFalse(resolve_effective_permissions(conn, a_def)["effective"]["cluster_attack"])
        finally:
            conn.close()

        # Before revocation, attack succeeds.
        ok_atk = self.svc.call_tool(
            "agora_cluster_attack",
            {
                "session_id": sid, "attacker_cluster_id": c_adv, "target_cluster_id": c_def,
                "attacker_agent_id": a_adv, "attack_type": "counterexample", "evidence": "edge case x=-1",
            },
        )
        self.assertFalse(ok_atk["isError"])

        # Revoke cluster_attack on agent -> agora_cluster_attack MUST return PERMISSION_DENIED.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "agent", a_adv, "revoke", {"cluster_attack": False})
        finally:
            conn.close()
        denied_atk = self.svc.call_tool(
            "agora_cluster_attack",
            {
                "session_id": sid, "attacker_cluster_id": c_adv, "target_cluster_id": c_def,
                "attacker_agent_id": a_adv, "attack_type": "exploit_poc", "evidence": "should fail",
            },
        )
        self.assertTrue(denied_atk["isError"])
        self.assertEqual(denied_atk["structuredContent"]["error"], "PERMISSION_DENIED")

        # Also test cluster-level revocation without attacker_agent_id.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "cluster", c_adv, "revoke", {"cluster_attack": False})
        finally:
            conn.close()
        denied_cls_atk = self.svc.call_tool(
            "agora_cluster_attack",
            {
                "session_id": sid, "attacker_cluster_id": c_adv, "target_cluster_id": c_def,
                "attack_type": "exploit_poc", "evidence": "cluster revoked",
            },
        )
        self.assertTrue(denied_cls_atk["isError"])
        self.assertEqual(denied_cls_atk["structuredContent"]["error"], "PERMISSION_DENIED")

        # Revoke board_mention_team -> mentioning @team:<id> fails with PERMISSION_DENIED.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "agent", a_adv, "revoke", {"board_mention_team": False})
        finally:
            conn.close()
        denied_tm = self.svc.call_tool(
            "agora_post",
            {"session_id": sid, "author_agent_id": a_adv, "body": f"Ping @team:{t1}"},
        )
        self.assertTrue(denied_tm["isError"])
        self.assertEqual(denied_tm["structuredContent"]["error"], "PERMISSION_DENIED")

        # Revoke board_mention_cluster -> mentioning @cluster:<id> fails with PERMISSION_DENIED.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "agent", a_adv, "revoke", {"board_mention_cluster": False})
        finally:
            conn.close()
        denied_cm = self.svc.call_tool(
            "agora_post",
            {"session_id": sid, "author_agent_id": a_adv, "body": f"Ping @cluster:{c_def}"},
        )
        self.assertTrue(denied_cm["isError"])
        self.assertEqual(denied_cm["structuredContent"]["error"], "PERMISSION_DENIED")

        # Plain post still succeeds while board_post is True.
        ok_plain = self.svc.call_tool(
            "agora_post",
            {"session_id": sid, "author_agent_id": a_adv, "body": "Just a status note"},
        )
        self.assertFalse(ok_plain["isError"])

        # Revoke board_post -> ANY post by agent fails with PERMISSION_DENIED.
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, sid, "agent", a_adv, "revoke", {"board_post": False})
        finally:
            conn.close()
        denied_post = self.svc.call_tool(
            "agora_post",
            {"session_id": sid, "author_agent_id": a_adv, "body": "Blocked post"},
        )
        self.assertTrue(denied_post["isError"])
        self.assertEqual(denied_post["structuredContent"]["error"], "PERMISSION_DENIED")

    # --- B4: Private #team: room isolation ---

    def test_b4_private_team_room_isolation_in_read_board_and_external_dispatch(self):
        sid = self.svc.call_tool("agora_session_create", {"title": "SecretRoom"})["structuredContent"]["session_id"]
        t_priv = self.svc.call_tool(
            "agora_team_create",
            {"session_id": sid, "name": "VaultTeam", "private_room_enabled": True},
        )["structuredContent"]["team_id"]
        t_open = self.svc.call_tool(
            "agora_team_create",
            {"session_id": sid, "name": "OpenTeam", "private_room_enabled": False},
        )["structuredContent"]["team_id"]

        member = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "team_id": t_priv, "display_name": "Insider", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        coord = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Coord", "role": "coordinator", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        outsider = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "team_id": t_open, "display_name": "Outsider", "provider_id": "opencodex", "model_id": "mock-m", "skip_model_check": True},
        )["structuredContent"]["agent"]["agent_id"]
        ext_insider = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "team_id": t_priv, "display_name": "ExtInsider", "provider_id": "opencodex", "model_id": "mock-m", "skip_model_check": True},
        )["structuredContent"]["agent"]["agent_id"]

        secret_body = "TOP_SECRET_CIPHER_KEY_42"
        open_body = "PUBLIC_TEAM_NOTE_99"
        self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#team:{t_priv}", "author_agent_id": member, "body": secret_body})
        self.svc.call_tool("agora_post", {"session_id": sid, "channel": f"#team:{t_open}", "author_agent_id": outsider, "body": open_body})

        # Outsider reading all channels MUST NOT see secret_body, but sees open_body.
        out_all = self.svc.call_tool("agora_read_board", {"session_id": sid, "viewer_agent_id": outsider})
        self.assertFalse(out_all["isError"])
        out_bodies = [p["body"] for p in out_all["structuredContent"]["posts"]]
        self.assertNotIn(secret_body, out_bodies)
        self.assertIn(open_body, out_bodies)

        # Outsider explicitly requesting private room MUST get PERMISSION_DENIED.
        out_direct = self.svc.call_tool(
            "agora_read_board",
            {"session_id": sid, "channel": f"#team:{t_priv}", "viewer_agent_id": outsider},
        )
        self.assertTrue(out_direct["isError"])
        self.assertEqual(out_direct["structuredContent"]["error"], "PERMISSION_DENIED")

        # Outsider requesting by team name MUST also get PERMISSION_DENIED.
        out_by_name = self.svc.call_tool(
            "agora_read_board",
            {"session_id": sid, "channel": "#team:VaultTeam", "viewer_agent_id": outsider},
        )
        self.assertTrue(out_by_name["isError"])
        self.assertEqual(out_by_name["structuredContent"]["error"], "PERMISSION_DENIED")

        # Member and coordinator DO see the secret post.
        for viewer in (member, coord):
            res = self.svc.call_tool(
                "agora_read_board",
                {"session_id": sid, "channel": f"#team:{t_priv}", "viewer_agent_id": viewer},
            )
            self.assertFalse(res["isError"])
            self.assertEqual([p["body"] for p in res["structuredContent"]["posts"]], [secret_body])

        # External dispatch context MUST exclude secret_body for outsider, include for insider.
        captured_prompts: dict[str, str] = {}

        def _fake_turn(**kwargs):
            key = "insider" if "Insider" in kwargs["system_prompt"] or "ExtInsider" in kwargs["system_prompt"] else "outsider"
            captured_prompts[key] = kwargs["user_prompt"]
            return ProviderTurnResult(
                ok=True, provider_id="opencodex", requested_model="mock-m", reported_model="mock-m",
                text=f"ack-{key}", input_tokens=1, output_tokens=1,
            )

        with mock.patch.object(
            self.svc.registry,
            "assert_model_available",
            return_value={"status": "connected", "capabilities": {}},
        ), mock.patch.object(OpenCodexAdapter, "run_turn", side_effect=_fake_turn):
            conn = connect_db(self.svc.db_path)
            try:
                self.svc.registry.dispatch_external_agents(
                    conn, sid, [outsider], "check updates", self.svc.receipts_dir, auto_post=False
                )
                self.svc.registry.dispatch_external_agents(
                    conn, sid, [ext_insider], "check updates", self.svc.receipts_dir, auto_post=False
                )
            finally:
                conn.close()

        self.assertNotIn(secret_body, captured_prompts["outsider"])
        self.assertIn(open_body, captured_prompts["outsider"])
        self.assertIn(secret_body, captured_prompts["insider"])


if __name__ == "__main__":
    unittest.main()

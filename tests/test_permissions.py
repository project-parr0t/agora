import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import connect_db
from server.mcp_server import AgoraService
from server.expert_system import NON_CODING_ROLES
from server.permissions import EXPERT_NON_CODING_ROLES, PermissionErrorAgora, manage_permissions, resolve_effective_permissions


class TestPermissions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
        self.sid = self.svc.call_tool("agora_session_create", {"title": "Perm Test"})["structuredContent"]["session_id"]
        self.cid = self.svc.call_tool("agora_cluster_create", {"session_id": self.sid, "name": "C1"})["structuredContent"]["cluster_id"]
        self.tid = self.svc.call_tool("agora_team_create", {"session_id": self.sid, "cluster_id": self.cid, "name": "T1"})["structuredContent"]["team_id"]
        self.aid = self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": self.sid,
                "cluster_id": self.cid,
                "team_id": self.tid,
                "display_name": "Dev",
                "provider_id": "agy-native",
                "model_id": "gemini-helium-high",
            },
        )["structuredContent"]["agent"]["agent_id"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_option_b_workspace_write_default_true(self):
        conn = connect_db(self.svc.db_path)
        try:
            eff = resolve_effective_permissions(conn, self.aid)["effective"]
            self.assertTrue(eff["workspace_write"])
            self.assertTrue(eff["workspace_read"])
            self.assertFalse(eff["shell_exec"])
        finally:
            conn.close()

    def test_inheritance_and_dynamic_custom_crud(self):
        conn = connect_db(self.svc.db_path)
        try:
            manage_permissions(conn, self.sid, "cluster", self.cid, "grant", {"shell_exec": True})
            manage_permissions(conn, self.sid, "team", self.tid, "create_custom", {"deploy_staging": True, "max_files": 5})
            manage_permissions(conn, self.sid, "agent", self.aid, "revoke", {"workspace_write": False})

            eff = resolve_effective_permissions(conn, self.aid)["effective"]
            self.assertTrue(eff["shell_exec"])
            self.assertFalse(eff["workspace_write"])
            self.assertTrue(eff["custom"]["deploy_staging"])
            self.assertEqual(eff["custom"]["max_files"], 5)

            manage_permissions(conn, self.sid, "team", self.tid, "delete_custom", {"deploy_staging": True})
            eff2 = resolve_effective_permissions(conn, self.aid)["effective"]
            self.assertNotIn("deploy_staging", eff2["custom"])

            # Safety floor rejects custom keys trying to override hive reset / DB hooks
            for forbidden in (
                "override_hive_reset",
                "allow_reset_grant",
                "grant_reset_grant",
                "grant_reset_grant_audit",
                "grant_hive_reset",
                "skip_safety_floor",
                "bypass_approval_gate",
                "bypass_approval_gate_v2",
                "disable_mcp_gate",
                "disable_db_lock",
            ):
                with self.assertRaises(PermissionErrorAgora, msg=forbidden):
                    manage_permissions(conn, self.sid, "agent", self.aid, "create_custom", {forbidden: True})

            # Benign metadata names are NOT blocked by overly broad substring checks.
            for benign in (
                "hive_reset_audit",
                "reset_grant_audit",
                "allow_custom_metric",
                "allow_hook_metrics",
                "db_read_cache",
                "skip_cache",
                "grant_staging_deploy",
                "hook_metrics",
                "disable_feedback",
            ):
                manage_permissions(conn, self.sid, "agent", self.aid, "create_custom", {benign: True})

            # Malformed custom containers & empty custom dicts are rejected before any mutation.
            for act in ("grant", "revoke", "set", "create_custom", "delete_custom"):
                with self.assertRaises(PermissionErrorAgora, msg=f"{act}:non-dict"):
                    manage_permissions(conn, self.sid, "agent", self.aid, act, {"custom": "bad"})
                with self.assertRaises(PermissionErrorAgora, msg=f"{act}:empty"):
                    manage_permissions(conn, self.sid, "agent", self.aid, act, {"custom": {}})

            # Revoke/delete_custom normalize whitespace and reject reserved/empty keys.
            manage_permissions(conn, self.sid, "agent", self.aid, "revoke", {"  hook_metrics  ": True})
            eff3 = resolve_effective_permissions(conn, self.aid)["effective"]
            self.assertFalse(eff3["custom"]["hook_metrics"])
            self.assertNotIn("  hook_metrics  ", eff3["custom"])
            with self.assertRaises(PermissionErrorAgora):
                manage_permissions(conn, self.sid, "agent", self.aid, "revoke", {"override_hive_reset": True})
            with self.assertRaises(PermissionErrorAgora):
                manage_permissions(conn, self.sid, "agent", self.aid, "delete_custom", {"   ": True})
        finally:
            conn.close()

    def test_expert_non_coding_roles_ssot_and_defaults(self):
        self.assertEqual(EXPERT_NON_CODING_ROLES, NON_CODING_ROLES)
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "ExpertPermSSOT", "preset": "expert_system", "goal": "Verify non-coding defaults"},
        )["structuredContent"]["session_id"]
        c_mgmt = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Mgmt"})["structuredContent"]["cluster_id"]
        c_audit = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Audit"})["structuredContent"]["cluster_id"]
        conn = connect_db(self.svc.db_path)
        try:
            for role, cid in (
                ("pm", c_mgmt),
                ("manager", c_mgmt),
                ("auditor", c_audit),
                ("audit_lead", c_audit),
                ("audit_reviewer", c_audit),
            ):
                aid = self.svc.call_tool(
                    "agora_agent_register",
                    {
                        "session_id": sid,
                        "cluster_id": cid,
                        "display_name": role,
                        "role": role,
                        "provider_id": "agy-native",
                        "model_id": "gemini-helium-high",
                    },
                )["structuredContent"]["agent"]["agent_id"]
                res = resolve_effective_permissions(conn, aid, session_id=sid)
                self.assertFalse(res["effective"]["workspace_write"], msg=f"{role} must default to read-only")
                self.assertEqual(res["sources"]["workspace_write"], f"expert_role_default:{role}")

            # Coding worker remains writable by default, and player-coach overrides non-coding default.
            dev_id = self.svc.call_tool(
                "agora_agent_register",
                {"session_id": sid, "cluster_id": c_mgmt, "display_name": "Dev", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
            )["structuredContent"]["agent"]["agent_id"]
            self.assertTrue(resolve_effective_permissions(conn, dev_id, session_id=sid)["effective"]["workspace_write"])

            pc_id = self.svc.call_tool(
                "agora_agent_register",
                {"session_id": sid, "cluster_id": c_mgmt, "display_name": "PM-PC", "role": "pm", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
            )["structuredContent"]["agent"]["agent_id"]
            self.svc.call_tool(
                "agora_expert_assign_role",
                {"session_id": sid, "agent_id": pc_id, "role": "pm", "department_cluster_id": c_mgmt, "is_player_coach": True},
            )
            self.assertTrue(resolve_effective_permissions(conn, pc_id, session_id=sid)["effective"]["workspace_write"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

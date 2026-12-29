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
from server.permissions import PermissionErrorAgora, manage_permissions, resolve_effective_permissions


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
            with self.assertRaises(PermissionErrorAgora):
                manage_permissions(conn, self.sid, "agent", self.aid, "create_custom", {"override_hive_reset": True})
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

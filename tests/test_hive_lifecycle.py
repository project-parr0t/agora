import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.auth_gate import (
    execute_hive_reset,
    get_active_grant_status,
    request_hive_reset,
    resolve_reset_request,
    revoke_session_grants,
)
from server.hive_db import connect_db
from server.mcp_server import AgoraService


class TestHiveLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_session(self):
        res = self.svc.call_tool("agora_session_create", {"title": "Alpha Session", "goal": "Test lifecycle"})
        self.assertFalse(res["isError"])
        sid = res["structuredContent"]["session_id"]
        self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": sid,
                "display_name": "Worker1",
                "provider_id": "agy-native",
                "model_id": "gemini-helium-high",
                "runtime_handle": "conv-w1",
            },
        )
        self.svc.call_tool("agora_post", {"session_id": sid, "body": "Hello board"})
        return sid

    def test_reset_blocked_without_grant(self):
        self._seed_session()
        res = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="c1", reason="wipe")
        self.assertEqual(res["status"], "APPROVAL_REQUIRED")
        self.assertTrue(res["request_id"].startswith("rst_"))

        conn = connect_db(self.svc.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()["c"]
            self.assertEqual(count, 1)
        finally:
            conn.close()

    def test_one_time_grant_consumed_atomically(self):
        self._seed_session()
        conn = connect_db(self.svc.db_path)
        try:
            req = request_hive_reset(conn, "c1", mode="snapshot_reset", reason="one shot")
            resolve_reset_request(conn, req["request_id"], "one_time", granted_via="app_ui")
        finally:
            conn.close()

        r1 = execute_hive_reset(
            self.svc.db_path, self.svc.backup_dir, conversation_id="c1", request_id=req["request_id"], reason="first"
        )
        self.assertEqual(r1["status"], "RESET_COMPLETE")
        self.assertEqual(r1["grant_scope"], "one_time")
        self.assertEqual(r1["agy_handles_to_kill"], ["conv-w1"])
        self.assertTrue(Path(r1["snapshot_path"]).is_file())

        # Second reset must be blocked again!
        self._seed_session()
        r2 = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="c1", reason="second")
        self.assertEqual(r2["status"], "APPROVAL_REQUIRED")

    def test_session_grant_isolated_and_revokable(self):
        self._seed_session()
        conn = connect_db(self.svc.db_path)
        try:
            req = request_hive_reset(conn, "conv-A", reason="allow session")
            resolve_reset_request(conn, req["request_id"], "session", granted_via="app_ui")
        finally:
            conn.close()

        # Different conversation MUST be denied
        other = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="conv-B", reason="sneak")
        self.assertEqual(other["status"], "APPROVAL_REQUIRED")

        # Same conversation allowed repeatedly
        r1 = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="conv-A", reason="first")
        self.assertEqual(r1["status"], "RESET_COMPLETE")
        self._seed_session()
        r2 = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="conv-A", reason="second")
        self.assertEqual(r2["status"], "RESET_COMPLETE")

        # Revoke blocks future resets
        conn = connect_db(self.svc.db_path)
        try:
            rev = revoke_session_grants(conn, "conv-A")
            self.assertEqual(rev["revoked_count"], 1)
            self.assertEqual(get_active_grant_status(conn, "conv-A")["mode"], "none")
        finally:
            conn.close()
        self._seed_session()
        r3 = execute_hive_reset(self.svc.db_path, self.svc.backup_dir, conversation_id="conv-A", reason="after revoke")
        self.assertEqual(r3["status"], "APPROVAL_REQUIRED")

    def test_session_close_and_clear(self):
        sid = self._seed_session()
        clr = self.svc.call_tool("agora_session_clear", {"session_id": sid, "scope": "board_only"})
        self.assertFalse(clr["isError"])
        self.assertTrue(Path(clr["structuredContent"]["snapshot_path"]).is_file())
        posts = self.svc.call_tool("agora_read_board", {"session_id": sid})["structuredContent"]["posts"]
        self.assertEqual(len(posts), 0)

        cls = self.svc.call_tool("agora_session_close", {"session_id": sid, "summary": "Done"})
        self.assertFalse(cls["isError"])
        self.assertEqual(cls["structuredContent"]["agy_handles_to_kill"], ["conv-w1"])
        # Posting to closed session must fail
        blocked = self.svc.call_tool("agora_post", {"session_id": sid, "body": "late message"})
        self.assertTrue(blocked["isError"])

    def test_create_hive_backup_closes_src_when_dest_connect_fails(self):
        import sqlite3
        from unittest import mock
        from server.hive_db import create_hive_backup

        fake_src = mock.MagicMock()

        def fake_connect(path, timeout=10.0):
            if "hive-epoch-" in str(path):
                raise sqlite3.OperationalError("dest open failed")
            return fake_src

        with mock.patch("server.hive_db.sqlite3.connect", side_effect=fake_connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "dest open failed"):
                create_hive_backup(self.svc.db_path, self.svc.backup_dir, 1)
        fake_src.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

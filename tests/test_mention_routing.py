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
from server.topology import compute_wakeup_plan, parse_mentions, post_message, verify_nway_panel


class TestMentionRouting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
        self.sid = self.svc.call_tool("agora_session_create", {"title": "3-Way", "max_concurrent_active": 2})["structuredContent"]["session_id"]
        self.c1 = self.svc.call_tool("agora_cluster_create", {"session_id": self.sid, "name": "A", "dispatch_policy": "lead_only"})["structuredContent"]["cluster_id"]
        self.c2 = self.svc.call_tool("agora_cluster_create", {"session_id": self.sid, "name": "B", "dispatch_policy": "lead_only"})["structuredContent"]["cluster_id"]
        self.c3 = self.svc.call_tool("agora_cluster_create", {"session_id": self.sid, "name": "C", "dispatch_policy": "lead_only"})["structuredContent"]["cluster_id"]
        self.t1 = self.svc.call_tool("agora_team_create", {"session_id": self.sid, "cluster_id": self.c1, "name": "T1", "mention_policy": "all"})["structuredContent"]["team_id"]
        self.svc.call_tool("agora_cluster_set_relation", {"session_id": self.sid, "source_cluster_id": self.c1, "target_cluster_id": self.c2, "relation": "collaborative"})
        self.svc.call_tool("agora_cluster_set_relation", {"session_id": self.sid, "source_cluster_id": self.c1, "target_cluster_id": self.c3, "relation": "hostile"})
        self.svc.call_tool("agora_cluster_set_relation", {"session_id": self.sid, "source_cluster_id": self.c2, "target_cluster_id": self.c3, "relation": "hostile"})

        def reg(cid, tid, name, role="worker"):
            return self.svc.call_tool(
                "agora_agent_register",
                {"session_id": self.sid, "cluster_id": cid, "team_id": tid, "display_name": name, "role": role, "provider_id": "agy-native", "model_id": "gemini-helium-high"},
            )["structuredContent"]["agent"]["agent_id"]

        self.a1 = reg(self.c1, self.t1, "A-Lead", "cluster_lead")
        self.a2 = reg(self.c1, self.t1, "A-Dev", "worker")
        self.b1 = reg(self.c2, None, "B-Lead", "cluster_lead")
        self.c1_lead = reg(self.c3, None, "C-Lead", "cluster_lead")

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_and_route_mentions(self):
        parsed = parse_mentions(f"Ping @team:{self.t1} @allies @opponents and check #12")
        kinds = [m["kind"] for m in parsed]
        self.assertEqual(kinds, ["team", "allies", "opponents"])

        conn = connect_db(self.svc.db_path)
        try:
            res = post_message(conn, self.sid, "#public", self.a1, "agent", f"@allies sync and @opponents respond")
            targets = {m["target_agent_id"] for m in res["mentions"]}
            self.assertEqual(targets, {self.b1, self.c1_lead})

            # Fair N-way round-robin capped at max_concurrent_active=2
            plan = compute_wakeup_plan(conn, self.sid)
            self.assertEqual(plan["available_slots"], 2)
            self.assertEqual(len(plan["agy_native_wakeups"]), 2)

            # Directed cycle across 3 clusters => COMPLETE
            post_message(conn, self.sid, "#public", self.b1, "agent", f"@cluster:{self.c3} check")
            post_message(conn, self.sid, "#public", self.c1_lead, "agent", f"@cluster:{self.c1} reply")
            ver = verify_nway_panel(conn, self.sid)
            self.assertEqual(ver["status"], "COMPLETE")
            self.assertTrue(ver["strongly_connected"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

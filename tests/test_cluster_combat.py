import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.combat_engine import adjudicate_attack, annihilate_cluster, cast_elimination_vote, submit_cluster_attack, submit_cluster_defense
from server.hive_db import connect_db
from server.mcp_server import AgoraService


class TestClusterCombat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _setup_arena(self, elimination_mode: str, allow_adversarial: bool = True, ws_a: str = ""):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "Arena", "preset": "cluster_warfare", "allow_adversarial": allow_adversarial, "elimination_mode": elimination_mode},
        )["structuredContent"]["session_id"]
        c1 = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": sid, "name": "Red", "posture_mode": "adversarial", "workspace_path": ws_a, "max_integrity_hp": 100},
        )["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": sid, "name": "Blue", "posture_mode": "adversarial", "max_integrity_hp": 100},
        )["structuredContent"]["cluster_id"]
        a1 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c1, "display_name": "R1", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high", "runtime_handle": "conv-r1"},
        )["structuredContent"]["agent"]["agent_id"]
        a2 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c2, "display_name": "B1", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high", "runtime_handle": "conv-b1"},
        )["structuredContent"]["agent"]["agent_id"]
        a3 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c2, "display_name": "B2", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        return sid, c1, c2, a1, a2, a3

    def test_evidence_ko_and_invalid_backfire(self):
        sid, c1, c2, a1, a2, _ = self._setup_arena("evidence_ko")
        conn = connect_db(self.svc.db_path)
        try:
            atk = submit_cluster_attack(conn, sid, c1, c2, a1, "counterexample", "Input x=0 crashes handler")
            submit_cluster_defense(conn, atk["attack_id"], a2, "Guarded on line 14")
            ver = adjudicate_attack(conn, atk["attack_id"], "arbiter", "invalid", damage=20, rationale="Unreproduced claim")
            self.assertEqual(ver["verdict"], "invalid")
            red_hp = conn.execute("SELECT integrity_hp FROM clusters WHERE cluster_id = ?", (c1,)).fetchone()["integrity_hp"]
            self.assertEqual(red_hp, 80)

            ko_atk = submit_cluster_attack(conn, sid, c1, c2, a1, "exploit_poc", "Verified crash PoC")
            ko_ver = adjudicate_attack(conn, ko_atk["attack_id"], "arbiter", "knockout", rationale="Confirmed crash")
            self.assertEqual(ko_ver["annihilation"]["status"], "ANNIHILATED")
            blue_st = conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"]
            self.assertEqual(blue_st, "annihilated")
        finally:
            conn.close()

    def test_manual_approval_mode_queues_instead_of_auto_kill(self):
        sid, c1, c2, a1, _, _ = self._setup_arena("manual_approval")
        conn = connect_db(self.svc.db_path)
        try:
            atk = submit_cluster_attack(conn, sid, c1, c2, a1, "fatal_flaw", "Fatal flaw verified")
            ver = adjudicate_attack(conn, atk["attack_id"], "arbiter", "knockout", rationale="Lethal")
            self.assertTrue(ver["pending_manual_approval"])
            self.assertIsNone(ver["annihilation"])
            blue_st = conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"]
            self.assertNotEqual(blue_st, "annihilated")
        finally:
            conn.close()

    def test_vote_elimination(self):
        sid, c1, c2, a1, a2, a3 = self._setup_arena("vote_elimination")
        conn = connect_db(self.svc.db_path)
        try:
            cast_elimination_vote(conn, sid, c2, a1, "eliminate", "Missed spec")
            r2 = cast_elimination_vote(conn, sid, c2, a2, "eliminate", "Concede")
            self.assertIsNotNone(r2["annihilation"])
            self.assertEqual(r2["annihilation"]["status"], "ANNIHILATED")
        finally:
            conn.close()

    def test_purge_worktree_refuses_user_repo_outside_temp_root(self):
        external_dir = Path(self.tmp.name) / "user_repo_precious"
        external_dir.mkdir()
        sentinel = external_dir / "keep_me.txt"
        sentinel.write_text("safe", encoding="utf-8")

        sid, c1, _, _, _, _ = self._setup_arena("evidence_ko", ws_a=str(external_dir))
        conn = connect_db(self.svc.db_path)
        try:
            res = annihilate_cluster(conn, sid, c1, disposition="purge_worktree", plugin_data_dir=self.svc.data_dir)
            self.assertEqual(res["disposition_detail"], "purge_skipped_outside_temp_worktrees_root")
            self.assertTrue(sentinel.is_file())
        finally:
            conn.close()

        # Registered temp worktree inside plugin_data_dir/worktrees/ IS purged cleanly.
        temp_wt = self.svc.worktrees_dir / "wt_disposable"
        temp_wt.mkdir(parents=True)
        (temp_wt / "temp.txt").write_text("bye", encoding="utf-8")
        sid2, c2, _, _, _, _ = self._setup_arena("evidence_ko", ws_a=str(temp_wt))
        conn = connect_db(self.svc.db_path)
        try:
            res2 = annihilate_cluster(conn, sid2, c2, disposition="purge_worktree", plugin_data_dir=self.svc.data_dir)
            self.assertTrue(res2["disposition_detail"].startswith("purged_temp_worktree:"))
            self.assertFalse(temp_wt.exists())
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

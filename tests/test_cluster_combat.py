import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.combat_engine import annihilate_cluster, cast_elimination_vote
from server.hive_db import connect_db
from server.mcp_server import AgoraService
from server.verification_engine import adjudicate_finding, respond_to_finding, submit_finding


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
            {"session_id": sid, "name": "Red", "posture_mode": "adversarial", "workspace_path": ws_a},
        )["structuredContent"]["cluster_id"]
        c2 = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": sid, "name": "Blue", "posture_mode": "adversarial"},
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

    def test_evidence_disposition_and_dismissed_zero_penalty(self):
        sid, c1, c2, a1, a2, _ = self._setup_arena("evidence_disposition")
        conn = connect_db(self.svc.db_path)
        try:
            fnd = submit_finding(
                conn, sid, c2, "counterexample", "Input x=0 crashes handler",
                reporter_cluster_id=c1, reporter_agent_id=a1, severity="major",
            )
            respond_to_finding(conn, fnd["finding_id"], a2, "Guarded on line 14", response_type="rebuttal")
            ver = adjudicate_finding(conn, fnd["finding_id"], "arbiter", "dismissed", rationale="Unreproduced claim")
            self.assertEqual(ver["verdict"], "dismissed")
            # Zero backfire penalty on reporter!
            red_row = conn.execute("SELECT status, verification_status FROM clusters WHERE cluster_id = ?", (c1,)).fetchone()
            self.assertEqual(red_row["status"], "active")
            self.assertEqual(red_row["verification_status"], "unverified")

            crit = submit_finding(
                conn, sid, c2, "exploit_poc", "Verified crash PoC",
                reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical",
            )
            # Without trigger_disposition, cluster stays blocked (patchable) rather than dying automatically.
            r1 = adjudicate_finding(conn, crit["finding_id"], "arbiter", "confirmed", severity="critical", rationale="Confirmed crash")
            self.assertIsNone(r1["annihilation"])
            self.assertEqual(r1["verification_status"], "blocked")

            # Explicit patch + resolve restores cluster cleanly.
            respond_to_finding(conn, crit["finding_id"], a2, "Fixed null guard", response_type="patch", patch_ref="commit:abc123")
            r2 = adjudicate_finding(conn, crit["finding_id"], "arbiter", "resolved", rationale="Retest green", verification_ref="test:ok")
            self.assertEqual(r2["verification_status"], "unverified")
            blue_st = conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"]
            self.assertEqual(blue_st, "active")

            # Explicit trigger_disposition=True in evidence_disposition annihilates safely.
            crit2 = submit_finding(
                conn, sid, c2, "fatal_flaw", "Unfixable design flaw",
                reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical",
            )
            r3 = adjudicate_finding(conn, crit2["finding_id"], "arbiter", "confirmed", severity="critical", trigger_disposition=True)
            self.assertEqual(r3["annihilation"]["status"], "ANNIHILATED")
        finally:
            conn.close()

    def test_manual_approval_mode_queues_first_class_pending_disposition(self):
        sid, c1, c2, a1, _, _ = self._setup_arena("manual_approval")
        conn = connect_db(self.svc.db_path)
        try:
            fnd = submit_finding(
                conn, sid, c2, "fatal_flaw", "Fatal flaw verified",
                reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical",
            )
            ver = adjudicate_finding(conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical", rationale="Lethal")
            self.assertTrue(ver["pending_disposition"])
            self.assertIsNone(ver["annihilation"])
            blue_st = conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"]
            self.assertEqual(blue_st, "pending_disposition")
        finally:
            conn.close()

    def test_vote_elimination_never_bypassed_by_adjudication(self):
        sid, c1, c2, a1, a2, _ = self._setup_arena("vote_elimination")
        conn = connect_db(self.svc.db_path)
        try:
            # NC-H1: critical confirmed finding in vote_elimination MUST NOT auto-annihilate!
            fnd = submit_finding(
                conn, sid, c2, "fatal_flaw", "Critical issue",
                reporter_cluster_id=c1, reporter_agent_id=a1, severity="critical",
            )
            ver = adjudicate_finding(
                conn, fnd["finding_id"], "arbiter", "confirmed", severity="critical",
                rationale="Valid critical finding", trigger_disposition=True,
            )
            self.assertIsNone(ver["annihilation"])
            self.assertFalse(ver["pending_disposition"])
            blue_st = conn.execute("SELECT status FROM clusters WHERE cluster_id = ?", (c2,)).fetchone()["status"]
            self.assertEqual(blue_st, "active")

            # Voting reaching quorum DOES annihilate cleanly.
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

        sid, c1, _, _, _, _ = self._setup_arena("evidence_disposition", ws_a=str(external_dir))
        conn = connect_db(self.svc.db_path)
        try:
            res = annihilate_cluster(conn, sid, c1, disposition="purge_worktree", plugin_data_dir=self.svc.data_dir)
            self.assertEqual(res["disposition_detail"], "purge_skipped_outside_temp_worktrees_root")
            self.assertTrue(sentinel.is_file())
        finally:
            conn.close()

        temp_wt = self.svc.worktrees_dir / "wt_disposable"
        temp_wt.mkdir(parents=True)
        (temp_wt / "temp.txt").write_text("bye", encoding="utf-8")
        sid2, c2, _, _, _, _ = self._setup_arena("evidence_disposition", ws_a=str(temp_wt))
        conn = connect_db(self.svc.db_path)
        try:
            res2 = annihilate_cluster(conn, sid2, c2, disposition="purge_worktree", plugin_data_dir=self.svc.data_dir)
            self.assertTrue(res2["disposition_detail"].startswith("purged_temp_worktree:"))
            self.assertFalse(temp_wt.exists())
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

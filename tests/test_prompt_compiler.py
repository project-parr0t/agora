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
from server.prompt_compiler import compile_agent_prompt


class TestPromptCompiler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)
        self.sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "Prompts", "allow_adversarial": True, "elimination_mode": "evidence_disposition"},
        )["structuredContent"]["session_id"]
        self.cid = self.svc.call_tool(
            "agora_cluster_create",
            {"session_id": self.sid, "name": "ClusterAlpha", "mission": "Deliver parser", "posture_mode": "adversarial"},
        )["structuredContent"]["cluster_id"]
        self.tid = self.svc.call_tool(
            "agora_team_create",
            {
                "session_id": self.sid,
                "cluster_id": self.cid,
                "name": "RedTeam",
                "alignment": {"cooperation_style": "skeptical-redteam", "risk_posture": "aggressive"},
            },
        )["structuredContent"]["team_id"]
        self.solo_id = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": self.sid, "display_name": "Solo", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        self.team_only_tid = self.svc.call_tool(
            "agora_team_create",
            {"session_id": self.sid, "name": "StandaloneTeam", "alignment": {"cooperation_style": "consensus"}},
        )["structuredContent"]["team_id"]
        self.team_id_agent = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": self.sid, "team_id": self.team_only_tid, "display_name": "Teammate", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        self.cluster_agent = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": self.sid, "cluster_id": self.cid, "team_id": self.tid, "display_name": "Breaker", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_swarm_team_cluster_prompts_diverge_cleanly(self):
        conn = connect_db(self.svc.db_path)
        try:
            solo = compile_agent_prompt(conn, self.solo_id)
            team = compile_agent_prompt(conn, self.team_id_agent)
            clus = compile_agent_prompt(conn, self.cluster_agent)

            self.assertEqual(solo["topology_kind"], "solo")
            self.assertEqual(team["topology_kind"], "team")
            self.assertEqual(clus["topology_kind"], "cluster+team")

            self.assertIn("Flat Swarm Base", solo["layers"]["L1"])
            self.assertIn("Team Base Charter", team["layers"]["L1"])
            self.assertIn("consensus", team["layers"]["L1"])
            self.assertIn("Cluster Base Doctrine", clus["layers"]["L1"])
            self.assertIn("Adversarial Verification Active", clus["layers"]["L1"])
            self.assertNotIn("HP=", clus["layers"]["L1"])
            self.assertNotIn("integrity_hp", clus["compiled_prompt"])
            self.assertIn("skeptical-redteam", clus["layers"]["L1"])
            self.assertIn("Deliver parser", clus["layers"]["L1"])
        finally:
            conn.close()

    def test_expert_system_pure_orchestration_role_overlays(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "PureOrch", "preset": "expert_system", "goal": "Plan-Audit-Exec"},
        )["structuredContent"]["session_id"]
        c_mgmt = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Management"})["structuredContent"]["cluster_id"]
        c_audit = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Audit"})["structuredContent"]["cluster_id"]
        coord = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "display_name": "Coord", "role": "coordinator", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        pm = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_mgmt, "display_name": "PM", "role": "pm", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        aud = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_audit, "display_name": "Auditor", "role": "auditor", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        conn = connect_db(self.svc.db_path)
        try:
            p_coord = compile_agent_prompt(conn, coord)
            p_pm = compile_agent_prompt(conn, pm)
            p_aud = compile_agent_prompt(conn, aud)
            self.assertIn("Pure Orchestration", p_coord["layers"]["L2"])
            self.assertIn("NEVER author/override Management plans", p_coord["layers"]["L2"])
            self.assertIn("agora_expert_plan_submit", p_pm["layers"]["L2"])
            self.assertIn("explicit artifact_id", p_aud["layers"]["L2"])
            self.assertIn("Pure-Orchestration Governance", p_aud["layers"]["L2"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

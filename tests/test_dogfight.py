import os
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

from server.dogfight import (
    agree_proposal,
    build_dogfight_snapshot,
    concede_fighter,
    reset_dogfight_state,
    verify_dogfight,
)
from server.hive_db import connect_db, init_db, resolve_default_data_dir_info, SCHEMA_VERSION, get_hive_meta
from server.mcp_server import AgoraService


class TestDogfightAndParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _call(self, tool: str, args: dict):
        return self.svc.call_tool(tool, args)

    def _bootstrap_dogfight(self, sid: str = "df-1"):
        res = self._call(
            "agora_session_bootstrap",
            {
                "session_id": sid,
                "title": "JVM vs Rust vs Go",
                "goal": "Argue best backend runtime until conclusion",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "cls-rust",
                        "name": "Rust",
                        "posture_mode": "adversarial",
                        "members": [
                            {"agent_id": "rust-van", "display_name": "RustVanguard", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                            {"agent_id": "rust-def", "display_name": "RustDefender", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                        ],
                    },
                    {
                        "cluster_id": "cls-go",
                        "name": "Go",
                        "posture_mode": "adversarial",
                        "members": [
                            {"agent_id": "go-brk", "display_name": "GoBreaker", "role": "breaker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                        ],
                    },
                    {
                        "cluster_id": "cls-java",
                        "name": "Java",
                        "posture_mode": "adversarial",
                        "members": [
                            {"agent_id": "java-str", "display_name": "JavaStrategist", "role": "strategist", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                        ],
                    },
                ],
                "opening_post": "Brawl begins on #public. Defend your runtime or concede.",
            },
        )
        self.assertFalse(res["isError"], res["content"][0]["text"])
        return res["structuredContent"]

    def test_schema_v4_and_bootstrap_defaults(self):
        self.assertEqual(SCHEMA_VERSION, 5)
        out = self._bootstrap_dogfight("df-schema")
        sess = out["session"]
        self.assertEqual(sess["preset"], "dogfight")
        self.assertEqual(sess["allow_adversarial"], 1)
        self.assertEqual(sess["elimination_mode"], "voluntary_surrender")

        ver = self._call("agora_verify_dogfight", {"session_id": "df-schema"})
        self.assertFalse(ver["isError"])
        data = ver["structuredContent"]
        self.assertEqual(data["status"], "IN_PROGRESS")
        self.assertFalse(data["terminal"])
        self.assertEqual(data["active_factions"], 3)
        self.assertEqual(data["active_fighters"], 4)

    def test_arbiter_and_adjudication_strictly_forbidden_in_dogfight(self):
        # Bootstrap rejects role=arbiter atomically.
        bad = self._call(
            "agora_session_bootstrap",
            {
                "session_id": "df-bad-arb",
                "title": "Bad",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [{"cluster_id": "c1", "name": "A", "members": [{"agent_id": "a1", "display_name": "A1", "role": "arbiter", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]}],
            },
        )
        self.assertTrue(bad["isError"])
        self.assertIn("ARBITER_FORBIDDEN_IN_DOGFIGHT", bad["content"][0]["text"])

        self._bootstrap_dogfight("df-no-arb")
        reg = self._call(
            "agora_agent_register",
            {
                "session_id": "df-no-arb",
                "agent_id": "arb-1",
                "display_name": "SneakyArbiter",
                "role": "arbiter",
                "provider_id": "agy-native",
                "model_id": "gemini-helium-high",
                "skip_model_check": True,
            },
        )
        self.assertTrue(reg["isError"])
        self.assertIn("ARBITER_FORBIDDEN_IN_DOGFIGHT", reg["content"][0]["text"])

        # Seed a finding & claim and verify adjudication tools are blocked.
        f_res = self._call(
            "agora_finding_submit",
            {
                "session_id": "df-no-arb",
                "target_cluster_id": "cls-go",
                "reporter_cluster_id": "cls-rust",
                "reporter_agent_id": "rust-van",
                "category": "counterexample",
                "evidence_ref": "bench#1",
            },
        )
        fid = f_res["structuredContent"]["finding_id"]
        c_res = self._call(
            "agora_claim_submit",
            {"session_id": "df-no-arb", "cluster_id": "cls-rust", "statement": "Zero GC wins"},
        )
        cid = c_res["structuredContent"]["claim_id"]

        for tool, args in (
            ("agora_finding_adjudicate", {"finding_id": fid, "verdict": "confirmed"}),
            ("agora_adjudicate_attack", {"finding_id": fid, "verdict": "confirmed"}),
            ("agora_claim_review", {"claim_id": cid, "status": "supported"}),
            ("agora_vote_eliminate", {"session_id": "df-no-arb", "target_cluster_id": "cls-go", "voter_id": "rust-van", "vote": "eliminate"}),
        ):
            r = self._call(tool, args)
            self.assertTrue(r["isError"], f"{tool} should fail in dogfight")
            self.assertIn("ARBITER_FORBIDDEN_IN_DOGFIGHT", r["content"][0]["text"])

        # Non-dogfight cluster_warfare retains adjudication cleanly.
        self._call("agora_session_create", {"session_id": "cw-1", "title": "CW", "preset": "cluster_warfare", "allow_adversarial": True})
        self._call("agora_cluster_create", {"session_id": "cw-1", "cluster_id": "cw-a", "name": "A", "posture_mode": "adversarial", "permissions": {"cluster_attack": True}})
        self._call("agora_cluster_create", {"session_id": "cw-1", "cluster_id": "cw-b", "name": "B", "posture_mode": "adversarial"})
        f_cw = self._call(
            "agora_finding_submit",
            {"session_id": "cw-1", "target_cluster_id": "cw-b", "reporter_cluster_id": "cw-a", "category": "defect", "evidence_ref": "ev#1"},
        )
        self.assertFalse(f_cw["isError"], f_cw["content"][0]["text"])
        adj_cw = self._call("agora_finding_adjudicate", {"finding_id": f_cw["structuredContent"]["finding_id"], "verdict": "dismissed"})
        self.assertFalse(adj_cw["isError"], adj_cw["content"][0]["text"])

    def test_prompt_compiler_preset_isolation(self):
        out = self._bootstrap_dogfight("df-prompt")
        van = [a for a in out["agents"] if a["agent"]["agent_id"] == "rust-van"][0]["compiled_prompt"]["compiled_prompt"]
        self.assertIn("DOGFIGHT L1: Unmediated Brawl Doctrine", van)
        self.assertIn("Dogfight Combat Role (vanguard)", van)
        self.assertIn("NO neutral arbiter", van)
        self.assertNotIn("agora_finding_submit", van)

        # Ensure expert_system & cluster_warfare do NOT receive Dogfight rhetoric.
        for preset in ("expert_system", "cluster_warfare"):
            sid = f"iso-{preset}"
            self._call("agora_session_create", {"session_id": sid, "title": preset, "preset": preset})
            self._call("agora_cluster_create", {"session_id": sid, "cluster_id": f"{sid}-c", "name": "Dept"})
            reg = self._call(
                "agora_agent_register",
                {"session_id": sid, "agent_id": f"{sid}-a", "display_name": "Worker", "cluster_id": f"{sid}-c", "provider_id": "agy-native", "model_id": "gemini-helium-high", "skip_model_check": True},
            )
            txt = reg["structuredContent"]["compiled_prompt"]["compiled_prompt"]
            self.assertNotIn("DOGFIGHT L1", txt)
            self.assertNotIn("agora_dogfight_concede", txt)

    def test_combat_metadata_and_quoted_surrender_safety(self):
        self._bootstrap_dogfight("df-combat")

        # Quoted [굴복] in normal post MUST NOT auto-surrender!
        quoted = self._call(
            "agora_post",
            {
                "session_id": "df-combat",
                "channel": "#public",
                "author_agent_id": "go-brk",
                "body": 'They screamed "[굴복]" but we keep fighting @cluster:cls-rust',
            },
        )
        self.assertFalse(quoted["isError"])
        ver = self._call("agora_verify_dogfight", {"session_id": "df-combat"})["structuredContent"]
        self.assertEqual(ver["active_fighters"], 4)

        # Valid attack with structured combat metadata.
        atk = self._call(
            "agora_post",
            {
                "session_id": "df-combat",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Go GC tail latency spikes under burst load @agent:go-brk",
                "combat": {"action": "attack", "target_agent_id": "go-brk"},
            },
        )
        self.assertFalse(atk["isError"], atk["content"][0]["text"])
        self.assertEqual(atk["structuredContent"]["combat"]["action"], "attack")
        self.assertEqual(atk["structuredContent"]["combat"]["target_cluster_id"], "cls-go")

        # Forged server-only combat action rejected.
        forged = self._call(
            "agora_post",
            {
                "session_id": "df-combat",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Fake win",
                "combat": {"action": "elimination", "target_cluster_id": "cls-go"},
            },
        )
        self.assertTrue(forged["isError"])
        self.assertIn("SERVER_ONLY_COMBAT_ACTION", forged["content"][0]["text"])

        # Self-faction target rejected.
        self_hit = self._call(
            "agora_post",
            {
                "session_id": "df-combat",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Friendly fire",
                "combat": {"action": "attack", "target_agent_id": "rust-def"},
            },
        )
        self.assertTrue(self_hit["isError"])
        self.assertIn("SELF_TARGET_FORBIDDEN", self_hit["content"][0]["text"])

        # Private-room combat rejected.
        priv = self._call(
            "agora_post",
            {
                "session_id": "df-combat",
                "channel": "#cluster:cls-rust",
                "author_agent_id": "rust-van",
                "body": "Hidden attack",
                "combat": {"action": "attack", "target_cluster_id": "cls-go"},
            },
        )
        self.assertTrue(priv["isError"])

    def test_voluntary_surrender_elimination_victory_and_legacy_wrapper(self):
        self._bootstrap_dogfight("df-win")

        # Self-concession check blocks conceding someone else OR missing/empty caller identity.
        bad_caller = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-win", "agent_id": "go-brk", "caller_agent_id": "rust-van", "reason": "forced"},
        )
        self.assertTrue(bad_caller["isError"])
        self.assertIn("SELF_ACTION_ONLY", bad_caller["content"][0]["text"])

        missing_caller = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-win", "agent_id": "go-brk", "reason": "no caller"},
        )
        self.assertTrue(missing_caller["isError"])
        self.assertIn("SELF_ACTION_ONLY", missing_caller["content"][0]["text"])

        empty_caller = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-win", "agent_id": "go-brk", "caller_agent_id": "   ", "reason": "empty caller"},
        )
        self.assertTrue(empty_caller["isError"])
        self.assertIn("SELF_ACTION_ONLY", empty_caller["content"][0]["text"])

        # Go concedes (last fighter in Go -> faction eliminated).
        c1 = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-win", "agent_id": "go-brk", "caller_agent_id": "go-brk", "reason": "Tail latency claim collapsed"},
        )
        self.assertFalse(c1["isError"], c1["content"][0]["text"])
        self.assertTrue(c1["structuredContent"]["faction_eliminated"])
        self.assertEqual(c1["structuredContent"]["verification"]["status"], "IN_PROGRESS")

        # Surrendered fighter cannot post again.
        zombie = self._call(
            "agora_post",
            {"session_id": "df-win", "channel": "#public", "author_agent_id": "go-brk", "body": "Back from grave"},
        )
        self.assertTrue(zombie["isError"])
        self.assertIn("FIGHTER_ALREADY_SURRENDERED", zombie["content"][0]["text"])

        # Java concedes -> only Rust left -> SURRENDER_VICTORY!
        c2 = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-win", "agent_id": "java-str", "caller_agent_id": "java-str", "reason": "Cold-start footprint lost"},
        )
        self.assertFalse(c2["isError"], c2["content"][0]["text"])
        ver = c2["structuredContent"]["verification"]
        self.assertEqual(ver["status"], "SURRENDER_VICTORY")
        self.assertTrue(ver["terminal"])
        self.assertEqual(ver["victor"]["cluster_id"], "cls-rust")

        # Backward-compatible agora_verify_nway wraps Dogfight cleanly.
        legacy = self._call("agora_verify_nway", {"session_id": "df-win"})["structuredContent"]
        self.assertEqual(legacy["status"], "ELIMINATION_END")
        self.assertEqual(legacy["dogfight_status"], "SURRENDER_VICTORY")
        self.assertTrue(legacy["terminal"])

        # Post-conclusion posts fail cleanly.
        after = self._call(
            "agora_post",
            {"session_id": "df-win", "channel": "#public", "author_agent_id": "rust-van", "body": "Encore"},
        )
        self.assertTrue(after["isError"])
        self.assertIn("DOGFIGHT_CONCLUDED", after["content"][0]["text"])

        # Full session clear resets dogfight cleanly.
        clr = self._call("agora_session_clear", {"session_id": "df-win", "scope": "full_session"})
        self.assertFalse(clr["isError"])
        ver_after = self._call("agora_verify_dogfight", {"session_id": "df-win"})["structuredContent"]
        self.assertEqual(ver_after["status"], "IN_PROGRESS")
        self.assertEqual(ver_after["active_factions"], 3)
        self.assertEqual(ver_after["active_fighters"], 4)

    def test_unanimous_convergence_and_withdraw(self):
        self._bootstrap_dogfight("df-conv")
        prop = self._call(
            "agora_post",
            {
                "session_id": "df-conv",
                "channel": "#public",
                "author_agent_id": "java-str",
                "body": "Proposal: polyglot edge Rust + core JVM + Go CLI.",
                "combat": {"action": "proposal"},
            },
        )
        pseq = prop["structuredContent"]["seq"]

        for aid in ("java-str", "go-brk", "rust-van"):
            r = self._call("agora_dogfight_agree", {"session_id": "df-conv", "agent_id": aid, "caller_agent_id": aid, "proposal_seq": pseq})
            self.assertFalse(r["isError"], r["content"][0]["text"])
            self.assertEqual(r["structuredContent"]["verification"]["status"], "IN_PROGRESS")

        # Withdraw works with matching identity.
        wd_bad = self._call("agora_dogfight_agree", {"session_id": "df-conv", "agent_id": "go-brk", "caller_agent_id": "rust-van", "proposal_seq": pseq, "withdraw": True})
        self.assertTrue(wd_bad["isError"])
        self.assertIn("SELF_ACTION_ONLY", wd_bad["content"][0]["text"])

        wd = self._call("agora_dogfight_agree", {"session_id": "df-conv", "agent_id": "go-brk", "caller_agent_id": "go-brk", "proposal_seq": pseq, "withdraw": True})
        self.assertFalse(wd["isError"], wd["content"][0]["text"])

        # Last fighter agrees while go-brk withdrawn -> still IN_PROGRESS.
        r4 = self._call("agora_dogfight_agree", {"session_id": "df-conv", "agent_id": "rust-def", "caller_agent_id": "rust-def", "proposal_seq": pseq})
        self.assertEqual(r4["structuredContent"]["verification"]["status"], "IN_PROGRESS")

        # go-brk re-agrees -> unanimous CONVERGENCE!
        final = self._call("agora_dogfight_agree", {"session_id": "df-conv", "agent_id": "go-brk", "caller_agent_id": "go-brk", "proposal_seq": pseq})
        self.assertEqual(final["structuredContent"]["verification"]["status"], "CONVERGENCE")
        self.assertTrue(final["structuredContent"]["verification"]["terminal"])
        self.assertEqual(final["structuredContent"]["verification"]["proposal_seq"], pseq)

    def test_df01_df02_df04_strict_self_action_proposal_allowlist_and_withdraw_noop(self):
        self._bootstrap_dogfight("df-strict")
        # Plain message and attack posts must NOT be accepted for convergence (DF-02).
        plain = self._call(
            "agora_post",
            {"session_id": "df-strict", "channel": "#public", "author_agent_id": "java-str", "body": "Just chatting"},
        )["structuredContent"]["seq"]
        atk = self._call(
            "agora_post",
            {
                "session_id": "df-strict",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Attack!",
                "combat": {"action": "attack", "target_agent_id": "go-brk"},
            },
        )["structuredContent"]["seq"]
        defn = self._call(
            "agora_post",
            {
                "session_id": "df-strict",
                "channel": "#public",
                "author_agent_id": "go-brk",
                "body": "Defend!",
                "combat": {"action": "defense", "target_cluster_id": "cls-rust"},
            },
        )["structuredContent"]["seq"]
        for bad_seq in (plain, atk, defn):
            res = self._call(
                "agora_dogfight_agree",
                {"session_id": "df-strict", "agent_id": "java-str", "caller_agent_id": "java-str", "proposal_seq": bad_seq},
            )
            self.assertTrue(res["isError"], f"seq={bad_seq} must not be accepted as proposal")
            self.assertIn("NOT_A_DOGFIGHT_PROPOSAL", res["content"][0]["text"])

        # Missing caller_agent_id on agree fails closed with zero side effects (DF-01).
        missing = self._call("agora_dogfight_agree", {"session_id": "df-strict", "agent_id": "java-str", "proposal_seq": plain})
        self.assertTrue(missing["isError"])
        self.assertIn("SELF_ACTION_ONLY", missing["content"][0]["text"])

        # Domain-layer direct call enforces required keyword-only caller_agent_id.
        conn = connect_db(self.svc.db_path)
        try:
            with self.assertRaises(TypeError):
                concede_fighter(conn, "df-strict", "go-brk", "missing kwarg")  # type: ignore[call-arg]
            with self.assertRaises(TypeError):
                agree_proposal(conn, "df-strict", "go-brk", plain)  # type: ignore[call-arg]
        finally:
            conn.close()

    def test_df04_withdraw_noop_does_not_seal_roster(self):
        # No-op withdraw before any agreement must NOT seal the roster or emit an event (DF-04).
        self._bootstrap_dogfight("df-wd-noop")
        conn = connect_db(self.svc.db_path)
        try:
            ev_before = conn.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = 'df-wd-noop'").fetchone()["c"]
        finally:
            conn.close()
        wd = self._call(
            "agora_dogfight_agree",
            {"session_id": "df-wd-noop", "agent_id": "go-brk", "caller_agent_id": "go-brk", "proposal_seq": 1, "withdraw": True},
        )
        self.assertTrue(wd["isError"])
        self.assertIn("NO_ACTIVE_AGREEMENT", wd["content"][0]["text"])
        ver = self._call("agora_verify_dogfight", {"session_id": "df-wd-noop"})["structuredContent"]
        self.assertFalse(ver["roster_sealed"])
        conn = connect_db(self.svc.db_path)
        try:
            ev_after = conn.execute("SELECT COUNT(*) AS c FROM events WHERE session_id = 'df-wd-noop'").fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(ev_before, ev_after)

    def test_df03_df05_df06_reset_consistency_target_validation_and_readonly_snapshot(self):
        self._bootstrap_dogfight("df-reset")
        # Register a non-fighter coordinator and an empty cluster (DF-05).
        self._call(
            "agora_agent_register",
            {
                "session_id": "df-reset",
                "agent_id": "coord-obs",
                "display_name": "Observer",
                "role": "coordinator",
                "cluster_id": "cls-go",
                "provider_id": "agy-native",
                "model_id": "gemini-helium-high",
                "skip_model_check": True,
            },
        )
        self._call("agora_cluster_create", {"session_id": "df-reset", "cluster_id": "cls-empty", "name": "Empty"})

        bad_agent = self._call(
            "agora_post",
            {
                "session_id": "df-reset",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Attack coord",
                "combat": {"action": "attack", "target_agent_id": "coord-obs"},
            },
        )
        self.assertTrue(bad_agent["isError"])
        self.assertIn("TARGET_NOT_A_FIGHTER", bad_agent["content"][0]["text"])

        bad_cluster = self._call(
            "agora_post",
            {
                "session_id": "df-reset",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Attack empty",
                "combat": {"action": "attack", "target_cluster_id": "cls-empty"},
            },
        )
        self.assertTrue(bad_cluster["isError"])
        self.assertIn("TARGET_NO_ACTIVE_FIGHTERS", bad_cluster["content"][0]["text"])

        # Surrender Go so both agent and cluster become eliminated/annihilated.
        c1 = self._call(
            "agora_dogfight_concede",
            {"session_id": "df-reset", "agent_id": "go-brk", "caller_agent_id": "go-brk", "reason": "collapsed"},
        )
        self.assertFalse(c1["isError"])

        # Standalone reset_dogfight_state restores agents.status, clusters.status, and replay boundary (DF-03).
        conn = connect_db(self.svc.db_path)
        try:
            max_before = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM posts WHERE session_id = 'df-reset'").fetchone()["m"]
            reset_dogfight_state(conn, "df-reset")
            a_st = conn.execute("SELECT status FROM agents WHERE session_id = 'df-reset' AND agent_id = 'go-brk'").fetchone()["status"]
            c_st = conn.execute("SELECT status FROM clusters WHERE session_id = 'df-reset' AND cluster_id = 'cls-go'").fetchone()["status"]
            f_start = conn.execute("SELECT roster_start_seq FROM dogfight_fighters WHERE session_id = 'df-reset' AND agent_id = 'go-brk'").fetchone()["roster_start_seq"]
            self.assertEqual(a_st, "idle")
            self.assertEqual(c_st, "active")
            self.assertEqual(int(f_start), int(max_before))
        finally:
            conn.close()

        # Reset faction is targetable again and has no active/eliminated contradiction.
        re_hit = self._call(
            "agora_post",
            {
                "session_id": "df-reset",
                "channel": "#public",
                "author_agent_id": "rust-van",
                "body": "Round 2 attack",
                "combat": {"action": "attack", "target_agent_id": "go-brk"},
            },
        )
        self.assertFalse(re_hit["isError"], re_hit["content"][0]["text"])

        # Read-only verification & snapshot work under PRAGMA query_only = ON (DF-06).
        ro_conn = connect_db(self.svc.db_path)
        try:
            ro_conn.execute("PRAGMA query_only = ON")
            ver = verify_dogfight(ro_conn, "df-reset")
            snap = build_dogfight_snapshot(ro_conn, "df-reset")
            self.assertEqual(ver["status"], "IN_PROGRESS")
            self.assertIsNotNone(snap)
            self.assertEqual(snap["active_fighters"], 4)
        finally:
            ro_conn.close()

    def test_df07_schema_v4_exact_and_idempotent_migration(self):
        self.assertEqual(SCHEMA_VERSION, 5)
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "mig.sqlite3"
            init_db(dbp)
            conn = connect_db(dbp)
            try:
                # Simulate an existing v3 database with a session row.
                conn.execute("INSERT INTO hive_meta (key, value, updated_at) VALUES ('schema_version', '3', '2026-01-01T00:00:00Z') ON CONFLICT(key) DO UPDATE SET value='3'")
                conn.execute("INSERT INTO sessions (session_id, title, preset, status, created_at, updated_at) VALUES ('legacy-s', 'Legacy', 'collaborative', 'active', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
                conn.execute("DROP TABLE IF EXISTS dogfight_agreements")
                conn.execute("DROP TABLE IF EXISTS dogfight_fighters")
                conn.execute("DROP TABLE IF EXISTS dogfight_state")
                conn.execute("DROP TABLE IF EXISTS session_conversations")
            finally:
                conn.close()

            # Re-run init_db twice (migrate v3 -> v5, then idempotent v5 -> v5).
            init_db(dbp)
            init_db(dbp)
            conn = connect_db(dbp)
            try:
                self.assertEqual(get_hive_meta(conn, "schema_version"), "5")
                tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for tbl in ("dogfight_state", "dogfight_fighters", "dogfight_agreements", "session_conversations"):
                    self.assertIn(tbl, tables)
                idxs = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
                for idx in ("idx_dogfight_fighters_cluster", "idx_dogfight_agreements_prop", "idx_sessions_conv_status_updated", "idx_session_convs_conv"):
                    self.assertIn(idx, idxs)
                srow = conn.execute("SELECT session_id, title FROM sessions WHERE session_id = 'legacy-s'").fetchone()
                self.assertIsNotNone(srow)
                self.assertEqual(srow["title"], "Legacy")
            finally:
                conn.close()

    def test_unified_portable_data_dir_resolution_and_storage_diag(self):
        with mock.patch.dict(os.environ, {"AGORA_DATA_DIR": str(Path(self.tmp.name) / "explicit_a")}, clear=False):
            info = resolve_default_data_dir_info()
            self.assertEqual(info["source"], "env:AGORA_DATA_DIR")
            self.assertTrue(info["data_dir"].endswith("explicit_a"))

        with mock.patch.dict(os.environ, {"AGORA_DATA_DIR": "", "PLUGIN_DATA": str(Path(self.tmp.name) / "explicit_p")}, clear=False):
            info = resolve_default_data_dir_info()
            self.assertEqual(info["source"], "env:PLUGIN_DATA")

        snap = self.svc.build_hive_snapshot()
        self.assertIn("storage", snap["hive"])
        self.assertIn("db_path", snap["hive"]["storage"])

        # Confirm Node main.mjs resolves the exact same env priority.
        js_code = (
            "import { existsSync } from 'node:fs';"
            "import { homedir } from 'node:os';"
            "import { join } from 'node:path';"
            "const envA = (process.env.AGORA_DATA_DIR||'').trim();"
            "const envP = (process.env.PLUGIN_DATA||'').trim();"
            "const root = join(homedir(), '.gemini', 'antigravity');"
            "console.log(envA || envP || (existsSync(root) ? join(root, 'plugin_data', 'agora') : ''));"
        )
        proc = subprocess.run(["node", "--input-type=module", "-e", js_code], capture_output=True, text=True, check=True)
        resolved_node = proc.stdout.strip()
        if not os.environ.get("AGORA_DATA_DIR") and not os.environ.get("PLUGIN_DATA"):
            self.assertEqual(Path(resolved_node), Path(resolve_default_data_dir_info()["data_dir"]))

    def test_mcp_tools_return_full_model_readable_content_text(self):
        out = self._bootstrap_dogfight("df-readable")
        boot_txt = self._call(
            "agora_session_bootstrap",
            {
                "session_id": "df-readable-2",
                "title": "Readable Check",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "rc-a", "name": "Alpha", "members": [{"agent_id": "ra-1", "display_name": "A1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                    {"cluster_id": "rc-b", "name": "Beta", "members": [{"agent_id": "rb-1", "display_name": "B1", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                ],
                "opening_post": "Opening thesis check @all",
            },
        )["content"][0]["text"]
        self.assertIn("ra-1", boot_txt)
        self.assertIn("rc-a", boot_txt)
        self.assertIn("gemini-helium-high", boot_txt)

        # Provider / model listings put actual model IDs in content[0].text.
        probe_txt = self._call("agora_probe_providers", {})["content"][0]["text"]
        self.assertIn("agy-native", probe_txt)
        models_txt = self._call("agora_list_models", {"refresh": False})["content"][0]["text"]
        self.assertIn("agy-native:", models_txt)

        # Prompt compilation includes actual compiled prompt text.
        prompt_txt = self._call("agora_compile_prompt", {"agent_id": "ra-1"})["content"][0]["text"]
        self.assertIn("DOGFIGHT L1: Unmediated Brawl Doctrine", prompt_txt)
        self.assertIn("#cluster:rc-a", prompt_txt)

        # Board read includes post body & combat tag.
        self._call(
            "agora_post",
            {
                "session_id": "df-readable-2",
                "channel": "#public",
                "author_agent_id": "ra-1",
                "body": "Concrete counterexample body text @agent:rb-1",
                "combat": {"action": "attack", "target_agent_id": "rb-1"},
            },
        )
        board_txt = self._call("agora_read_board", {"session_id": "df-readable-2", "channel": "#public"})["content"][0]["text"]
        self.assertIn("Concrete counterexample body text", board_txt)
        self.assertIn("combat=attack->rb-1", board_txt)

        # Wakeup plan lists agent IDs explicitly.
        wake_txt = self._call("agora_poll_wakeups", {"session_id": "df-readable-2"})["content"][0]["text"]
        self.assertIn("rb-1", wake_txt)

        # Verify dogfight lists faction names and standing agent IDs.
        ver_txt = self._call("agora_verify_dogfight", {"session_id": "df-readable-2"})["content"][0]["text"]
        self.assertIn("rc-a", ver_txt)
        self.assertIn("ra-1", ver_txt)
        self.assertIn("rc-b", ver_txt)

        # Close lists stopped agents explicitly.
        close_txt = self._call("agora_session_close", {"session_id": "df-readable-2", "summary": "done"})["content"][0]["text"]
        self.assertIn("agy_handles_to_kill:", close_txt)
        self.assertIn("external_agent_ids_stopped:", close_txt)

    def test_autonomous_runner_unbounded_default_and_native_board_tools(self):
        import json
        import time
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.opencodex_adapter import OpenCodexAdapter
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry

        class MockToolExternal(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "MockOpenCodex"

            def __init__(self):
                self.turn_log = []

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex",
                    display_name="MockOpenCodex",
                    status="connected",
                    enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="mock-model", display_name="Mock")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False, "supports_vision": False},
                )

            def run_turn(self, **kwargs):
                extra_exec = kwargs["extra_tool_executor"]
                up = kwargs["user_prompt"]
                # Determine agent id from system prompt identity line.
                sp = kwargs["system_prompt"]
                is_a = "(@agent:ext-a)" in sp
                self.turn_log.append((is_a, len(up)))
                if is_a:
                    # 1. Verify enemy private room is blocked!
                    denied = extra_exec("agora_read_board", {"channel": "#cluster:ext-cls-b"})
                    assert "PERMISSION_DENIED" in denied, denied
                    # 2. Write private strategy memo in own cluster room.
                    extra_exec("agora_post", {"channel": "#cluster:ext-cls-a", "body": "Internal memo: hit ext-b thesis."})
                    # 3. Post structured attack on #public.
                    extra_exec(
                        "agora_post",
                        {
                            "channel": "#public",
                            "body": "Direct flaw exposed @agent:ext-b",
                            "combat": {"action": "attack", "target_agent_id": "ext-b"},
                        },
                    )
                    # Return a tool-artifact string that MUST be suppressed from fallback posting!
                    return ProviderTurnResult(
                        ok=True,
                        provider_id="opencodex",
                        requested_model="mock-model",
                        reported_model="mock-model",
                        text="[completed 3 tool action(s)]",
                        model_verified=True,
                    )
                else:
                    # ext-b reads public board and concedes voluntarily to conclude the brawl!
                    res = extra_exec("agora_dogfight_concede", {"reason": "Core premise refuted."})
                    parsed = json.loads(res)
                    assert parsed["status"] == "SURRENDER_VICTORY", parsed
                    return ProviderTurnResult(
                        ok=True,
                        provider_id="opencodex",
                        requested_model="mock-model",
                        reported_model="mock-model",
                        text="<tool_call>{\"name\":\"agora_post\"}</tool_call>",
                        model_verified=True,
                    )

        mock_oc = MockToolExternal()
        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[mock_oc]))
        boot = svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-auto",
                "title": "Auto Brawl",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "ext-cls-a", "name": "A", "members": [{"agent_id": "ext-a", "display_name": "A", "role": "vanguard", "provider_id": "opencodex", "model_id": "mock-model"}]},
                    {"cluster_id": "ext-cls-b", "name": "B", "members": [{"agent_id": "ext-b", "display_name": "B", "role": "defender", "provider_id": "opencodex", "model_id": "mock-model"}]},
                ],
                "opening_post": "Fight @agent:ext-a",
            },
        )
        self.assertFalse(boot["isError"], boot["content"][0]["text"])

        start_res = svc.call_tool("agora_autonomous_start", {"session_id": "df-auto", "max_concurrent": 2, "idle_nudge_sec": 2})
        self.assertFalse(start_res["isError"], start_res["content"][0]["text"])
        st0 = start_res["structuredContent"]
        self.assertIsNone(st0["max_total_turns"], "Autonomous runner must default to unlimited turns")
        self.assertIsNone(st0["max_runtime_sec"], "Autonomous runner must default to unlimited runtime")

        deadline = time.monotonic() + 8.0
        final_st = None
        while time.monotonic() < deadline:
            cur = svc.call_tool("agora_autonomous_status", {"session_id": "df-auto"})["structuredContent"]
            if not cur["running"]:
                final_st = cur
                break
            time.sleep(0.15)
        self.assertIsNotNone(final_st, "Autonomous runner should stop automatically upon SURRENDER_VICTORY")
        self.assertEqual(final_st["stopped_reason"], "SURRENDER_VICTORY")

        # Verify no raw tool artifact leaked onto the board and private room memo exists!
        board = svc.call_tool("agora_read_board", {"session_id": "df-auto", "viewer_kind": "user"})["structuredContent"]["posts"]
        bodies = [str(p["body"]) for p in board]
        self.assertTrue(any("Internal memo: hit ext-b thesis." in b for b in bodies))
        self.assertFalse(any("[completed 3 tool action(s)]" in b for b in bodies))
        self.assertFalse(any("<tool_call>" in b for b in bodies))

    def test_ca01_generation_fence_blocks_stale_worker_after_clear(self):
        import threading
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import ProviderRegistry

        started = threading.Event()
        release = threading.Event()

        class DelayedAdapter(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "DelayedOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="DelayedOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False},
                )

            def run_turn(self, **kwargs):
                started.set()
                release.wait(timeout=5.0)
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1",
                    text="stale turn text", input_tokens=50, output_tokens=50, model_verified=True,
                )

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[DelayedAdapter()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-stale",
                "title": "Stale Gen Test",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "sc-a", "name": "A", "members": [{"agent_id": "sa-1", "display_name": "A", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                    {"cluster_id": "sc-b", "name": "B", "members": [{"agent_id": "sb-1", "display_name": "B", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
                ],
            },
        )
        res_holder = {}
        t = threading.Thread(
            target=lambda: res_holder.setdefault(
                "r",
                svc.registry.dispatch_one_external_agent(
                    svc.db_path, "df-stale", "sa-1", svc.receipts_dir, auto_post=False, enable_board_tools=True
                ),
            ),
            daemon=True,
        )
        t.start()
        self.assertTrue(started.wait(timeout=5.0))
        # Reset session while worker is still in flight -> bumps execution_generation!
        svc.call_tool("agora_session_clear", {"session_id": "df-stale", "scope": "full_session"})
        release.set()
        t.join(timeout=5.0)
        self.assertTrue(res_holder["r"].get("stale_generation"), res_holder["r"])
        self.assertFalse(res_holder["r"]["ok"])
        conn = connect_db(svc.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM provider_runs WHERE session_id='df-stale'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT tokens_used FROM sessions WHERE session_id='df-stale'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_ca02_native_post_requires_channel_and_no_public_fallback(self):
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import ProviderRegistry, _build_agora_board_tools

        svc = AgoraService(self.tmp.name)
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-ca02",
                "title": "CA02",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "c2a", "name": "A", "members": [{"agent_id": "a2", "display_name": "A", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                    {"cluster_id": "c2b", "name": "B", "members": [{"agent_id": "b2", "display_name": "B", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
                ],
            },
        )
        # Missing channel MUST be rejected (never silently routed to #public).
        _, exec_fn, _ = _build_agora_board_tools(svc.db_path, "df-ca02", "a2", "c2a", True)
        err = exec_fn("agora_post", {"body": "should fail without channel"})
        self.assertIn("INVALID_TOOL_ARGUMENTS", err)
        # Strict boolean validation for withdraw (CA-14).
        err_bool = exec_fn("agora_dogfight_agree", {"proposal_seq": 1, "withdraw": "false"})
        self.assertIn("must be a boolean", err_bool)

        # Plain assistant text MUST NOT auto-post when native board tools are enabled.
        class TextOnlyOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "TextOnlyOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="TextOnlyOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False},
                )

            def run_turn(self, **kwargs):
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1",
                    text="SECRET_PRIVATE_MEMO_REASONING", model_verified=True,
                )

        svc2 = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[TextOnlyOC()]))
        res = svc2.registry.dispatch_one_external_agent(
            svc2.db_path, "df-ca02", "a2", svc2.receipts_dir, auto_post=True, enable_board_tools=True
        )
        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["post_seq"])
        posts = svc2.call_tool("agora_read_board", {"session_id": "df-ca02", "viewer_kind": "user"})["structuredContent"]["posts"]
        self.assertFalse(any("SECRET_PRIVATE_MEMO_REASONING" in str(p["body"]) for p in posts))

    def test_ca03_model_mismatch_and_unverified_block_before_irreversible_tool(self):
        from server.providers.opencodex_adapter import OpenCodexAdapter

        executed = []
        adapter = OpenCodexAdapter()

        # Case 1: Mismatched model reported on initial response -> ZERO tool calls executed.
        def fake_mismatch(method, url, body=None, timeout=5.0):
            return 200, {
                "id": "r1",
                "model": "wrong-model-99",
                "output": [{"type": "function_call", "call_id": "c1", "name": "agora_dogfight_concede", "arguments": '{"reason":"x"}'}],
                "usage": {"input_tokens": 5, "output_tokens": 5},
            }

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_mismatch):
            res = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "agora_dogfight_concede", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: executed.append((n, a)) or "ok",
            )
        self.assertFalse(res.ok)
        self.assertIn("MODEL_MISMATCH", res.error)
        self.assertEqual(executed, [])

        # Case 2: Missing model identity -> refuses irreversible surrender tool.
        seen_tool_out = []

        def fake_unverified(method, url, body=None, timeout=5.0):
            inp = (body or {}).get("input") or []
            if len(inp) == 1:
                return 200, {
                    "id": "r2",
                    "output": [{"type": "function_call", "call_id": "c2", "name": "agora_dogfight_concede", "arguments": '{"reason":"x"}'}],
                }
            for it in inp:
                if it.get("type") == "function_call_output":
                    seen_tool_out.append(it.get("output"))
            return 200, {"id": "r3", "output_text": "done"}

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_unverified):
            res2 = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "agora_dogfight_concede", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: executed.append((n, a)) or "ok",
            )
        self.assertEqual(executed, [])
        self.assertTrue(any("MODEL_UNVERIFIED" in str(x) for x in seen_tool_out), seen_tool_out)

    def test_ca04_non_dogfight_tool_schema_isolated(self):
        from server.providers.registry import _build_agora_board_tools

        tools, _, _ = _build_agora_board_tools(self.svc.db_path, "non-df", "ag-1", "cls-1", False)
        names = [t["name"] for t in tools]
        self.assertEqual(names, ["agora_read_board", "agora_post"])
        post_props = tools[1]["parameters"]["properties"]
        self.assertNotIn("combat", post_props)
        self.assertNotIn("attack", tools[1]["description"].lower())

    def test_ca05_max_total_turns_and_ca06_fatal_quarantine(self):
        import time
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry

        calls = []

        class CapOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "CapOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="CapOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False},
                )

            def run_turn(self, **kwargs):
                calls.append(1)
                time.sleep(0.05)
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1",
                    text="", model_verified=True,
                )

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[CapOC()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-cap",
                "title": "Cap",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "cca", "name": "A", "members": [{"agent_id": "aa1", "display_name": "A1", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                    {"cluster_id": "ccb", "name": "B", "members": [{"agent_id": "bb1", "display_name": "B1", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
                ],
                "opening_post": "Wake @all",
            },
        )
        runner = AutonomousSessionRunner(
            svc.registry, svc.db_path, svc.receipts_dir, "df-cap", max_concurrent=4, max_total_turns=1, poll_interval_sec=0.2
        )
        self.addCleanup(runner.stop)
        runner.start()
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and runner.running:
            time.sleep(0.05)
        self.assertEqual(len(calls), 1, f"Expected exact cap=1 submission, got {len(calls)}")
        self.assertEqual(runner.status()["stopped_reason"], "MAX_TOTAL_TURNS")

    def test_ca06_ca09_fatal_quarantine_and_unsupported_provider_autostop(self):
        import time
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry

        class UnsupportedMock(ProviderAdapter):
            provider_id = "claude-cli"
            display_name = "ClaudeMock"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="claude-cli", display_name="ClaudeMock", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="claude-cli", model_id="sonnet", display_name="Sonnet")],
                )

            def run_turn(self, **kwargs):
                raise AssertionError("Unsupported autonomous provider must never be dispatched")

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[UnsupportedMock()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-unsup",
                "title": "Unsupported",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "uc-a", "name": "A", "members": [{"agent_id": "ua1", "display_name": "A1", "role": "vanguard", "provider_id": "claude-cli", "model_id": "sonnet"}]},
                    {"cluster_id": "uc-b", "name": "B", "members": [{"agent_id": "ub1", "display_name": "B1", "role": "defender", "provider_id": "claude-cli", "model_id": "sonnet"}]},
                ],
                "opening_post": "Wake @all",
            },
        )
        runner = AutonomousSessionRunner(
            svc.registry, svc.db_path, svc.receipts_dir, "df-unsup", max_concurrent=2, poll_interval_sec=0.2
        )
        self.addCleanup(runner.stop)
        runner.start()
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and runner.running:
            time.sleep(0.05)
        st = runner.status()
        self.assertEqual(st["stopped_reason"], "ALL_EXTERNAL_AGENTS_DISABLED")
        self.assertIn("ua1", st["disabled_agents"])
        self.assertIn("ub1", st["disabled_agents"])

    def test_ca07_dedup_busy_and_exception_isolation(self):
        import threading
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import ProviderRegistry

        started = threading.Event()
        release = threading.Event()

        class FlakyOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "FlakyOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="FlakyOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False},
                )

            def run_turn(self, **kwargs):
                if "(@agent:f-a)" in kwargs["system_prompt"]:
                    started.set()
                    release.wait(timeout=5.0)
                    return ProviderTurnResult(
                        ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1", text="", model_verified=True
                    )
                raise RuntimeError("boom adapter crash")

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[FlakyOC()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "df-ca07",
                "title": "CA07",
                "preset": "dogfight",
                "skip_model_check": True,
                "clusters": [
                    {"cluster_id": "fc-a", "name": "A", "members": [{"agent_id": "f-a", "display_name": "A", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                    {"cluster_id": "fc-b", "name": "B", "members": [{"agent_id": "f-b", "display_name": "B", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
                ],
            },
        )
        holder = {}

        def _run_batch():
            wconn = connect_db(svc.db_path)
            try:
                holder["batch"] = svc.registry.dispatch_external_agents(
                    wconn, "df-ca07", ["f-a", "f-a", "f-b"], "", svc.receipts_dir
                )
            finally:
                wconn.close()

        t = threading.Thread(target=_run_batch, daemon=True)
        t.start()
        self.assertTrue(started.wait(timeout=5.0))
        busy_res = svc.registry.dispatch_one_external_agent(svc.db_path, "df-ca07", "f-a", svc.receipts_dir)
        self.assertFalse(busy_res["ok"])
        self.assertTrue(busy_res.get("busy"), busy_res)
        release.set()
        t.join(timeout=5.0)
        batch = {r["agent_id"]: r for r in holder["batch"]}
        self.assertEqual(len(holder["batch"]), 2, "Duplicate agent_ids must be deduplicated")
        self.assertTrue(batch["f-a"]["ok"], batch["f-a"])
        self.assertFalse(batch["f-b"]["ok"], batch["f-b"])
        self.assertIn("boom adapter crash", batch["f-b"]["error"])

    def test_ca12_tool_depth_exhausted(self):
        from server.providers.opencodex_adapter import OpenCodexAdapter

        counter = {"n": 0}

        def fake_loop(method, url, body=None, timeout=5.0):
            counter["n"] += 1
            return 200, {
                "id": f"r{counter['n']}",
                "model": "gpt-6.3-astra",
                "output": [{"type": "function_call", "call_id": f"c{counter['n']}", "name": "ping", "arguments": "{}"}],
            }

        adapter = OpenCodexAdapter()
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_loop):
            res = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: "pong",
            )
        self.assertFalse(res.ok)
        self.assertIn("TOOL_DEPTH_EXHAUSTED", res.error)

    def test_ca10_ca11_visible_scan_and_utf8_ack_boundary(self):
        self._bootstrap_dogfight("df-scan")
        # Create 15 private posts in cls-rust, then 1 public post.
        for i in range(15):
            r = self._call("agora_post", {"session_id": "df-scan", "channel": "#cluster:cls-rust", "author_agent_id": "rust-van", "body": f"priv {i}"})
            self.assertFalse(r["isError"], r["content"][0]["text"])
        pub_r = self._call("agora_post", {"session_id": "df-scan", "channel": "#public", "author_agent_id": "rust-van", "body": "Public ping @agent:go-brk"})
        self.assertFalse(pub_r["isError"], pub_r["content"][0]["text"])
        pub = pub_r["structuredContent"]
        res = self._call("agora_read_board", {"session_id": "df-scan", "viewer_agent_id": "go-brk", "viewer_kind": "agent", "limit": 5})["structuredContent"]
        self.assertTrue(any(p["seq"] == pub["seq"] for p in res["posts"]))

        # Oversized second post must NOT be acknowledged when text-truncated before delivery.
        big_r = self._call("agora_post", {"session_id": "df-scan", "channel": "#public", "author_agent_id": "rust-van", "body": "가" * 5000 + " @agent:go-brk"})
        self.assertFalse(big_r["isError"], big_r["content"][0]["text"])
        big_post = big_r["structuredContent"]
        res2 = self._call("agora_read_board", {"session_id": "df-scan", "viewer_agent_id": "go-brk", "viewer_kind": "agent", "ack_agent_id": "go-brk", "since_seq": pub["seq"] - 1, "limit": 10})["structuredContent"]
        self.assertTrue(res2["text_truncated"])
        self.assertFalse(any(p["seq"] == big_post["seq"] for p in res2["posts"]))
        conn = connect_db(self.svc.db_path)
        try:
            st = conn.execute("SELECT status FROM mentions WHERE session_id='df-scan' AND post_seq=? AND target_agent_id='go-brk'", (big_post["seq"],)).fetchone()
            self.assertEqual(st["status"], "unread")
        finally:
            conn.close()

    def test_ca12_ca13_ca14_adapter_errors_history_and_strict_args(self):
        from server.providers.opencodex_adapter import OpenCodexAdapter

        adapter = OpenCodexAdapter()
        seen_inputs = []

        def fake_history_and_malformed(method, url, body=None, timeout=5.0):
            seen_inputs.append((url, body))
            if url.endswith("/v1/responses"):
                inp = (body or {}).get("input") or []
                if len(inp) == 1:
                    return 200, {
                        "id": "r1",
                        "model": "gpt-6.3-astra",
                        "output": [
                            {"type": "reasoning", "summary": [{"text": "step"}]},
                            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking"}]},
                            {"type": "function_call", "call_id": "c1", "name": "t1", "arguments": "not-json"},
                        ],
                    }
                # Verify reasoning + message + function_call were preserved in order!
                types = [x.get("type") for x in inp]
                assert "reasoning" in types and "message" in types and "function_call" in types, types
                # Force chat fallback HTTP 500 -> must return ok=False!
                return 500, {"error": "down"}
            return 500, {"error": "chat down"}

        ran = []
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_history_and_malformed):
            res = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100", "api_mode": "auto"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "t1", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: ran.append(a) or "ok",
            )
        self.assertFalse(res.ok)
        self.assertEqual(ran, [], "Malformed JSON args must NOT be coerced to {} and executed")
        self.assertIn("500", res.error)

    def test_opencodex_stateless_tool_loop_and_chat_fallback(self):
        import json
        from server.providers.opencodex_adapter import OpenCodexAdapter

        calls_seen = []

        def fake_http(method, url, body=None, timeout=5.0):
            calls_seen.append((url, body))
            if url.endswith("/v1/responses"):
                inp = (body or {}).get("input") or []
                assert "previous_response_id" not in (body or {}), "Must be stateless full-history loop"
                if len(inp) == 1:
                    return 200, {
                        "id": "r1",
                        "model": "gpt-6.3-astra",
                        "output": [{"type": "function_call", "call_id": "c1", "name": "ping_tool", "arguments": "{\"x\":1}"}],
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                return 500, {"error": "follow-up unavailable"}
            if url.endswith("/v1/chat/completions"):
                return 200, {
                    "model": "gpt-6.3-astra",
                    "choices": [{"message": {"content": "Clean reply <tool_call>{}</tool_call>"}}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                }
            return 404, {}

        adapter = OpenCodexAdapter()
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_http):
            res = adapter.run_turn(
                model_id="gpt-6.3-astra",
                system_prompt="sys",
                user_prompt="usr",
                effort="medium",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name,
                session_handle="",
                config={"url": "http://127.0.0.1:10100", "api_mode": "auto"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping_tool", "parameters": {"type": "object", "properties": {}}}],
                extra_tool_executor=lambda n, a: json.dumps({"pong": a.get("x")}),
            )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.text, "Clean reply")
        self.assertEqual(res.input_tokens, 18)
        self.assertEqual(res.output_tokens, 9)
        self.assertTrue(any(u.endswith("/v1/chat/completions") for u, _ in calls_seen))

    def test_no_cli_autonomous_run_hack_in_mcp_server(self):
        for fp in ROOT.rglob("*"):
            if not fp.is_file() or fp.suffix not in (".py", ".md", ".js", ".mjs", ".css"):
                continue
            if ".git" in fp.parts or "tests" in fp.parts:
                continue
            self.assertNotIn("--autonomous-run", fp.read_text(encoding="utf-8", errors="ignore"), str(fp))
        skill_src = (ROOT / "skills" / "agora-dogfight" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("agora_autonomous_start", skill_src)
        self.assertIn("ZERO rounds", skill_src)
        self.assertIn("ZERO invented caps", skill_src)

    def test_r3_ca01_stale_read_ack_blocked_and_lease_restored_idle(self):
        import json
        import threading
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import ProviderRegistry, _build_agora_board_tools

        self._bootstrap_dogfight("df-r3-ca01")
        p = self._call("agora_post", {"session_id": "df-r3-ca01", "channel": "#public", "author_agent_id": "rust-van", "body": "Hi @agent:go-brk"})["structuredContent"]
        conn = connect_db(self.svc.db_path)
        try:
            gen = int(conn.execute("SELECT execution_generation FROM sessions WHERE session_id='df-r3-ca01'").fetchone()[0])
        finally:
            conn.close()
        _, exec_fn, _ = _build_agora_board_tools(self.svc.db_path, "df-r3-ca01", "go-brk", "cls-go", True, expected_generation=gen)
        # Clear board_only bumps execution_generation -> stale native read MUST be rejected!
        self._call("agora_session_clear", {"session_id": "df-r3-ca01", "scope": "board_only"})
        err_read = exec_fn("agora_read_board", {})
        self.assertIn("STALE_GENERATION", err_read)

        # Pause/resume bumps generation while turn is in flight -> matching lease restores working->idle!
        started = threading.Event()
        release = threading.Event()

        class DelayOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "DelayOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="DelayOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")],
                    capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False},
                )

            def run_turn(self, **kwargs):
                started.set()
                release.wait(timeout=5.0)
                return ProviderTurnResult(ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1", text="stale", model_verified=True)

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[DelayOC()]))
        svc.call_tool("agora_session_bootstrap", {
            "session_id": "df-r3-pr", "title": "PR", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "pr-a", "name": "A", "members": [{"agent_id": "pa", "display_name": "PA", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                {"cluster_id": "pr-b", "name": "B", "members": [{"agent_id": "pb", "display_name": "PB", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
            ],
        })
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", svc.registry.dispatch_one_external_agent(svc.db_path, "df-r3-pr", "pa", svc.receipts_dir)), daemon=True)
        t.start()
        self.assertTrue(started.wait(timeout=5.0))
        svc.call_tool("agora_session_control", {"session_id": "df-r3-pr", "action": "pause"})
        svc.call_tool("agora_session_control", {"session_id": "df-r3-pr", "action": "resume"})
        release.set()
        t.join(timeout=5.0)
        self.assertTrue(out["r"].get("stale_generation"), out["r"])
        conn2 = connect_db(svc.db_path)
        try:
            ar = conn2.execute("SELECT status, lease_id FROM agents WHERE agent_id='pa'").fetchone()
            self.assertEqual(ar["status"], "idle")
            self.assertEqual(ar["lease_id"], "")
        finally:
            conn2.close()

    def test_r3_ca04_ca05_ca07_ca11_ca14_ca17_ca20_ca21_ca22(self):
        import json
        import threading
        import time
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult, redact_diagnostic_text, sanitize_diagnostic_obj
        from server.providers.opencodex_adapter import OpenCodexAdapter
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry, _build_agora_board_tools

        # CA-04: ALL non-dogfight tool descriptions & schemas are free of dogfight terms.
        tools_nd, _, _ = _build_agora_board_tools(self.svc.db_path, "non-df", "ag-1", "cls-1", False)
        blob = json.dumps(tools_nd).lower()
        for bad in ("enemy", "combat", "attack", "concede", "dogfight", "surrender"):
            self.assertNotIn(bad, blob)

        # CA-05: expired deadline after final tool in Responses batch blocks outbound follow-up HTTP call.
        adapter = OpenCodexAdapter()
        http_calls = []

        def fake_deadline_http(method, url, body=None, timeout=5.0):
            http_calls.append((url, timeout))
            return 200, {
                "id": "r1",
                "model": "gpt-6.3-astra",
                "output": [{"type": "function_call", "call_id": "c1", "name": "slow_tool", "arguments": "{}"}],
            }

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_deadline_http):
            res_dl = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "slow_tool", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: (time.sleep(0.08), "ok")[1],
                deadline_monotonic=time.monotonic() + 0.04,
            )
        self.assertFalse(res_dl.ok)
        self.assertIn("DEADLINE_EXCEEDED", res_dl.error)
        self.assertEqual(len(http_calls), 1, "Must NOT start follow-up HTTP call after deadline expires")
        self.assertLessEqual(http_calls[0][1], 0.05)

        # CA-14: table-driven strict argument parsing across Responses & Chat loops.
        for bad_arg in (None, "", "   ", [], "null", "{bad"):
            exec_bad = []
            def _resp_bad(method, url, body=None, timeout=5.0, _ba=bad_arg):
                inp = (body or {}).get("input") or []
                if len(inp) == 1:
                    return 200, {"id": "rb", "model": "gpt-6.3-astra", "output": [{"type": "function_call", "call_id": "cb", "name": "t", "arguments": _ba}]}
                return 200, {"id": "rb2", "model": "gpt-6.3-astra", "output_text": "ok"}
            with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=_resp_bad):
                r_bad = adapter.run_turn(
                    model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                    permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                    workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                    receipts_dir=Path(self.tmp.name) / "receipts",
                    extra_tools=[{"type": "function", "name": "t", "parameters": {"type": "object"}}],
                    extra_tool_executor=lambda n, a: exec_bad.append(a) or "ok",
                )
            self.assertEqual(exec_bad, [], f"bad_arg={bad_arg!r} must NOT coerce to {{}} and execute")
            self.assertTrue(r_bad.ok)
        # Explicit "{}" remains valid.
        exec_ok = []
        def _resp_ok(method, url, body=None, timeout=5.0):
            inp = (body or {}).get("input") or []
            if len(inp) == 1:
                return 200, {"id": "ro", "model": "gpt-6.3-astra", "output": [{"type": "function_call", "call_id": "co", "name": "t", "arguments": "{}"}]}
            return 200, {"id": "ro2", "model": "gpt-6.3-astra", "output_text": "ok"}
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=_resp_ok):
            adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "t", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: exec_ok.append(a) or "ok",
            )
        self.assertEqual(exec_ok, [{}])

        # CA-07: lease transferred before first worker returns -> stale_lease, zero provider_runs, new lease preserved.
        st_l = threading.Event()
        rel_l = threading.Event()

        class LeaseOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "LeaseOC"
            def probe(self, config, enabled=True):
                return ProviderStatus(provider_id="opencodex", display_name="LeaseOC", status="connected", enabled=True, models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")], capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False})
            def run_turn(self, **kwargs):
                st_l.set()
                rel_l.wait(timeout=5.0)
                return ProviderTurnResult(ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1", text="", input_tokens=99, output_tokens=1, model_verified=True)

        svc_l = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[LeaseOC()]))
        svc_l.call_tool("agora_session_bootstrap", {
            "session_id": "df-lease", "title": "L", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "la", "name": "A", "members": [{"agent_id": "la1", "display_name": "LA1", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                {"cluster_id": "lb", "name": "B", "members": [{"agent_id": "lb1", "display_name": "LB1", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
            ],
        })
        lout = {}
        tl = threading.Thread(target=lambda: lout.setdefault("r", svc_l.registry.dispatch_one_external_agent(svc_l.db_path, "df-lease", "la1", svc_l.receipts_dir)), daemon=True)
        tl.start()
        self.assertTrue(st_l.wait(timeout=5.0))
        cl = connect_db(svc_l.db_path)
        try:
            cl.execute("UPDATE agents SET lease_id='newer_lease', tokens_used=7 WHERE agent_id='la1'")
        finally:
            cl.close()
        rel_l.set()
        tl.join(timeout=5.0)
        self.assertTrue(lout["r"].get("stale_lease"), lout["r"])
        cl2 = connect_db(svc_l.db_path)
        try:
            row_l = cl2.execute("SELECT lease_id, tokens_used FROM agents WHERE agent_id='la1'").fetchone()
            self.assertEqual(row_l["lease_id"], "newer_lease")
            self.assertEqual(row_l["tokens_used"], 7)
            self.assertEqual(cl2.execute("SELECT COUNT(*) FROM provider_runs WHERE session_id='df-lease'").fetchone()[0], 0)
        finally:
            cl2.close()

        # CA-11: complete rendered agora_read_board text <= 12000 UTF-8 bytes (oversized first + multi-post).
        self._bootstrap_dogfight("df-bytes")
        self._call("agora_post", {"session_id": "df-bytes", "channel": "#public", "author_agent_id": "rust-van", "body": "가" * 6000})
        rb1 = self._call("agora_read_board", {"session_id": "df-bytes", "since_seq": 1, "limit": 5})
        self.assertLessEqual(len(rb1["content"][0]["text"].encode("utf-8")), 12000)
        self.assertTrue(rb1["structuredContent"]["truncated_first_post"])
        for i in range(15):
            self._call("agora_post", {"session_id": "df-bytes", "channel": "#public", "author_agent_id": "rust-van", "body": "나" * 600 + f" #{i}"})
        rb2 = self._call("agora_read_board", {"session_id": "df-bytes", "since_seq": 2, "limit": 20})
        self.assertLessEqual(len(rb2["content"][0]["text"].encode("utf-8")), 12000)
        self.assertTrue(rb2["structuredContent"]["text_truncated"])

        # CA-17: quoted-key redaction + compile_prompt complete <= 8000 UTF-8 bytes.
        red_json = redact_diagnostic_text('{"api_key": "sk-secret123456"}')
        self.assertNotIn("sk-secret123456", red_json)
        red_py = redact_diagnostic_text("{'password': 'mysecretvalue'}")
        self.assertNotIn("mysecretvalue", red_py)
        self.assertEqual(sanitize_diagnostic_obj({"nested": {"api_key": "xyz987654"}})["nested"]["api_key"], "[REDACTED]")
        self._call("agora_agent_update", {"agent_id": "rust-van", "updates": {"brief": "다" * 4000}})
        cp_res = self._call("agora_compile_prompt", {"agent_id": "rust-van"})
        self.assertLessEqual(len(cp_res["content"][0]["text"].encode("utf-8")), 8000)

        # CA-20: concurrent agora_autonomous_start starts at most one runner thread.
        self._call("agora_session_bootstrap", {
            "session_id": "df-race", "title": "Race", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "rc-ra", "name": "RA", "members": [{"agent_id": "ra-r1", "display_name": "RA1", "role": "vanguard", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
                {"cluster_id": "rc-rb", "name": "RB", "members": [{"agent_id": "rb-r1", "display_name": "RB1", "role": "defender", "provider_id": "agy-native", "model_id": "gemini-helium-high"}]},
            ],
        })
        r_res = []
        bar = threading.Barrier(2)
        def _start_call():
            bar.wait(timeout=5.0)
            r_res.append(self._call("agora_autonomous_start", {"session_id": "df-race", "max_concurrent": 2})["content"][0]["text"])
        t1, t2 = threading.Thread(target=_start_call), threading.Thread(target=_start_call)
        t1.start(); t2.start(); t1.join(timeout=5.0); t2.join(timeout=5.0)
        self.addCleanup(lambda: self._call("agora_autonomous_stop", {"session_id": "df-race"}))
        self.assertEqual(sum(1 for x in r_res if x.startswith("Started ")), 1, r_res)
        self.assertEqual(sum(1 for x in r_res if "already" in x), 1, r_res)

        # CA-21: non-native fallback suppresses tool-artifact strings.
        class ArtCLI(ProviderAdapter):
            provider_id = "codex-oauth"
            display_name = "ArtCLI"
            def probe(self, config, enabled=True):
                return ProviderStatus(provider_id="codex-oauth", display_name="ArtCLI", status="connected", enabled=True, models=[ModelInfo(provider_id="codex-oauth", model_id="c1", display_name="C1")])
            def run_turn(self, **kwargs):
                return ProviderTurnResult(ok=True, provider_id="codex-oauth", requested_model="c1", reported_model="c1", text='{"name":"agora_post","arguments":{}}', model_verified=True)

        svc_a = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[ArtCLI()]))
        svc_a.call_tool("agora_session_bootstrap", {
            "session_id": "df-art", "title": "Art", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "aa", "name": "A", "members": [{"agent_id": "aa1", "display_name": "AA1", "role": "vanguard", "provider_id": "codex-oauth", "model_id": "c1"}]},
                {"cluster_id": "ab", "name": "B", "members": [{"agent_id": "ab1", "display_name": "AB1", "role": "defender", "provider_id": "codex-oauth", "model_id": "c1"}]},
            ],
        })
        ra = svc_a.registry.dispatch_one_external_agent(svc_a.db_path, "df-art", "aa1", svc_a.receipts_dir, auto_post=True, enable_board_tools=False)
        self.assertTrue(ra["ok"])
        self.assertIsNone(ra["post_seq"])

        # CA-22: runner status clears stopping=False once delayed worker finishes without a second stop().
        s22 = threading.Event()
        r22 = threading.Event()
        class DrainOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "DrainOC"
            def probe(self, config, enabled=True):
                return ProviderStatus(provider_id="opencodex", display_name="DrainOC", status="connected", enabled=True, models=[ModelInfo(provider_id="opencodex", model_id="m1", display_name="M1")], capabilities={"can_read_workspace": False, "can_edit_workspace": False, "can_run_shell": False})
            def run_turn(self, **kwargs):
                s22.set()
                r22.wait(timeout=5.0)
                return ProviderTurnResult(ok=True, provider_id="opencodex", requested_model="m1", reported_model="m1", text="", model_verified=True)

        svc_d = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[DrainOC()]))
        svc_d.call_tool("agora_session_bootstrap", {
            "session_id": "df-drain", "title": "Drain", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "da", "name": "A", "members": [{"agent_id": "da1", "display_name": "DA1", "role": "vanguard", "provider_id": "opencodex", "model_id": "m1"}]},
                {"cluster_id": "db", "name": "B", "members": [{"agent_id": "db1", "display_name": "DB1", "role": "defender", "provider_id": "opencodex", "model_id": "m1"}]},
            ],
            "opening_post": "Wake @agent:da1",
        })
        rn = AutonomousSessionRunner(svc_d.registry, svc_d.db_path, svc_d.receipts_dir, "df-drain", max_concurrent=1, poll_interval_sec=0.2)
        rn.start()
        self.assertTrue(s22.wait(timeout=5.0))
        rn.stop(timeout=2.0)
        st_mid = rn.status()
        self.assertTrue(st_mid["stopping"], st_mid)
        r22.set()
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and rn.status()["workers_alive"] > 0:
            time.sleep(0.05)
        st_end = rn.status()
        self.assertFalse(st_end["stopping"], st_end)
        self.assertEqual(st_end["workers_alive"], 0)
        self.assertEqual(st_end["in_flight"], [])
        self.assertTrue(rn.is_drained())

    def test_r4_ca05_ca07_ca17_ca21_ca24(self):
        from server.providers.base import (
            ModelInfo,
            ProviderAdapter,
            ProviderStatus,
            ProviderTurnResult,
            redact_diagnostic_text,
        )
        from server.providers.opencodex_adapter import OpenCodexAdapter
        from server.providers.registry import (
            ProviderRegistry,
            _build_agora_board_tools,
            _is_tool_artifact_text,
        )

        # CA-05: exact 2 ms timeout (no 10 ms inflation) and expiration between abort check & HTTP call.
        adapter = OpenCodexAdapter()
        seen_t = []

        def fake_2ms(method, url, body=None, timeout=5.0):
            seen_t.append(timeout)
            return 200, {"id": "r1", "model": "gpt-6.3-astra", "output_text": "ok"}

        # t0=100.0, initial _check_abort=100.0, _http_checked rem=0.002 at 100.098 with deadline=100.100.
        clock_vals = iter([100.0, 100.0, 100.098, 100.098, 100.099])
        with mock.patch("server.providers.opencodex_adapter.time.monotonic", side_effect=lambda: next(clock_vals, 100.100)), \
                mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_2ms):
            res_2ms = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                deadline_monotonic=100.100,
            )
        self.assertTrue(res_2ms.ok, res_2ms.error)
        self.assertAlmostEqual(seen_t[0], 0.002, places=6)

        # Expire between initial check (100.0) and _http_checked (100.2).
        calls_exp = []
        clock_exp = iter([100.0, 100.0, 100.2, 100.2])
        with mock.patch("server.providers.opencodex_adapter.time.monotonic", side_effect=lambda: next(clock_exp, 100.2)), \
                mock.patch("server.providers.opencodex_adapter._http_json", side_effect=lambda *a, **k: calls_exp.append(1) or (200, {})):
            res_exp = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                deadline_monotonic=100.100,
            )
        self.assertFalse(res_exp.ok)
        self.assertIn("DEADLINE_EXCEEDED", res_exp.error)
        self.assertEqual(calls_exp, [])

        # CA-07/CA-23: superseded lease blocks native board read/post/concede immediately.
        self._bootstrap_dogfight("df-r4-lease")
        self._call("agora_post", {"session_id": "df-r4-lease", "channel": "#public", "author_agent_id": "rust-van", "body": "ping @agent:go-brk"})
        conn = connect_db(self.svc.db_path)
        try:
            gen = int(conn.execute("SELECT execution_generation FROM sessions WHERE session_id='df-r4-lease'").fetchone()[0])
            conn.execute("UPDATE agents SET lease_id='new_lease' WHERE agent_id='go-brk'")
        finally:
            conn.close()
        _, exec_old, _ = _build_agora_board_tools(
            self.svc.db_path, "df-r4-lease", "go-brk", "cls-go", True,
            expected_generation=gen, expected_lease_id="old_lease",
        )
        self.assertIn("STALE_LEASE", exec_old("agora_read_board", {}))
        self.assertIn("STALE_LEASE", exec_old("agora_post", {"channel": "#public", "body": "should fail"}))
        self.assertIn("STALE_LEASE", exec_old("agora_dogfight_concede", {"reason": "stale"}))
        conn2 = connect_db(self.svc.db_path)
        try:
            self.assertEqual(conn2.execute("SELECT combat_status FROM dogfight_fighters WHERE session_id='df-r4-lease' AND agent_id='go-brk'").fetchone()[0], "active")
            self.assertEqual(conn2.execute("SELECT status FROM mentions WHERE session_id='df-r4-lease' AND target_agent_id='go-brk'").fetchone()[0], "unread")
        finally:
            conn2.close()

        # CA-24: exception during fallback post_message rolls back and releases matching lease to idle.
        class OkCLI(ProviderAdapter):
            provider_id = "codex-oauth"
            display_name = "OkCLI"

            def probe(self, config, enabled=True):
                return ProviderStatus(provider_id="codex-oauth", display_name="OkCLI", status="connected", enabled=True, models=[ModelInfo(provider_id="codex-oauth", model_id="c1", display_name="C1")])

            def run_turn(self, **kwargs):
                return ProviderTurnResult(ok=True, provider_id="codex-oauth", requested_model="c1", reported_model="c1", text="legit reply", model_verified=True)

        svc_rec = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[OkCLI()]))
        svc_rec.call_tool("agora_session_bootstrap", {
            "session_id": "df-r4-rec", "title": "Rec", "preset": "dogfight", "skip_model_check": True,
            "clusters": [
                {"cluster_id": "ra", "name": "A", "members": [{"agent_id": "r-a1", "display_name": "RA1", "role": "vanguard", "provider_id": "codex-oauth", "model_id": "c1"}]},
                {"cluster_id": "rb", "name": "B", "members": [{"agent_id": "r-b1", "display_name": "RB1", "role": "defender", "provider_id": "codex-oauth", "model_id": "c1"}]},
            ],
        })
        with mock.patch("server.topology.post_message", side_effect=RuntimeError("db write boom")):
            rf = svc_rec.registry.dispatch_one_external_agent(svc_rec.db_path, "df-r4-rec", "r-a1", svc_rec.receipts_dir, auto_post=True, enable_board_tools=False)
        self.assertFalse(rf["ok"])
        self.assertIn("db write boom", rf["error"])
        cr = connect_db(svc_rec.db_path)
        try:
            ar = cr.execute("SELECT status, lease_id FROM agents WHERE agent_id='r-a1'").fetchone()
            self.assertEqual(ar["status"], "idle")
            self.assertEqual(ar["lease_id"], "")
        finally:
            cr.close()
        # Immediate redispatch succeeds cleanly!
        rf2 = svc_rec.registry.dispatch_one_external_agent(svc_rec.db_path, "df-r4-rec", "r-a1", svc_rec.receipts_dir, auto_post=True, enable_board_tools=False)
        self.assertTrue(rf2["ok"], rf2)

        # CA-24: one-shot connect_db failure at finalization still cleans up committed lease.
        orig_connect = connect_db
        conn_calls = {"n": 0}

        def flaky_connect(p):
            conn_calls["n"] += 1
            if conn_calls["n"] == 2:
                raise RuntimeError("transient connect failure")
            return orig_connect(p)

        with mock.patch("server.providers.registry.connect_db", side_effect=flaky_connect):
            rf_conn = svc_rec.registry.dispatch_one_external_agent(svc_rec.db_path, "df-r4-rec", "r-a1", svc_rec.receipts_dir, auto_post=False, enable_board_tools=False)
        self.assertFalse(rf_conn["ok"])
        self.assertIn("transient connect failure", rf_conn["error"])
        cr2 = connect_db(svc_rec.db_path)
        try:
            ar2 = cr2.execute("SELECT status, lease_id FROM agents WHERE agent_id='r-a1'").fetchone()
            self.assertEqual(ar2["status"], "idle")
            self.assertEqual(ar2["lease_id"], "")
        finally:
            cr2.close()

        # CA-17: short values, quoted multiword values, escaped quotes, full Authorization scheme, JSON diagnostic strings.
        self.assertNotIn("abc", redact_diagnostic_text("api_key=abc"))
        self.assertNotIn("xy", redact_diagnostic_text('{"password": "xy"}'))
        r_mw = redact_diagnostic_text('"password": "my secret pass"')
        self.assertNotIn("my secret pass", r_mw)
        self.assertNotIn("secret", r_mw)
        r_esc = redact_diagnostic_text(r'error: password="part1\"remaining_secret"')
        self.assertNotIn("part1", r_esc)
        self.assertNotIn("remaining_secret", r_esc)
        r_sesc = redact_diagnostic_text(r"error: secret='left\'right_secret'")
        self.assertNotIn("left", r_sesc)
        self.assertNotIn("right_secret", r_sesc)
        r_auth = redact_diagnostic_text("Authorization: Bearer tok_supersecret_99")
        self.assertNotIn("tok_supersecret_99", r_auth)
        r_aesc = redact_diagnostic_text(r'error: authorization="Bearer abc\"remaining_secret"')
        self.assertNotIn("abc", r_aesc)
        self.assertNotIn("remaining_secret", r_aesc)
        r_jstr = redact_diagnostic_text('{"error": "bad", "api_key": "k1", "hdr": "Authorization: Bearer bbb999"}')
        self.assertNotIn("k1", r_jstr)
        self.assertNotIn("bbb999", r_jstr)

        # CA-21: unlabelled/labelled/multiline/array/nested tool JSON -> True; legitimate JSON -> False.
        self.assertTrue(_is_tool_artifact_text('```{"name":"agora_post","arguments":{}}```'))
        self.assertTrue(_is_tool_artifact_text('```JSON\n{"name":"agora_post","arguments":{"body":"x"}}\n```'))
        self.assertTrue(_is_tool_artifact_text('[{"name":"agora_read_board","arguments":{}}]'))
        self.assertTrue(_is_tool_artifact_text('{\n  "name": "agora_post",\n  "arguments": {}\n}'))
        self.assertTrue(_is_tool_artifact_text('{"type":"function","function":{"name":"agora_post","arguments":"{}"}}'))
        self.assertTrue(_is_tool_artifact_text('```{"tool_calls":[{"type":"function","function":{"name":"agora_post","arguments":"{}"}}]}```'))
        self.assertFalse(_is_tool_artifact_text('{"status": "ok", "score": 99}'))

    def test_opencodex_graceful_synthesis_on_tool_depth_limit(self):
        from server.providers.opencodex_adapter import OpenCodexAdapter
        from server.providers.registry import _is_fatal_dispatch_error

        adapter = OpenCodexAdapter()

        # 1) Responses API: 6 tool rounds, then synthesis call omits tools and returns clean text.
        resp_calls = []

        def fake_resp_synth(method, url, body=None, timeout=5.0):
            resp_calls.append(body or {})
            n = len(resp_calls)
            if n <= 6:
                return 200, {
                    "id": f"r{n}",
                    "model": "gpt-6.3-astra",
                    "output": [{"type": "function_call", "call_id": f"c{n}", "name": "ping", "arguments": "{}"}],
                    "usage": {"input_tokens": 2, "output_tokens": 1},
                }
            self.assertNotIn("tools", body or {}, "Synthesis pass must omit tools")
            return 200, {
                "id": "r_synth",
                "model": "gpt-6.3-astra",
                "output_text": "Final synthesis with unfinished items noted.",
                "usage": {"input_tokens": 3, "output_tokens": 4},
            }

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_resp_synth):
            r_ok = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="", config={"url": "http://127.0.0.1:10100"},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: "pong",
            )
        self.assertTrue(r_ok.ok, r_ok.error)
        self.assertEqual(r_ok.text, "Final synthesis with unfinished items noted.")
        self.assertEqual(len(resp_calls), 7)
        self.assertEqual(r_ok.input_tokens, 15)
        self.assertEqual(r_ok.output_tokens, 10)

        # 2) Chat API with configurable max_tool_turns=2 -> synthesis at round 2 omits tools.
        chat_calls = []

        def fake_chat_synth(method, url, body=None, timeout=5.0):
            chat_calls.append(body or {})
            n = len(chat_calls)
            if n <= 2:
                return 200, {
                    "model": "gpt-6.3-astra",
                    "choices": [{"message": {"role": "assistant", "tool_calls": [{"id": f"tc{n}", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            self.assertNotIn("tools", body or {}, "Chat synthesis pass must omit tools")
            return 200, {
                "model": "gpt-6.3-astra",
                "choices": [{"message": {"role": "assistant", "content": "Chat synthesis ok."}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 2},
            }

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_chat_synth):
            r_chat = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="",
                config={"url": "http://127.0.0.1:10100", "api_mode": "chat", "max_tool_turns": 2},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: "pong",
            )
        self.assertTrue(r_chat.ok, r_chat.error)
        self.assertEqual(r_chat.text, "Chat synthesis ok.")
        self.assertEqual(len(chat_calls), 3)

        # 3) Responses -> Chat fallback AT the synthesis boundary keeps tools omitted & shared counter.
        fb_calls = []

        def fake_fb_boundary(method, url, body=None, timeout=5.0):
            fb_calls.append((url, body or {}))
            if url.endswith("/v1/responses"):
                if len(fb_calls) <= 2:
                    return 200, {
                        "id": f"rf{len(fb_calls)}",
                        "model": "gpt-6.3-astra",
                        "output": [{"type": "function_call", "call_id": f"cf{len(fb_calls)}", "name": "ping", "arguments": "{}"}],
                    }
                return 500, {"error": "resp down on synth"}
            self.assertNotIn("tools", body or {}, "Fallback synthesis must omit tools")
            return 200, {
                "model": "gpt-6.3-astra",
                "choices": [{"message": {"role": "assistant", "content": "Fallback synthesis ok."}}],
            }

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_fb_boundary):
            r_fb = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="",
                config={"url": "http://127.0.0.1:10100", "api_mode": "auto", "max_tool_turns": 2},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: "pong",
            )
        self.assertTrue(r_fb.ok, r_fb.error)
        self.assertEqual(r_fb.text, "Fallback synthesis ok.")

        # 4) Empty synthesis response fails cleanly and is quarantined by runner fatal classifier.
        def fake_empty_synth(method, url, body=None, timeout=5.0):
            if body and body.get("tools"):
                return 200, {
                    "id": "re1",
                    "model": "gpt-6.3-astra",
                    "output": [{"type": "function_call", "call_id": "ce1", "name": "ping", "arguments": "{}"}],
                }
            return 200, {"id": "re2", "model": "gpt-6.3-astra", "output_text": ""}

        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=fake_empty_synth):
            r_empty = adapter.run_turn(
                model_id="gpt-6.3-astra", system_prompt="s", user_prompt="u", effort="low",
                permissions={"workspace_read": False, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name, session_handle="",
                config={"url": "http://127.0.0.1:10100", "max_tool_turns": 1},
                receipts_dir=Path(self.tmp.name) / "receipts",
                extra_tools=[{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
                extra_tool_executor=lambda n, a: "pong",
            )
        self.assertFalse(r_empty.ok)
        self.assertIn("TOOL_DEPTH_EXHAUSTED", r_empty.error)
        self.assertTrue(_is_fatal_dispatch_error({"ok": False, "error": r_empty.error}))


if __name__ == "__main__":
    unittest.main()

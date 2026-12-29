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
        self.assertEqual(SCHEMA_VERSION, 4)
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
        self.assertEqual(SCHEMA_VERSION, 4)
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
            finally:
                conn.close()

            # Re-run init_db twice (migrate v3 -> v4, then idempotent v4 -> v4).
            init_db(dbp)
            init_db(dbp)
            conn = connect_db(dbp)
            try:
                self.assertEqual(get_hive_meta(conn, "schema_version"), "4")
                tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for tbl in ("dogfight_state", "dogfight_fighters", "dogfight_agreements"):
                    self.assertIn(tbl, tables)
                idxs = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
                for idx in ("idx_dogfight_fighters_cluster", "idx_dogfight_agreements_prop"):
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
                # Force fallback to /v1/chat/completions on follow-up HTTP 500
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
        mcp_src = (ROOT / "server" / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn("--autonomous-run", mcp_src)
        skill_src = (ROOT / "skills" / "agora-dogfight" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("agora_autonomous_start", skill_src)
        self.assertIn("ZERO rounds", skill_src)
        self.assertIn("ZERO invented caps", skill_src)


if __name__ == "__main__":
    unittest.main()

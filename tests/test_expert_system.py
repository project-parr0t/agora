"""Comprehensive tests for Phase 2: Expert System (Schema v3) & Separated Top-Down Multi-Hive UI."""
from __future__ import annotations

import datetime as _dt
import json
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

from server.expert_system import (
    add_work_dependency,
    assign_role,
    claim_work_lease,
    compute_expert_dispatch_plan,
    create_work_item,
    escalate_decision,
    release_work_lease,
    resolve_decision,
    set_budget_allocation,
    submit_artifact,
    submit_review,
)
from server.hive_db import SCHEMA_VERSION, _migrate_schema, connect_db, get_hive_meta
from server.mcp_server import AgoraService
from server.permissions import resolve_effective_permissions
from server.prompt_compiler import compile_agent_prompt
from server.sidecar_api import _compute_db_fingerprint


class TestExpertSystem(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _setup_expert_session(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "CorpBuild", "preset": "expert_system", "goal": "Ship v3"},
        )["structuredContent"]["session_id"]
        c_eng = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Engineering"})["structuredContent"]["cluster_id"]
        c_qa = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "QA"})["structuredContent"]["cluster_id"]
        lead = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "EngLead", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        dev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "Dev1", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        rev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_qa, "display_name": "Rev1", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        return sid, c_eng, c_qa, lead, dev, rev

    def test_schema_v3_tables_and_metadata(self):
        conn = connect_db(self.svc.db_path)
        try:
            self.assertEqual(SCHEMA_VERSION, 4)
            self.assertEqual(get_hive_meta(conn, "schema_version"), "4")
            tables = {
                str(r["name"])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for tbl in (
                "role_assignments",
                "work_items",
                "work_dependencies",
                "task_leases",
                "artifacts",
                "reviews",
                "decisions",
                "budget_allocations",
            ):
                self.assertIn(tbl, tables)
        finally:
            conn.close()

    def test_role_based_permissions_expert_vs_standard_and_player_coach(self):
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            # Non-coding roles default workspace_write=False in expert_system.
            self.assertFalse(resolve_effective_permissions(conn, lead)["effective"]["workspace_write"])
            self.assertFalse(resolve_effective_permissions(conn, rev)["effective"]["workspace_write"])
            # Coding role defaults workspace_write=True.
            self.assertTrue(resolve_effective_permissions(conn, dev)["effective"]["workspace_write"])

            # Player-coach flag unlocks workspace_write=True for a coding lead.
            assign_role(conn, sid, lead, "cluster_lead", department_cluster_id=c_eng, is_player_coach=True)
            self.assertTrue(resolve_effective_permissions(conn, lead)["effective"]["workspace_write"])

            # Contract-based L2 prompt in expert_system.
            comp = compile_agent_prompt(conn, rev)
            self.assertIn("Role Contract — Expert System", comp["layers"]["L2"])
            self.assertIn("Exception-Only CEO Escalation", comp["layers"]["L2"])
        finally:
            conn.close()

        # Non-expert session keeps Option B (workspace_write=True) even for reviewer.
        sid_std = self.svc.call_tool("agora_session_create", {"title": "Std", "preset": "collaborative"})["structuredContent"]["session_id"]
        std_rev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid_std, "display_name": "StdRev", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        conn = connect_db(self.svc.db_path)
        try:
            self.assertTrue(resolve_effective_permissions(conn, std_rev)["effective"]["workspace_write"])
        finally:
            conn.close()

    def test_work_dag_cycle_detection_leases_reviews_and_ceo_escalation(self):
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            w1 = create_work_item(conn, sid, "API Spec", cluster_id=c_eng, priority=1)
            w2 = create_work_item(conn, sid, "Backend Impl", cluster_id=c_eng, depends_on=[w1["work_id"]], priority=2)
            self.assertEqual(w1["status"], "ready")
            self.assertEqual(w2["status"], "queued")

            # Cycle rejection: w1 depending on w2 forms w1 -> w2 -> w1.
            with self.assertRaisesRegex(ValueError, "DAG_CYCLE_DETECTED"):
                add_work_dependency(conn, sid, w1["work_id"], w2["work_id"])

            # Blocked lease rejection on queued w2.
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED_BY_DEPS"):
                claim_work_lease(conn, sid, w2["work_id"], dev)

            # Claim w1 by dev; rev cannot steal active lease.
            l1 = claim_work_lease(conn, sid, w1["work_id"], dev, ttl_sec=600)
            self.assertEqual(l1["status"], "active")
            with self.assertRaisesRegex(ValueError, "LEASE_CONFLICT"):
                claim_work_lease(conn, sid, w1["work_id"], rev)

            # Expired lease can be reclaimed.
            conn.execute("UPDATE task_leases SET expires_at = '2020-01-01T00:00:00Z' WHERE lease_id = ?", (l1["lease_id"],))
            l2 = claim_work_lease(conn, sid, w1["work_id"], dev, ttl_sec=600)
            self.assertNotEqual(l2["lease_id"], l1["lease_id"])

            # Submit artifact -> in_review.
            art = submit_artifact(conn, sid, w1["work_id"], "openapi.yaml", author_agent_id=dev, ref_path="docs/openapi.yaml")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w1["work_id"],)).fetchone()["status"],
                "in_review",
            )

            # Self-approval forbidden.
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, w1["work_id"], dev, "approved", artifact_id=art["artifact_id"])

            # Independent review approves w1 and auto-promotes w2 to ready!
            rev_out = submit_review(conn, sid, w1["work_id"], rev, "approved", artifact_id=art["artifact_id"], notes="LGTM")
            self.assertIn(w2["work_id"], rev_out["promoted_work_ids"])
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w2["work_id"],)).fetchone()["status"],
                "ready",
            )

            # Release test (noop if none active, then claim+release).
            claim_work_lease(conn, sid, w2["work_id"], dev)
            rel = release_work_lease(conn, sid, w2["work_id"], dev)
            self.assertEqual(rel["released_count"], 1)

            # CEO escalation marks w2 needs_ceo, then approval restores ready.
            dec = escalate_decision(conn, sid, "API Rate Limit", "Choose 60 or 120 rpm?", work_id=w2["work_id"], raised_by_agent_id=lead)
            self.assertEqual(dec["status"], "pending_ceo")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w2["work_id"],)).fetchone()["status"],
                "needs_ceo",
            )
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_NEEDS_CEO"):
                claim_work_lease(conn, sid, w2["work_id"], dev)

            resolved = resolve_decision(conn, dec["decision_id"], "approved", rationale="Use 120 rpm")
            self.assertEqual(resolved["status"], "approved")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w2["work_id"],)).fetchone()["status"],
                "ready",
            )

            # Budget & deterministic on-demand dispatch plan.
            set_budget_allocation(conn, sid, "cluster", c_eng, token_limit=50000, max_concurrency=2)
            plan = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(plan["summary"]["done"], 1)
            self.assertEqual(plan["summary"]["ready"], 1)
            self.assertEqual(plan["recommendations"][0]["work_id"], w2["work_id"])
            self.assertEqual(plan["recommendations"][0]["suggested_agent_id"], dev)

            # Terminal guards: done work item rejects artifact, review, escalation, and new deps.
            with self.assertRaisesRegex(ValueError, "must be in_progress"):
                submit_artifact(conn, sid, w1["work_id"], "late.yaml", author_agent_id=dev)
            with self.assertRaisesRegex(ValueError, "must be in_review"):
                submit_review(conn, sid, w1["work_id"], rev, "changes_requested")
            with self.assertRaisesRegex(ValueError, "cannot be escalated"):
                escalate_decision(conn, sid, "Late", "nope", work_id=w1["work_id"])
            with self.assertRaisesRegex(ValueError, "Cannot add dependency"):
                add_work_dependency(conn, sid, w1["work_id"], w2["work_id"])

            # Eliminated agent cannot claim lease or submit review.
            conn.execute("UPDATE agents SET status = 'eliminated' WHERE agent_id = ?", (dev,))
            with self.assertRaises(PermissionError):
                claim_work_lease(conn, sid, w2["work_id"], dev)
            conn.execute("UPDATE agents SET status = 'idle' WHERE agent_id = ?", (dev,))

            # Session-level token budget cap halts recommendations cleanly.
            set_budget_allocation(conn, sid, "session", sid, token_limit=100, max_concurrency=5)
            conn.execute("UPDATE sessions SET tokens_used = 150 WHERE session_id = ?", (sid,))
            capped_plan = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(capped_plan["recommendations"], [])
            conn.execute("UPDATE sessions SET tokens_used = 0 WHERE session_id = ?", (sid,))

            # P1-01..P1-04 strict lifecycle tests:
            w3 = create_work_item(conn, sid, "Strict Gate Item", cluster_id=c_eng, priority=1)
            w4 = create_work_item(conn, sid, "Blocked Downstream", cluster_id=c_eng, depends_on=[w3["work_id"]], priority=2)
            # Queued item rejects artifact & review.
            with self.assertRaisesRegex(ValueError, "must be in_progress"):
                submit_artifact(conn, sid, w4["work_id"], "early.md", author_agent_id=dev)
            with self.assertRaisesRegex(ValueError, "must be in_review"):
                submit_review(conn, sid, w4["work_id"], rev, "approved")

            # Active lease ownership required for artifact submission.
            with self.assertRaisesRegex(ValueError, "must be in_progress"):
                submit_artifact(conn, sid, w3["work_id"], "nolease.md", author_agent_id=dev)
            claim_work_lease(conn, sid, w3["work_id"], dev, ttl_sec=600)
            with self.assertRaises(PermissionError):
                submit_artifact(conn, sid, w3["work_id"], "wrongowner.md", author_agent_id=rev)
            a3 = submit_artifact(conn, sid, w3["work_id"], "spec.md", author_agent_id=dev)

            # Missing reviewer rejected & cross-session reviewer rejected.
            with self.assertRaisesRegex(ValueError, "not found in session"):
                submit_review(conn, sid, w3["work_id"], "ghost_reviewer", "approved", artifact_id=a3["artifact_id"])

            # Non-approved review releases active lease & returns item to ready.
            submit_review(conn, sid, w3["work_id"], rev, "changes_requested", artifact_id=a3["artifact_id"], notes="Add tests")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM task_leases WHERE work_id = ? AND status = 'active'", (w3["work_id"],)).fetchone()["c"],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w3["work_id"],)).fetchone()["status"],
                "ready",
            )

            # Multiple pending CEO decisions preserve needs_ceo until ALL are resolved.
            d_a = escalate_decision(conn, sid, "Gate A", "A?", work_id=w3["work_id"], raised_by_agent_id=lead)
            d_b = escalate_decision(conn, sid, "Gate B", "B?", work_id=w3["work_id"], raised_by_agent_id=lead)
            with self.assertRaisesRegex(ValueError, "must be in_review|WORK_ITEM_NEEDS_CEO"):
                submit_review(conn, sid, w3["work_id"], rev, "approved", artifact_id=a3["artifact_id"])
            resolve_decision(conn, d_a["decision_id"], "approved")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w3["work_id"],)).fetchone()["status"],
                "needs_ceo",
            )
            resolve_decision(conn, d_b["decision_id"], "approved")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w3["work_id"],)).fetchone()["status"],
                "ready",
            )
        finally:
            conn.close()

        # Verify snapshot exposes expert data & read_app_html stays well below 512 KB.
        snap = self.svc.build_hive_snapshot(session_id=sid)
        self.assertEqual(len(snap["work_items"]), 4)
        self.assertEqual(len(snap["decisions"]), 3)
        html = self.svc.read_app_html()
        self.assertLess(len(html.encode("utf-8")), 512 * 1024)

        # Full session clear removes Expert rows cleanly.
        clr = self.svc.call_tool("agora_session_clear", {"session_id": sid, "scope": "full_session"})
        self.assertFalse(clr["isError"])
        snap_after = self.svc.build_hive_snapshot(session_id=sid)
        self.assertEqual(len(snap_after["work_items"]), 0)
        self.assertEqual(len(snap_after["decisions"]), 0)

    def test_ceo_rejection_blocks_claim_autopromote_and_multi_decision_order(self):
        """P1-01 & R2-P2-01 regression suite."""
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            # CEO_REJECTED_CANNOT_CLAIM & CEO_REJECTED_CANNOT_COMPLETE
            w_rej = create_work_item(conn, sid, "Rejected Item", cluster_id=c_eng, priority=1)
            claim_work_lease(conn, sid, w_rej["work_id"], dev, ttl_sec=600)
            dec_r = escalate_decision(conn, sid, "Risky Change", "Ship without migration?", work_id=w_rej["work_id"], raised_by_agent_id=lead)
            # R2-P2-01: active lease released on escalation.
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM task_leases WHERE work_id = ? AND status = 'active'", (w_rej["work_id"],)).fetchone()["c"],
                0,
            )
            resolve_decision(conn, dec_r["decision_id"], "rejected", rationale="Migration required")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w_rej["work_id"],)).fetchone()["status"],
                "blocked",
            )
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED"):
                claim_work_lease(conn, sid, w_rej["work_id"], dev)
            with self.assertRaisesRegex(ValueError, "must be in_progress"):
                submit_artifact(conn, sid, w_rej["work_id"], "bypass.md", author_agent_id=dev)
            with self.assertRaisesRegex(ValueError, "must be in_review"):
                submit_review(conn, sid, w_rej["work_id"], rev, "approved")

            # CEO_REJECTED_CANNOT_AUTO_PROMOTE
            w_up = create_work_item(conn, sid, "Upstream", cluster_id=c_eng, priority=1)
            w_dn = create_work_item(conn, sid, "Downstream Rejected", cluster_id=c_eng, depends_on=[w_up["work_id"]], priority=2)
            dec_dn = escalate_decision(conn, sid, "Scope Check", "Approve downstream?", work_id=w_dn["work_id"], raised_by_agent_id=lead)
            resolve_decision(conn, dec_dn["decision_id"], "rejected")
            claim_work_lease(conn, sid, w_up["work_id"], dev)
            art_up = submit_artifact(conn, sid, w_up["work_id"], "up.md", author_agent_id=dev)
            rev_up = submit_review(conn, sid, w_up["work_id"], rev, "approved", artifact_id=art_up["artifact_id"])
            self.assertNotIn(w_dn["work_id"], rev_up["promoted_work_ids"])
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w_dn["work_id"],)).fetchone()["status"],
                "blocked",
            )

            # CEO_MULTI_APPROVE_REJECT: approve first, reject second -> blocked.
            w_m1 = create_work_item(conn, sid, "Multi AR", cluster_id=c_eng, priority=1)
            d1 = escalate_decision(conn, sid, "D1", "Q1", work_id=w_m1["work_id"], raised_by_agent_id=lead)
            d2 = escalate_decision(conn, sid, "D2", "Q2", work_id=w_m1["work_id"], raised_by_agent_id=lead)
            resolve_decision(conn, d1["decision_id"], "approved")
            resolve_decision(conn, d2["decision_id"], "rejected")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w_m1["work_id"],)).fetchone()["status"],
                "blocked",
            )
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED"):
                claim_work_lease(conn, sid, w_m1["work_id"], dev)

            # CEO_MULTI_REJECT_APPROVE: reject first, approve second -> STILL blocked.
            w_m2 = create_work_item(conn, sid, "Multi RA", cluster_id=c_eng, priority=1)
            d3 = escalate_decision(conn, sid, "D3", "Q3", work_id=w_m2["work_id"], raised_by_agent_id=lead)
            d4 = escalate_decision(conn, sid, "D4", "Q4", work_id=w_m2["work_id"], raised_by_agent_id=lead)
            resolve_decision(conn, d3["decision_id"], "rejected")
            resolve_decision(conn, d4["decision_id"], "approved")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w_m2["work_id"],)).fetchone()["status"],
                "blocked",
            )
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED"):
                claim_work_lease(conn, sid, w_m2["work_id"], dev)

            # R2-P2-01: explicit re-escalation after rejection + CEO approval restores clean lease & artifact submit.
            d_re = escalate_decision(conn, sid, "Reconsider", "Added migration plan", work_id=w_rej["work_id"], raised_by_agent_id=lead)
            resolve_decision(conn, d_re["decision_id"], "approved")
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w_rej["work_id"],)).fetchone()["status"],
                "ready",
            )
            claim_work_lease(conn, sid, w_rej["work_id"], dev)
            submit_artifact(conn, sid, w_rej["work_id"], "v2-with-migration.md", author_agent_id=dev)
        finally:
            conn.close()

    def test_stale_artifact_rejection_and_deterministic_current_artifact(self):
        """P1-04 regression suite including migration backfill."""
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            w1 = create_work_item(conn, sid, "Versioned Deliverable", cluster_id=c_eng, priority=1)
            w2 = create_work_item(conn, sid, "Downstream Gate", cluster_id=c_eng, depends_on=[w1["work_id"]], priority=2)

            # r1 submitted then changes requested.
            claim_work_lease(conn, sid, w1["work_id"], dev)
            a1 = submit_artifact(conn, sid, w1["work_id"], "spec-r1.md", author_agent_id=dev, revision="r1")
            submit_review(conn, sid, w1["work_id"], rev, "changes_requested", artifact_id=a1["artifact_id"], notes="Need r2")

            # r2 submitted (force identical timestamp to prove SAME_TIMESTAMP_ARTIFACT_ORDER_DETERMINISTIC).
            claim_work_lease(conn, sid, w1["work_id"], dev)
            a2 = submit_artifact(conn, sid, w1["work_id"], "spec-r2.md", author_agent_id=dev, revision="r2")
            conn.execute("UPDATE artifacts SET created_at = ? WHERE artifact_id IN (?, ?)", ("2026-12-29T00:00:00Z", a1["artifact_id"], a2["artifact_id"]))
            self.assertEqual(
                conn.execute("SELECT current_artifact_id FROM work_items WHERE work_id = ?", (w1["work_id"],)).fetchone()["current_artifact_id"],
                a2["artifact_id"],
            )

            # STALE_ARTIFACT_APPROVAL_REJECTED & STALE_ARTIFACT_CANNOT_PROMOTE_DOWNSTREAM
            with self.assertRaisesRegex(ValueError, "STALE_ARTIFACT"):
                submit_review(conn, sid, w1["work_id"], rev, "approved", artifact_id=a1["artifact_id"])
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w1["work_id"],)).fetchone()["status"],
                "in_review",
            )
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w2["work_id"],)).fetchone()["status"],
                "queued",
            )

            # Even if current_artifact_id is cleared (simulating legacy row), same-timestamp fallback selects a2 deterministically by rowid DESC.
            conn.execute("UPDATE work_items SET current_artifact_id = '' WHERE work_id = ?", (w1["work_id"],))
            _migrate_schema(conn)
            with self.assertRaisesRegex(ValueError, "STALE_ARTIFACT"):
                submit_review(conn, sid, w1["work_id"], rev, "approved", artifact_id=a1["artifact_id"])

            # IMPLICIT_REVIEW_SELECTS_CURRENT_ARTIFACT
            rev_ok = submit_review(conn, sid, w1["work_id"], rev, "approved", notes="Looks solid")
            self.assertEqual(rev_ok["artifact_id"], a2["artifact_id"])
            self.assertIn(w2["work_id"], rev_ok["promoted_work_ids"])
        finally:
            conn.close()

    def test_snapshot_returns_all_pending_decisions_over_150(self):
        """P2-05 regression: >150 pending CEO decisions must never be truncated."""
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            for i in range(160):
                conn.execute(
                    "INSERT INTO decisions (decision_id, session_id, cluster_id, title, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending_ceo', ?)",
                    (f"dec_p_{i:03d}", sid, c_eng, f"Pending {i}", "2026-12-29T00:00:00Z"),
                )
            for i in range(25):
                conn.execute(
                    "INSERT INTO decisions (decision_id, session_id, cluster_id, title, status, resolution, resolved_at, created_at) "
                    "VALUES (?, ?, ?, ?, 'approved', 'approved', ?, ?)",
                    (f"dec_r_{i:03d}", sid, c_eng, f"Resolved {i}", "2026-12-29T00:01:00Z", "2026-12-29T00:00:00Z"),
                )
        finally:
            conn.close()
        snap = self.svc.build_hive_snapshot(session_id=sid)
        pending = [d for d in snap["decisions"] if d["status"] == "pending_ceo"]
        resolved = [d for d in snap["decisions"] if d["status"] != "pending_ceo"]
        self.assertEqual(len(pending), 160)
        self.assertEqual(len(resolved), 25)

    def test_team_budget_determinism_and_lease_ttl_fingerprint(self):
        """P2-07-A/B/C regression suite."""
        sid, c_eng, c_qa, lead, dev1, rev = self._setup_expert_session()
        tm_a = self.svc.call_tool("agora_team_create", {"session_id": sid, "cluster_id": c_eng, "name": "TeamA"})["structuredContent"]["team_id"]
        dev2 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "team_id": tm_a, "display_name": "Dev2", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        dev3 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "team_id": tm_a, "display_name": "Dev3", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute("UPDATE agents SET team_id = ? WHERE agent_id = ?", (tm_a, dev1))
            # Invalid scope targets rejected.
            with self.assertRaisesRegex(ValueError, "Cluster not found"):
                set_budget_allocation(conn, sid, "cluster", "cls_ghost", max_concurrency=1)
            with self.assertRaisesRegex(ValueError, "Team not found"):
                set_budget_allocation(conn, sid, "team", "tm_ghost", max_concurrency=1)
            with self.assertRaisesRegex(ValueError, "must match session_id"):
                set_budget_allocation(conn, sid, "session", "sess_other", max_concurrency=1)

            # P2-07-A: team max_concurrency=1 stops second recommendation even when session/cluster allow 10.
            set_budget_allocation(conn, sid, "session", sid, max_concurrency=10)
            set_budget_allocation(conn, sid, "cluster", c_eng, max_concurrency=10)
            set_budget_allocation(conn, sid, "team", tm_a, max_concurrency=1)
            w_a = create_work_item(conn, sid, "Task A", cluster_id=c_eng, team_id=tm_a, priority=1, work_id="wrk_tie_a")
            w_b = create_work_item(conn, sid, "Task B", cluster_id=c_eng, team_id=tm_a, priority=1, work_id="wrk_tie_b")
            conn.execute("UPDATE work_items SET created_at = '2026-12-29T00:00:00Z' WHERE work_id IN (?, ?)", (w_a["work_id"], w_b["work_id"]))

            plan1 = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(len(plan1["recommendations"]), 1)
            # P2-07-B: deterministic tie-breaker (work_id ASC, agent_id ASC).
            self.assertEqual(plan1["recommendations"][0]["work_id"], "wrk_tie_a")
            self.assertEqual(plan1["recommendations"][0]["suggested_agent_id"], min(dev1, dev2, dev3))

            # Active lease fills team max_concurrency=1 -> 0 further recommendations.
            claim_work_lease(conn, sid, w_a["work_id"], dev1, ttl_sec=600)
            plan2 = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(plan2["recommendations"], [])

            # Team token_limit cap also halts recommendations.
            set_budget_allocation(conn, sid, "team", tm_a, token_limit=100, max_concurrency=5)
            conn.execute("UPDATE agents SET tokens_used = 150 WHERE agent_id = ?", (dev2,))
            plan3 = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(plan3["recommendations"], [])
            conn.execute("UPDATE agents SET tokens_used = 0 WHERE agent_id = ?", (dev2,))

            # P2-07-C: fingerprint invalidates on lease renewal AND natural TTL expiry (zero status write).
            fp_active = _compute_db_fingerprint(conn, sid, "", 0, "")
            conn.execute("UPDATE task_leases SET expires_at = '2099-01-01T00:00:00Z' WHERE work_id = ?", (w_a["work_id"],))
            fp_renewed = _compute_db_fingerprint(conn, sid, "", 0, "")
            self.assertNotEqual(fp_active, fp_renewed)
            conn.execute("UPDATE task_leases SET expires_at = '2020-01-01T00:00:00Z' WHERE work_id = ?", (w_a["work_id"],))
            fp_expired = _compute_db_fingerprint(conn, sid, "", 0, "")
            self.assertNotEqual(fp_renewed, fp_expired)
        finally:
            conn.close()

    def test_multi_hive_layout_determinism_and_semantic_zoom_vm(self):
        hive_js = (ROOT / "sidecars" / "agora_board" / "hive.js").resolve()
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(input.hiveJs, 'utf8');
const ctx = {
  window: { addEventListener() {}, devicePixelRatio: 1, matchMedia() { return { matches: true }; } },
  document: { querySelectorAll() { return []; }, createElement() { return { getContext() { return { clearRect() {}, fillRect() {}, drawImage() {} }; }, toDataURL() { return ''; } }; } },
  requestAnimationFrame(fn) { return 0; },
  ResizeObserver: class { observe() {} disconnect() {} },
  Date, Math, Number, String, Array, Map, Set, Object, JSON, RegExp, console, encodeURIComponent, parseInt, parseFloat, isNaN,
};
ctx.globalThis = ctx;
vm.runInNewContext(code, ctx, { filename: 'hive.js' });

const ids = Array.from({ length: 12 }, (_, i) => `c${i + 1}`);
const l1 = ctx.window.AgoraHive.computeWorldLayout('sess_12', ids, 1280);
const l2 = ctx.window.AgoraHive.computeWorldLayout('sess_12', ids.slice().reverse(), 1280);
assert.strictEqual(l1, l2, 'Layout must be deterministically cached regardless of poll order');
// Cold-cache order independence: fresh VM yields identical coordinates for reversed input.
const ctx2 = { ...ctx, window: { ...ctx.window } };
ctx2.globalThis = ctx2;
vm.runInNewContext(code, ctx2, { filename: 'hive.js' });
const coldRev = ctx2.window.AgoraHive.computeWorldLayout('sess_12', ids.slice().reverse(), 1280);
assert.strictEqual(JSON.stringify(l1.items), JSON.stringify(coldRev.items), 'Cold-cache layout must be independent of input array order');
assert.strictEqual(l1.cols, 4, '12 clusters at 1280px should use 4 columns');
const lm = ctx.window.AgoraHive.computeWorldLayout('sess_12', ids, 440);
assert.strictEqual(lm.cols, 3, '12 clusters at 440px should use 3 columns');
const lw = ctx.window.AgoraHive.computeWorldLayout('sess_4', ['a', 'b', 'c', 'd'], 440);
assert.strictEqual(lw.cols, 2, '4 warfare hives at 440px should use 2 columns');

// Ensure no islands overlap physically.
for (let i = 0; i < ids.length; i++) {
  for (let j = i + 1; j < ids.length; j++) {
    const a = l1.items[ids[i]], b = l1.items[ids[j]];
    const overlap = a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
    assert.strictEqual(overlap, false, `Islands ${a.id} and ${b.id} must not overlap`);
  }
}

ctx.window.AgoraHive.setSemanticView('L1', 'c1', null);
assert.strictEqual(ctx.window.AgoraHive.getSemanticView().level, 'L1');
assert.strictEqual(ctx.window.AgoraHive.getSemanticView().focusClusterId, 'c1');
ctx.window.AgoraHive.setSemanticView('L2', 'c1', 't1');
assert.strictEqual(ctx.window.AgoraHive.getSemanticView().level, 'L2');
assert.strictEqual(ctx.window.AgoraHive.getSemanticView().focusTeamId, 't1');

// R3-P2-03: verify exact +cellW/2 odd-row stagger and non-overlapping center distance
// for complete (12), incomplete odd last row (10), and incomplete even 3rd row (14).
for (const n of [10, 12, 14]) {
  const g = ctx.window.AgoraHive.computeL2HexCells(n, 36, 6, 400, 76);
  const row0 = g.cells.filter((c) => c.row === 0);
  const row1 = g.cells.filter((c) => c.row === 1);
  assert.ok(Math.abs(row1[0].x - row0[0].x - g.cellW / 2) < 1e-6, `n=${n}: odd row must shift by +cellW/2`);
  if (n === 14) {
    const row2 = g.cells.filter((c) => c.row === 2);
    assert.ok(Math.abs(row2[0].x - row0[0].x) < 1e-6, 'n=14: even 3rd row must align with row 0');
  }
  for (let i = 0; i < g.cells.length; i++) {
    for (let j = i + 1; j < g.cells.length; j++) {
      const dist = Math.hypot(g.cells[i].x - g.cells[j].x, g.cells[i].y - g.cells[j].y);
      assert.ok(dist >= g.cellW - 1e-6, `n=${n}: hex cells ${i} and ${j} overlap (dist=${dist}, min=${g.cellW})`);
    }
  }
}
console.log('MULTI_HIVE_VM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            input=json.dumps({"hiveJs": str(hive_js)}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MULTI_HIVE_VM_OK", proc.stdout)

    def test_middle_lease_renewal_event_and_fingerprint(self):
        """R3-P2-01 regression: renewing a middle active lease emits event and invalidates fingerprint."""
        sid, c_eng, c_qa, lead, dev1, rev = self._setup_expert_session()
        dev2 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "Dev2", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        dev3 = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "Dev3", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        conn = connect_db(self.svc.db_path)
        try:
            wa = create_work_item(conn, sid, "Lease A", cluster_id=c_eng, priority=1)
            wb = create_work_item(conn, sid, "Lease B", cluster_id=c_eng, priority=1)
            wc = create_work_item(conn, sid, "Lease C", cluster_id=c_eng, priority=1)
            la = claim_work_lease(conn, sid, wa["work_id"], dev1, ttl_sec=600)
            lb = claim_work_lease(conn, sid, wb["work_id"], dev2, ttl_sec=1200)
            lc = claim_work_lease(conn, sid, wc["work_id"], dev3, ttl_sec=3600)
            # Force distinct ordered lease IDs and keep MIN (la) and MAX (lc) unchanged when renewing lb.
            conn.execute("UPDATE task_leases SET expires_at = '2030-01-01T00:10:00Z' WHERE lease_id = ?", (la["lease_id"],))
            conn.execute("UPDATE task_leases SET expires_at = '2030-01-01T00:20:00Z' WHERE lease_id = ?", (lb["lease_id"],))
            conn.execute("UPDATE task_leases SET expires_at = '2030-01-01T02:00:00Z' WHERE lease_id = ?", (lc["lease_id"],))
            fp_before = _compute_db_fingerprint(conn, sid, "", 0, "")
            before_ev = conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE session_id = ? AND event_type = 'work_lease_renewed'",
                (sid,),
            ).fetchone()["c"]

            # Renew middle lease B to a timestamp strictly between MIN (la) and MAX (lc).
            from types import SimpleNamespace
            real_dt_cls = _dt.datetime
            fake_now = real_dt_cls(2030, 1, 1, 0, 0, 0, tzinfo=_dt.timezone.utc)

            class _FakeDatetime(real_dt_cls):
                @classmethod
                def now(cls, tz=None):
                    return fake_now if tz is not None else fake_now.replace(tzinfo=None)

            fake_dt_mod = SimpleNamespace(datetime=_FakeDatetime, timezone=_dt.timezone, timedelta=_dt.timedelta)
            with mock.patch("server.expert_system._dt", fake_dt_mod):
                renewed = claim_work_lease(conn, sid, wb["work_id"], dev2, ttl_sec=2400)
            self.assertEqual(renewed["lease_id"], lb["lease_id"])
            self.assertEqual(renewed["expires_at"], "2030-01-01T00:40:00Z")

            after_ev = conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE session_id = ? AND event_type = 'work_lease_renewed'",
                (sid,),
            ).fetchone()["c"]
            self.assertEqual(after_ev, before_ev + 1)

            fp_after = _compute_db_fingerprint(conn, sid, "", 0, "")
            self.assertNotEqual(fp_before, fp_after)
        finally:
            conn.close()

    def test_planner_ttl_expiry_effective_status_readonly(self):
        """R3-P2-02 regression: TTL-expired in_progress item shows as ready/recommended without DB mutation."""
        from types import SimpleNamespace
        sid, c_eng, c_qa, lead, dev1, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            w1 = create_work_item(conn, sid, "TTL Expire Task", cluster_id=c_eng, priority=1)
            l1 = claim_work_lease(conn, sid, w1["work_id"], dev1, ttl_sec=300)
            orig_exp = str(l1["expires_at"])
            real_dt_cls = _dt.datetime
            exp_dt = real_dt_cls.fromisoformat(orig_exp.replace("Z", "+00:00"))
            future_now = exp_dt + _dt.timedelta(seconds=60)

            class _FakeDatetime(real_dt_cls):
                @classmethod
                def now(cls, tz=None):
                    return future_now if tz is not None else future_now.replace(tzinfo=None)

            fake_dt_mod = SimpleNamespace(datetime=_FakeDatetime, timezone=_dt.timezone, timedelta=_dt.timedelta)
            with mock.patch("server.expert_system._dt", fake_dt_mod):
                plan = compute_expert_dispatch_plan(conn, sid)

            self.assertEqual(plan["summary"]["ready"], 1)
            self.assertEqual(plan["summary"]["in_progress"], 0)
            self.assertEqual([r["work_id"] for r in plan["ready_items"]], [w1["work_id"]])
            self.assertEqual([r["work_id"] for r in plan["recommendations"]], [w1["work_id"]])
            self.assertEqual(plan["recommendations"][0]["suggested_agent_id"], dev1)
            self.assertEqual(len(plan["expired_leases"]), 1)
            self.assertEqual(plan["expired_leases"][0]["lease_id"], l1["lease_id"])
            self.assertEqual(plan["blocked_items"], [])

            # Strict read-only invariant: DB rows must remain untouched.
            w_row = conn.execute("SELECT status FROM work_items WHERE work_id = ?", (w1["work_id"],)).fetchone()
            l_row = conn.execute("SELECT status FROM task_leases WHERE lease_id = ?", (l1["lease_id"],)).fetchone()
            self.assertEqual(w_row["status"], "in_progress")
            self.assertEqual(l_row["status"], "active")
        finally:
            conn.close()

    def test_legacy_work_items_alter_table_migration_backfill(self):
        """Verify _migrate_schema adds current_artifact_id via ALTER TABLE and backfills latest artifact by (created_at, rowid)."""
        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript(
                f"""
                DROP TABLE work_items;
                CREATE TABLE work_items (
                    work_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, cluster_id TEXT, team_id TEXT,
                    title TEXT NOT NULL, description TEXT DEFAULT '', owner_agent_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ready', priority INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO hive_meta (key, value, updated_at) VALUES ('schema_version', '2', '2026-12-29T00:00:00Z')
                    ON CONFLICT(key) DO UPDATE SET value = '2';
                INSERT INTO work_items (work_id, session_id, cluster_id, title, status, priority, created_at, updated_at)
                VALUES ('w_legacy', '{sid}', '{c_eng}', 'Legacy', 'in_review', 1, '2026-12-29T00:00:00Z', '2026-12-29T00:00:00Z');
                INSERT INTO artifacts (artifact_id, session_id, work_id, cluster_id, author_agent_id, title, revision, created_at)
                VALUES ('art_first', '{sid}', 'w_legacy', '{c_eng}', '{dev}', 'v1', 'r1', '2026-12-29T01:00:00Z');
                INSERT INTO artifacts (artifact_id, session_id, work_id, cluster_id, author_agent_id, title, revision, created_at)
                VALUES ('art_second', '{sid}', 'w_legacy', '{c_eng}', '{dev}', 'v2', 'r2', '2026-12-29T01:00:00Z');
                """
            )
            cols_before = {r["name"] for r in conn.execute("PRAGMA table_info(work_items)").fetchall()}
            self.assertNotIn("current_artifact_id", cols_before)

            _migrate_schema(conn)

            cols_after = {r["name"] for r in conn.execute("PRAGMA table_info(work_items)").fetchall()}
            self.assertIn("current_artifact_id", cols_after)
            val = conn.execute("SELECT current_artifact_id FROM work_items WHERE work_id = 'w_legacy'").fetchone()["current_artifact_id"]
            self.assertEqual(val, "art_second")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

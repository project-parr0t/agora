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
    get_plan_approval_status,
    release_work_lease,
    resolve_decision,
    review_plan,
    set_budget_allocation,
    submit_artifact,
    submit_plan,
    submit_review,
)
from server.hive_db import SCHEMA_VERSION, _migrate_schema, connect_db, get_hive_meta
from server.mcp_server import AgoraService
from server.permissions import resolve_effective_permissions
from server.prompt_compiler import compile_agent_prompt
from server.verification_engine import set_quality_gate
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
            self.assertEqual(SCHEMA_VERSION, 6)
            self.assertEqual(get_hive_meta(conn, "schema_version"), "6")
            wi_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(work_items)").fetchall()}
            for col in ("work_kind", "requires_audit_approval", "plan_revision"):
                self.assertIn(col, wi_cols)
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

    def test_expert_autonomous_board_tools_and_all_work_done(self):
        """Verify role-gated expert_system native tools, governance checks, and ALL_WORK_DONE termination."""
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry, _build_agora_board_tools

        sid, c_eng, c_qa, lead, dev, rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            w1 = create_work_item(conn, sid, "Auto Spec", cluster_id=c_eng, owner_agent_id=dev, priority=1)
        finally:
            conn.close()

        # P0-4: Coding role (implementer) gets work/artifact tools ONLY, NOT review/quality-gate tools.
        dev_tools, dev_exec, dev_actions = _build_agora_board_tools(
            self.svc.db_path, sid, dev, c_eng, False, is_expert=True, agent_role="implementer"
        )
        tool_names = {t["name"] for t in dev_tools}
        for req_name in ("agora_expert_dispatch_plan", "agora_expert_work_lease", "agora_expert_artifact_submit"):
            self.assertIn(req_name, tool_names)
        for denied_name in ("agora_expert_review_submit", "agora_quality_gate_set"):
            self.assertNotIn(denied_name, tool_names)
        self.assertIn("PERMISSION_DENIED", dev_exec("agora_expert_review_submit", {"work_id": w1["work_id"], "verdict": "approved", "notes": "self"}))
        self.assertIn("PERMISSION_DENIED", dev_exec("agora_quality_gate_set", {"cluster_id": c_eng, "gate_name": "auto_gate", "status": "passed"}))

        # P0-5: Assigned ready work cannot be hijacked by another agent (including reviewer/manager).
        _, rev_exec_pre, _ = _build_agora_board_tools(
            self.svc.db_path, sid, rev, c_qa, False, is_expert=True, agent_role="reviewer"
        )
        hijack_res = rev_exec_pre("agora_expert_work_lease", {"work_id": w1["work_id"], "action": "claim"})
        self.assertIn("PERMISSION_DENIED", hijack_res)

        self.assertTrue(json.loads(dev_exec("agora_expert_dispatch_plan", {}))["ok"])
        self.assertTrue(json.loads(dev_exec("agora_expert_work_lease", {"work_id": w1["work_id"], "action": "claim"}))["ok"])
        art_res = json.loads(
            dev_exec(
                "agora_expert_artifact_submit",
                {"work_id": w1["work_id"], "title": "Spec", "summary": "Done"},
            )
        )
        self.assertTrue(art_res["ok"])
        self.assertEqual(len(dev_actions), 2)

        # Independent reviewer approves via native tool & sets quality gate.
        rev_tools, rev_exec, rev_actions = _build_agora_board_tools(
            self.svc.db_path, sid, rev, c_qa, False, is_expert=True, agent_role="reviewer"
        )
        rev_tool_names = {t["name"] for t in rev_tools}
        self.assertIn("agora_expert_review_submit", rev_tool_names)
        self.assertIn("agora_quality_gate_set", rev_tool_names)
        rev_res = json.loads(
            rev_exec("agora_expert_review_submit", {"work_id": w1["work_id"], "verdict": "approved", "notes": "OK"})
        )
        self.assertTrue(rev_res["ok"])

        # P0-3: Quality gate enforces stored DB producer_agent_id (blocks omitted/spoofed producer & coding verifier).
        conn = connect_db(self.svc.db_path)
        try:
            set_quality_gate(conn, sid, c_eng, "auto_gate", "pending", producer_agent_id=dev)
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, c_eng, "auto_gate", "passed", producer_agent_id="", verifier_agent_id=dev)
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, c_eng, "auto_gate", "passed", producer_agent_id=lead, verifier_agent_id=rev)
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, c_eng, "new_gate", "passed", producer_agent_id=lead, verifier_agent_id=dev)
        finally:
            conn.close()

        gate_res = json.loads(
            rev_exec("agora_quality_gate_set", {"cluster_id": c_eng, "gate_name": "auto_gate", "status": "passed"})
        )
        self.assertTrue(gate_res["ok"])
        self.assertEqual(gate_res["gate"]["producer_agent_id"], dev)
        # Waived gate is blocked from autonomous tool surface.
        self.assertIn("ERROR:", rev_exec("agora_quality_gate_set", {"cluster_id": c_eng, "gate_name": "auto_gate", "status": "waived"}))
        self.assertEqual(len(rev_actions), 2)

        # Runner stops cleanly with ALL_WORK_DONE when every work item is done.
        runner = AutonomousSessionRunner(ProviderRegistry(), self.svc.db_path, self.svc.receipts_dir, sid, poll_interval_sec=0.2)
        runner.start()
        runner._thread.join(timeout=5.0)
        st = runner.status()
        self.assertFalse(st["running"])
        self.assertEqual(st["stopped_reason"], "ALL_WORK_DONE")

    def test_atomic_expert_bootstrap_and_native_wakeups(self):
        from server.topology import compute_wakeup_plan

        res = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "exp-atomic-1",
                "title": "Atomic Expert",
                "preset": "expert_system",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "ea_dev",
                        "name": "Dev",
                        "members": [
                            {"agent_id": "ea_coder", "display_name": "Coder", "role": "implementer", "provider_id": "agy-native", "model_id": "gemini-helium-high", "runtime_handle": "h-coder"},
                            {"agent_id": "ea_rev", "display_name": "Rev", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high", "runtime_handle": "h-rev"},
                        ],
                    }
                ],
                "budgets": [{"scope_kind": "session", "token_limit": 200000, "max_concurrency": 3}],
                "work_items": [
                    {"work_id": "ew1", "title": "Build", "cluster_id": "ea_dev", "owner_agent_id": "ea_coder"},
                    {"work_id": "ew2", "title": "Deploy", "cluster_id": "ea_dev", "owner_agent_id": "ea_coder", "depends_on": ["ew1"]},
                ],
                "quality_gates": [{"cluster_id": "ea_dev", "gate_name": "build_ok", "producer_agent_id": "ea_coder"}],
            },
        )
        self.assertFalse(res["isError"], res["content"][0]["text"])
        sc = res["structuredContent"]
        self.assertEqual(len(sc["role_assignments"]), 2)
        self.assertEqual(len(sc["budgets"]), 1)
        self.assertEqual(len(sc["work_items"]), 2)
        self.assertEqual(len(sc["quality_gates"]), 1)
        self.assertIn("[subagent=agora-coder]", res["content"][0]["text"])
        self.assertIn("[subagent=agora-worker]", res["content"][0]["text"])
        self.assertIn("agora-monitor", res["content"][0]["text"])

        conn = connect_db(self.svc.db_path)
        try:
            plan = compute_wakeup_plan(conn, "exp-atomic-1")
            wakes = plan["agy_native_wakeups"]
            self.assertTrue(any(w["target_agent_id"] == "ea_coder" and w.get("reason") == "work_ready" for w in wakes))
        finally:
            conn.close()

    def test_opencodex_context_bounding_and_single_flight_reviewer(self):
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.opencodex_adapter import (
            MAX_BOARD_OUTPUT_BYTES,
            MAX_HISTORY_BYTES,
            MAX_TOOL_OUTPUT_BYTES,
            OpenCodexAdapter,
            _compact_tool_output,
            _execute_local_tool,
        )
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry

        # 1) read_file returns bounded excerpt with offset continuation metadata.
        big_file = Path(self.tmp.name) / "big.txt"
        big_file.write_text("A" * 32000, encoding="utf-8")
        out1 = _execute_local_tool("read_file", {"path": "big.txt"}, Path(self.tmp.name), {"workspace_read": True})
        self.assertIn("next=", out1)
        self.assertLessEqual(len(out1.encode("utf-8")), MAX_TOOL_OUTPUT_BYTES)

        # 2) agora_read_board compaction stays <= MAX_BOARD_OUTPUT_BYTES and valid JSON.
        huge_board = json.dumps(
            {
                "ok": True,
                "posts": [{"seq": i, "channel": "#public", "author_agent_id": "a", "post_type": "message", "body": "X" * 2000} for i in range(1, 25)],
                "has_more": False,
                "next_cursor": 25,
                "acked_mentions": 0,
            }
        )
        comp = _compact_tool_output("agora_read_board", huge_board, MAX_BOARD_OUTPUT_BYTES)
        self.assertLessEqual(len(comp.encode("utf-8")), MAX_BOARD_OUTPUT_BYTES)
        self.assertTrue(json.loads(comp)["ok"])

        # 3) Single-flight reviewer routing dispatches only ONE reviewer despite concurrent mentions + in_review,
        #    and suppresses idle manager nudges while agy-native owns a ready work item.
        calls: list[str] = []
        import threading
        import time as _t

        lock = threading.Lock()
        started = threading.Event()
        release = threading.Event()

        class MockOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "MockOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="MockOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="sol", display_name="Sol")],
                )

            def run_turn(self, **kwargs):
                with lock:
                    calls.append(kwargs.get("session_handle") or "turn")
                started.set()
                release.wait(timeout=1.5)
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="sol", reported_model="sol",
                    text="done", model_verified=True,
                )

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[MockOC()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "exp-sf-1",
                "title": "SingleFlight",
                "preset": "expert_system",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "sf_c",
                        "name": "C",
                        "members": [
                            {"agent_id": "sf_dev", "display_name": "Dev", "role": "implementer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                            {"agent_id": "sf_m1", "display_name": "M1", "role": "cluster_lead", "provider_id": "opencodex", "model_id": "sol"},
                            {"agent_id": "sf_m2", "display_name": "M2", "role": "team_lead", "provider_id": "opencodex", "model_id": "sol"},
                            {"agent_id": "sf_qa", "display_name": "QA", "role": "reviewer", "provider_id": "opencodex", "model_id": "sol"},
                        ],
                    }
                ],
                "work_items": [{"work_id": "sfw1", "title": "W1", "cluster_id": "sf_c", "owner_agent_id": "sf_dev"}],
            },
        )
        # While sf_dev (agy-native) owns ready sfw1, idle nudge MUST stay silent (0 calls).
        runner_idle = AutonomousSessionRunner(svc.registry, svc.db_path, svc.receipts_dir, "exp-sf-1", idle_nudge_sec=0.1, poll_interval_sec=0.1)
        runner_idle.start()
        _t.sleep(0.45)
        runner_idle.stop()
        if runner_idle._thread is not None:
            runner_idle._thread.join(timeout=3.0)
        self.assertEqual(len(calls), 0, f"Unexpected idle nudge while native dev owns ready work: {calls}")

        # Submit artifact -> in_review AND mention ALL 3 external managers concurrently.
        conn = connect_db(svc.db_path)
        try:
            claim_work_lease(conn, "exp-sf-1", "sfw1", "sf_dev")
            submit_artifact(conn, "exp-sf-1", "sfw1", "Art", author_agent_id="sf_dev", summary="S")
        finally:
            conn.close()
        svc.call_tool("agora_post", {"session_id": "exp-sf-1", "channel": "#public", "author_agent_id": "sf_dev", "body": "@agent:sf_m1 @agent:sf_m2 @agent:sf_qa please review sfw1"})

        runner_rev = AutonomousSessionRunner(svc.registry, svc.db_path, svc.receipts_dir, "exp-sf-1", max_concurrent=4, poll_interval_sec=0.1)
        runner_rev.start()
        self.assertTrue(started.wait(timeout=3.0))
        _t.sleep(0.35)
        with lock:
            concurrent_count = len(calls)
        release.set()
        runner_rev.stop()
        if runner_rev._thread is not None:
            runner_rev._thread.join(timeout=3.0)
        # Ensure pool worker finishes before tearDown cleans up SQLite file on Windows.
        dl_fin = _t.monotonic() + 3.0
        while _t.monotonic() < dl_fin and runner_rev.status().get("workers_alive", 0) > 0:
            _t.sleep(0.05)
        self.assertEqual(concurrent_count, 1, f"Expected single-flight reviewer dispatch (1), got {concurrent_count}")
        self.assertLessEqual(MAX_HISTORY_BYTES, 16384)

    def test_opencodex_tool_loop_bounds_five_32kb_reads_and_keeps_call_ids_paired(self):
        from server.providers.opencodex_adapter import MAX_REQUEST_INPUT_CHARS, OpenCodexAdapter

        big_file = Path(self.tmp.name) / "huge_loop.txt"
        big_file.write_text("B" * 32000, encoding="utf-8")
        seen_inputs: list[list[dict]] = []
        turn_idx = {"n": 0}

        def _fake_http(method, url, *, body=None, timeout=5.0):
            if body and isinstance(body.get("input"), list):
                seen_inputs.append(body["input"])
            turn_idx["n"] += 1
            n = turn_idx["n"]
            if n <= 5:
                return 200, {
                    "id": f"resp_{n}",
                    "model": "sol",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": f"cid_{n}",
                            "name": "read_file",
                            "arguments": json.dumps({"path": "huge_loop.txt", "offset": (n - 1) * 4096}),
                        }
                    ],
                }
            return 200, {
                "id": "resp_final",
                "model": "sol",
                "usage": {"input_tokens": 100, "output_tokens": 20},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK bounded"}]}],
            }

        adapter = OpenCodexAdapter()
        with mock.patch("server.providers.opencodex_adapter._http_json", side_effect=_fake_http):
            res = adapter.run_turn(
                model_id="sol",
                system_prompt="SYS",
                user_prompt="Read file repeatedly",
                effort="medium",
                permissions={"workspace_read": True, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name,
                session_handle="loop-bound",
                config={"url": "http://127.0.0.1:10100", "api_mode": "responses", "stream": False},
                receipts_dir=Path(self.tmp.name) / "receipts",
            )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.text, "OK bounded")
        self.assertEqual(len(seen_inputs), 6)
        for inp in seen_inputs:
            ser = json.dumps(inp, ensure_ascii=False)
            self.assertLessEqual(len(ser), MAX_REQUEST_INPUT_CHARS)
            self.assertLess(len(ser), 30000)
            fc_ids = {it.get("call_id") for it in inp if isinstance(it, dict) and it.get("type") == "function_call"}
            out_ids = {it.get("call_id") for it in inp if isinstance(it, dict) and it.get("type") == "function_call_output"}
            self.assertTrue(out_ids.issubset(fc_ids), f"Orphaned function_call_output: {out_ids - fc_ids}")

    def test_bootstrap_auto_starts_autonomous_for_dogfight_and_expert_only_when_enabled(self):
        import time as _t
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.registry import ProviderRegistry

        class QuietOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "QuietOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="QuietOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="sol", display_name="Sol")],
                )

            def run_turn(self, **kwargs):
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="sol", reported_model="sol",
                    text="", model_verified=True,
                )

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[QuietOC()]))
        for sid, preset in (("auto-df-def", "dogfight"), ("auto-ex-def", "expert_system")):
            r = svc.call_tool(
                "agora_session_bootstrap",
                {
                    "session_id": sid,
                    "title": sid,
                    "preset": preset,
                    "clusters": [
                        {
                            "cluster_id": f"c_{sid}",
                            "name": "C",
                            "members": [{"agent_id": f"a_{sid}", "display_name": "A", "role": "vanguard" if preset == "dogfight" else "reviewer", "provider_id": "opencodex", "model_id": "sol"}],
                        }
                    ],
                },
            )
            self.assertFalse(r["isError"], r["content"][0]["text"])
            try:
                self.assertIn("autonomous_runner", r["structuredContent"])
                self.assertTrue(r["structuredContent"]["autonomous_runner"]["ok"])
            finally:
                runner = svc._autonomous_runners.get(sid)
                svc.call_tool("agora_autonomous_stop", {"session_id": sid})
                if runner and runner._thread is not None:
                    runner._thread.join(timeout=3.0)
                dl = _t.monotonic() + 3.0
                while runner and _t.monotonic() < dl and runner.status().get("workers_alive", 0) > 0:
                    _t.sleep(0.05)

        r_off = svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "auto-ex-off",
                "title": "OptOut",
                "preset": "expert_system",
                "start_autonomous": False,
                "clusters": [
                    {
                        "cluster_id": "c_off",
                        "name": "C",
                        "members": [{"agent_id": "a_off", "display_name": "A", "role": "reviewer", "provider_id": "opencodex", "model_id": "sol"}],
                    }
                ],
            },
        )
        self.assertFalse(r_off["isError"], r_off["content"][0]["text"])
        self.assertNotIn("autonomous_runner", r_off["structuredContent"])

    def test_read_file_pagination_continuity_and_abandoned_external_recovery(self):
        import re
        import threading
        import time as _t
        from server.providers.base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult
        from server.providers.opencodex_adapter import MAX_TOOL_OUTPUT_BYTES, _compact_tool_output, _execute_local_tool
        from server.providers.registry import AutonomousSessionRunner, ProviderRegistry

        # 1) Pagination byte continuity with UTF-8 multi-byte chars (incl. 4-byte emoji) and tight parallel max_output_bytes.
        sample = ("0123456789한글😀테스트ABCDE\n" * 400).encode("utf-8")
        pfile = Path(self.tmp.name) / "paged.txt"
        pfile.write_bytes(sample)
        reconstructed: list[bytes] = []
        offset = 0
        for cap in (MAX_TOOL_OUTPUT_BYTES, 1024, 1500, 256, MAX_TOOL_OUTPUT_BYTES):
            if offset >= len(sample):
                break
            out = _execute_local_tool(
                "read_file",
                {"path": "paged.txt", "offset": offset},
                Path(self.tmp.name),
                {"workspace_read": True},
                max_output_bytes=cap,
            )
            self.assertLessEqual(len(out.encode("utf-8")), cap)
            self.assertEqual(_compact_tool_output("read_file", out, cap), out)
            m = re.match(r"^\[offset=\d+ shown=\d+/\d+ next=(\d+)\]\n", out)
            if m:
                next_off = int(m.group(1))
                body = out[m.end():].encode("utf-8")
                self.assertEqual(offset + len(body), next_off)
                reconstructed.append(body)
                offset = next_off
            else:
                reconstructed.append(out.encode("utf-8"))
                offset = len(sample)
        while offset < len(sample):
            out = _execute_local_tool(
                "read_file", {"path": "paged.txt", "offset": offset}, Path(self.tmp.name), {"workspace_read": True}
            )
            self.assertLessEqual(len(out.encode("utf-8")), MAX_TOOL_OUTPUT_BYTES)
            m = re.match(r"^\[offset=\d+ shown=\d+/\d+ next=(\d+)\]\n", out)
            if m:
                body = out[m.end():].encode("utf-8")
                next_off = int(m.group(1))
                self.assertEqual(offset + len(body), next_off)
                reconstructed.append(body)
                offset = next_off
            else:
                reconstructed.append(out.encode("utf-8"))
                offset = len(sample)
        self.assertEqual(b"".join(reconstructed), sample)

        # Specific 4-byte emoji split-at-byte-3 boundary test (b"A"*253 + 4-byte emoji + b"tail").
        emoji_sample = b"A" * 253 + "😀".encode("utf-8") + b"tail" * 80
        efile = Path(self.tmp.name) / "emoji.txt"
        efile.write_bytes(emoji_sample)
        e_parts: list[bytes] = []
        e_off = 0
        while e_off < len(emoji_sample):
            out = _execute_local_tool(
                "read_file",
                {"path": "emoji.txt", "offset": e_off},
                Path(self.tmp.name),
                {"workspace_read": True},
                max_output_bytes=300,
            )
            self.assertLessEqual(len(out.encode("utf-8")), 300)
            m = re.match(r"^\[offset=\d+ shown=\d+/\d+ next=(\d+)\]\n", out)
            if m:
                body = out[m.end():].encode("utf-8")
                e_parts.append(body)
                e_off = int(m.group(1))
            else:
                e_parts.append(out.encode("utf-8"))
                e_off = len(emoji_sample)
        self.assertEqual(b"".join(e_parts), emoji_sample)

        # Small-buffer (limit=4) UTF-8 boundary test: b"A" + 4-byte emoji + b"B".
        small_emoji = b"A" + "😀".encode("utf-8") + b"B"
        se_file = Path(self.tmp.name) / "small_emoji.txt"
        se_file.write_bytes(small_emoji)
        se_first = _execute_local_tool(
            "read_file",
            {"path": "small_emoji.txt", "offset": 0, "limit": 4},
            Path(self.tmp.name),
            {"workspace_read": True},
        )
        self.assertEqual(se_first, "[offset=0 shown=1/6 next=1]\nA")
        se_parts: list[bytes] = []
        se_off = 0
        while se_off < len(small_emoji):
            out = _execute_local_tool(
                "read_file",
                {"path": "small_emoji.txt", "offset": se_off, "limit": 4},
                Path(self.tmp.name),
                {"workspace_read": True},
            )
            self.assertNotIn("\ufffd", out)
            m = re.match(r"^\[offset=\d+ shown=\d+/\d+ next=(\d+)\]\n", out)
            if m:
                se_parts.append(out[m.end():].encode("utf-8"))
                se_off = int(m.group(1))
            else:
                se_parts.append(out.encode("utf-8"))
                se_off = len(small_emoji)
        self.assertEqual(b"".join(se_parts), small_emoji)

        # Sub-4-byte limits must be rejected explicitly so a 4-byte UTF-8 char is never split or replaced.
        lead_emoji = "😀B".encode("utf-8")
        le_file = Path(self.tmp.name) / "lead_emoji.txt"
        le_file.write_bytes(lead_emoji)
        for bad_limit in (0, 1, 2, 3):
            err_out = _execute_local_tool(
                "read_file",
                {"path": "lead_emoji.txt", "offset": 0, "limit": bad_limit},
                Path(self.tmp.name),
                {"workspace_read": True},
            )
            self.assertTrue(err_out.startswith("ERROR:"), f"limit={bad_limit} should error, got {err_out!r}")

        # 2) Abandoned external in_progress work item triggers bounded recovery wakeup (does not deadlock).
        woke = threading.Event()
        wake_count = {"n": 0}

        class RecoveryOC(ProviderAdapter):
            provider_id = "opencodex"
            display_name = "RecoveryOC"

            def probe(self, config, enabled=True):
                return ProviderStatus(
                    provider_id="opencodex", display_name="RecoveryOC", status="connected", enabled=True,
                    models=[ModelInfo(provider_id="opencodex", model_id="sol", display_name="Sol")],
                )

            def run_turn(self, **kwargs):
                wake_count["n"] += 1
                woke.set()
                return ProviderTurnResult(
                    ok=True, provider_id="opencodex", requested_model="sol", reported_model="sol",
                    text="still working", model_verified=True,
                )

        svc = AgoraService(self.tmp.name, registry=ProviderRegistry(adapters=[RecoveryOC()]))
        svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "exp-abn-1",
                "title": "Abandoned",
                "preset": "expert_system",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "abn_c",
                        "name": "C",
                        "members": [{"agent_id": "abn_ext", "display_name": "Ext", "role": "implementer", "provider_id": "opencodex", "model_id": "sol"}],
                    }
                ],
                "work_items": [{"work_id": "abnw1", "title": "Stuck", "cluster_id": "abn_c", "owner_agent_id": "abn_ext"}],
            },
        )
        conn = connect_db(svc.db_path)
        try:
            claim_work_lease(conn, "exp-abn-1", "abnw1", "abn_ext")
        finally:
            conn.close()

        runner = AutonomousSessionRunner(svc.registry, svc.db_path, svc.receipts_dir, "exp-abn-1", poll_interval_sec=0.1, idle_nudge_sec=60.0)
        runner.start()
        try:
            self.assertTrue(woke.wait(timeout=3.0), "Abandoned external in_progress item should trigger recovery wakeup")
            _t.sleep(0.45)
        finally:
            runner.stop()
            if runner._thread is not None:
                runner._thread.join(timeout=3.0)
            dl = _t.monotonic() + 3.0
            while _t.monotonic() < dl and runner.status().get("workers_alive", 0) > 0:
                _t.sleep(0.05)
        self.assertGreaterEqual(wake_count["n"], 1)
        self.assertLessEqual(wake_count["n"], 2, f"Expected bounded recovery wakeups (<=2), got {wake_count['n']}")

    def test_work_create_preserves_priority_zero_and_readonly_plan(self):
        from server.providers.registry import _build_agora_board_tools
        from server.topology import compute_wakeup_plan

        sid, c_eng, _c_qa, _lead, dev, rev = self._setup_expert_session()
        r0 = self.svc.call_tool("agora_expert_work_create", {"session_id": sid, "title": "P0 Urgent", "priority": 0})
        self.assertFalse(r0["isError"], r0["content"][0]["text"])
        self.assertEqual(r0["structuredContent"]["priority"], 0)

        r_def = self.svc.call_tool("agora_expert_work_create", {"session_id": sid, "title": "Default P"})
        self.assertEqual(r_def["structuredContent"]["priority"], 2)

        r_none = self.svc.call_tool("agora_expert_work_create", {"session_id": sid, "title": "None P", "priority": None})
        self.assertEqual(r_none["structuredContent"]["priority"], 2)

        # Read-only agora_expert_dispatch_plan succeeds under concurrent write lock (no BEGIN IMMEDIATE).
        _, dev_exec, _ = _build_agora_board_tools(self.svc.db_path, sid, dev, c_eng, False, is_expert=True, agent_role="implementer")
        writer = connect_db(self.svc.db_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            plan_raw = dev_exec("agora_expert_dispatch_plan", {})
            self.assertTrue(json.loads(plan_raw)["ok"], plan_raw)
            writer.execute("ROLLBACK")
        finally:
            writer.close()

        # Foreign-session artifact_id cannot satisfy author lookup in compute_wakeup_plan.
        sid2, c2, _cq2, _l2, dev2, _r2 = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            w_a = create_work_item(conn, sid, "W_A", cluster_id=c_eng, owner_agent_id=dev)
            w_b = create_work_item(conn, sid2, "W_B", cluster_id=c2, owner_agent_id=dev2)
            # Insert artifact in session 2 authored by rev (who is the reviewer in session 1).
            conn.execute(
                "INSERT INTO artifacts (artifact_id, session_id, work_id, cluster_id, author_agent_id, title, revision, created_at) "
                "VALUES ('art_foreign', ?, ?, ?, ?, 'F', 'r1', '2026-12-30T00:00:00Z')",
                (sid2, w_b["work_id"], c2, rev),
            )
            conn.execute(
                "UPDATE work_items SET status='in_review', current_artifact_id='art_foreign' WHERE work_id=?",
                (w_a["work_id"],),
            )
            conn.execute(
                "UPDATE agents SET status='working' WHERE session_id=? AND agent_id!=?",
                (sid, rev),
            )
            conn.execute(
                "UPDATE agents SET provider_id='agy-native', status='idle', runtime_handle='h-rev' WHERE session_id=? AND agent_id=?",
                (sid, rev),
            )
            plan = compute_wakeup_plan(conn, sid)
            # Because art_foreign belongs to sid2 (not sid), rev is NOT treated as art_author of w_a in sid.
            self.assertTrue(any(w["target_agent_id"] == rev and w.get("reason") == "work_in_review" for w in plan["agy_native_wakeups"]))
        finally:
            conn.close()

    def test_plan_audit_governance_conditions_1_to_5(self):
        """Regression suite for Audit binding conditions (1)-(5) in #510."""
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "Governance", "preset": "expert_system", "goal": "Plan-Audit-Exec"},
        )["structuredContent"]["session_id"]
        c_mgmt = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Management"})["structuredContent"]["cluster_id"]
        c_audit = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Audit"})["structuredContent"]["cluster_id"]
        c_eng = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Engineering"})["structuredContent"]["cluster_id"]
        c_qa = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "QA"})["structuredContent"]["cluster_id"]

        pm = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_mgmt, "display_name": "PM", "role": "pm", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        mgmt_rev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_mgmt, "display_name": "MgmtRev", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        auditor = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_audit, "display_name": "Auditor", "role": "auditor", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        audit_lead = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_audit, "display_name": "AuditLead", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        qa_rev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_qa, "display_name": "QARev", "role": "reviewer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        dev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "Dev", "role": "implementer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]

        conn = connect_db(self.svc.db_path)
        try:
            # Create plan item (auto-sets requires_audit_approval=1) and downstream execution item pinned to r1.
            wp = create_work_item(conn, sid, "Master Plan", cluster_id=c_mgmt, owner_agent_id=pm, work_kind="plan", work_id="w_plan_g")
            self.assertEqual(wp["work_kind"], "plan")
            self.assertEqual(wp["requires_audit_approval"], 1)
            we = create_work_item(conn, sid, "Build Feature", cluster_id=c_eng, owner_agent_id=dev, depends_on=[wp["work_id"]], plan_revision="r1", work_id="w_exec_g")
            self.assertEqual(we["status"], "queued")

            # Dispatch plan reports unapproved plan and never recommends coding worker for plan item.
            dp0 = compute_expert_dispatch_plan(conn, sid)
            self.assertFalse(dp0["plan_governance"]["plan_approved"])
            self.assertEqual(dp0["recommendations"], [])

            # Audit role cannot author a plan.
            claim_work_lease(conn, sid, wp["work_id"], pm)
            with self.assertRaises(PermissionError):
                submit_plan(conn, sid, wp["work_id"], "Hijack Plan", author_agent_id=auditor, revision="r1")

            # Submit r1 via MCP tool.
            p_res = self.svc.call_tool(
                "agora_expert_plan_submit",
                {"session_id": sid, "work_id": wp["work_id"], "title": "Plan v1", "author_agent_id": pm, "revision": "r1"},
            )
            self.assertFalse(p_res["isError"], p_res["content"][0]["text"])
            art_r1 = p_res["structuredContent"]["artifact_id"]

            # Condition (3): omitted/empty artifact_id rejected on plan review.
            with self.assertRaisesRegex(ValueError, "ARTIFACT_ID_REQUIRED"):
                submit_review(conn, sid, wp["work_id"], auditor, "approved")
            with self.assertRaisesRegex(ValueError, "ARTIFACT_ID_REQUIRED"):
                review_plan(conn, sid, wp["work_id"], auditor, "approved", artifact_id="")

            # Condition (1): non-audit role, same-cluster reviewer, non-audit cluster reviewer, and coding role denied.
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, wp["work_id"], pm, "approved", artifact_id=art_r1)
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, wp["work_id"], audit_lead, "approved", artifact_id=art_r1)
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, wp["work_id"], mgmt_rev, "approved", artifact_id=art_r1)
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, wp["work_id"], qa_rev, "approved", artifact_id=art_r1)
            with self.assertRaises(PermissionError):
                submit_review(conn, sid, wp["work_id"], dev, "approved", artifact_id=art_r1)

            # changes_requested keeps work ready for revision; r2 supersedes r1.
            submit_review(conn, sid, wp["work_id"], auditor, "changes_requested", artifact_id=art_r1, notes="Add bounds")
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = ?", (wp["work_id"],)).fetchone()["status"], "ready")
            claim_work_lease(conn, sid, wp["work_id"], pm)
            art_r2 = submit_plan(conn, sid, wp["work_id"], "Plan v2", author_agent_id=pm, revision="r2")["artifact_id"]
            with self.assertRaisesRegex(ValueError, "STALE_ARTIFACT"):
                submit_review(conn, sid, wp["work_id"], auditor, "approved", artifact_id=art_r1)

            # Approve r2 -> plan is done at r2, BUT we (pinned to r1) MUST stay re-gated/blocked!
            rev_r2 = self.svc.call_tool(
                "agora_expert_plan_review",
                {"session_id": sid, "work_id": wp["work_id"], "reviewer_agent_id": auditor, "verdict": "approved", "artifact_id": art_r2},
            )
            self.assertFalse(rev_r2["isError"], rev_r2["content"][0]["text"])
            self.assertEqual(rev_r2["structuredContent"]["plan_revision"], "r2")
            self.assertTrue(rev_r2["structuredContent"]["plan_approval"]["plan_approved"])
            self.assertNotIn(we["work_id"], rev_r2["structuredContent"]["promoted_work_ids"])
            with self.assertRaisesRegex(ValueError, "plan_revision"):
                claim_work_lease(conn, sid, we["work_id"], dev)
            dp_mismatch = compute_expert_dispatch_plan(conn, sid)
            self.assertEqual(dp_mismatch["recommendations"], [])
            self.assertTrue(any(b["work_id"] == we["work_id"] and any("plan_revision" in x for x in b["blockers"]) for b in dp_mismatch["blocked_items"]))

            # Unpinned downstream item w_exec_r2 (pinned to r2) unlocks cleanly.
            we2 = create_work_item(conn, sid, "Build Feature r2", cluster_id=c_eng, owner_agent_id=dev, depends_on=[wp["work_id"]], plan_revision="r2")
            self.assertEqual(we2["status"], "ready")

            # Condition (4): supersede=True re-opens plan as in_review (r3) and re-gates we2 back to queued!
            sup = submit_plan(conn, sid, wp["work_id"], "Plan v3", author_agent_id=pm, revision="r3", supersede=True)
            self.assertTrue(sup["superseded"])
            self.assertIn(we2["work_id"], sup["regated_work_ids"])
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = ?", (we2["work_id"],)).fetchone()["status"], "queued")
            self.assertFalse(get_plan_approval_status(conn, sid, wp["work_id"])["plan_approved"])

            # Condition (2): rejected transitions plan to blocked and clears current_artifact_id.
            rej_out = submit_review(conn, sid, wp["work_id"], auditor, "rejected", artifact_id=sup["artifact_id"], notes="Out of scope")
            self.assertEqual(rej_out["cleared_artifact_id"], sup["artifact_id"])
            wp_row = conn.execute("SELECT status, current_artifact_id, plan_revision FROM work_items WHERE work_id = ?", (wp["work_id"],)).fetchone()
            self.assertEqual(wp_row["status"], "blocked")
            self.assertEqual(wp_row["current_artifact_id"], "")
            self.assertEqual(wp_row["plan_revision"], "")
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED"):
                claim_work_lease(conn, sid, wp["work_id"], pm)

            # Regular item rejected also transitions to blocked and clears current_artifact_id.
            wr = create_work_item(conn, sid, "Regular Task", cluster_id=c_eng, owner_agent_id=dev)
            claim_work_lease(conn, sid, wr["work_id"], dev)
            ar = submit_artifact(conn, sid, wr["work_id"], "Draft", author_agent_id=dev)
            submit_review(conn, sid, wr["work_id"], qa_rev, "rejected", artifact_id=ar["artifact_id"], notes="Redo")
            wr_row = conn.execute("SELECT status, current_artifact_id FROM work_items WHERE work_id = ?", (wr["work_id"],)).fetchone()
            self.assertEqual(wr_row["status"], "blocked")
            self.assertEqual(wr_row["current_artifact_id"], "")

            # Condition (5): set_quality_gate(status="passed") blocks empty, unregistered, inactive, coding, non-audit, player-coach.
            set_quality_gate(conn, sid, c_eng, "strict_gate", "pending", producer_agent_id=dev)
            for bad_v in ("", "ghost_agent", dev, pm, audit_lead):
                with self.assertRaises(PermissionError):
                    set_quality_gate(conn, sid, c_eng, "strict_gate", "passed", verifier_agent_id=bad_v)
            conn.execute("UPDATE agents SET status = 'eliminated' WHERE agent_id = ?", (qa_rev,))
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, c_eng, "strict_gate", "passed", verifier_agent_id=qa_rev)
            conn.execute("UPDATE agents SET status = 'idle' WHERE agent_id = ?", (qa_rev,))
            assign_role(conn, sid, qa_rev, "reviewer", department_cluster_id=c_qa, is_player_coach=True)
            with self.assertRaises(PermissionError):
                set_quality_gate(conn, sid, c_eng, "strict_gate", "passed", verifier_agent_id=qa_rev)
            assign_role(conn, sid, qa_rev, "reviewer", department_cluster_id=c_qa, is_player_coach=False)
            passed = set_quality_gate(conn, sid, c_eng, "strict_gate", "passed", verifier_agent_id=auditor)
            self.assertEqual(passed["status"], "passed")
        finally:
            conn.close()

    def test_v5_to_v6_work_items_migration_idempotent(self):
        sid, c_eng, _c_qa, _lead, _dev, _rev = self._setup_expert_session()
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript(
                f"""
                DROP TABLE work_items;
                CREATE TABLE work_items (
                    work_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, cluster_id TEXT, team_id TEXT,
                    owner_agent_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                    acceptance_criteria TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 2,
                    status TEXT NOT NULL DEFAULT 'ready', requires_ceo INTEGER NOT NULL DEFAULT 0,
                    estimated_tokens INTEGER NOT NULL DEFAULT 0, actual_tokens INTEGER NOT NULL DEFAULT 0,
                    current_artifact_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO hive_meta (key, value, updated_at) VALUES ('schema_version', '5', '2026-12-30T00:00:00Z')
                    ON CONFLICT(key) DO UPDATE SET value = '5';
                INSERT INTO work_items (work_id, session_id, cluster_id, title, status, created_at, updated_at)
                VALUES ('w_v5', '{sid}', '{c_eng}', 'Legacy v5', 'ready', '2026-12-30T00:00:00Z', '2026-12-30T00:00:00Z');
                """
            )
            _migrate_schema(conn)
            _migrate_schema(conn)
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(work_items)").fetchall()}
            for col in ("work_kind", "requires_audit_approval", "plan_revision"):
                self.assertIn(col, cols)
            row = conn.execute("SELECT work_kind, requires_audit_approval, plan_revision FROM work_items WHERE work_id = 'w_v5'").fetchone()
            self.assertEqual(row["work_kind"], "task")
            self.assertEqual(row["requires_audit_approval"], 0)
            self.assertEqual(row["plan_revision"], "")
            self.assertEqual(get_hive_meta(conn, "schema_version"), "6")
        finally:
            conn.close()

    def test_bootstrap_b1_single_compile_and_optional_web_board(self):
        from server import mcp_server as mcp_mod

        # B1: 12-agent expert_system bootstrap compiles each prompt exactly once (12 calls, not 24).
        clusters = [
            {
                "cluster_id": f"b1_c{i}",
                "name": f"Dept{i}",
                "members": [
                    {"agent_id": f"b1_l{i}", "display_name": f"Lead{i}", "role": "cluster_lead", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                    {"agent_id": f"b1_w{i}", "display_name": f"Dev{i}", "role": "implementer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                ],
            }
            for i in range(6)
        ]
        orig_compile = mcp_mod.compile_agent_prompt
        call_count = {"n": 0}

        def _counting_compile(*args, **kwargs):
            call_count["n"] += 1
            return orig_compile(*args, **kwargs)

        with mock.patch("server.mcp_server.compile_agent_prompt", side_effect=_counting_compile):
            res = self.svc.call_tool(
                "agora_session_bootstrap",
                {
                    "session_id": "b1-opt-1",
                    "title": "B1 Test",
                    "preset": "expert_system",
                    "skip_model_check": True,
                    "start_autonomous": False,
                    "clusters": clusters,
                },
            )
        self.assertFalse(res["isError"], res["content"][0]["text"])
        self.assertEqual(call_count["n"], 12, f"Expected 12 single-pass compiles, got {call_count['n']}")
        self.assertNotIn("web_board", res["structuredContent"])

        # Optional open_web_board=False on agora_open stays off; open_web_board=True starts 127.0.0.1 listener and close stops it.
        op_off = self.svc.call_tool("agora_open", {"session_id": "b1-opt-1"})
        self.assertFalse(op_off["isError"])
        self.assertNotIn("web_board", op_off["structuredContent"])

        op_on = self.svc.call_tool("agora_open", {"session_id": "b1-opt-1", "open_web_board": True})
        self.assertFalse(op_on["isError"], op_on["content"][0]["text"])
        wb = op_on["structuredContent"]["web_board"]
        self.assertTrue(wb["running"])
        self.assertEqual(wb["host"], "127.0.0.1")
        self.assertIn("http://127.0.0.1:", wb["url"])
        self.assertIn(wb["url"], op_on["content"][0]["text"])

        cls_res = self.svc.call_tool("agora_session_close", {"session_id": "b1-opt-1", "summary": "done"})
        self.assertFalse(cls_res["isError"])
        self.assertTrue(cls_res["structuredContent"]["web_board_stopped"])

    def test_transitive_downstream_regate_repromote_and_cycle_guard(self):
        """Regression test for QA blocker #521/#522: superseding a plan re-gates transitive QA items and re-promotes safely on re-approval."""
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "TransitiveDAG", "preset": "expert_system", "goal": "Plan->Impls->QA"},
        )["structuredContent"]["session_id"]
        c_mgmt = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Management"})["structuredContent"]["cluster_id"]
        c_audit = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Audit"})["structuredContent"]["cluster_id"]
        c_eng = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Engineering"})["structuredContent"]["cluster_id"]
        c_qa = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "QA"})["structuredContent"]["cluster_id"]

        pm = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_mgmt, "display_name": "PM", "role": "pm", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        aud = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_audit, "display_name": "Auditor", "role": "auditor", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        dev = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_eng, "display_name": "Dev", "role": "implementer", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]
        qa = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_qa, "display_name": "QA", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
        )["structuredContent"]["agent"]["agent_id"]

        conn = connect_db(self.svc.db_path)
        try:
            wp = create_work_item(conn, sid, "Master Plan", cluster_id=c_mgmt, owner_agent_id=pm, work_kind="plan", work_id="t_plan")
            c1 = create_work_item(conn, sid, "Impl 1", cluster_id=c_eng, owner_agent_id=dev, depends_on=[wp["work_id"]], work_id="t_c1")
            c2 = create_work_item(conn, sid, "Impl 2", cluster_id=c_eng, owner_agent_id=dev, depends_on=[wp["work_id"]], work_id="t_c2")
            w_qa = create_work_item(conn, sid, "QA Unpinned", cluster_id=c_qa, owner_agent_id=qa, depends_on=[c1["work_id"], c2["work_id"]], work_kind="qa", work_id="t_qa")
            w_qa_pin = create_work_item(
                conn, sid, "QA Pinned r1", cluster_id=c_qa, owner_agent_id=qa,
                depends_on=[c1["work_id"], c2["work_id"]], work_kind="qa", plan_revision="r1", work_id="t_qa_pin",
            )

            # Approve plan r1 -> c1, c2 unlock.
            claim_work_lease(conn, sid, wp["work_id"], pm)
            p_r1 = submit_plan(conn, sid, wp["work_id"], "Plan r1", author_agent_id=pm, revision="r1")
            review_plan(conn, sid, wp["work_id"], aud, "approved", artifact_id=p_r1["artifact_id"])

            # Complete both direct children c1 and c2 -> both QA items become ready.
            for child in (c1, c2):
                claim_work_lease(conn, sid, child["work_id"], dev)
                art = submit_artifact(conn, sid, child["work_id"], f"{child['work_id']} art", author_agent_id=dev)
                submit_review(conn, sid, child["work_id"], aud, "approved", artifact_id=art["artifact_id"])
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa'").fetchone()["status"], "ready")
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa_pin'").fetchone()["status"], "ready")

            # Supersede plan with r2 -> transitive QA items MUST re-gate back to queued!
            sup = submit_plan(conn, sid, wp["work_id"], "Plan r2", author_agent_id=pm, revision="r2", supersede=True)
            self.assertIn("t_qa", sup["regated_work_ids"])
            self.assertIn("t_qa_pin", sup["regated_work_ids"])
            self.assertNotIn("t_c1", sup["regated_work_ids"])
            self.assertNotIn("t_c2", sup["regated_work_ids"])
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa'").fetchone()["status"], "queued")
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa_pin'").fetchone()["status"], "queued")

            # Transitive ancestor plan blocker prevents lease claim & shows in dispatch plan blocked_items.
            with self.assertRaisesRegex(ValueError, "WORK_ITEM_BLOCKED_BY_DEPS.*t_plan"):
                claim_work_lease(conn, sid, "t_qa", qa)
            dp_mid = compute_expert_dispatch_plan(conn, sid)
            self.assertTrue(any(b["work_id"] == "t_qa" and "t_plan" in b["blockers"] for b in dp_mid["blocked_items"]))

            # Re-approve plan r2 -> unpinned t_qa re-promotes to ready, while t_qa_pin (pinned to r1) stays queued!
            rev2 = review_plan(conn, sid, wp["work_id"], aud, "approved", artifact_id=sup["artifact_id"])
            self.assertIn("t_qa", rev2["promoted_work_ids"])
            self.assertNotIn("t_qa_pin", rev2["promoted_work_ids"])
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa'").fetchone()["status"], "ready")
            self.assertEqual(conn.execute("SELECT status FROM work_items WHERE work_id = 't_qa_pin'").fetchone()["status"], "queued")
            with self.assertRaisesRegex(ValueError, "t_plan@plan_revision:r1!=r2"):
                claim_work_lease(conn, sid, "t_qa_pin", qa)

            # Cycle-safety guard: synthetic cycle in work_dependencies terminates cleanly.
            conn.execute(
                "INSERT INTO work_dependencies (session_id, work_id, depends_on_work_id, created_at) VALUES (?, 't_c1', 't_qa', '2026-12-30T00:00:00Z')",
                (sid,),
            )
            dp_cyc = compute_expert_dispatch_plan(conn, sid)
            self.assertIn("blocked_items", dp_cyc)
        finally:
            conn.close()

    def test_external_board_tools_expose_plan_and_audit_roles(self):
        import json as _json
        from server.providers.registry import EXPERT_REVIEWER_ROLES, _build_agora_board_tools

        for role in ("auditor", "audit_lead", "audit_reviewer"):
            self.assertIn(role, EXPERT_REVIEWER_ROLES)

        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "ExtAuditTools", "preset": "expert_system", "goal": "Plan->Audit->Gate"},
        )["structuredContent"]["session_id"]
        c_mgmt = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Management"})["structuredContent"]["cluster_id"]
        c_audit = self.svc.call_tool("agora_cluster_create", {"session_id": sid, "name": "Audit"})["structuredContent"]["cluster_id"]
        pm = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_mgmt, "display_name": "PM", "role": "pm", "provider_id": "opencodex", "model_id": "gpt-6.3-astra"},
        )["structuredContent"]["agent"]["agent_id"]
        aud = self.svc.call_tool(
            "agora_agent_register",
            {"session_id": sid, "cluster_id": c_audit, "display_name": "Auditor", "role": "auditor", "provider_id": "opencodex", "model_id": "gpt-6.3-astra"},
        )["structuredContent"]["agent"]["agent_id"]

        conn = connect_db(self.svc.db_path)
        try:
            wp = create_work_item(conn, sid, "Master Plan", cluster_id=c_mgmt, owner_agent_id=pm, work_kind="plan", work_id="ext_plan")
            claim_work_lease(conn, sid, wp["work_id"], pm)
        finally:
            conn.close()

        pm_tools, pm_exec, _ = _build_agora_board_tools(
            self.svc.db_path, sid, pm, c_mgmt, False, is_expert=True, agent_role="pm"
        )
        pm_names = {t["name"] for t in pm_tools}
        self.assertIn("agora_expert_plan_submit", pm_names)
        self.assertNotIn("agora_expert_plan_review", pm_names)
        self.assertNotIn("agora_expert_review_submit", pm_names)

        for audit_role in ("auditor", "audit_lead", "audit_reviewer"):
            aud_tools, _, _ = _build_agora_board_tools(
                self.svc.db_path, sid, aud, c_audit, False, is_expert=True, agent_role=audit_role
            )
            aud_names = {t["name"] for t in aud_tools}
            self.assertNotIn("agora_expert_plan_submit", aud_names)
            self.assertIn("agora_expert_plan_review", aud_names)
            self.assertIn("agora_expert_review_submit", aud_names)
            self.assertIn("agora_quality_gate_set", aud_names)
            gate_tool = next(t for t in aud_tools if t["name"] == "agora_quality_gate_set")
            self.assertIn("evidence_ref", gate_tool["parameters"]["properties"])

        # Execute end-to-end plan submit (PM) -> plan review (Auditor) -> quality gate (Auditor).
        aud_tools, aud_exec, _ = _build_agora_board_tools(
            self.svc.db_path, sid, aud, c_audit, False, is_expert=True, agent_role="auditor"
        )
        sub_res = _json.loads(
            pm_exec("agora_expert_plan_submit", {"work_id": wp["work_id"], "title": "Plan r1", "summary": "Scope OK", "revision": "r1"})
        )
        self.assertTrue(sub_res["ok"])
        art_id = sub_res["artifact"]["artifact_id"]

        rev_res = _json.loads(
            aud_exec("agora_expert_plan_review", {"work_id": wp["work_id"], "artifact_id": art_id, "verdict": "approved", "notes": "Verified"})
        )
        self.assertTrue(rev_res["ok"])
        self.assertEqual(rev_res["review"]["verdict"], "approved")
        self.assertEqual(rev_res["review"]["plan_revision"], "r1")
        conn = connect_db(self.svc.db_path)
        try:
            st = conn.execute("SELECT status FROM work_items WHERE work_id = ?", (wp["work_id"],)).fetchone()["status"]
            self.assertEqual(st, "done")
        finally:
            conn.close()

        gate_res = _json.loads(
            aud_exec(
                "agora_quality_gate_set",
                {"cluster_id": c_mgmt, "gate_name": "plan_approved", "status": "passed", "producer_agent_id": pm, "evidence_ref": art_id},
            )
        )
        self.assertTrue(gate_res["ok"])
        self.assertEqual(gate_res["gate"]["status"], "passed")
        self.assertEqual(gate_res["gate"]["evidence_ref"], art_id)


if __name__ == "__main__":
    unittest.main()

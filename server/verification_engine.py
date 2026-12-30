"""Verification-native quality, adversarial challenge, claims, and disposition engine.

Replaces legacy integrity HP completely with:
- Findings (open -> challenged | patch_submitted -> confirmed | dismissed | resolved)
- Quality Gates (pending | running | passed | failed | waived) with no-self-approval
- Claims / Hypotheses (proposed -> under_review -> supported | inconclusive | refuted -> revised)
- 3 orthogonal cluster axes:
  1. Execution: agent statuses (idle | working | waiting | paused)
  2. Verification: unverified | validating | challenged | blocked | retesting | verified
  3. Org Lifecycle / Disposition: active | pending_disposition | suspended | archived | dissolved | annihilated

All cross-cluster challenges, defenses, patches, rulings, and votes post to #public
(Arena is a logical filter view on #public, not a separate hidden physical channel).
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, json_dumps, json_loads, new_id, utc_now, write_transaction
from .permissions import resolve_effective_permissions
from .topology import post_message
from .worktree import is_strictly_inside, remove_cluster_worktree

sys.dont_write_bytecode = True

VALID_FINDING_CATEGORIES = (
    "fatal_flaw",
    "exploit_poc",
    "counterexample",
    "benchmark_defeat",
    "design_refutation",
    "defect",
    "security",
    "regression",
)
VALID_SEVERITIES = ("critical", "major", "minor", "info")
VALID_FINDING_VERDICTS = ("confirmed", "dismissed", "resolved", "retest_failed")
VALID_GATE_STATUSES = ("pending", "running", "passed", "failed", "waived")
VALID_CLAIM_STATUSES = ("proposed", "under_review", "supported", "inconclusive", "refuted", "revised")
VALID_ELIMINATION_MODES = (
    "manual_approval",
    "vote_elimination",
    "evidence_disposition",
    "policy_based_archive",
    "voluntary_surrender",
)
VALID_DISPOSITIONS = ("archive", "absorb", "purge_worktree")
VALID_VERIFICATION_MODES = ("findings_gates", "claims_findings")


def normalize_elimination_mode(mode: str | None) -> str:
    m = (mode or "manual_approval").strip().lower()
    if m == "integrity_hp":
        raise ValueError(
            "integrity_hp mode has been removed; use Findings + Quality Gates with "
            "manual_approval, vote_elimination, evidence_disposition, or policy_based_archive."
        )
    if m == "evidence_ko":
        return "evidence_disposition"
    if m not in VALID_ELIMINATION_MODES:
        raise ValueError(f"elimination_mode must be one of {VALID_ELIMINATION_MODES}")
    return m


def _is_strictly_inside(child: Path, parent: Path) -> bool:
    return is_strictly_inside(child, parent)


def compute_cluster_verification_summary(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
) -> dict[str, Any]:
    f_rows = conn.execute(
        "SELECT severity, status FROM findings WHERE session_id = ? AND target_cluster_id = ?",
        (session_id, cluster_id),
    ).fetchall()
    open_critical = 0
    open_major = 0
    open_minor = 0
    confirmed_critical = 0
    confirmed_major = 0
    open_findings = 0
    retesting_findings = 0
    challenged_findings = 0
    resolved_findings = 0
    dismissed_findings = 0
    for r in f_rows:
        st = str(r["status"])
        sev = str(r["severity"])
        if st in ("open", "challenged", "patch_submitted", "retesting", "confirmed"):
            open_findings += 1
            if sev == "critical":
                open_critical += 1
            elif sev == "major":
                open_major += 1
            elif sev in ("minor", "info"):
                open_minor += 1
        if st == "confirmed":
            if sev == "critical":
                confirmed_critical += 1
            elif sev == "major":
                confirmed_major += 1
        elif st in ("patch_submitted", "retesting"):
            retesting_findings += 1
        elif st in ("open", "challenged"):
            challenged_findings += 1
        elif st == "resolved":
            resolved_findings += 1
        elif st == "dismissed":
            dismissed_findings += 1

    g_rows = conn.execute(
        "SELECT status, required FROM quality_gates WHERE session_id = ? AND cluster_id = ?",
        (session_id, cluster_id),
    ).fetchall()
    total_gates = len(g_rows)
    passed_gates = sum(1 for g in g_rows if g["status"] in ("passed", "waived"))
    failed_gates = sum(1 for g in g_rows if g["status"] == "failed")
    running_gates = sum(1 for g in g_rows if g["status"] == "running")
    pending_gates = sum(1 for g in g_rows if g["status"] == "pending")
    all_req_passed = total_gates > 0 and all(
        g["status"] in ("passed", "waived") for g in g_rows if int(g["required"])
    )

    c_rows = conn.execute(
        "SELECT status FROM claims WHERE session_id = ? AND cluster_id = ?",
        (session_id, cluster_id),
    ).fetchall()
    supported_claims = sum(1 for c in c_rows if c["status"] == "supported")
    refuted_claims = sum(1 for c in c_rows if c["status"] == "refuted")
    active_claims = sum(1 for c in c_rows if c["status"] in ("proposed", "under_review", "revised"))

    if confirmed_critical > 0 or failed_gates > 0:
        vstatus = "blocked"
    elif retesting_findings > 0:
        vstatus = "retesting"
    elif confirmed_major > 0 or challenged_findings > 0 or refuted_claims > 0:
        vstatus = "challenged"
    elif running_gates > 0 or active_claims > 0:
        vstatus = "validating"
    elif all_req_passed and open_findings == 0:
        vstatus = "verified"
    elif total_gates == 0 and len(f_rows) == 0 and supported_claims > 0 and refuted_claims == 0:
        vstatus = "verified"
    elif pending_gates > 0:
        vstatus = "validating"
    else:
        vstatus = "unverified"

    return {
        "verification_status": vstatus,
        "open_findings": open_findings,
        "open_critical": open_critical,
        "open_major": open_major,
        "open_minor": open_minor,
        "confirmed_critical": confirmed_critical,
        "confirmed_major": confirmed_major,
        "retesting_findings": retesting_findings,
        "resolved_findings": resolved_findings,
        "dismissed_findings": dismissed_findings,
        "total_gates": total_gates,
        "passed_gates": passed_gates,
        "failed_gates": failed_gates,
        "running_gates": running_gates,
        "supported_claims": supported_claims,
        "refuted_claims": refuted_claims,
        "total_claims": len(c_rows),
    }


def recompute_cluster_verification_status(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    *,
    emit_event: bool = True,
    post_seq: int | None = None,
) -> dict[str, Any]:
    summary = compute_cluster_verification_summary(conn, session_id, cluster_id)
    now = utc_now()
    conn.execute(
        "UPDATE clusters SET verification_status = ?, updated_at = ? WHERE cluster_id = ? AND session_id = ?",
        (summary["verification_status"], now, cluster_id, session_id),
    )
    if emit_event:
        payload: dict[str, Any] = {"cluster_id": cluster_id, **summary}
        if post_seq is not None:
            payload["post_seq"] = int(post_seq)
        append_event(conn, session_id, "cluster_verification_updated", payload)
    return summary


def reconcile_cluster_disposition(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    vsum: dict[str, Any],
    *,
    reason: str = "",
    post_seq: int | None = None,
    emit_event: bool = True,
) -> dict[str, Any]:
    """Keep clusters.status='pending_disposition' strictly aligned with confirmed_critical count."""
    srow = conn.execute(
        "SELECT allow_adversarial, elimination_mode FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    crow = conn.execute(
        "SELECT status FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchone()
    if not srow or not crow:
        return {"status": "missing", "changed": False, "pending_disposition": False}
    cur_status = str(crow["status"])
    if cur_status in ("annihilated", "archived", "dissolved", "suspended"):
        return {"status": cur_status, "changed": False, "pending_disposition": False}

    elim_mode = normalize_elimination_mode(str(srow["elimination_mode"] or "manual_approval"))
    should_pending = bool(
        int(srow["allow_adversarial"])
        and elim_mode == "manual_approval"
        and int(vsum.get("confirmed_critical", 0)) > 0
    )
    target_status = "pending_disposition" if should_pending else "active"
    if cur_status == target_status:
        return {"status": cur_status, "changed": False, "pending_disposition": should_pending}

    now = utc_now()
    conn.execute(
        "UPDATE clusters SET status = ?, updated_at = ? WHERE cluster_id = ? AND session_id = ?",
        (target_status, now, cluster_id, session_id),
    )
    if emit_event:
        payload: dict[str, Any] = {
            "cluster_id": cluster_id,
            "prev_status": cur_status,
            "status": target_status,
            "pending_disposition": should_pending,
            "confirmed_critical": int(vsum.get("confirmed_critical", 0)),
            "reason": reason,
        }
        if post_seq is not None:
            payload["post_seq"] = int(post_seq)
        append_event(conn, session_id, "cluster_disposition_updated", payload)
    return {
        "prev_status": cur_status,
        "status": target_status,
        "changed": True,
        "pending_disposition": should_pending,
    }


def submit_finding(
    conn: sqlite3.Connection,
    session_id: str,
    target_cluster_id: str,
    category: str,
    evidence_ref: str,
    *,
    reporter_cluster_id: str = "",
    reporter_agent_id: str = "",
    severity: str = "major",
    title: str = "",
    target_artifact_id: str = "",
    target_revision: str = "",
    reproduction_ref: str = "",
) -> dict[str, Any]:
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if category not in VALID_FINDING_CATEGORIES:
        raise ValueError(f"category must be one of {VALID_FINDING_CATEGORIES}")
    sev = (severity or "major").strip().lower()
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"severity must be one of {VALID_SEVERITIES}")
    if not (evidence_ref or "").strip():
        raise ValueError("Finding requires non-empty evidence_ref.")

    dst = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (target_cluster_id, session_id),
    ).fetchone()
    if not dst or dst["status"] == "annihilated":
        raise ValueError(f"Target cluster unavailable: {target_cluster_id}")

    is_cross_cluster_challenge = bool(reporter_cluster_id and reporter_cluster_id != target_cluster_id)
    if is_cross_cluster_challenge:
        src = conn.execute(
            "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
            (reporter_cluster_id, session_id),
        ).fetchone()
        if not src or src["status"] == "annihilated":
            raise ValueError(f"Reporter cluster unavailable: {reporter_cluster_id}")
        if int(srow["allow_adversarial"]):
            agent_row = None
            if reporter_agent_id:
                agent_row = conn.execute(
                    "SELECT agent_id FROM agents WHERE agent_id = ? AND session_id = ?",
                    (reporter_agent_id, session_id),
                ).fetchone()
            if agent_row is not None:
                eff_perms = resolve_effective_permissions(conn, reporter_agent_id, session_id=session_id)["effective"]
                if not eff_perms.get("cluster_attack", False):
                    raise PermissionError(
                        f"PERMISSION_DENIED: cluster_attack revoked for agent {reporter_agent_id}"
                    )
            else:
                cluster_perms = json_loads(src["permissions_json"], {})
                base_atk = str(src["posture_mode"] or "") == "adversarial"
                allowed = bool(cluster_perms["cluster_attack"]) if "cluster_attack" in cluster_perms else base_atk
                if not allowed:
                    raise PermissionError(
                        f"PERMISSION_DENIED: cluster_attack revoked for cluster {reporter_cluster_id}"
                    )

    finding_id = new_id("fnd")
    now = utc_now()
    post_type = "challenge" if is_cross_cluster_challenge else "finding"
    src_label = f"@cluster:{reporter_cluster_id}" if reporter_cluster_id else "verification"
    target_line = f"Artifact: {target_artifact_id} ({target_revision or 'latest'})\n" if target_artifact_id else ""
    title_line = f"Title: {title}\n" if title else ""
    body = (
        f"[FINDING {finding_id}] {src_label} -> @cluster:{target_cluster_id} "
        f"({category} · {sev.upper()})\n"
        f"{title_line}{target_line}"
        f"Evidence: {evidence_ref}\n"
        + (f"Repro: {reproduction_ref}\n" if reproduction_ref else "")
        + f"Response requested from @cluster:{target_cluster_id}. Review: @role:arbiter"
    )
    with write_transaction(conn):
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=reporter_agent_id,
            author_kind="agent" if reporter_agent_id else "system",
            body=body,
            post_type=post_type,
            metadata={
                "finding_id": finding_id,
                "reporter_cluster_id": reporter_cluster_id,
                "target_cluster_id": target_cluster_id,
                "category": category,
                "severity": sev,
                "target_artifact_id": target_artifact_id,
                "target_revision": target_revision,
            },
        )
        conn.execute(
            """
            INSERT INTO findings
                (finding_id, session_id, target_cluster_id, reporter_cluster_id, reporter_agent_id,
                 target_artifact_id, target_revision, category, severity, title, evidence_ref,
                 reproduction_ref, status, post_seq, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
            """,
            (
                finding_id,
                session_id,
                target_cluster_id,
                reporter_cluster_id,
                reporter_agent_id,
                target_artifact_id,
                target_revision,
                category,
                sev,
                title,
                evidence_ref,
                reproduction_ref,
                post["seq"],
                now,
                now,
            ),
        )
        vsum = recompute_cluster_verification_status(conn, session_id, target_cluster_id, post_seq=post["seq"])
        append_event(
            conn,
            session_id,
            "finding_submitted",
            {
                "finding_id": finding_id,
                "reporter_cluster_id": reporter_cluster_id,
                "target_cluster_id": target_cluster_id,
                "reporter_agent_id": reporter_agent_id,
                "category": category,
                "severity": sev,
                "target_artifact_id": target_artifact_id,
                "post_seq": post["seq"],
                "verification_status": vsum["verification_status"],
            },
        )
        row = dict(conn.execute("SELECT * FROM findings WHERE finding_id = ?", (finding_id,)).fetchone())
        row["verification_status"] = vsum["verification_status"]
        return row


def respond_to_finding(
    conn: sqlite3.Connection,
    finding_id: str,
    defender_agent_id: str,
    response_text: str,
    *,
    response_type: str = "rebuttal",
    patch_ref: str = "",
) -> dict[str, Any]:
    if not (response_text or "").strip():
        raise ValueError("Response text cannot be empty.")

    rtype = (response_type or "rebuttal").strip().lower()
    if rtype not in ("rebuttal", "patch"):
        raise ValueError("response_type must be 'rebuttal' or 'patch'")

    with write_transaction(conn):
        frow = conn.execute("SELECT * FROM findings WHERE finding_id = ?", (finding_id,)).fetchone()
        if not frow:
            raise ValueError(f"Finding not found: {finding_id}")
        if frow["status"] in ("resolved", "dismissed"):
            raise ValueError(f"Finding {finding_id} is already {frow['status']}.")

        session_id = str(frow["session_id"])
        target_cid = str(frow["target_cluster_id"])
        if defender_agent_id:
            ag = conn.execute(
                "SELECT cluster_id, role FROM agents WHERE agent_id = ? AND session_id = ?",
                (defender_agent_id, session_id),
            ).fetchone()
            if ag and str(ag["cluster_id"] or "") != target_cid and str(ag["role"] or "").lower() != "coordinator":
                raise PermissionError(
                    f"PERMISSION_DENIED: agent '{defender_agent_id}' does not belong to target cluster '{target_cid}'."
                )

        new_status = "patch_submitted" if rtype == "patch" else "challenged"
        post_type = "patch" if rtype == "patch" else "defense"
        label = "PATCH" if rtype == "patch" else "DEFENSE"
        body = (
            f"[{label} {finding_id}] @cluster:{target_cid} responding to #{frow['post_seq']}\n"
            f"{response_text}\n"
            + (f"Patch Ref: {patch_ref}\n" if patch_ref else "")
            + "Awaiting verification/ruling from @role:arbiter"
        )
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=defender_agent_id,
            author_kind="agent" if defender_agent_id else "system",
            body=body,
            post_type=post_type,
            reply_to_seq=frow["post_seq"],
            metadata={
                "finding_id": finding_id,
                "target_cluster_id": target_cid,
                "reporter_cluster_id": frow["reporter_cluster_id"],
                "response_type": rtype,
                "patch_ref": patch_ref,
            },
        )
        now = utc_now()
        conn.execute(
            """
            UPDATE findings
            SET defense_text = ?, defender_agent_id = ?, patch_ref = CASE WHEN ? != '' THEN ? ELSE patch_ref END,
                defense_post_seq = ?, status = ?, updated_at = ?
            WHERE finding_id = ?
            """,
            (response_text, defender_agent_id, patch_ref, patch_ref, post["seq"], new_status, now, finding_id),
        )
        vsum = recompute_cluster_verification_status(conn, session_id, target_cid, post_seq=post["seq"])
        disp = reconcile_cluster_disposition(
            conn, session_id, target_cid, vsum,
            reason=f"Finding {finding_id} updated to {new_status}",
            post_seq=post["seq"],
        )
        append_event(
            conn,
            session_id,
            "finding_updated",
            {
                "finding_id": finding_id,
                "reporter_cluster_id": frow["reporter_cluster_id"],
                "target_cluster_id": target_cid,
                "defender_agent_id": defender_agent_id,
                "response_type": rtype,
                "status": new_status,
                "post_seq": post["seq"],
                "verification_status": vsum["verification_status"],
                "cluster_status": disp["status"],
            },
        )
        out = dict(conn.execute("SELECT * FROM findings WHERE finding_id = ?", (finding_id,)).fetchone())
        out["verification_status"] = vsum["verification_status"]
        out["cluster_status"] = disp["status"]
        return out


def adjudicate_finding(
    conn: sqlite3.Connection,
    finding_id: str,
    arbiter_id: str,
    verdict: str,
    *,
    severity: str | None = None,
    rationale: str = "",
    verification_ref: str = "",
    trigger_disposition: bool = False,
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    ver = (verdict or "").strip().lower()
    if ver not in VALID_FINDING_VERDICTS:
        raise ValueError(f"verdict must be one of {VALID_FINDING_VERDICTS}")

    now = utc_now()
    with write_transaction(conn):
        frow = conn.execute("SELECT * FROM findings WHERE finding_id = ?", (finding_id,)).fetchone()
        if not frow:
            raise ValueError(f"Finding not found: {finding_id}")
        if frow["status"] in ("resolved", "dismissed"):
            raise ValueError(f"Finding {finding_id} is already {frow['status']}.")

        session_id = str(frow["session_id"])
        target_cid = str(frow["target_cluster_id"])
        reporter_cid = str(frow["reporter_cluster_id"] or "")

        # Enforce arbiter neutrality if arbiter_id references a registered agent.
        if arbiter_id:
            ag = conn.execute(
                "SELECT cluster_id, role FROM agents WHERE agent_id = ? AND session_id = ?",
                (arbiter_id, session_id),
            ).fetchone()
            if ag:
                ar_cid = str(ag["cluster_id"] or "")
                ar_role = str(ag["role"] or "").lower()
                if ar_role != "coordinator" and ar_cid and ar_cid in (target_cid, reporter_cid):
                    raise PermissionError(
                        f"PERMISSION_DENIED: arbiter '{arbiter_id}' belongs to involved cluster '{ar_cid}'."
                    )

        srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        target = conn.execute(
            "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
            (target_cid, session_id),
        ).fetchone()
        if not srow or not target:
            raise ValueError("Finding references missing session or cluster.")

        eff_severity = (severity or frow["severity"] or "major").strip().lower()
        if eff_severity not in VALID_SEVERITIES:
            raise ValueError(f"severity must be one of {VALID_SEVERITIES}")

        new_status = {
            "confirmed": "confirmed",
            "dismissed": "dismissed",
            "resolved": "resolved",
            "retest_failed": "confirmed",
        }[ver]

        conn.execute(
            """
            UPDATE findings
            SET status = ?, severity = ?, arbiter_id = ?, rationale = ?,
                verification_ref = CASE WHEN ? != '' THEN ? ELSE verification_ref END,
                updated_at = ?
            WHERE finding_id = ?
            """,
            (new_status, eff_severity, arbiter_id, rationale, verification_ref, verification_ref, now, finding_id),
        )

        vsum = recompute_cluster_verification_status(conn, session_id, target_cid, emit_event=False)

        # Decoupled Disposition Policy:
        # - 'dismissed' imposes ZERO penalty on reporter.
        # - 'vote_elimination' NEVER auto-annihilates or queues pending_disposition on adjudication.
        # - 'manual_approval' reconciles first-class status='pending_disposition' <-> 'active'
        #   strictly from confirmed_critical count (handles confirmed, dismissed, resolved, and severity downgrade).
        # - 'evidence_disposition'/'policy_based_archive' annihilate ONLY when trigger_disposition=True.
        annihilation_result: dict[str, Any] | None = None
        elim_mode = normalize_elimination_mode(str(srow["elimination_mode"] or "manual_approval"))
        disp = reconcile_cluster_disposition(
            conn,
            session_id,
            target_cid,
            vsum,
            reason=f"Finding {finding_id} adjudicated as {ver} (severity={eff_severity})",
            post_seq=None,
            emit_event=False,
        )
        pending_disposition = bool(disp["pending_disposition"])

        if ver in ("confirmed", "retest_failed") and int(srow["allow_adversarial"]) and eff_severity == "critical":
            if target["status"] != "annihilated" and elim_mode in ("evidence_disposition", "policy_based_archive") and trigger_disposition:
                annihilation_result = annihilate_cluster(
                    conn,
                    session_id=session_id,
                    cluster_id=target_cid,
                    disposition="archive",
                    reason=f"Critical finding {finding_id} confirmed: {rationale}",
                    actor=arbiter_id or "arbiter",
                    victor_cluster_id=reporter_cid,
                    plugin_data_dir=plugin_data_dir,
                )
                pending_disposition = False
                disp["status"] = "annihilated"

        body = (
            f"[RULING {finding_id}] {ver.upper()} (severity={eff_severity})\n"
            f"Target @cluster:{target_cid}"
            + (f" | Reporter @cluster:{reporter_cid}" if reporter_cid else "")
            + f"\nVerification Status: {vsum['verification_status']}\n"
            + f"Rationale: {rationale or 'No additional rationale.'}"
            + ("\nCluster queued as pending_disposition awaiting explicit user approval." if pending_disposition else "")
        )
        arb_exists = bool(
            arbiter_id
            and conn.execute(
                "SELECT 1 FROM agents WHERE agent_id = ? AND session_id = ?",
                (arbiter_id, session_id),
            ).fetchone()
        )
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=arbiter_id if arb_exists else "",
            author_kind="agent" if arb_exists else "system",
            author_display="" if arb_exists else (arbiter_id or "Arbiter"),
            body=body,
            post_type="ruling",
            reply_to_seq=frow["post_seq"],
            metadata={
                "finding_id": finding_id,
                "verdict": ver,
                "severity": eff_severity,
                "target_cluster_id": target_cid,
                "reporter_cluster_id": reporter_cid,
                "pending_disposition": pending_disposition,
                "verification_status": vsum["verification_status"],
                "cluster_status": disp["status"],
            },
        )
        # Emit verification & disposition events strictly AFTER post_created with explicit post_seq.
        append_event(
            conn,
            session_id,
            "cluster_verification_updated",
            {"cluster_id": target_cid, "post_seq": post["seq"], **vsum},
        )
        if disp.get("changed"):
            append_event(
                conn,
                session_id,
                "cluster_disposition_updated",
                {
                    "cluster_id": target_cid,
                    "post_seq": post["seq"],
                    "prev_status": disp.get("prev_status", ""),
                    "status": disp["status"],
                    "pending_disposition": pending_disposition,
                    "confirmed_critical": int(vsum.get("confirmed_critical", 0)),
                    "reason": f"Finding {finding_id} adjudicated as {ver} (severity={eff_severity})",
                },
            )
        append_event(
            conn,
            session_id,
            "finding_adjudicated",
            {
                "finding_id": finding_id,
                "verdict": ver,
                "severity": eff_severity,
                "target_cluster_id": target_cid,
                "reporter_cluster_id": reporter_cid,
                "arbiter_id": arbiter_id,
                "post_seq": post["seq"],
                "verification_status": vsum["verification_status"],
                "cluster_status": disp["status"],
                "pending_disposition": pending_disposition,
                "annihilated": bool(annihilation_result),
            },
        )
        return {
            "finding_id": finding_id,
            "verdict": ver,
            "severity": eff_severity,
            "status": new_status,
            "verification_status": vsum["verification_status"],
            "cluster_status": disp["status"],
            "pending_disposition": pending_disposition,
            "annihilation": annihilation_result,
        }


def set_quality_gate(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    gate_name: str,
    status: str,
    *,
    required: bool = True,
    evidence_ref: str = "",
    producer_agent_id: str = "",
    verifier_agent_id: str = "",
    notes: str = "",
) -> dict[str, Any]:
    st = (status or "pending").strip().lower()
    if st not in VALID_GATE_STATUSES:
        raise ValueError(f"gate status must be one of {VALID_GATE_STATUSES}")
    gname = (gate_name or "").strip()
    if not gname:
        raise ValueError("gate_name is required.")
    if st == "passed" and producer_agent_id and verifier_agent_id and producer_agent_id == verifier_agent_id:
        raise PermissionError(
            f"PERMISSION_DENIED: self-approval forbidden for quality gate '{gname}' ({verifier_agent_id})."
        )
    crow = conn.execute(
        "SELECT cluster_id FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchone()
    if not crow:
        raise ValueError(f"Cluster not found: {cluster_id}")

    now = utc_now()
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT gate_id, producer_agent_id FROM quality_gates WHERE session_id = ? AND cluster_id = ? AND gate_name = ?",
            (session_id, cluster_id, gname),
        ).fetchone()
        stored_producer = str(existing["producer_agent_id"] or "").strip() if existing else ""
        supplied_producer = (producer_agent_id or "").strip()
        supplied_verifier = (verifier_agent_id or "").strip()
        if stored_producer and supplied_producer and supplied_producer != stored_producer:
            raise PermissionError(
                f"PERMISSION_DENIED: producer_agent_id mismatch for quality gate '{gname}' "
                f"(stored='{stored_producer}', supplied='{supplied_producer}')."
            )
        effective_producer = stored_producer or supplied_producer
        if st == "passed":
            if not supplied_verifier:
                raise PermissionError(
                    f"PERMISSION_DENIED: verifier_agent_id is required to mark quality gate '{gname}' passed."
                )
            if effective_producer and effective_producer == supplied_verifier:
                raise PermissionError(
                    f"PERMISSION_DENIED: self-approval forbidden for quality gate '{gname}' ({supplied_verifier})."
                )
            vrow = conn.execute(
                "SELECT role, status FROM agents WHERE session_id = ? AND agent_id = ?",
                (session_id, supplied_verifier),
            ).fetchone()
            if not vrow:
                raise PermissionError(
                    f"PERMISSION_DENIED: verifier '{supplied_verifier}' is not registered in session '{session_id}'."
                )
            vstatus = str(vrow["status"] or "").strip().lower()
            if vstatus in ("eliminated", "retired", "killed"):
                raise PermissionError(
                    f"PERMISSION_DENIED: inactive verifier '{supplied_verifier}' ({vstatus}) cannot mark quality gate '{gname}' passed."
                )
            vrole = str(vrow["role"] or "").strip().lower()
            is_pc = False
            try:
                ra_row = conn.execute(
                    "SELECT role, is_player_coach FROM role_assignments WHERE session_id = ? AND agent_id = ?",
                    (session_id, supplied_verifier),
                ).fetchone()
                if ra_row:
                    if ra_row["role"]:
                        vrole = str(ra_row["role"]).strip().lower()
                    is_pc = bool(int(ra_row["is_player_coach"] or 0))
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
            allowed_gate_roles = frozenset({"reviewer", "verifier", "arbiter", "auditor", "audit_lead", "audit_reviewer"})
            if is_pc or vrole not in allowed_gate_roles:
                raise PermissionError(
                    f"PERMISSION_DENIED: role '{vrole or 'unknown'}'{' (player-coach)' if is_pc else ''} "
                    f"('{supplied_verifier}') is not authorized to mark quality gate '{gname}' passed."
                )
        gid = str(existing["gate_id"]) if existing else new_id("gate")
        conn.execute(
            """
            INSERT INTO quality_gates
                (gate_id, session_id, cluster_id, gate_name, status, required, evidence_ref,
                 producer_agent_id, verifier_agent_id, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, cluster_id, gate_name) DO UPDATE SET
                status = excluded.status,
                required = excluded.required,
                evidence_ref = excluded.evidence_ref,
                producer_agent_id = CASE WHEN excluded.producer_agent_id != '' THEN excluded.producer_agent_id ELSE quality_gates.producer_agent_id END,
                verifier_agent_id = CASE WHEN excluded.verifier_agent_id != '' THEN excluded.verifier_agent_id ELSE quality_gates.verifier_agent_id END,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (gid, session_id, cluster_id, gname, st, 1 if required else 0, evidence_ref, effective_producer, supplied_verifier, notes, now),
        )
        vsum = recompute_cluster_verification_status(conn, session_id, cluster_id)
        append_event(
            conn,
            session_id,
            "quality_gate_updated",
            {
                "gate_id": gid,
                "cluster_id": cluster_id,
                "gate_name": gname,
                "status": st,
                "required": bool(required),
                "verification_status": vsum["verification_status"],
            },
        )
        out = dict(conn.execute("SELECT * FROM quality_gates WHERE gate_id = ?", (gid,)).fetchone())
        out["verification_status"] = vsum["verification_status"]
        return out


def submit_claim(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    statement: str,
    *,
    author_agent_id: str = "",
    evidence_ref: str = "",
) -> dict[str, Any]:
    if not (statement or "").strip():
        raise ValueError("Claim statement cannot be empty.")
    crow = conn.execute(
        "SELECT cluster_id FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchone()
    if not crow:
        raise ValueError(f"Cluster not found: {cluster_id}")
    claim_id = new_id("clm")
    now = utc_now()
    def _is_registered(aid: str) -> bool:
        return bool(
            aid and conn.execute("SELECT 1 FROM agents WHERE agent_id = ? AND session_id = ?", (aid, session_id)).fetchone()
        )
    has_auth = _is_registered(author_agent_id)
    with write_transaction(conn):
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=author_agent_id if has_auth else "",
            author_kind="agent" if has_auth else "system",
            author_display="" if has_auth else (author_agent_id or "Agora System"),
            body=f"[CLAIM {claim_id}] @cluster:{cluster_id}: {statement}" + (f"\nEvidence: {evidence_ref}" if evidence_ref else ""),
            post_type="claim",
            metadata={"claim_id": claim_id, "cluster_id": cluster_id, "status": "proposed"},
        )
        conn.execute(
            """
            INSERT INTO claims
                (claim_id, session_id, cluster_id, author_agent_id, statement, evidence_ref,
                 status, post_seq, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)
            """,
            (claim_id, session_id, cluster_id, author_agent_id, statement, evidence_ref, post["seq"], now, now),
        )
        vsum = recompute_cluster_verification_status(conn, session_id, cluster_id, post_seq=post["seq"])
        append_event(
            conn,
            session_id,
            "claim_updated",
            {
                "claim_id": claim_id,
                "cluster_id": cluster_id,
                "status": "proposed",
                "post_seq": post["seq"],
                "verification_status": vsum["verification_status"],
            },
        )
        return dict(conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone())


def review_claim(
    conn: sqlite3.Connection,
    claim_id: str,
    status: str,
    *,
    reviewer_id: str = "",
    rationale: str = "",
    evidence_ref: str = "",
) -> dict[str, Any]:
    st = (status or "").strip().lower()
    if st not in VALID_CLAIM_STATUSES:
        raise ValueError(f"claim status must be one of {VALID_CLAIM_STATUSES}")
    row = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
    if not row:
        raise ValueError(f"Claim not found: {claim_id}")
    session_id = str(row["session_id"])
    cluster_id = str(row["cluster_id"])
    now = utc_now()
    with write_transaction(conn):
        conn.execute(
            """
            UPDATE claims
            SET status = ?, reviewer_id = ?, rationale = ?,
                evidence_ref = CASE WHEN ? != '' THEN ? ELSE evidence_ref END,
                updated_at = ?
            WHERE claim_id = ?
            """,
            (st, reviewer_id, rationale, evidence_ref, evidence_ref, now, claim_id),
        )
        vsum = recompute_cluster_verification_status(conn, session_id, cluster_id, emit_event=False)
        has_rev = bool(
            reviewer_id and conn.execute("SELECT 1 FROM agents WHERE agent_id = ? AND session_id = ?", (reviewer_id, session_id)).fetchone()
        )
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=reviewer_id if has_rev else "",
            author_kind="agent" if has_rev else "system",
            author_display="" if has_rev else (reviewer_id or "Reviewer"),
            body=f"[CLAIM {claim_id}] -> **{st.upper()}** (@cluster:{cluster_id}). {rationale}",
            post_type="ruling",
            reply_to_seq=row["post_seq"],
            metadata={"claim_id": claim_id, "cluster_id": cluster_id, "status": st},
        )
        append_event(
            conn,
            session_id,
            "cluster_verification_updated",
            {"cluster_id": cluster_id, "post_seq": post["seq"], **vsum},
        )
        append_event(
            conn,
            session_id,
            "claim_updated",
            {
                "claim_id": claim_id,
                "cluster_id": cluster_id,
                "status": st,
                "reviewer_id": reviewer_id,
                "post_seq": post["seq"],
                "verification_status": vsum["verification_status"],
            },
        )
        return dict(conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone())


def annihilate_cluster(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    disposition: str = "archive",
    reason: str = "",
    actor: str = "arbiter",
    victor_cluster_id: str = "",
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if disposition not in VALID_DISPOSITIONS:
        raise ValueError(f"disposition must be one of {VALID_DISPOSITIONS}")
    now = utc_now()
    is_nested = bool(conn.in_transaction)
    pending_purge: tuple[Path, str] | None = None
    with write_transaction(conn):
        crow = conn.execute(
            "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
            (cluster_id, session_id),
        ).fetchone()
        if not crow:
            raise ValueError(f"Cluster not found: {cluster_id}")
        if crow["status"] == "annihilated":
            return {"status": "ALREADY_ANNIHILATED", "cluster_id": cluster_id}

        agent_rows = conn.execute(
            "SELECT agent_id, provider_id, runtime_handle FROM agents WHERE cluster_id = ? AND session_id = ?",
            (cluster_id, session_id),
        ).fetchall()
        agy_handles = [str(r["runtime_handle"]) for r in agent_rows if r["provider_id"] == "agy-native" and r["runtime_handle"]]
        external_cancelled = [str(r["agent_id"]) for r in agent_rows if r["provider_id"] != "agy-native"]

        conn.execute(
            "UPDATE clusters SET status = 'annihilated', updated_at = ? WHERE cluster_id = ? AND session_id = ?",
            (now, cluster_id, session_id),
        )
        conn.execute(
            "UPDATE teams SET status = 'dissolved', updated_at = ? WHERE cluster_id = ? AND session_id = ?",
            (now, cluster_id, session_id),
        )
        conn.execute(
            "UPDATE agents SET status = 'eliminated', updated_at = ? WHERE cluster_id = ? AND session_id = ?",
            (now, cluster_id, session_id),
        )
        conn.execute(
            "UPDATE mentions SET status = 'cancelled' WHERE session_id = ? AND status = 'unread' "
            "AND target_agent_id IN (SELECT agent_id FROM agents WHERE cluster_id = ? AND session_id = ?)",
            (session_id, cluster_id, session_id),
        )

        disposition_detail = "archived_read_only"
        if disposition == "absorb" and victor_cluster_id:
            vrow = conn.execute(
                "SELECT artifacts_json FROM clusters WHERE cluster_id = ? AND session_id = ?",
                (victor_cluster_id, session_id),
            ).fetchone()
            if vrow:
                absorbed = json_loads(vrow["artifacts_json"], [])
                src_artifacts = json_loads(crow["artifacts_json"], [])
                absorbed.append(
                    {
                        "absorbed_from": cluster_id,
                        "absorbed_at": now,
                        "items": src_artifacts,
                    }
                )
                conn.execute(
                    "UPDATE clusters SET artifacts_json = ?, updated_at = ? WHERE cluster_id = ? AND session_id = ?",
                    (json_dumps(absorbed), now, victor_cluster_id, session_id),
                )
                disposition_detail = f"absorbed_into:{victor_cluster_id}"
        elif disposition == "purge_worktree":
            if is_nested:
                raise RuntimeError("purge_worktree cannot execute inside an uncommitted outer transaction.")
            ws_path = str(crow["workspace_path"] or "").strip()
            if ws_path and plugin_data_dir:
                allowed_root = Path(plugin_data_dir).resolve() / "worktrees"
                pending_purge = (allowed_root, ws_path)
                disposition_detail = "purge_pending_post_commit"
            else:
                disposition_detail = "purge_skipped_no_registered_temp_worktree"

        tombstone_body = (
            f"[TOMBSTONE] Cluster @cluster:{cluster_id} ({crow['name']}) has been ANNIHILATED.\n"
            f"Actor: {actor} | Disposition: {disposition_detail}\n"
            f"Reason: {reason or 'Disposition condition reached.'}\n"
            f"Eliminated agents: {len(agent_rows)} | Surviving work preserved per disposition."
        )
        tombstone_post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id="",
            author_kind="system",
            body=tombstone_body,
            post_type="tombstone",
            metadata={
                "cluster_id": cluster_id,
                "disposition": disposition,
                "disposition_detail": disposition_detail,
                "victor_cluster_id": victor_cluster_id,
            },
        )
        append_event(
            conn,
            session_id,
            "cluster_annihilated",
            {
                "cluster_id": cluster_id,
                "cluster_name": crow["name"],
                "post_seq": tombstone_post["seq"],
                "disposition": disposition,
                "disposition_detail": disposition_detail,
                "victor_cluster_id": victor_cluster_id,
                "actor": actor,
                "reason": reason,
                "eliminated_agents": [str(r["agent_id"]) for r in agent_rows],
            },
        )

    # Execute filesystem worktree purge strictly AFTER the top-level DB transaction commits
    # so a DB rollback (including nested savepoint rollback) never deletes files on disk.
    if pending_purge is not None and not conn.in_transaction:
        disposition_detail = remove_cluster_worktree(pending_purge[0], pending_purge[1])
        append_event(
            conn,
            session_id,
            "cluster_worktree_purged",
            {"cluster_id": cluster_id, "disposition_detail": disposition_detail},
        )

    return {
        "status": "ANNIHILATED",
        "cluster_id": cluster_id,
        "disposition": disposition,
        "disposition_detail": disposition_detail,
        "eliminated_count": len(agent_rows),
        "agy_handles_to_kill": agy_handles,
        "external_agent_ids_cancelled": external_cancelled,
    }


def cast_elimination_vote(
    conn: sqlite3.Connection,
    session_id: str,
    target_cluster_id: str,
    voter_id: str,
    vote: str,
    reason: str = "",
    voter_kind: str = "agent",
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if vote not in ("eliminate", "spare"):
        raise ValueError("vote must be 'eliminate' or 'spare'")
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if not int(srow["allow_adversarial"]):
        raise ValueError("Adversarial elimination is disabled for this session.")
    target = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (target_cluster_id, session_id),
    ).fetchone()
    if not target or target["status"] == "annihilated":
        raise ValueError(f"Target cluster unavailable: {target_cluster_id}")

    if voter_kind == "agent":
        vrow = conn.execute(
            "SELECT status FROM agents WHERE agent_id = ? AND session_id = ?",
            (voter_id, session_id),
        ).fetchone()
        if not vrow or str(vrow["status"]) in ("eliminated", "retired", "killed"):
            raise PermissionError(f"PERMISSION_DENIED: voter '{voter_id}' is not an active agent in session '{session_id}'.")

    now = utc_now()
    with write_transaction(conn):
        conn.execute(
            """
            INSERT INTO elimination_votes (session_id, target_cluster_id, voter_id, voter_kind, vote, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, target_cluster_id, voter_id)
            DO UPDATE SET vote = excluded.vote, reason = excluded.reason, created_at = excluded.created_at
            """,
            (session_id, target_cluster_id, voter_id, voter_kind, vote, reason, now),
        )

        votes = conn.execute(
            "SELECT voter_id, vote, reason FROM elimination_votes WHERE session_id = ? AND target_cluster_id = ?",
            (session_id, target_cluster_id),
        ).fetchall()
        elim_votes = sum(1 for v in votes if v["vote"] == "eliminate")
        spare_votes = sum(1 for v in votes if v["vote"] == "spare")
        total_eligible = conn.execute(
            "SELECT COUNT(*) AS c FROM agents WHERE session_id = ? AND status NOT IN ('eliminated','retired','killed')",
            (session_id,),
        ).fetchone()["c"]
        quorum_ratio = float(srow["vote_quorum_ratio"] or 0.66)
        required_votes = max(2, int((int(total_eligible) * quorum_ratio) + 0.9999)) if int(total_eligible) >= 2 else 1

        post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=voter_id if voter_kind == "agent" else "",
            author_kind=voter_kind,
            body=f"[VOTE] {voter_id} voted **{vote.upper()}** on @cluster:{target_cluster_id} ({elim_votes}/{required_votes} to eliminate). {reason}",
            post_type="vote",
            metadata={"target_cluster_id": target_cluster_id, "vote": vote, "elim_votes": elim_votes, "required_votes": required_votes},
        )

        annihilation_result: dict[str, Any] | None = None
        if normalize_elimination_mode(str(srow["elimination_mode"])) == "vote_elimination" and elim_votes >= required_votes and elim_votes > spare_votes:
            annihilation_result = annihilate_cluster(
                conn,
                session_id=session_id,
                cluster_id=target_cluster_id,
                disposition="archive",
                reason=f"Eliminated by vote ({elim_votes}/{required_votes}, spare={spare_votes})",
                actor="vote_elimination",
                plugin_data_dir=plugin_data_dir,
            )

    return {
        "session_id": session_id,
        "target_cluster_id": target_cluster_id,
        "elim_votes": elim_votes,
        "spare_votes": spare_votes,
        "required_votes": required_votes,
        "annihilation": annihilation_result,
    }

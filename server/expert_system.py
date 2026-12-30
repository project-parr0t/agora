"""Expert System corporate orchestration engine for Agora (Schema v3).

Provides:
- Role assignments (with player-coach flag for coding leads)
- Work item DAG with cycle detection (DFS)
- Atomic task leases with dependency checks & TTL expiry
- Artifacts & independent reviews (strict no-self-approval + downstream auto-ready)
- Exception-only CEO decision escalations & resolutions
- Scope-based token/concurrency budget allocations
- Pure deterministic on-demand dispatch planner (zero background daemon thread)
"""
from __future__ import annotations

import datetime as _dt
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, json_dumps, json_loads, new_id, utc_now, write_transaction
from .topology import post_message

sys.dont_write_bytecode = True

VALID_WORK_STATUSES = ("queued", "ready", "in_progress", "in_review", "needs_ceo", "done", "blocked", "cancelled")
VALID_REVIEW_VERDICTS = ("approved", "changes_requested", "rejected")
VALID_DECISION_RESOLUTIONS = ("approved", "rejected")
VALID_BUDGET_SCOPES = ("session", "cluster", "team")
NON_CODING_ROLES = frozenset(
    {"reviewer", "verifier", "arbiter", "researcher", "monitor", "coordinator", "cluster_lead", "team_lead"}
)


def _expires_at(ttl_sec: int) -> str:
    return (
        (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=max(30, int(ttl_sec))))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _is_expired(iso_ts: str | None) -> bool:
    if not iso_ts:
        return False
    try:
        dt = _dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return _dt.datetime.now(_dt.timezone.utc) >= dt
    except ValueError:
        return True


def _expire_stale_leases(conn: sqlite3.Connection, session_id: str) -> int:
    now = utc_now()
    rows = conn.execute(
        "SELECT lease_id, work_id, expires_at FROM task_leases WHERE session_id = ? AND status = 'active'",
        (session_id,),
    ).fetchall()
    expired = 0
    for r in rows:
        if _is_expired(str(r["expires_at"])):
            conn.execute(
                "UPDATE task_leases SET status = 'expired', released_at = ? WHERE lease_id = ?",
                (now, r["lease_id"]),
            )
            conn.execute(
                "UPDATE work_items SET status = 'ready', updated_at = ? "
                "WHERE work_id = ? AND status = 'in_progress'",
                (now, r["work_id"]),
            )
            expired += 1
    return expired


def _unfinished_blockers(conn: sqlite3.Connection, session_id: str, work_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT d.depends_on_work_id, w.status
        FROM work_dependencies d
        JOIN work_items w ON w.work_id = d.depends_on_work_id AND w.session_id = d.session_id
        WHERE d.session_id = ? AND d.work_id = ?
        """,
        (session_id, work_id),
    ).fetchall()
    return [str(r["depends_on_work_id"]) for r in rows if str(r["status"]) != "done"]


def _would_create_cycle(conn: sqlite3.Connection, session_id: str, work_id: str, depends_on_work_id: str) -> bool:
    if work_id == depends_on_work_id:
        return True
    rows = conn.execute(
        "SELECT work_id, depends_on_work_id FROM work_dependencies WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    adj: dict[str, list[str]] = {}
    for r in rows:
        adj.setdefault(str(r["work_id"]), []).append(str(r["depends_on_work_id"]))
    # Adding edge work_id -> depends_on_work_id creates a cycle iff work_id is reachable from depends_on_work_id.
    stack = [depends_on_work_id]
    seen: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur == work_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(adj.get(cur, ()))
    return False


def _promote_ready_downstream(conn: sqlite3.Connection, session_id: str, completed_work_id: str) -> list[str]:
    now = utc_now()
    rows = conn.execute(
        "SELECT work_id FROM work_dependencies WHERE session_id = ? AND depends_on_work_id = ?",
        (session_id, completed_work_id),
    ).fetchall()
    promoted: list[str] = []
    for r in rows:
        wid = str(r["work_id"])
        wrow = conn.execute(
            "SELECT status FROM work_items WHERE work_id = ? AND session_id = ?",
            (wid, session_id),
        ).fetchone()
        if not wrow or str(wrow["status"]) != "queued":
            continue
        if not _unfinished_blockers(conn, session_id, wid):
            conn.execute(
                "UPDATE work_items SET status = 'ready', updated_at = ? WHERE work_id = ? AND session_id = ?",
                (now, wid, session_id),
            )
            promoted.append(wid)
    return promoted


def assign_role(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    role: str,
    *,
    department_cluster_id: str | None = None,
    team_id: str | None = None,
    is_player_coach: bool = False,
    title: str = "",
) -> dict[str, Any]:
    r_clean = (role or "").strip().lower()
    if not r_clean:
        raise ValueError("role is required.")
    now = utc_now()
    with write_transaction(conn):
        arow = conn.execute(
            "SELECT * FROM agents WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        ).fetchone()
        if not arow:
            raise ValueError(f"Agent not found in session {session_id}: {agent_id}")
        dept = department_cluster_id if department_cluster_id is not None else arow["cluster_id"]
        tid = team_id if team_id is not None else arow["team_id"]
        conn.execute(
            """
            INSERT INTO role_assignments
                (session_id, agent_id, role, department_cluster_id, team_id, is_player_coach, title, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, agent_id) DO UPDATE SET
                role = excluded.role,
                department_cluster_id = excluded.department_cluster_id,
                team_id = excluded.team_id,
                is_player_coach = excluded.is_player_coach,
                title = excluded.title,
                updated_at = excluded.updated_at
            """,
            (session_id, agent_id, r_clean, dept, tid, 1 if is_player_coach else 0, title, now),
        )
        conn.execute(
            "UPDATE agents SET role = ?, cluster_id = ?, team_id = ?, updated_at = ? WHERE agent_id = ? AND session_id = ?",
            (r_clean, dept, tid, now, agent_id, session_id),
        )
        if dept and r_clean == "cluster_lead":
            conn.execute("UPDATE clusters SET lead_agent_id = ?, updated_at = ? WHERE cluster_id = ? AND session_id = ?", (agent_id, now, dept, session_id))
        if tid and r_clean == "team_lead":
            conn.execute("UPDATE teams SET lead_agent_id = ?, updated_at = ? WHERE team_id = ? AND session_id = ?", (agent_id, now, tid, session_id))
        append_event(
            conn,
            session_id,
            "role_assigned",
            {"agent_id": agent_id, "role": r_clean, "is_player_coach": bool(is_player_coach), "cluster_id": dept, "team_id": tid},
        )
        return dict(
            conn.execute(
                "SELECT * FROM role_assignments WHERE session_id = ? AND agent_id = ?",
                (session_id, agent_id),
            ).fetchone()
        )


def create_work_item(
    conn: sqlite3.Connection,
    session_id: str,
    title: str,
    *,
    cluster_id: str | None = None,
    team_id: str | None = None,
    owner_agent_id: str = "",
    description: str = "",
    acceptance_criteria: str = "",
    priority: int = 2,
    depends_on: list[str] | None = None,
    requires_ceo: bool = False,
    estimated_tokens: int = 0,
    work_id: str = "",
) -> dict[str, Any]:
    if not (title or "").strip():
        raise ValueError("Work item title is required.")
    wid = (work_id or "").strip() or new_id("wrk")
    deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
    now = utc_now()
    with write_transaction(conn):
        srow = conn.execute("SELECT session_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not srow:
            raise ValueError(f"Session not found: {session_id}")
        conn.execute(
            """
            INSERT INTO work_items
                (work_id, session_id, cluster_id, team_id, owner_agent_id, title, description,
                 acceptance_criteria, priority, status, requires_ceo, estimated_tokens, actual_tokens,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, 0, ?, ?)
            """,
            (
                wid,
                session_id,
                cluster_id or None,
                team_id or None,
                owner_agent_id,
                title.strip(),
                description,
                acceptance_criteria,
                int(priority),
                1 if requires_ceo else 0,
                max(0, int(estimated_tokens or 0)),
                now,
                now,
            ),
        )
        for dep_id in deps:
            drow = conn.execute(
                "SELECT work_id FROM work_items WHERE work_id = ? AND session_id = ?",
                (dep_id, session_id),
            ).fetchone()
            if not drow:
                raise ValueError(f"Dependency work item not found in session: {dep_id}")
            if _would_create_cycle(conn, session_id, wid, dep_id):
                raise ValueError(f"DAG_CYCLE_DETECTED: adding dependency {wid} -> {dep_id} forms a cycle.")
            conn.execute(
                "INSERT OR IGNORE INTO work_dependencies (session_id, work_id, depends_on_work_id, created_at) VALUES (?, ?, ?, ?)",
                (session_id, wid, dep_id, now),
            )
        blockers = _unfinished_blockers(conn, session_id, wid)
        if blockers:
            conn.execute("UPDATE work_items SET status = 'queued', updated_at = ? WHERE work_id = ?", (now, wid))
        append_event(
            conn,
            session_id,
            "work_item_created",
            {"work_id": wid, "cluster_id": cluster_id, "team_id": team_id, "depends_on": deps, "status": "queued" if blockers else "ready"},
        )
        out = dict(conn.execute("SELECT * FROM work_items WHERE work_id = ?", (wid,)).fetchone())
        out["depends_on"] = deps
        out["unfinished_blockers"] = blockers
        return out


def add_work_dependency(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    depends_on_work_id: str,
) -> dict[str, Any]:
    now = utc_now()
    with write_transaction(conn):
        wrow = conn.execute(
            "SELECT status FROM work_items WHERE work_id = ? AND session_id = ?",
            (work_id, session_id),
        ).fetchone()
        if not wrow:
            raise ValueError(f"Work item not found in session: {work_id}")
        if str(wrow["status"]) in ("done", "cancelled", "in_progress", "in_review"):
            raise ValueError(f"Cannot add dependency while work item {work_id} is {wrow['status']}.")
        if not conn.execute(
            "SELECT 1 FROM work_items WHERE work_id = ? AND session_id = ?",
            (depends_on_work_id, session_id),
        ).fetchone():
            raise ValueError(f"Work item not found in session: {depends_on_work_id}")
        if _would_create_cycle(conn, session_id, work_id, depends_on_work_id):
            raise ValueError(f"DAG_CYCLE_DETECTED: {work_id} -> {depends_on_work_id} introduces a dependency cycle.")
        conn.execute(
            "INSERT OR IGNORE INTO work_dependencies (session_id, work_id, depends_on_work_id, created_at) VALUES (?, ?, ?, ?)",
            (session_id, work_id, depends_on_work_id, now),
        )
        blockers = _unfinished_blockers(conn, session_id, work_id)
        if blockers:
            conn.execute(
                "UPDATE work_items SET status = 'queued', updated_at = ? WHERE work_id = ? AND session_id = ? AND status = 'ready'",
                (now, work_id, session_id),
            )
        append_event(
            conn,
            session_id,
            "work_dependency_added",
            {"work_id": work_id, "depends_on_work_id": depends_on_work_id},
        )
        return {"work_id": work_id, "depends_on_work_id": depends_on_work_id, "unfinished_blockers": blockers}


def claim_work_lease(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    agent_id: str,
    *,
    ttl_sec: int = 1800,
) -> dict[str, Any]:
    now = utc_now()
    with write_transaction(conn):
        _expire_stale_leases(conn, session_id)
        wrow = conn.execute(
            "SELECT * FROM work_items WHERE work_id = ? AND session_id = ?",
            (work_id, session_id),
        ).fetchone()
        if not wrow:
            raise ValueError(f"Work item not found: {work_id}")
        if str(wrow["status"]) == "needs_ceo":
            raise ValueError(f"WORK_ITEM_NEEDS_CEO: {work_id} is awaiting CEO decision.")
        pending_ceo = conn.execute(
            "SELECT COUNT(*) AS c FROM decisions WHERE session_id = ? AND work_id = ? AND status = 'pending_ceo'",
            (session_id, work_id),
        ).fetchone()["c"]
        if int(pending_ceo) > 0:
            raise ValueError(f"WORK_ITEM_NEEDS_CEO: {work_id} has {pending_ceo} pending CEO decision(s).")
        if str(wrow["status"]) == "blocked":
            raise ValueError(f"WORK_ITEM_BLOCKED: {work_id} is blocked and cannot be leased without explicit reconsideration.")
        if str(wrow["status"]) in ("done", "cancelled", "in_review"):
            raise ValueError(f"Work item {work_id} cannot be leased while status={wrow['status']}.")
        blockers = _unfinished_blockers(conn, session_id, work_id)
        if blockers:
            raise ValueError(f"WORK_ITEM_BLOCKED_BY_DEPS: {work_id} waits on {', '.join(blockers)}")
        arow = conn.execute(
            "SELECT status FROM agents WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        ).fetchone()
        if not arow:
            raise ValueError(f"Agent not found in session: {agent_id}")
        if str(arow["status"]) in ("eliminated", "retired", "killed"):
            raise PermissionError(f"PERMISSION_DENIED: inactive agent '{agent_id}' ({arow['status']}) cannot claim a lease.")

        active = conn.execute(
            "SELECT * FROM task_leases WHERE session_id = ? AND work_id = ? AND status = 'active'",
            (session_id, work_id),
        ).fetchone()
        if active and str(active["agent_id"]) != agent_id:
            raise ValueError(
                f"LEASE_CONFLICT: work item {work_id} is already leased by {active['agent_id']} until {active['expires_at']}."
            )
        if active and str(active["agent_id"]) == agent_id:
            if str(wrow["status"]) != "in_progress":
                raise ValueError(f"Work item {work_id} lease cannot be renewed while status={wrow['status']} (must be in_progress).")
            new_exp = _expires_at(ttl_sec)
            conn.execute("UPDATE task_leases SET expires_at = ? WHERE lease_id = ?", (new_exp, active["lease_id"]))
            append_event(
                conn,
                session_id,
                "work_lease_renewed",
                {"lease_id": active["lease_id"], "work_id": work_id, "agent_id": agent_id, "expires_at": new_exp},
            )
            return dict(conn.execute("SELECT * FROM task_leases WHERE lease_id = ?", (active["lease_id"],)).fetchone())

        if str(wrow["status"]) != "ready":
            raise ValueError(f"Work item {work_id} cannot accept a new lease while status={wrow['status']} (must be ready).")
        owner_id = str(wrow["owner_agent_id"] or "").strip()
        if owner_id and owner_id != agent_id:
            raise PermissionError(
                f"PERMISSION_DENIED: work item '{work_id}' is assigned to '{owner_id}' and cannot be leased by '{agent_id}'."
            )

        lease_id = new_id("lse")
        exp = _expires_at(ttl_sec)
        cur_w = conn.execute(
            """
            UPDATE work_items
            SET owner_agent_id = ?, status = 'in_progress', updated_at = ?
            WHERE work_id = ? AND session_id = ? AND status = 'ready'
              AND (owner_agent_id IS NULL OR owner_agent_id = '' OR owner_agent_id = ?)
            """,
            (agent_id, now, work_id, session_id, agent_id),
        )
        if cur_w.rowcount != 1:
            raise ValueError(
                f"LEASE_CONFLICT: work item '{work_id}' is no longer ready/claimable by '{agent_id}'."
            )
        conn.execute(
            """
            INSERT INTO task_leases (lease_id, session_id, work_id, agent_id, status, leased_at, expires_at)
            VALUES (?, ?, ?, ?, 'active', ?, ?)
            """,
            (lease_id, session_id, work_id, agent_id, now, exp),
        )
        append_event(
            conn,
            session_id,
            "work_lease_claimed",
            {"lease_id": lease_id, "work_id": work_id, "agent_id": agent_id, "expires_at": exp},
        )
        return dict(conn.execute("SELECT * FROM task_leases WHERE lease_id = ?", (lease_id,)).fetchone())


def release_work_lease(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    agent_id: str = "",
) -> dict[str, Any]:
    now = utc_now()
    with write_transaction(conn):
        if agent_id:
            cur = conn.execute(
                "UPDATE task_leases SET status = 'released', released_at = ? "
                "WHERE session_id = ? AND work_id = ? AND agent_id = ? AND status = 'active'",
                (now, session_id, work_id, agent_id),
            )
        else:
            cur = conn.execute(
                "UPDATE task_leases SET status = 'released', released_at = ? "
                "WHERE session_id = ? AND work_id = ? AND status = 'active'",
                (now, session_id, work_id),
            )
        if cur.rowcount > 0:
            conn.execute(
                "UPDATE work_items SET status = 'ready', updated_at = ? "
                "WHERE work_id = ? AND session_id = ? AND status = 'in_progress'",
                (now, work_id, session_id),
            )
            append_event(conn, session_id, "work_lease_released", {"work_id": work_id, "agent_id": agent_id})
        return {"work_id": work_id, "released_count": cur.rowcount}


def submit_artifact(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    title: str,
    *,
    author_agent_id: str = "",
    artifact_kind: str = "deliverable",
    ref_path: str = "",
    revision: str = "r1",
    summary: str = "",
) -> dict[str, Any]:
    if not (title or "").strip():
        raise ValueError("Artifact title is required.")
    if not (author_agent_id or "").strip():
        raise ValueError("author_agent_id is required to submit an artifact.")
    now = utc_now()
    aid = new_id("art")
    with write_transaction(conn):
        _expire_stale_leases(conn, session_id)
        wrow = conn.execute(
            "SELECT * FROM work_items WHERE work_id = ? AND session_id = ?",
            (work_id, session_id),
        ).fetchone()
        if not wrow:
            raise ValueError(f"Work item not found: {work_id}")
        if str(wrow["status"]) != "in_progress":
            raise ValueError(f"Work item {work_id} cannot accept artifacts while status={wrow['status']} (must be in_progress).")
        pending_ceo = conn.execute(
            "SELECT COUNT(*) AS c FROM decisions WHERE session_id = ? AND work_id = ? AND status = 'pending_ceo'",
            (session_id, work_id),
        ).fetchone()["c"]
        if int(pending_ceo) > 0:
            raise ValueError(f"WORK_ITEM_NEEDS_CEO: {work_id} has pending CEO decision(s).")
        blockers = _unfinished_blockers(conn, session_id, work_id)
        if blockers:
            raise ValueError(f"WORK_ITEM_BLOCKED_BY_DEPS: {work_id} waits on {', '.join(blockers)}")
        arow = conn.execute(
            "SELECT status FROM agents WHERE agent_id = ? AND session_id = ?",
            (author_agent_id, session_id),
        ).fetchone()
        if not arow:
            raise ValueError(f"Author agent not found in session: {author_agent_id}")
        if str(arow["status"]) in ("eliminated", "retired", "killed"):
            raise PermissionError(f"PERMISSION_DENIED: inactive author '{author_agent_id}' ({arow['status']}) cannot submit artifacts.")
        active_lease = conn.execute(
            "SELECT agent_id, expires_at FROM task_leases WHERE session_id = ? AND work_id = ? AND status = 'active'",
            (session_id, work_id),
        ).fetchone()
        if not active_lease or _is_expired(str(active_lease["expires_at"])):
            raise PermissionError(f"PERMISSION_DENIED: active valid lease required to submit artifact for '{work_id}'.")
        if str(active_lease["agent_id"]) != author_agent_id:
            raise PermissionError(f"PERMISSION_DENIED: artifact author '{author_agent_id}' does not own active lease for '{work_id}'.")
        conn.execute(
            """
            INSERT INTO artifacts
                (artifact_id, session_id, work_id, cluster_id, author_agent_id, title,
                 artifact_kind, ref_path, revision, summary, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (aid, session_id, work_id, wrow["cluster_id"], author_agent_id, title.strip(), artifact_kind, ref_path, revision, summary, now),
        )
        conn.execute(
            "UPDATE work_items SET status = 'in_review', current_artifact_id = ?, updated_at = ? WHERE work_id = ? AND session_id = ?",
            (aid, now, work_id, session_id),
        )
        append_event(
            conn,
            session_id,
            "artifact_submitted",
            {"artifact_id": aid, "work_id": work_id, "author_agent_id": author_agent_id, "revision": revision},
        )
        return dict(conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (aid,)).fetchone())


def submit_review(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    reviewer_agent_id: str,
    verdict: str,
    *,
    artifact_id: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    ver = (verdict or "").strip().lower()
    if ver not in VALID_REVIEW_VERDICTS:
        raise ValueError(f"verdict must be one of {VALID_REVIEW_VERDICTS}")
    if not (reviewer_agent_id or "").strip():
        raise ValueError("reviewer_agent_id is required.")
    now = utc_now()
    rid = new_id("rev")
    with write_transaction(conn):
        wrow = conn.execute(
            "SELECT * FROM work_items WHERE work_id = ? AND session_id = ?",
            (work_id, session_id),
        ).fetchone()
        if not wrow:
            raise ValueError(f"Work item not found: {work_id}")
        if str(wrow["status"]) != "in_review":
            raise ValueError(f"Work item {work_id} cannot be reviewed while status={wrow['status']} (must be in_review).")
        pending_ceo = conn.execute(
            "SELECT COUNT(*) AS c FROM decisions WHERE session_id = ? AND work_id = ? AND status = 'pending_ceo'",
            (session_id, work_id),
        ).fetchone()["c"]
        if int(pending_ceo) > 0:
            raise ValueError(f"WORK_ITEM_NEEDS_CEO: {work_id} has pending CEO decision(s).")
        if ver == "approved":
            blockers = _unfinished_blockers(conn, session_id, work_id)
            if blockers:
                raise ValueError(f"WORK_ITEM_BLOCKED_BY_DEPS: {work_id} waits on {', '.join(blockers)}")
        rev_row = conn.execute(
            "SELECT status FROM agents WHERE agent_id = ? AND session_id = ?",
            (reviewer_agent_id, session_id),
        ).fetchone()
        if not rev_row:
            raise ValueError(f"Reviewer agent not found in session: {reviewer_agent_id}")
        if str(rev_row["status"]) in ("eliminated", "retired", "killed"):
            raise PermissionError(
                f"PERMISSION_DENIED: inactive reviewer '{reviewer_agent_id}' ({rev_row['status']}) cannot submit reviews."
            )
        current_art_id = str(wrow["current_artifact_id"] or "") if "current_artifact_id" in wrow.keys() else ""
        latest_row = conn.execute(
            "SELECT artifact_id, author_agent_id FROM artifacts WHERE session_id = ? AND work_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id, work_id),
        ).fetchone()
        effective_current_id = current_art_id or (str(latest_row["artifact_id"]) if latest_row else "")

        resolved_artifact_id = artifact_id or None
        artifact_author = ""
        if resolved_artifact_id:
            arow = conn.execute(
                "SELECT artifact_id, author_agent_id FROM artifacts WHERE artifact_id = ? AND session_id = ? AND work_id = ?",
                (resolved_artifact_id, session_id, work_id),
            ).fetchone()
            if not arow:
                raise ValueError(f"Artifact not found for work item {work_id}: {resolved_artifact_id}")
            if effective_current_id and str(resolved_artifact_id) != effective_current_id:
                raise ValueError(
                    f"STALE_ARTIFACT: cannot review '{resolved_artifact_id}' because current artifact for '{work_id}' is '{effective_current_id}'."
                )
            artifact_author = str(arow["author_agent_id"] or "")
        else:
            current_art = None
            if effective_current_id:
                current_art = conn.execute(
                    "SELECT artifact_id, author_agent_id FROM artifacts WHERE artifact_id = ? AND session_id = ? AND work_id = ?",
                    (effective_current_id, session_id, work_id),
                ).fetchone()
            if not current_art:
                current_art = latest_row
            if current_art:
                resolved_artifact_id = str(current_art["artifact_id"])
                artifact_author = str(current_art["author_agent_id"] or "")
            elif ver == "approved":
                raise ValueError(f"Cannot approve work item {work_id} without a submitted artifact.")

        if ver == "approved":
            owner_id = str(wrow["owner_agent_id"] or "")
            if reviewer_agent_id in (owner_id, artifact_author):
                raise PermissionError(
                    f"PERMISSION_DENIED: self-approval forbidden for work item '{work_id}' ({reviewer_agent_id})."
                )

        conn.execute(
            """
            INSERT INTO reviews (review_id, session_id, work_id, artifact_id, reviewer_agent_id, verdict, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rid, session_id, work_id, resolved_artifact_id, reviewer_agent_id, ver, notes, now),
        )
        promoted: list[str] = []
        # Always release active leases consistently when review finishes (approved OR returned).
        conn.execute(
            "UPDATE task_leases SET status = 'released', released_at = ? WHERE session_id = ? AND work_id = ? AND status = 'active'",
            (now, session_id, work_id),
        )
        if ver == "approved":
            conn.execute(
                "UPDATE work_items SET status = 'done', updated_at = ? WHERE work_id = ? AND session_id = ?",
                (now, work_id, session_id),
            )
            promoted = _promote_ready_downstream(conn, session_id, work_id)
        else:
            conn.execute(
                "UPDATE work_items SET status = 'ready', updated_at = ? WHERE work_id = ? AND session_id = ? AND status != 'done'",
                (now, work_id, session_id),
            )
        append_event(
            conn,
            session_id,
            "review_submitted",
            {"review_id": rid, "work_id": work_id, "artifact_id": resolved_artifact_id or "", "reviewer_agent_id": reviewer_agent_id, "verdict": ver, "promoted_work_ids": promoted},
        )
        out = dict(conn.execute("SELECT * FROM reviews WHERE review_id = ?", (rid,)).fetchone())
        out["promoted_work_ids"] = promoted
        return out


def escalate_decision(
    conn: sqlite3.Connection,
    session_id: str,
    title: str,
    summary: str,
    *,
    work_id: str | None = None,
    cluster_id: str | None = None,
    raised_by_agent_id: str = "",
    options: list[str] | None = None,
) -> dict[str, Any]:
    if not (title or "").strip():
        raise ValueError("Decision title is required.")
    now = utc_now()
    did = new_id("dec")
    opts = [str(o) for o in (options or ["Approve", "Reject"])]
    released_leases = 0
    with write_transaction(conn):
        if work_id:
            wrow = conn.execute(
                "SELECT cluster_id, status FROM work_items WHERE work_id = ? AND session_id = ?",
                (work_id, session_id),
            ).fetchone()
            if not wrow:
                raise ValueError(f"Work item not found: {work_id}")
            if str(wrow["status"]) in ("done", "cancelled"):
                raise ValueError(f"Work item {work_id} is already {wrow['status']} and cannot be escalated.")
            if str(wrow["status"]) == "blocked":
                pending_on_blocked = conn.execute(
                    "SELECT COUNT(*) AS c FROM decisions WHERE session_id = ? AND work_id = ? AND status = 'pending_ceo'",
                    (session_id, work_id),
                ).fetchone()["c"]
                if int(pending_on_blocked) > 0:
                    raise ValueError(
                        f"Work item {work_id} is blocked with {pending_on_blocked} pending CEO decision(s); resolve them first."
                    )
            if cluster_id is None:
                cluster_id = wrow["cluster_id"]
            lcur = conn.execute(
                "UPDATE task_leases SET status = 'released', released_at = ? "
                "WHERE session_id = ? AND work_id = ? AND status = 'active'",
                (now, session_id, work_id),
            )
            released_leases = int(lcur.rowcount or 0)
            conn.execute(
                "UPDATE work_items SET status = 'needs_ceo', requires_ceo = 1, updated_at = ? WHERE work_id = ? AND session_id = ?",
                (now, work_id, session_id),
            )
        has_author = bool(
            raised_by_agent_id
            and conn.execute(
                "SELECT 1 FROM agents WHERE agent_id = ? AND session_id = ?",
                (raised_by_agent_id, session_id),
            ).fetchone()
        )
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=raised_by_agent_id if has_author else "",
            author_kind="agent" if has_author else "system",
            author_display="" if has_author else (raised_by_agent_id or "Executive Escalation"),
            body=f"[CEO DECISION {did}] {title.strip()}\n{summary.strip()}" + (f"\nWork: {work_id}" if work_id else ""),
            post_type="escalation",
            metadata={"decision_id": did, "work_id": work_id or "", "cluster_id": cluster_id or ""},
        )
        conn.execute(
            """
            INSERT INTO decisions
                (decision_id, session_id, work_id, cluster_id, raised_by_agent_id, title, summary,
                 options_json, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_ceo', ?)
            """,
            (did, session_id, work_id or None, cluster_id or None, raised_by_agent_id, title.strip(), summary.strip(), json_dumps(opts), now),
        )
        append_event(
            conn,
            session_id,
            "decision_escalated",
            {
                "decision_id": did,
                "work_id": work_id or "",
                "cluster_id": cluster_id or "",
                "post_seq": post["seq"],
                "released_leases": released_leases,
            },
        )
        out = dict(conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (did,)).fetchone())
        out["options"] = opts
        return out


def resolve_decision(
    conn: sqlite3.Connection,
    decision_id: str,
    resolution: str,
    *,
    resolved_by: str = "ceo_user",
    rationale: str = "",
) -> dict[str, Any]:
    res = (resolution or "").strip().lower()
    if res not in VALID_DECISION_RESOLUTIONS:
        raise ValueError(f"resolution must be one of {VALID_DECISION_RESOLUTIONS}")
    now = utc_now()
    with write_transaction(conn):
        drow = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
        if not drow:
            raise ValueError(f"Decision not found: {decision_id}")
        if str(drow["status"]) != "pending_ceo":
            raise ValueError(f"Decision {decision_id} is already {drow['status']}.")
        session_id = str(drow["session_id"])
        work_id = drow["work_id"]
        conn.execute(
            """
            UPDATE decisions
            SET status = ?, resolution = ?, resolved_by = ?, rationale = ?, resolved_at = ?
            WHERE decision_id = ?
            """,
            (res, res, resolved_by, rationale, now, decision_id),
        )
        if work_id:
            remaining_pending = conn.execute(
                "SELECT COUNT(*) AS c FROM decisions WHERE session_id = ? AND work_id = ? AND status = 'pending_ceo'",
                (session_id, work_id),
            ).fetchone()["c"]
            if res == "rejected":
                conn.execute(
                    "UPDATE task_leases SET status = 'released', released_at = ? "
                    "WHERE session_id = ? AND work_id = ? AND status = 'active'",
                    (now, session_id, work_id),
                )
                conn.execute(
                    "UPDATE work_items SET status = 'blocked', updated_at = ? "
                    "WHERE work_id = ? AND session_id = ? AND status NOT IN ('done', 'cancelled')",
                    (now, work_id, session_id),
                )
            elif int(remaining_pending) == 0:
                cur_w = conn.execute(
                    "SELECT status FROM work_items WHERE work_id = ? AND session_id = ?",
                    (work_id, session_id),
                ).fetchone()
                if cur_w and str(cur_w["status"]) == "needs_ceo":
                    blockers = _unfinished_blockers(conn, session_id, str(work_id))
                    next_st = "queued" if blockers else "ready"
                    conn.execute(
                        "UPDATE work_items SET status = ?, updated_at = ? WHERE work_id = ? AND session_id = ? AND status = 'needs_ceo'",
                        (next_st, now, work_id, session_id),
                    )
        post = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id="",
            author_kind="user" if resolved_by == "ceo_user" else "system",
            author_display="CEO (User)" if resolved_by == "ceo_user" else resolved_by,
            body=f"[CEO RESOLUTION {decision_id}] **{res.upper()}** — {drow['title']}" + (f"\n{rationale}" if rationale else ""),
            post_type="ruling",
            metadata={"decision_id": decision_id, "resolution": res, "work_id": work_id or ""},
        )
        append_event(
            conn,
            session_id,
            "decision_resolved",
            {"decision_id": decision_id, "resolution": res, "work_id": work_id or "", "post_seq": post["seq"]},
        )
        out = dict(conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone())
        out["options"] = json_loads(out.pop("options_json", "[]"), [])
        return out


def set_budget_allocation(
    conn: sqlite3.Connection,
    session_id: str,
    scope_kind: str,
    scope_id: str,
    *,
    token_limit: int = 0,
    max_concurrency: int = 0,
) -> dict[str, Any]:
    sk = (scope_kind or "").strip().lower()
    if sk not in VALID_BUDGET_SCOPES:
        raise ValueError(f"scope_kind must be one of {VALID_BUDGET_SCOPES}")
    sid_val = (scope_id or session_id).strip()
    now = utc_now()
    with write_transaction(conn):
        if sk == "session":
            if sid_val != session_id:
                raise ValueError(f"Session budget scope_id '{sid_val}' must match session_id '{session_id}'.")
            if not conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone():
                raise ValueError(f"Session not found: {session_id}")
        elif sk == "cluster":
            if not conn.execute("SELECT 1 FROM clusters WHERE session_id = ? AND cluster_id = ?", (session_id, sid_val)).fetchone():
                raise ValueError(f"Cluster not found in session {session_id}: {sid_val}")
        elif sk == "team":
            if not conn.execute("SELECT 1 FROM teams WHERE session_id = ? AND team_id = ?", (session_id, sid_val)).fetchone():
                raise ValueError(f"Team not found in session {session_id}: {sid_val}")
        existing = conn.execute(
            "SELECT allocation_id FROM budget_allocations WHERE session_id = ? AND scope_kind = ? AND scope_id = ?",
            (session_id, sk, sid_val),
        ).fetchone()
        aid = str(existing["allocation_id"]) if existing else new_id("bdg")
        conn.execute(
            """
            INSERT INTO budget_allocations (allocation_id, session_id, scope_kind, scope_id, token_limit, max_concurrency, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, scope_kind, scope_id) DO UPDATE SET
                token_limit = excluded.token_limit,
                max_concurrency = excluded.max_concurrency,
                updated_at = excluded.updated_at
            """,
            (aid, session_id, sk, sid_val, max(0, int(token_limit or 0)), max(0, int(max_concurrency or 0)), now),
        )
        append_event(
            conn,
            session_id,
            "budget_allocation_updated",
            {"scope_kind": sk, "scope_id": sid_val, "token_limit": int(token_limit or 0), "max_concurrency": int(max_concurrency or 0)},
        )
        return dict(conn.execute("SELECT * FROM budget_allocations WHERE allocation_id = ?", (aid,)).fetchone())


def compute_expert_dispatch_plan(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Pure deterministic on-demand dispatch planner (no background daemon thread)."""
    items = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM work_items WHERE session_id = ? ORDER BY priority ASC, created_at ASC, work_id ASC",
            (session_id,),
        ).fetchall()
    ]
    deps = [
        dict(r)
        for r in conn.execute(
            "SELECT work_id, depends_on_work_id FROM work_dependencies WHERE session_id = ? ORDER BY work_id ASC, depends_on_work_id ASC",
            (session_id,),
        ).fetchall()
    ]
    leases = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM task_leases WHERE session_id = ? ORDER BY leased_at ASC, lease_id ASC",
            (session_id,),
        ).fetchall()
    ]
    decisions = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM decisions WHERE session_id = ? AND status = 'pending_ceo' ORDER BY created_at ASC, decision_id ASC",
            (session_id,),
        ).fetchall()
    ]
    budgets = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM budget_allocations WHERE session_id = ? ORDER BY scope_kind ASC, scope_id ASC",
            (session_id,),
        ).fetchall()
    ]
    agents = [
        dict(r)
        for r in conn.execute(
            "SELECT agent_id, display_name, role, cluster_id, team_id, status, tokens_used "
            "FROM agents WHERE session_id = ? ORDER BY agent_id ASC",
            (session_id,),
        ).fetchall()
    ]
    clusters = {
        str(r["cluster_id"]): dict(r)
        for r in conn.execute("SELECT cluster_id, name, status, tokens_used, token_budget FROM clusters WHERE session_id = ?", (session_id,)).fetchall()
    }
    ra_map = {
        str(r["agent_id"]): dict(r)
        for r in conn.execute("SELECT * FROM role_assignments WHERE session_id = ?", (session_id,)).fetchall()
    }

    dep_map: dict[str, list[str]] = {}
    for d in deps:
        dep_map.setdefault(str(d["work_id"]), []).append(str(d["depends_on_work_id"]))
    item_by_id = {str(w["work_id"]): w for w in items}
    item_status = {wid: str(w["status"]) for wid, w in item_by_id.items()}

    active_leases = [l for l in leases if l["status"] == "active" and not _is_expired(str(l["expires_at"]))]
    expired_leases = [l for l in leases if l["status"] == "expired" or (l["status"] == "active" and _is_expired(str(l["expires_at"])))]
    busy_agents = {str(l["agent_id"]) for l in active_leases}
    active_lease_work_ids = {str(l["work_id"]) for l in active_leases}
    pending_ceo_work_ids = {str(d["work_id"]) for d in decisions if d.get("work_id")}

    # Read-only effective status: natural TTL expiry frees in_progress work items without mutating the DB.
    effective_status: dict[str, str] = {}
    for w in items:
        wid = str(w["work_id"])
        st = str(w["status"])
        blockers = [d for d in dep_map.get(wid, []) if item_status.get(d) != "done"]
        if (
            st == "in_progress"
            and wid not in active_lease_work_ids
            and wid not in pending_ceo_work_ids
            and not blockers
        ):
            effective_status[wid] = "ready"
        else:
            effective_status[wid] = st

    cluster_active_cnt: dict[str, int] = {}
    team_active_cnt: dict[str, int] = {}
    team_tokens_used: dict[str, int] = {}
    for a in agents:
        if a.get("team_id"):
            atid = str(a["team_id"])
            team_tokens_used[atid] = team_tokens_used.get(atid, 0) + int(a.get("tokens_used") or 0)
    for l in active_leases:
        w = item_by_id.get(str(l["work_id"]))
        if w and w.get("cluster_id"):
            cid = str(w["cluster_id"])
            cluster_active_cnt[cid] = cluster_active_cnt.get(cid, 0) + 1
        if w and w.get("team_id"):
            tid = str(w["team_id"])
            team_active_cnt[tid] = team_active_cnt.get(tid, 0) + 1

    session_row = conn.execute(
        "SELECT tokens_used, token_budget FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    session_tokens_used = int(session_row["tokens_used"]) if session_row else 0
    budget_map = {(str(b["scope_kind"]), str(b["scope_id"])): b for b in budgets}
    sess_budget = budget_map.get(("session", session_id))
    sess_over_tokens = bool(sess_budget and int(sess_budget["token_limit"]) > 0 and session_tokens_used >= int(sess_budget["token_limit"]))
    sess_active_cnt = len(active_leases)

    ready_items: list[dict[str, Any]] = []
    blocked_items: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []

    for w in items:
        wid = str(w["work_id"])
        st = effective_status[wid]
        blockers = [d for d in dep_map.get(wid, []) if item_status.get(d) != "done"]
        if st in ("queued", "blocked") or (st == "ready" and blockers):
            blocked_items.append({"work_id": wid, "title": w["title"], "status": st, "blockers": blockers})
        elif st == "ready":
            ready_items.append({"work_id": wid, "title": w["title"], "cluster_id": w["cluster_id"], "team_id": w["team_id"], "priority": w["priority"]})
            if sess_over_tokens:
                continue
            if sess_budget and int(sess_budget["max_concurrency"]) > 0 and sess_active_cnt >= int(sess_budget["max_concurrency"]):
                continue
            cid = str(w["cluster_id"] or "")
            tid = str(w["team_id"] or "")
            cb = budget_map.get(("cluster", cid)) if cid else None
            tb = budget_map.get(("team", tid)) if tid else None
            c_info = clusters.get(cid)
            if c_info and c_info["status"] == "annihilated":
                continue
            if cb and int(cb["max_concurrency"]) > 0 and cluster_active_cnt.get(cid, 0) >= int(cb["max_concurrency"]):
                continue
            if cb and int(cb["token_limit"]) > 0 and c_info and int(c_info["tokens_used"]) >= int(cb["token_limit"]):
                continue
            if tb and int(tb["max_concurrency"]) > 0 and team_active_cnt.get(tid, 0) >= int(tb["max_concurrency"]):
                continue
            if tb and int(tb["token_limit"]) > 0 and team_tokens_used.get(tid, 0) >= int(tb["token_limit"]):
                continue
            # Pick first idle eligible coding worker (or player-coach) in matching cluster/team.
            candidates = [
                a for a in agents
                if a["agent_id"] not in busy_agents
                and a["status"] not in ("eliminated", "retired", "killed")
                and (not cid or str(a["cluster_id"] or "") == cid)
                and (not tid or str(a["team_id"] or "") == tid)
                and (
                    str(a["role"]).lower() not in NON_CODING_ROLES
                    or bool(ra_map.get(str(a["agent_id"]), {}).get("is_player_coach"))
                )
            ]
            if candidates:
                pick = candidates[0]
                recommendations.append(
                    {
                        "work_id": wid,
                        "title": w["title"],
                        "suggested_agent_id": pick["agent_id"],
                        "suggested_agent_name": pick["display_name"],
                        "cluster_id": cid,
                        "team_id": tid,
                    }
                )
                busy_agents.add(str(pick["agent_id"]))
                sess_active_cnt += 1
                if cid:
                    cluster_active_cnt[cid] = cluster_active_cnt.get(cid, 0) + 1
                if tid:
                    team_active_cnt[tid] = team_active_cnt.get(tid, 0) + 1

    return {
        "session_id": session_id,
        "summary": {
            "total": len(items),
            "ready": len(ready_items),
            "in_progress": sum(1 for w in items if effective_status[str(w["work_id"])] == "in_progress"),
            "in_review": sum(1 for w in items if effective_status[str(w["work_id"])] == "in_review"),
            "needs_ceo": sum(1 for w in items if effective_status[str(w["work_id"])] == "needs_ceo"),
            "blocked": len(blocked_items),
            "done": sum(1 for w in items if effective_status[str(w["work_id"])] == "done"),
            "pending_ceo_decisions": len(decisions),
        },
        "ready_items": ready_items,
        "blocked_items": blocked_items,
        "active_leases": active_leases,
        "expired_leases": expired_leases,
        "pending_decisions": [
            {**d, "options": json_loads(d.pop("options_json", "[]"), [])}
            for d in decisions
        ],
        "recommendations": recommendations,
    }

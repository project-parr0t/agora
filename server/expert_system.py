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
VALID_WORK_KINDS = ("task", "plan", "audit", "qa")
VALID_REVIEW_VERDICTS = ("approved", "changes_requested", "rejected")
VALID_DECISION_RESOLUTIONS = ("approved", "rejected")
VALID_BUDGET_SCOPES = ("session", "cluster", "team")
NON_CODING_ROLES = frozenset(
    {"reviewer", "verifier", "arbiter", "auditor", "audit_lead", "audit_reviewer", "researcher", "monitor", "coordinator", "cluster_lead", "team_lead", "pm", "manager"}
)
CODING_ROLES = frozenset({"worker", "implementer", "specialist"})
AUDIT_AUTHORITY_ROLES = frozenset({"reviewer", "verifier", "arbiter", "auditor", "audit_lead", "audit_reviewer"})


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key] if key in row.keys() else default
    except (IndexError, KeyError, AttributeError):
        return default


def _is_plan_or_audit_row(wrow: Any) -> bool:
    wkind = str(_row_get(wrow, "work_kind", "task") or "task").strip().lower()
    req_audit = bool(int(_row_get(wrow, "requires_audit_approval", 0) or 0))
    return wkind in ("plan", "audit") or req_audit


def _is_audit_cluster_info(cluster_id: str, name: str = "") -> bool:
    blob = f"{cluster_id or ''} {name or ''}".lower()
    return ("audit" in blob) or ("감사" in blob)


def _session_has_audit_cluster(conn: sqlite3.Connection, session_id: str) -> bool:
    rows = conn.execute(
        "SELECT cluster_id, name FROM clusters WHERE session_id = ? AND status != 'annihilated'",
        (session_id,),
    ).fetchall()
    return any(_is_audit_cluster_info(str(r["cluster_id"] or ""), str(r["name"] or "")) for r in rows)


def _agent_effective_role_cluster(
    conn: sqlite3.Connection, session_id: str, agent_id: str
) -> tuple[str, str, bool]:
    arow = conn.execute(
        "SELECT role, cluster_id FROM agents WHERE session_id = ? AND agent_id = ?",
        (session_id, agent_id),
    ).fetchone()
    role = str(arow["role"] or "").strip().lower() if arow else ""
    cid = str(arow["cluster_id"] or "").strip() if arow else ""
    is_pc = False
    try:
        ra = conn.execute(
            "SELECT role, department_cluster_id, is_player_coach FROM role_assignments WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        ).fetchone()
        if ra:
            if ra["role"]:
                role = str(ra["role"]).strip().lower()
            if ra["department_cluster_id"]:
                cid = str(ra["department_cluster_id"]).strip()
            is_pc = bool(int(ra["is_player_coach"] or 0))
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
    return role, cid, is_pc


def _check_audit_approval_authority(
    conn: sqlite3.Connection, session_id: str, reviewer_agent_id: str, wrow: Any
) -> None:
    role, rev_cid, is_pc = _agent_effective_role_cluster(conn, session_id, reviewer_agent_id)
    wid = str(_row_get(wrow, "work_id", ""))
    if is_pc or role not in AUDIT_AUTHORITY_ROLES:
        raise PermissionError(
            f"PERMISSION_DENIED: role '{role or 'unknown'}'{' (player-coach)' if is_pc else ''} "
            f"lacks audit authority to approve plan/audit item '{wid}'."
        )
    work_cid = str(_row_get(wrow, "cluster_id", "") or "").strip()
    if work_cid and rev_cid and rev_cid == work_cid:
        raise PermissionError(
            f"PERMISSION_DENIED: same-cluster reviewer '{reviewer_agent_id}' ({rev_cid}) "
            f"cannot approve plan/audit item '{wid}'."
        )
    if _session_has_audit_cluster(conn, session_id):
        crow = (
            conn.execute(
                "SELECT cluster_id, name FROM clusters WHERE session_id = ? AND cluster_id = ?",
                (session_id, rev_cid),
            ).fetchone()
            if rev_cid
            else None
        )
        cname = str(crow["name"] or "") if crow else ""
        if not rev_cid or not _is_audit_cluster_info(rev_cid, cname):
            raise PermissionError(
                f"PERMISSION_DENIED: reviewer '{reviewer_agent_id}' (cluster='{rev_cid or 'none'}') "
                f"is not in an Audit cluster and cannot approve plan/audit item '{wid}'."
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


def _plan_revision_blocker(cur_rev: str, dep_row: Any) -> str:
    """Return blocker token when downstream item's pinned plan_revision does not match approved upstream plan/audit revision."""
    req_rev = str(cur_rev or "").strip()
    if not req_rev or not _is_plan_or_audit_row(dep_row):
        return ""
    dep_rev = str(_row_get(dep_row, "plan_revision", "") or "").strip()
    dep_id = str(_row_get(dep_row, "depends_on_work_id", None) or _row_get(dep_row, "work_id", ""))
    if dep_rev != req_rev:
        return f"{dep_id}@plan_revision:{req_rev}!={dep_rev or 'unapproved'}"
    return ""


def _transitive_downstream_ids(conn: sqlite3.Connection, session_id: str, root_work_id: str) -> list[str]:
    """Return all transitive downstream dependent work_ids via BFS (cycle-safe)."""
    rows = conn.execute(
        "SELECT work_id, depends_on_work_id FROM work_dependencies WHERE session_id = ? "
        "ORDER BY depends_on_work_id ASC, work_id ASC",
        (session_id,),
    ).fetchall()
    children: dict[str, list[str]] = {}
    for r in rows:
        children.setdefault(str(r["depends_on_work_id"]), []).append(str(r["work_id"]))
    seen: set[str] = {root_work_id}
    queue: list[str] = list(children.get(root_work_id, ()))
    out: list[str] = []
    idx = 0
    while idx < len(queue):
        cur = queue[idx]
        idx += 1
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        queue.extend(children.get(cur, ()))
    return out


def _unfinished_blockers(conn: sqlite3.Connection, session_id: str, work_id: str) -> list[str]:
    cur_row = conn.execute(
        "SELECT plan_revision FROM work_items WHERE session_id = ? AND work_id = ?",
        (session_id, work_id),
    ).fetchone()
    cur_rev = str(_row_get(cur_row, "plan_revision", "") or "").strip()
    dep_rows = conn.execute(
        "SELECT work_id, depends_on_work_id FROM work_dependencies WHERE session_id = ? "
        "ORDER BY work_id ASC, depends_on_work_id ASC",
        (session_id,),
    ).fetchall()
    dep_map: dict[str, list[str]] = {}
    for r in dep_rows:
        dep_map.setdefault(str(r["work_id"]), []).append(str(r["depends_on_work_id"]))
    direct_deps = dep_map.get(work_id, [])
    if not direct_deps:
        return []
    item_rows = conn.execute(
        "SELECT work_id, status, work_kind, requires_audit_approval, plan_revision "
        "FROM work_items WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    item_map = {str(r["work_id"]): r for r in item_rows}
    blockers: list[str] = []
    seen_blockers: set[str] = set()

    def _add_blk(tok: str) -> None:
        if tok and tok not in seen_blockers:
            seen_blockers.add(tok)
            blockers.append(tok)

    for dep_id in direct_deps:
        r = item_map.get(dep_id)
        if not r or str(r["status"]) != "done":
            _add_blk(dep_id)
            continue
        rev_blk = _plan_revision_blocker(cur_rev, r)
        if rev_blk:
            _add_blk(rev_blk)

    # Also enforce transitive upstream plan/audit approval & plan_revision match (cycle-safe BFS).
    seen_anc: set[str] = {work_id}
    queue: list[str] = list(direct_deps)
    direct_set = set(direct_deps)
    idx = 0
    while idx < len(queue):
        anc_id = queue[idx]
        idx += 1
        if anc_id in seen_anc:
            continue
        seen_anc.add(anc_id)
        anc = item_map.get(anc_id)
        if anc and anc_id not in direct_set and _is_plan_or_audit_row(anc):
            if str(anc["status"]) != "done":
                _add_blk(anc_id)
            else:
                rev_blk = _plan_revision_blocker(cur_rev, anc)
                if rev_blk:
                    _add_blk(rev_blk)
        queue.extend(dep_map.get(anc_id, ()))
    return blockers


def _regate_downstream_items(conn: sqlite3.Connection, session_id: str, plan_work_id: str) -> list[str]:
    """Re-gate all transitive ready downstream items back to queued when an upstream plan/audit is rejected or superseded."""
    now = utc_now()
    descendants = _transitive_downstream_ids(conn, session_id, plan_work_id)
    regated: list[str] = []
    for wid in descendants:
        cur = conn.execute(
            "UPDATE work_items SET status = 'queued', updated_at = ? "
            "WHERE work_id = ? AND session_id = ? AND status = 'ready'",
            (now, wid, session_id),
        )
        if cur.rowcount > 0:
            regated.append(wid)
    return regated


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
    descendants = _transitive_downstream_ids(conn, session_id, completed_work_id)
    promoted: list[str] = []
    for wid in descendants:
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
    work_kind: str = "task",
    requires_audit_approval: bool | None = None,
    plan_revision: str = "",
) -> dict[str, Any]:
    if not (title or "").strip():
        raise ValueError("Work item title is required.")
    wkind = (work_kind or "task").strip().lower()
    if wkind not in VALID_WORK_KINDS:
        raise ValueError(f"work_kind must be one of {VALID_WORK_KINDS}")
    req_audit = (wkind in ("plan", "audit")) if requires_audit_approval is None else bool(requires_audit_approval)
    prev = (plan_revision or "").strip()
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
                 work_kind, requires_audit_approval, plan_revision, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, 0, ?, ?, ?, ?, ?)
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
                wkind,
                1 if req_audit else 0,
                prev,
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
        is_plan_or_audit = _is_plan_or_audit_row(wrow)
        current_art_id = str(wrow["current_artifact_id"] or "") if "current_artifact_id" in wrow.keys() else ""
        latest_row = conn.execute(
            "SELECT artifact_id, author_agent_id, revision FROM artifacts WHERE session_id = ? AND work_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id, work_id),
        ).fetchone()
        effective_current_id = current_art_id or (str(latest_row["artifact_id"]) if latest_row else "")

        resolved_artifact_id = (artifact_id or "").strip() or None
        if is_plan_or_audit and not resolved_artifact_id:
            raise ValueError(
                f"ARTIFACT_ID_REQUIRED: explicit artifact_id is required when reviewing plan/audit item '{work_id}'."
            )
        artifact_author = ""
        artifact_revision = ""
        if resolved_artifact_id:
            arow = conn.execute(
                "SELECT artifact_id, author_agent_id, revision FROM artifacts WHERE artifact_id = ? AND session_id = ? AND work_id = ?",
                (resolved_artifact_id, session_id, work_id),
            ).fetchone()
            if not arow:
                raise ValueError(f"Artifact not found for work item {work_id}: {resolved_artifact_id}")
            if effective_current_id and str(resolved_artifact_id) != effective_current_id:
                raise ValueError(
                    f"STALE_ARTIFACT: cannot review '{resolved_artifact_id}' because current artifact for '{work_id}' is '{effective_current_id}'."
                )
            artifact_author = str(arow["author_agent_id"] or "")
            artifact_revision = str(arow["revision"] or "")
        else:
            current_art = None
            if effective_current_id:
                current_art = conn.execute(
                    "SELECT artifact_id, author_agent_id, revision FROM artifacts WHERE artifact_id = ? AND session_id = ? AND work_id = ?",
                    (effective_current_id, session_id, work_id),
                ).fetchone()
            if not current_art:
                current_art = latest_row
            if current_art:
                resolved_artifact_id = str(current_art["artifact_id"])
                artifact_author = str(current_art["author_agent_id"] or "")
                artifact_revision = str(current_art["revision"] or "")
            elif ver == "approved":
                raise ValueError(f"Cannot approve work item {work_id} without a submitted artifact.")

        if ver == "approved":
            owner_id = str(wrow["owner_agent_id"] or "")
            if reviewer_agent_id in (owner_id, artifact_author):
                raise PermissionError(
                    f"PERMISSION_DENIED: self-approval forbidden for work item '{work_id}' ({reviewer_agent_id})."
                )
            if is_plan_or_audit:
                _check_audit_approval_authority(conn, session_id, reviewer_agent_id, wrow)
            else:
                r_role, _, _ = _agent_effective_role_cluster(conn, session_id, reviewer_agent_id)
                if r_role in CODING_ROLES:
                    raise PermissionError(
                        f"PERMISSION_DENIED: coding role '{r_role}' ('{reviewer_agent_id}') cannot approve work item '{work_id}'."
                    )

        conn.execute(
            """
            INSERT INTO reviews (review_id, session_id, work_id, artifact_id, reviewer_agent_id, verdict, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rid, session_id, work_id, resolved_artifact_id, reviewer_agent_id, ver, notes, now),
        )
        promoted: list[str] = []
        regated: list[str] = []
        cleared_artifact_id = ""
        # Always release active leases consistently when review finishes (approved OR returned).
        conn.execute(
            "UPDATE task_leases SET status = 'released', released_at = ? WHERE session_id = ? AND work_id = ? AND status = 'active'",
            (now, session_id, work_id),
        )
        if ver == "approved":
            if is_plan_or_audit:
                approved_rev = artifact_revision or str(_row_get(wrow, "plan_revision", "") or "r1")
                conn.execute(
                    "UPDATE work_items SET status = 'done', plan_revision = ?, updated_at = ? WHERE work_id = ? AND session_id = ?",
                    (approved_rev, now, work_id, session_id),
                )
            else:
                conn.execute(
                    "UPDATE work_items SET status = 'done', updated_at = ? WHERE work_id = ? AND session_id = ?",
                    (now, work_id, session_id),
                )
            promoted = _promote_ready_downstream(conn, session_id, work_id)
        elif ver == "rejected":
            cleared_artifact_id = effective_current_id
            if is_plan_or_audit:
                conn.execute(
                    "UPDATE work_items SET status = 'blocked', current_artifact_id = '', plan_revision = '', updated_at = ? "
                    "WHERE work_id = ? AND session_id = ? AND status != 'done'",
                    (now, work_id, session_id),
                )
                regated = _regate_downstream_items(conn, session_id, work_id)
            else:
                conn.execute(
                    "UPDATE work_items SET status = 'blocked', current_artifact_id = '', updated_at = ? "
                    "WHERE work_id = ? AND session_id = ? AND status != 'done'",
                    (now, work_id, session_id),
                )
        else:
            conn.execute(
                "UPDATE work_items SET status = 'ready', updated_at = ? WHERE work_id = ? AND session_id = ? AND status != 'done'",
                (now, work_id, session_id),
            )
        append_event(
            conn,
            session_id,
            "review_submitted",
            {
                "review_id": rid,
                "work_id": work_id,
                "artifact_id": resolved_artifact_id or "",
                "reviewer_agent_id": reviewer_agent_id,
                "verdict": ver,
                "promoted_work_ids": promoted,
                "regated_work_ids": regated,
                "cleared_artifact_id": cleared_artifact_id,
            },
        )
        out = dict(conn.execute("SELECT * FROM reviews WHERE review_id = ?", (rid,)).fetchone())
        out["promoted_work_ids"] = promoted
        if regated:
            out["regated_work_ids"] = regated
        if cleared_artifact_id:
            out["cleared_artifact_id"] = cleared_artifact_id
        if ver == "approved" and is_plan_or_audit:
            out["plan_revision"] = artifact_revision or str(_row_get(wrow, "plan_revision", "") or "r1")
        return out


def submit_plan(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    title: str,
    *,
    author_agent_id: str,
    revision: str = "r1",
    ref_path: str = "",
    summary: str = "",
    supersede: bool = False,
) -> dict[str, Any]:
    """Submit a Management plan artifact (supports explicit supersede=True to re-gate downstream execution)."""
    if not (title or "").strip():
        raise ValueError("Plan title is required.")
    if not (author_agent_id or "").strip():
        raise ValueError("author_agent_id is required to submit a plan.")
    rev_clean = (revision or "r1").strip() or "r1"
    wrow = conn.execute(
        "SELECT * FROM work_items WHERE work_id = ? AND session_id = ?",
        (work_id, session_id),
    ).fetchone()
    if not wrow:
        raise ValueError(f"Work item not found: {work_id}")
    wkind = str(_row_get(wrow, "work_kind", "task") or "task").strip().lower()
    if wkind != "plan":
        raise ValueError(f"Work item '{work_id}' is work_kind='{wkind}', expected 'plan'.")
    arow = conn.execute(
        "SELECT status FROM agents WHERE agent_id = ? AND session_id = ?",
        (author_agent_id, session_id),
    ).fetchone()
    if not arow:
        raise ValueError(f"Author agent not found in session: {author_agent_id}")
    if str(arow["status"]) in ("eliminated", "retired", "killed"):
        raise PermissionError(f"PERMISSION_DENIED: inactive author '{author_agent_id}' ({arow['status']}) cannot submit plan.")
    a_role, _, _ = _agent_effective_role_cluster(conn, session_id, author_agent_id)
    if a_role in AUDIT_AUTHORITY_ROLES:
        raise PermissionError(
            f"PERMISSION_DENIED: audit role '{a_role}' ('{author_agent_id}') cannot author plans."
        )
    status = str(wrow["status"])
    if status == "done":
        if not supersede:
            raise ValueError(f"PLAN_ALREADY_APPROVED: plan '{work_id}' is done; pass supersede=True to submit revision '{rev_clean}'.")
        owner_id = str(wrow["owner_agent_id"] or "").strip()
        if owner_id and owner_id != author_agent_id:
            raise PermissionError(
                f"PERMISSION_DENIED: plan '{work_id}' is owned by '{owner_id}' and cannot be superseded by '{author_agent_id}'."
            )
        now = utc_now()
        aid = new_id("art")
        with write_transaction(conn):
            conn.execute(
                "UPDATE task_leases SET status = 'released', released_at = ? WHERE session_id = ? AND work_id = ? AND status = 'active'",
                (now, session_id, work_id),
            )
            conn.execute(
                """
                INSERT INTO artifacts
                    (artifact_id, session_id, work_id, cluster_id, author_agent_id, title,
                     artifact_kind, ref_path, revision, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'plan', ?, ?, ?, ?)
                """,
                (aid, session_id, work_id, wrow["cluster_id"], author_agent_id, title.strip(), ref_path, rev_clean, summary, now),
            )
            conn.execute(
                "UPDATE work_items SET status = 'in_review', current_artifact_id = ?, plan_revision = '', updated_at = ? "
                "WHERE work_id = ? AND session_id = ?",
                (aid, now, work_id, session_id),
            )
            regated = _regate_downstream_items(conn, session_id, work_id)
            append_event(
                conn,
                session_id,
                "plan_superseded",
                {"artifact_id": aid, "work_id": work_id, "author_agent_id": author_agent_id, "revision": rev_clean, "regated_work_ids": regated},
            )
            out = dict(conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (aid,)).fetchone())
            out["regated_work_ids"] = regated
            out["superseded"] = True
            return out
    return submit_artifact(
        conn,
        session_id,
        work_id,
        title,
        author_agent_id=author_agent_id,
        artifact_kind="plan",
        ref_path=ref_path,
        revision=rev_clean,
        summary=summary,
    )


def review_plan(
    conn: sqlite3.Connection,
    session_id: str,
    work_id: str,
    reviewer_agent_id: str,
    verdict: str,
    *,
    artifact_id: str,
    notes: str = "",
) -> dict[str, Any]:
    """Audit review wrapper enforcing plan kind and explicit artifact_id."""
    wrow = conn.execute(
        "SELECT work_kind, requires_audit_approval FROM work_items WHERE work_id = ? AND session_id = ?",
        (work_id, session_id),
    ).fetchone()
    if not wrow:
        raise ValueError(f"Work item not found: {work_id}")
    if not _is_plan_or_audit_row(wrow):
        raise ValueError(f"Work item '{work_id}' is not a plan/audit item.")
    if not (artifact_id or "").strip():
        raise ValueError(f"ARTIFACT_ID_REQUIRED: explicit artifact_id is required to review plan '{work_id}'.")
    return submit_review(
        conn,
        session_id,
        work_id,
        reviewer_agent_id,
        verdict,
        artifact_id=artifact_id,
        notes=notes,
    )


def get_plan_approval_status(
    conn: sqlite3.Connection, session_id: str, work_id: str = ""
) -> dict[str, Any]:
    """Read-only plan approval state summary for pure-orchestration gating."""
    if work_id:
        rows = conn.execute(
            "SELECT * FROM work_items WHERE session_id = ? AND work_id = ?",
            (session_id, work_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM work_items WHERE session_id = ? AND (work_kind IN ('plan', 'audit') OR requires_audit_approval = 1) "
            "ORDER BY priority ASC, created_at ASC, work_id ASC",
            (session_id,),
        ).fetchall()
    plans: list[dict[str, Any]] = []
    unapproved: list[str] = []
    for r in rows:
        wid = str(r["work_id"])
        approved = str(r["status"]) == "done" and bool(str(_row_get(r, "plan_revision", "") or "").strip())
        if not approved:
            unapproved.append(wid)
        plans.append(
            {
                "work_id": wid,
                "title": r["title"],
                "work_kind": str(_row_get(r, "work_kind", "task") or "task"),
                "status": str(r["status"]),
                "current_artifact_id": str(_row_get(r, "current_artifact_id", "") or ""),
                "approved_plan_revision": str(_row_get(r, "plan_revision", "") or ""),
                "plan_approved": approved,
            }
        )
    return {
        "session_id": session_id,
        "plan_approved": bool(plans) and not unapproved,
        "unapproved_plans": unapproved,
        "plans": plans,
    }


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
    def _effective_blockers(w_obj: dict[str, Any]) -> list[str]:
        wid_obj = str(w_obj["work_id"])
        cur_rev = str(w_obj.get("plan_revision") or "").strip()
        direct_deps = dep_map.get(wid_obj, [])
        if not direct_deps:
            return []
        out_blk: list[str] = []
        seen_blk: set[str] = set()

        def _add_blk(tok: str) -> None:
            if tok and tok not in seen_blk:
                seen_blk.add(tok)
                out_blk.append(tok)

        for dep_id in direct_deps:
            dep_w = item_by_id.get(dep_id)
            if not dep_w or item_status.get(dep_id) != "done":
                _add_blk(dep_id)
                continue
            rev_blk = _plan_revision_blocker(cur_rev, dep_w)
            if rev_blk:
                _add_blk(rev_blk)

        seen_anc: set[str] = {wid_obj}
        queue: list[str] = list(direct_deps)
        direct_set = set(direct_deps)
        idx = 0
        while idx < len(queue):
            anc_id = queue[idx]
            idx += 1
            if anc_id in seen_anc:
                continue
            seen_anc.add(anc_id)
            anc = item_by_id.get(anc_id)
            if anc and anc_id not in direct_set and _is_plan_or_audit_row(anc):
                if item_status.get(anc_id) != "done":
                    _add_blk(anc_id)
                else:
                    rev_blk = _plan_revision_blocker(cur_rev, anc)
                    if rev_blk:
                        _add_blk(rev_blk)
            queue.extend(dep_map.get(anc_id, ()))
        return out_blk

    effective_status: dict[str, str] = {}
    for w in items:
        wid = str(w["work_id"])
        st = str(w["status"])
        blockers = _effective_blockers(w)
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
        blockers = _effective_blockers(w)
        wkind = str(w.get("work_kind") or "task").strip().lower()
        if st in ("queued", "blocked") or (st == "ready" and blockers):
            blocked_items.append({"work_id": wid, "title": w["title"], "status": st, "work_kind": wkind, "blockers": blockers})
        elif st == "ready":
            ready_items.append({"work_id": wid, "title": w["title"], "cluster_id": w["cluster_id"], "team_id": w["team_id"], "priority": w["priority"], "work_kind": wkind})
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
            # Pure-orchestration routing: never recommend coding workers for plan/audit governance items.
            if wkind in ("plan", "audit"):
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

    plan_items = [w for w in items if _is_plan_or_audit_row(w)]
    unapproved_plan_ids = [
        str(w["work_id"])
        for w in plan_items
        if not (str(w["status"]) == "done" and bool(str(w.get("plan_revision") or "").strip()))
    ]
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
        "plan_governance": {
            "orchestration_mode": "pure_orchestration",
            "plan_count": len(plan_items),
            "plan_approved": (bool(plan_items) and not unapproved_plan_ids) if plan_items else True,
            "unapproved_plans": unapproved_plan_ids,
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

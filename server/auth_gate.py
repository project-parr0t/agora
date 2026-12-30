"""Hive Reset authorization gate (One time / At this session) with atomic nonces."""
from __future__ import annotations

import datetime as _dt
from pathlib import Path
import sqlite3
import sys
from typing import Any

from .hive_db import (
    append_event,
    connect_db,
    create_hive_backup,
    get_hive_meta,
    new_id,
    set_hive_meta,
    utc_now,
)

sys.dont_write_bytecode = True

VALID_GRANT_SCOPES = ("one_time", "session", "deny")
RESET_CLEAR_TABLES = (
    "reviews",
    "artifacts",
    "task_leases",
    "work_dependencies",
    "decisions",
    "work_items",
    "budget_allocations",
    "role_assignments",
    "elimination_votes",
    "findings",
    "quality_gates",
    "claims",
    "attacks",
    "mentions",
    "posts",
    "provider_runs",
    "permission_audit_log",
    "agents",
    "teams",
    "cluster_relations",
    "clusters",
    "sessions",
    "events",
)


def _expires_at(ttl_sec: int) -> str:
    return (
        (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=max(30, ttl_sec)))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _is_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return False
    try:
        dt = _dt.datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        return _dt.datetime.now(_dt.timezone.utc) >= dt
    except ValueError:
        return True


def request_hive_reset(
    conn: sqlite3.Connection,
    conversation_id: str,
    mode: str = "snapshot_reset",
    reason: str = "",
    requested_by: str = "coordinator",
) -> dict[str, Any]:
    conv = (conversation_id or "default").strip()
    existing = conn.execute(
        """
        SELECT * FROM hive_reset_requests
        WHERE conversation_id = ? AND status = 'pending'
        ORDER BY created_at DESC LIMIT 1
        """,
        (conv,),
    ).fetchone()
    if existing:
        return dict(existing)

    req_id = new_id("rst")
    now = utc_now()
    reset_mode = mode if mode in ("snapshot_reset", "hard_purge") else "snapshot_reset"
    conn.execute(
        """
        INSERT INTO hive_reset_requests
            (request_id, conversation_id, mode, reason, requested_by, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """,
        (req_id, conv, reset_mode, reason, requested_by, now),
    )
    append_event(
        conn,
        "",
        "reset_requested",
        {
            "request_id": req_id,
            "conversation_id": conv,
            "mode": reset_mode,
            "reason": reason,
            "requested_by": requested_by,
        },
    )
    row = conn.execute("SELECT * FROM hive_reset_requests WHERE request_id = ?", (req_id,)).fetchone()
    return dict(row)


def resolve_reset_request(
    conn: sqlite3.Connection,
    request_id: str,
    scope: str,
    granted_via: str = "app_ui",
    ttl_sec: int = 600,
) -> dict[str, Any]:
    if scope not in VALID_GRANT_SCOPES:
        raise ValueError(f"scope must be one of {VALID_GRANT_SCOPES}")

    now = utc_now()
    if scope == "deny":
        conn.execute("BEGIN IMMEDIATE")
        try:
            locked_req = conn.execute(
                "SELECT * FROM hive_reset_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if not locked_req:
                raise ValueError(f"Reset request not found: {request_id}")
            if str(locked_req["status"]) != "pending":
                raise ValueError(
                    f"Reset request {request_id} is already {locked_req['status']} and cannot be resolved again."
                )
            bound_conv = str(locked_req["conversation_id"] or "").strip()
            if not bound_conv:
                raise ValueError(f"Reset request {request_id} has empty conversation_id.")
            cur = conn.execute(
                """
                UPDATE hive_reset_requests
                SET status = 'denied', resolved_scope = 'deny', resolved_via = ?, resolved_at = ?
                WHERE request_id = ? AND status = 'pending'
                """,
                (granted_via, now, request_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"Reset request {request_id} could not be transitioned from pending.")
            append_event(
                conn,
                "",
                "reset_grant_updated",
                {"request_id": request_id, "conversation_id": bound_conv, "scope": "deny", "via": granted_via},
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return {"request_id": request_id, "conversation_id": bound_conv, "scope": "deny", "grant_id": ""}

    grant_id = new_id("grt")
    expires = _expires_at(ttl_sec) if scope == "one_time" else None
    conn.execute("BEGIN IMMEDIATE")
    try:
        locked_req = conn.execute(
            "SELECT * FROM hive_reset_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if not locked_req:
            raise ValueError(f"Reset request not found: {request_id}")
        if str(locked_req["status"]) != "pending":
            raise ValueError(
                f"Reset request {request_id} is already {locked_req['status']} and cannot be resolved again."
            )
        bound_conv = str(locked_req["conversation_id"] or "").strip()
        if not bound_conv:
            raise ValueError(f"Reset request {request_id} has empty conversation_id.")
        cur = conn.execute(
            """
            UPDATE hive_reset_requests
            SET status = 'approved', resolved_scope = ?, resolved_via = ?, resolved_at = ?
            WHERE request_id = ? AND status = 'pending'
            """,
            (scope, granted_via, now, request_id),
        )
        if cur.rowcount != 1:
            raise ValueError(f"Reset request {request_id} could not be transitioned from pending.")
        conn.execute(
            """
            INSERT INTO hive_reset_grants
                (grant_id, conversation_id, request_id, scope, granted_via, granted_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (grant_id, bound_conv, request_id, scope, granted_via, now, expires),
        )
        append_event(
            conn,
            "",
            "reset_grant_updated",
            {
                "request_id": request_id,
                "grant_id": grant_id,
                "conversation_id": bound_conv,
                "scope": scope,
                "via": granted_via,
                "expires_at": expires,
            },
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return {
        "request_id": request_id,
        "conversation_id": bound_conv,
        "scope": scope,
        "grant_id": grant_id,
        "expires_at": expires,
    }


def grant_direct_scope(
    conn: sqlite3.Connection,
    conversation_id: str,
    scope: str,
    granted_via: str = "app_ui",
    ttl_sec: int = 600,
) -> dict[str, Any]:
    """Allow UI or verified headless hook to pre-arm one_time or session reset grant."""
    if scope not in ("one_time", "session"):
        raise ValueError("scope must be 'one_time' or 'session'")
    conv = (conversation_id or "default").strip()
    grant_id = new_id("grt")
    now = utc_now()
    expires = _expires_at(ttl_sec) if scope == "one_time" else None
    conn.execute(
        """
        INSERT INTO hive_reset_grants
            (grant_id, conversation_id, request_id, scope, granted_via, granted_at, expires_at)
        VALUES (?, ?, '', ?, ?, ?, ?)
        """,
        (grant_id, conv, scope, granted_via, now, expires),
    )
    append_event(
        conn,
        "",
        "reset_grant_updated",
        {"grant_id": grant_id, "conversation_id": conv, "scope": scope, "via": granted_via, "expires_at": expires},
    )
    return {"grant_id": grant_id, "conversation_id": conv, "scope": scope, "expires_at": expires}


def revoke_session_grants(conn: sqlite3.Connection, conversation_id: str, actor: str = "user") -> dict[str, Any]:
    conv = (conversation_id or "default").strip()
    now = utc_now()
    cur = conn.execute(
        """
        UPDATE hive_reset_grants
        SET revoked_at = ?
        WHERE conversation_id = ? AND revoked_at IS NULL AND consumed_at IS NULL
        """,
        (now, conv),
    )
    append_event(
        conn,
        "",
        "reset_grant_updated",
        {"conversation_id": conv, "scope": "revoked", "actor": actor, "revoked_count": cur.rowcount},
    )
    return {"conversation_id": conv, "revoked_count": cur.rowcount}


def get_active_grant_status(conn: sqlite3.Connection, conversation_id: str = "") -> dict[str, Any]:
    conv = (conversation_id or "default").strip()
    # Check active session grant first.
    s_row = conn.execute(
        """
        SELECT * FROM hive_reset_grants
        WHERE conversation_id = ? AND scope = 'session' AND revoked_at IS NULL
        ORDER BY granted_at DESC LIMIT 1
        """,
        (conv,),
    ).fetchone()
    active_grant: dict[str, Any] | None = None
    if s_row:
        active_grant = dict(s_row)
    else:
        o_rows = conn.execute(
            """
            SELECT * FROM hive_reset_grants
            WHERE conversation_id = ? AND scope = 'one_time' AND revoked_at IS NULL AND consumed_at IS NULL
            ORDER BY granted_at DESC
            """,
            (conv,),
        ).fetchall()
        for r in o_rows:
            if not _is_expired(r["expires_at"]):
                active_grant = dict(r)
                break

    pending_rows = conn.execute(
        "SELECT * FROM hive_reset_requests WHERE status = 'pending' ORDER BY created_at DESC"
    ).fetchall()
    return {
        "conversation_id": conv,
        "mode": active_grant["scope"] if active_grant else "none",
        "grant_id": active_grant["grant_id"] if active_grant else "",
        "expires_at": active_grant["expires_at"] if active_grant else None,
        "granted_via": active_grant["granted_via"] if active_grant else "",
        "pending_requests": [dict(r) for r in pending_rows],
    }


def execute_hive_reset(
    db_path: str | Path,
    backup_dir: str | Path,
    conversation_id: str,
    request_id: str = "",
    mode: str = "snapshot_reset",
    reason: str = "",
    requested_by: str = "coordinator",
    confirm_request_only: bool = False,
) -> dict[str, Any]:
    conv = (conversation_id or "default").strip()
    reset_mode = mode if mode in ("snapshot_reset", "hard_purge") else "snapshot_reset"
    conn = connect_db(db_path)
    try:
        if confirm_request_only:
            req = request_hive_reset(conn, conv, reset_mode, reason, requested_by)
            return {
                "status": "APPROVAL_REQUIRED",
                "request_id": req["request_id"],
                "conversation_id": conv,
                "mode": req["mode"],
                "message": "Hive reset ticket created. Waiting for user One time / At this session approval.",
            }

        conn.execute("BEGIN IMMEDIATE")
        try:
            def _validate_request(eff_req_id: str) -> tuple[bool, str]:
                req_row = conn.execute(
                    "SELECT request_id, conversation_id, mode, status FROM hive_reset_requests WHERE request_id = ?",
                    (eff_req_id,),
                ).fetchone()
                if not req_row:
                    return (False, f"Hive reset blocked: reset request '{eff_req_id}' was not found.")
                if str(req_row["conversation_id"] or "").strip() != conv:
                    return (False, f"Hive reset blocked: reset request '{eff_req_id}' does not belong to conversation '{conv}'.")
                if str(req_row["status"] or "") != "approved":
                    return (False, f"Hive reset blocked: reset request '{eff_req_id}' is '{req_row['status']}', not approved.")
                req_mode = str(req_row["mode"] or "snapshot_reset")
                if reset_mode == "hard_purge" and req_mode != "hard_purge":
                    return (
                        False,
                        f"Hive reset blocked: approved request '{eff_req_id}' authorizes '{req_mode}', not 'hard_purge'.",
                    )
                return (True, "")

            # Validate an explicitly supplied request_id BEFORE using any session or one_time grant.
            explicit_req_id = (request_id or "").strip()
            rejection_reason = ""
            validated_req_id = ""
            if explicit_req_id:
                ok_req, err_req = _validate_request(explicit_req_id)
                if not ok_req:
                    conn.execute("ROLLBACK")
                    return {
                        "status": "APPROVAL_REQUIRED",
                        "request_id": "",
                        "conversation_id": conv,
                        "mode": reset_mode,
                        "message": err_req,
                    }
                validated_req_id = explicit_req_id

            # Verify valid session grant OR atomically consume one_time grant.
            session_grant = conn.execute(
                """
                SELECT * FROM hive_reset_grants
                WHERE conversation_id = ? AND scope = 'session' AND revoked_at IS NULL
                ORDER BY granted_at DESC LIMIT 1
                """,
                (conv,),
            ).fetchone()

            grant_used: dict[str, Any] | None = None
            if session_grant:
                grant_used = dict(session_grant)
            else:
                params: list[Any] = [conv]
                req_clause = ""
                if explicit_req_id:
                    req_clause = "AND (request_id = ? OR request_id = '')"
                    params.append(explicit_req_id)
                candidates = conn.execute(
                    f"""
                    SELECT * FROM hive_reset_grants
                    WHERE conversation_id = ? AND scope = 'one_time'
                      AND revoked_at IS NULL AND consumed_at IS NULL {req_clause}
                    ORDER BY granted_at DESC
                    """,
                    params,
                ).fetchall()
                now = utc_now()
                for cand in candidates:
                    if _is_expired(cand["expires_at"]):
                        continue
                    bound_req_id = str(cand["request_id"] or "").strip()
                    eff_req_id = explicit_req_id or bound_req_id
                    if eff_req_id:
                        ok_req, err_req = _validate_request(eff_req_id)
                        if not ok_req:
                            if not rejection_reason:
                                rejection_reason = err_req
                            continue
                    cur = conn.execute(
                        """
                        UPDATE hive_reset_grants
                        SET consumed_at = ?
                        WHERE grant_id = ? AND consumed_at IS NULL AND revoked_at IS NULL
                        """,
                        (now, cand["grant_id"]),
                    )
                    if cur.rowcount == 1:
                        grant_used = dict(cand)
                        validated_req_id = eff_req_id
                        break

            if not grant_used:
                if rejection_reason:
                    conn.execute("ROLLBACK")
                    return {
                        "status": "APPROVAL_REQUIRED",
                        "request_id": "",
                        "conversation_id": conv,
                        "mode": reset_mode,
                        "message": rejection_reason,
                    }
                conn.execute("COMMIT")
                req = request_hive_reset(conn, conv, reset_mode, reason, requested_by)
                return {
                    "status": "APPROVAL_REQUIRED",
                    "request_id": req["request_id"],
                    "conversation_id": conv,
                    "mode": req["mode"],
                    "message": (
                        "Hive reset blocked: no active user grant. Ask user to approve One time "
                        "or At this session in the Agora UI (or explicit chat authorization)."
                    ),
                }

            current_epoch = int(get_hive_meta(conn, "reset_epoch", "1") or "1")
            handle_rows = conn.execute(
                "SELECT agent_id, runtime_handle, provider_id FROM agents WHERE runtime_handle != ''"
            ).fetchall()
            agy_handles = [r["runtime_handle"] for r in handle_rows if r["provider_id"] == "agy-native"]
            external_cancelled = [r["agent_id"] for r in handle_rows if r["provider_id"] != "agy-native"]

            snapshot_path = ""
            if reset_mode != "hard_purge":
                snapshot_path = create_hive_backup(db_path, backup_dir, current_epoch)

            for table in RESET_CLEAR_TABLES:
                conn.execute(f"DELETE FROM {table}")

            if validated_req_id:
                cur_req = conn.execute(
                    "UPDATE hive_reset_requests SET status = 'executed' WHERE request_id = ? AND conversation_id = ? AND status = 'approved'",
                    (validated_req_id, conv),
                )
                if cur_req.rowcount != 1:
                    raise ValueError(f"Approved reset request {validated_req_id} could not be marked executed.")

            new_epoch = current_epoch + 1
            set_hive_meta(conn, "reset_epoch", str(new_epoch))
            set_hive_meta(conn, "last_reset_at", utc_now())
            set_hive_meta(conn, "last_reset_snapshot", snapshot_path)

            append_event(
                conn,
                "",
                "hive_reset_completed",
                {
                    "reset_epoch": new_epoch,
                    "mode": reset_mode,
                    "grant_scope": grant_used["scope"],
                    "grant_id": grant_used["grant_id"],
                    "snapshot_path": snapshot_path,
                    "reason": reason,
                },
            )
            conn.execute("COMMIT")
            return {
                "status": "RESET_COMPLETE",
                "reset_epoch": new_epoch,
                "mode": reset_mode,
                "grant_scope": grant_used["scope"],
                "grant_id": grant_used["grant_id"],
                "snapshot_path": snapshot_path,
                "agy_handles_to_kill": agy_handles,
                "external_agent_ids_cancelled": external_cancelled,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

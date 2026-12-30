#!/usr/bin/env python3
"""Sidecar JSON bridge CLI, persistent JSON-line server, and importable helper for Agora.

Usage:
  python -B server/sidecar_api.py serve [--data-dir D]
      (persistent newline-delimited JSON loop; avoids cold Python spawn per poll)
  python -B server/sidecar_api.py snapshot [--session-id X] [--conversation-id C]
      [--since-event-seq N] [--view-as A] [--refresh-providers] [--data-dir D]
  python -B server/sidecar_api.py action [--data-dir D]
      (reads JSON {"tool": "...", "args": {...}, "conversation_id": "..."} from stdin)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from server.hive_db import compute_plugin_build_id, connect_db, get_default_data_dir, utc_now  # noqa: E402
from server.mcp_server import AgoraService, session_belongs_to_conversation  # noqa: E402

_BUILD_ID_CACHE: tuple[float, str] = (0.0, "")


def _get_plugin_build_id(*, force: bool = False) -> str:
    """TTL-cached plugin build id to avoid repeated tree stat walks on every poll."""
    global _BUILD_ID_CACHE
    try:
        ttl_sec = max(0.0, float(os.environ.get("AGORA_SIDECAR_BUILD_CHECK_SEC", "1.0")))
    except ValueError:
        ttl_sec = 1.0
    now = time.monotonic()
    checked_at, cached_id = _BUILD_ID_CACHE
    if not force and cached_id and (now - checked_at) < ttl_sec:
        return cached_id
    fresh = compute_plugin_build_id(_PLUGIN_ROOT)
    _BUILD_ID_CACHE = (now, fresh)
    return fresh


def resolve_data_dir(explicit: str = "") -> Path:
    raw = (explicit or "").strip()
    if raw:
        p = Path(raw).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return get_default_data_dir()


def compute_etag(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


UI_ALLOWED_ACTION_TOOLS = frozenset(
    {
        "agora_app_sync",
        "agora_app_resolve_reset",
        "agora_app_revoke_reset_grant",
        "agora_app_post_user",
        "agora_app_control_session",
        "agora_app_manage_entity",
        "agora_app_configure_provider",
        "agora_post",
        "agora_hive_reset",
    }
)


def _compute_db_fingerprint(
    conn: sqlite3.Connection,
    session_id: str,
    conversation_id: str,
    since_event_seq: int,
    view_as_agent_id: str,
) -> str:
    """Fast SQLite fingerprint scoped to target session/conversation (no global data_version churn)."""
    conv = (conversation_id or "").strip()
    sid = (session_id or "").strip()
    mismatch = False
    if conv:
        if sid and not session_belongs_to_conversation(conn, sid, conv):
            sid = ""
            mismatch = True
        elif not sid:
            row = conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE conversation_id = ?
                   OR session_id IN (SELECT session_id FROM session_conversations WHERE conversation_id = ?)
                ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, updated_at DESC, session_id DESC
                LIMIT 1
                """,
                (conv, conv),
            ).fetchone()
            sid = str(row["session_id"]) if row else ""

    parts: list[Any] = [
        _get_plugin_build_id(),
        sid,
        conv,
        "conversation_mismatch" if mismatch else "",
        int(since_event_seq or 0),
        view_as_agent_id,
    ]
    now_iso = utc_now()
    scalar_queries: list[tuple[str, tuple[Any, ...]]] = [
        ("SELECT COALESCE(GROUP_CONCAT(key || '=' || value, '|'), '') FROM (SELECT key, value FROM hive_meta WHERE key != 'active_conversation_id' ORDER BY key)", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM provider_configs", ()),
        ("SELECT COUNT(*), COALESCE(MAX(resolved_at), ''), COALESCE(MAX(created_at), '') FROM hive_reset_requests WHERE conversation_id = ? OR ? = ''", (conv or "default", conv)),
        ("SELECT COUNT(*), COALESCE(MAX(revoked_at), ''), COALESCE(MAX(consumed_at), ''), COALESCE(MAX(granted_at), '') FROM hive_reset_grants WHERE conversation_id = ? OR ? = ''", (conv or "default", conv)),
    ]
    if conv:
        scalar_queries.append(
            (
                "SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM sessions "
                "WHERE conversation_id = ? OR session_id IN (SELECT session_id FROM session_conversations WHERE conversation_id = ?)",
                (conv, conv),
            )
        )
    elif sid:
        scalar_queries.append(("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM sessions WHERE session_id = ?", (sid,)))
    else:
        parts.append("unscoped")

    if sid:
        scalar_queries.extend(
            [
                ("SELECT COALESCE(MAX(event_seq), 0), COUNT(*) FROM events WHERE session_id = ? OR session_id = ''", (sid,)),
                ("SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM posts WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(mention_id), 0), SUM(CASE WHEN status='unread' THEN 1 ELSE 0 END) FROM mentions WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM clusters WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(GROUP_CONCAT(source_cluster_id || ':' || target_cluster_id || ':' || relation, '|'), '') FROM (SELECT source_cluster_id, target_cluster_id, relation, updated_at FROM cluster_relations WHERE session_id = ? ORDER BY source_cluster_id, target_cluster_id)", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM teams WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM agents WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM findings WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM quality_gates WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM claims WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM elimination_votes WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM role_assignments WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM work_items WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM work_dependencies WHERE session_id = ?", (sid,)),
                (
                    "SELECT COUNT(*), COALESCE(MAX(leased_at), ''), COALESCE(MAX(released_at), ''), "
                    "COALESCE(MAX(expires_at), ''), COALESCE(MIN(CASE WHEN status='active' THEN expires_at END), ''), "
                    "COALESCE(SUM(CASE WHEN status='active' AND expires_at > ? THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(CASE WHEN status='active' AND expires_at <= ? THEN 1 ELSE 0 END), 0) "
                    "FROM task_leases WHERE session_id = ?",
                    (now_iso, now_iso, sid),
                ),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM artifacts WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM reviews WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(resolved_at), ''), COALESCE(MAX(created_at), '') FROM decisions WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM budget_allocations WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(audit_id), 0) FROM permission_audit_log WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM provider_runs WHERE session_id = ?", (sid,)),
                ("SELECT COALESCE(terminal_status, ''), COALESCE(roster_sealed, 0), COALESCE(conclusion_seq, 0), COALESCE(updated_at, '') FROM dogfight_state WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(SUM(CASE WHEN combat_status='active' THEN 1 ELSE 0 END), 0) FROM dogfight_fighters WHERE session_id = ?", (sid,)),
                ("SELECT COUNT(*), COALESCE(MAX(created_at), ''), COALESCE(MAX(proposal_seq), 0) FROM dogfight_agreements WHERE session_id = ?", (sid,)),
            ]
        )

    for sql, qparams in scalar_queries:
        try:
            row = conn.execute(sql, qparams).fetchone()
            parts.extend(row if row else ())
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                parts.append("no_table")
            else:
                raise
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:20]


def get_snapshot(
    data_dir: str | Path = "",
    *,
    session_id: str = "",
    conversation_id: str = "",
    since_event_seq: int = 0,
    refresh_providers: bool = False,
    view_as_agent_id: str = "",
) -> dict[str, Any]:
    svc = AgoraService(resolve_data_dir(str(data_dir or "")))
    snap = svc.build_hive_snapshot(
        session_id=session_id,
        conversation_id=conversation_id,
        since_event_seq=since_event_seq,
        refresh_providers=refresh_providers,
        view_as_agent_id=view_as_agent_id,
    )
    etag = compute_etag(snap)
    return {"etag": etag, **snap}


def run_action(
    data_dir: str | Path = "",
    *,
    tool: str,
    args: dict[str, Any] | None = None,
    conversation_id: str = "",
) -> dict[str, Any]:
    svc = AgoraService(resolve_data_dir(str(data_dir or "")))
    return _run_action_with_service(svc, tool=tool, args=args, conversation_id=conversation_id)


def _run_action_with_service(
    svc: AgoraService,
    *,
    tool: str,
    args: dict[str, Any] | None = None,
    conversation_id: str = "",
) -> dict[str, Any]:
    if tool not in UI_ALLOWED_ACTION_TOOLS:
        return {
            "ok": False,
            "isError": True,
            "summary": f"PERMISSION_DENIED: Tool '{tool}' is not permitted via sidecar UI action.",
            "data": {"error": "PERMISSION_DENIED", "tool": tool},
        }
    call_args = dict(args or {})
    if tool == "agora_hive_reset" and call_args.get("confirm_request_only") is not True:
        return {
            "ok": False,
            "isError": True,
            "summary": "PERMISSION_DENIED: Sidecar UI may only submit confirm_request_only Hive reset tickets.",
            "data": {"error": "PERMISSION_DENIED", "tool": tool},
        }
    host_conv = (conversation_id or "").strip()
    arg_conv = str(call_args.get("conversation_id") or "").strip()
    if host_conv and arg_conv and host_conv != arg_conv:
        return {
            "ok": False,
            "isError": True,
            "summary": f"PERMISSION_DENIED: conversation_id mismatch ({arg_conv!r} != host {host_conv!r}).",
            "data": {"error": "CONVERSATION_MISMATCH"},
        }
    if host_conv and not arg_conv:
        call_args["conversation_id"] = host_conv

    raw_payload = call_args.get("payload")
    payload = dict(raw_payload) if isinstance(raw_payload, dict) else None
    if payload is not None:
        payload_conv = str(payload.get("conversation_id") or "").strip()
        if host_conv and payload_conv and host_conv != payload_conv:
            return {
                "ok": False,
                "isError": True,
                "summary": f"PERMISSION_DENIED: payload conversation_id mismatch ({payload_conv!r} != host {host_conv!r}).",
                "data": {"error": "CONVERSATION_MISMATCH"},
            }
        if host_conv and tool == "agora_app_control_session" and str(call_args.get("action") or "").strip() == "create":
            payload["conversation_id"] = host_conv
            call_args["payload"] = payload

    top_sid = str(call_args.get("session_id") or "").strip()
    payload_sid = str(payload.get("session_id") or "").strip() if payload is not None else ""
    if top_sid and payload_sid and top_sid != payload_sid:
        return {
            "ok": False,
            "isError": True,
            "summary": f"PERMISSION_DENIED: conflicting session_id values ({top_sid!r} != {payload_sid!r}).",
            "data": {"error": "CONVERSATION_MISMATCH"},
        }
    candidate_sids = [s for s in dict.fromkeys((top_sid, payload_sid)) if s]
    req_id = str(call_args.get("request_id") or "").strip() if tool == "agora_app_resolve_reset" else ""
    dec_id = (
        str(payload.get("decision_id") or "").strip()
        if (tool == "agora_app_manage_entity" and payload is not None and str(call_args.get("action") or "").strip() == "resolve_decision")
        else ""
    )

    if host_conv and (candidate_sids or req_id or dec_id):
        conn = svc._conn()
        try:
            for target_sid in candidate_sids:
                if not session_belongs_to_conversation(conn, target_sid, host_conv):
                    return {
                        "ok": False,
                        "isError": True,
                        "summary": f"PERMISSION_DENIED: session_id '{target_sid}' does not belong to conversation '{host_conv}'.",
                        "data": {"error": "CONVERSATION_MISMATCH", "session_id": target_sid},
                    }
            if req_id:
                rrow = conn.execute(
                    "SELECT conversation_id FROM hive_reset_requests WHERE request_id = ?",
                    (req_id,),
                ).fetchone()
                if not rrow or str(rrow["conversation_id"] or "").strip() != host_conv:
                    return {
                        "ok": False,
                        "isError": True,
                        "summary": f"PERMISSION_DENIED: reset request '{req_id}' is not accessible in conversation '{host_conv}'.",
                        "data": {"error": "CONVERSATION_MISMATCH", "request_id": req_id},
                    }
            if dec_id:
                drow = conn.execute(
                    "SELECT session_id FROM decisions WHERE decision_id = ?",
                    (dec_id,),
                ).fetchone()
                if not drow or not session_belongs_to_conversation(conn, str(drow["session_id"] or ""), host_conv):
                    return {
                        "ok": False,
                        "isError": True,
                        "summary": f"PERMISSION_DENIED: decision '{dec_id}' is not accessible in conversation '{host_conv}'.",
                        "data": {"error": "CONVERSATION_MISMATCH", "decision_id": dec_id},
                    }
        finally:
            conn.close()
    res = svc.call_tool(tool, call_args)
    is_error = bool(res.get("isError", False))
    content = res.get("content") or []
    summary = ""
    if content and isinstance(content[0], dict):
        summary = str(content[0].get("text") or "")
    return {
        "ok": not is_error,
        "isError": is_error,
        "summary": summary,
        "data": res.get("structuredContent") or {},
    }


def _emit_json(payload: dict[str, Any], *, newline: bool = False) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ("\n" if newline else ""))
    sys.stdout.flush()


def serve_loop(data_dir: str | Path = "") -> int:
    """Persistent newline-delimited JSON bridge reusing one AgoraService + fingerprint cache."""
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass

    svc = AgoraService(resolve_data_dir(str(data_dir or "")))
    fp_conn = connect_db(svc.db_path)
    cache: dict[tuple[str, str, int, str], tuple[str, str, dict[str, Any]]] = {}
    my_pid = os.getpid()

    try:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            raw = line.strip()
            if not raw:
                continue
            req_id: Any = None
            try:
                req = json.loads(raw)
                if not isinstance(req, dict):
                    raise ValueError("Request must be a JSON object.")
                req_id = req.get("id")
                cmd = str(req.get("cmd") or "").strip().lower()
                params = req.get("params") if isinstance(req.get("params"), dict) else {}

                if cmd == "ping":
                    _emit_json(
                        {
                            "id": req_id,
                            "ok": True,
                            "result": {"ok": True, "pid": my_pid, "build_id": _get_plugin_build_id()},
                        },
                        newline=True,
                    )
                    continue

                if cmd == "snapshot":
                    sid = str(params.get("session_id") or "")
                    conv = str(params.get("conversation_id") or "")
                    since_ev = int(params.get("since_event_seq") or 0)
                    refresh = bool(params.get("refresh_providers", False))
                    view_as = str(params.get("view_as_agent_id") or "")
                    req_etag = str(params.get("etag") or "").strip()
                    ckey = (sid, conv, since_ev, view_as)

                    fp = _compute_db_fingerprint(fp_conn, sid, conv, since_ev, view_as)

                    cached = cache.get(ckey)
                    if not refresh and cached and cached[0] == fp:
                        cached_etag, cached_snap = cached[1], cached[2]
                        b_id = (cached_snap.get("hive") or {}).get("build_id") or _get_plugin_build_id()
                        if req_etag and req_etag == cached_etag:
                            _emit_json(
                                {
                                    "id": req_id,
                                    "ok": True,
                                    "result": {
                                        "unchanged": True,
                                        "etag": cached_etag,
                                        "build_id": b_id,
                                        "conversation_id": cached_snap.get("conversation_id") or conv,
                                        "pid": my_pid,
                                    },
                                },
                                newline=True,
                            )
                            continue
                        _emit_json({"id": req_id, "ok": True, "result": {"pid": my_pid, "build_id": b_id, **cached_snap}}, newline=True)
                        continue

                    snap = svc.build_hive_snapshot(
                        session_id=sid,
                        conversation_id=conv,
                        since_event_seq=since_ev,
                        refresh_providers=refresh,
                        view_as_agent_id=view_as,
                    )
                    etag = compute_etag(snap)
                    b_id = (snap.get("hive") or {}).get("build_id") or _get_plugin_build_id()
                    full_snap = {"etag": etag, "build_id": b_id, **snap}
                    if len(cache) > 32:
                        cache.clear()
                    cache[ckey] = (fp, etag, full_snap)
                    if not refresh and req_etag and req_etag == etag:
                        _emit_json(
                            {
                                "id": req_id,
                                "ok": True,
                                "result": {
                                    "unchanged": True,
                                    "etag": etag,
                                    "build_id": b_id,
                                    "conversation_id": snap.get("conversation_id") or conv,
                                    "pid": my_pid,
                                },
                            },
                            newline=True,
                        )
                    else:
                        _emit_json({"id": req_id, "ok": True, "result": {"pid": my_pid, **full_snap}}, newline=True)
                    continue

                if cmd == "action":
                    tool = str(params.get("tool") or "").strip()
                    if not tool:
                        raise ValueError("Action requires non-empty 'tool'.")
                    tool_args = params.get("args") if isinstance(params.get("args"), dict) else {}
                    conv_id = str(params.get("conversation_id") or "").strip()
                    out = _run_action_with_service(svc, tool=tool, args=tool_args, conversation_id=conv_id)
                    cache.clear()
                    _emit_json({"id": req_id, "ok": True, "result": {"pid": my_pid, **out}}, newline=True)
                    continue

                raise ValueError(f"Unknown bridge command: {cmd!r}")
            except Exception as exc:
                _emit_json(
                    {
                        "id": req_id,
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "result": {
                            "ok": False,
                            "isError": True,
                            "summary": f"ERROR: {exc}",
                            "data": {"error": type(exc).__name__, "message": str(exc)},
                        },
                    },
                    newline=True,
                )
    finally:
        fp_conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agora sidecar JSON bridge")
    sub = parser.add_subparsers(dest="command", required=True)

    p_srv = sub.add_parser("serve", help="Run persistent newline-delimited JSON bridge on stdio.")
    p_srv.add_argument("--data-dir", default="")

    p_snap = sub.add_parser("snapshot", help="Emit Hive snapshot JSON with etag.")
    p_snap.add_argument("--session-id", default="")
    p_snap.add_argument("--conversation-id", default="")
    p_snap.add_argument("--since-event-seq", type=int, default=0)
    p_snap.add_argument("--view-as", default="")
    p_snap.add_argument("--refresh-providers", action="store_true")
    p_snap.add_argument("--data-dir", default="")

    p_act = sub.add_parser("action", help="Execute an Agora tool call from JSON on stdin.")
    p_act.add_argument("--data-dir", default="")

    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            return serve_loop(args.data_dir)

        if args.command == "snapshot":
            out = get_snapshot(
                args.data_dir,
                session_id=str(args.session_id or ""),
                conversation_id=str(args.conversation_id or ""),
                since_event_seq=int(args.since_event_seq or 0),
                refresh_providers=bool(args.refresh_providers),
                view_as_agent_id=str(args.view_as or ""),
            )
            _emit_json(out)
            return 0

        if args.command == "action":
            raw = sys.stdin.read()
            req = json.loads(raw) if raw.strip() else {}
            if not isinstance(req, dict):
                raise ValueError("Action payload must be a JSON object.")
            tool = str(req.get("tool") or "").strip()
            if not tool:
                raise ValueError("Action payload requires non-empty 'tool'.")
            tool_args = req.get("args") if isinstance(req.get("args"), dict) else {}
            conv_id = str(req.get("conversation_id") or "").strip()
            out = run_action(args.data_dir, tool=tool, args=tool_args, conversation_id=conv_id)
            _emit_json(out)
            return 0
    except Exception as exc:
        _emit_json(
            {
                "ok": False,
                "isError": True,
                "summary": f"ERROR: {exc}",
                "data": {"error": type(exc).__name__, "message": str(exc)},
            }
        )
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())

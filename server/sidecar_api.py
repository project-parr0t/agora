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
from typing import Any

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from server.hive_db import connect_db, get_default_data_dir, utc_now  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402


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


def _compute_db_fingerprint(
    conn: sqlite3.Connection,
    session_id: str,
    conversation_id: str,
    since_event_seq: int,
    view_as_agent_id: str,
) -> str:
    """Fast scalar SQLite fingerprint avoiding full snapshot build & prompt recompiles when idle."""
    parts: list[Any] = [
        session_id,
        conversation_id,
        int(since_event_seq or 0),
        view_as_agent_id,
    ]
    now_iso = utc_now()
    scalar_queries: tuple[tuple[str, tuple[Any, ...]], ...] = (
        ("SELECT COALESCE(MAX(event_seq), 0), COUNT(*) FROM events", ()),
        ("SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM posts", ()),
        ("SELECT COUNT(*), COALESCE(MAX(mention_id), 0), SUM(CASE WHEN status='unread' THEN 1 ELSE 0 END) FROM mentions", ()),
        ("SELECT COALESCE(GROUP_CONCAT(key || '=' || value, '|'), '') FROM (SELECT key, value FROM hive_meta ORDER BY key)", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM sessions", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM clusters", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(GROUP_CONCAT(source_cluster_id || ':' || target_cluster_id || ':' || relation, '|'), '') FROM (SELECT source_cluster_id, target_cluster_id, relation, updated_at FROM cluster_relations ORDER BY source_cluster_id, target_cluster_id)", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM teams", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM agents", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM findings", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM quality_gates", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM claims", ()),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM elimination_votes", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM role_assignments", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM work_items", ()),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM work_dependencies", ()),
        (
            "SELECT COUNT(*), COALESCE(MAX(leased_at), ''), COALESCE(MAX(released_at), ''), "
            "COALESCE(MAX(expires_at), ''), COALESCE(MIN(CASE WHEN status='active' THEN expires_at END), ''), "
            "COALESCE(SUM(CASE WHEN status='active' AND expires_at > ? THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN status='active' AND expires_at <= ? THEN 1 ELSE 0 END), 0) "
            "FROM task_leases",
            (now_iso, now_iso),
        ),
        (
            "SELECT COALESCE(GROUP_CONCAT(lease_id || ':' || expires_at, '|'), '') "
            "FROM (SELECT lease_id, expires_at FROM task_leases WHERE status = 'active' ORDER BY lease_id)",
            (),
        ),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM artifacts", ()),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM reviews", ()),
        ("SELECT COUNT(*), COALESCE(MAX(resolved_at), ''), COALESCE(MAX(created_at), '') FROM decisions", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM budget_allocations", ()),
        ("SELECT COUNT(*), COALESCE(MAX(audit_id), 0) FROM permission_audit_log", ()),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), '') FROM provider_runs", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM provider_configs", ()),
        ("SELECT COUNT(*), COALESCE(MAX(resolved_at), ''), COALESCE(MAX(created_at), '') FROM hive_reset_requests", ()),
        ("SELECT COUNT(*), COALESCE(MAX(revoked_at), ''), COALESCE(MAX(consumed_at), ''), COALESCE(MAX(granted_at), '') FROM hive_reset_grants", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(GROUP_CONCAT(session_id || ':' || terminal_status || ':' || roster_sealed || ':' || COALESCE(conclusion_seq, 0), '|'), '') FROM (SELECT session_id, terminal_status, roster_sealed, conclusion_seq, updated_at FROM dogfight_state ORDER BY session_id)", ()),
        ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(SUM(CASE WHEN combat_status='active' THEN 1 ELSE 0 END), 0) FROM dogfight_fighters", ()),
        ("SELECT COUNT(*), COALESCE(MAX(created_at), ''), COALESCE(MAX(proposal_seq), 0) FROM dogfight_agreements", ()),
    )
    dv = conn.execute("PRAGMA data_version").fetchone()
    if dv:
        parts.append(int(dv[0]))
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
    call_args = dict(args or {})
    if conversation_id and not call_args.get("conversation_id"):
        call_args["conversation_id"] = conversation_id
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
                    _emit_json({"id": req_id, "ok": True, "result": {"ok": True, "pid": my_pid}}, newline=True)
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
                        if req_etag and req_etag == cached_etag:
                            _emit_json(
                                {
                                    "id": req_id,
                                    "ok": True,
                                    "result": {
                                        "unchanged": True,
                                        "etag": cached_etag,
                                        "conversation_id": cached_snap.get("conversation_id") or conv,
                                        "pid": my_pid,
                                    },
                                },
                                newline=True,
                            )
                            continue
                        _emit_json({"id": req_id, "ok": True, "result": {"pid": my_pid, **cached_snap}}, newline=True)
                        continue

                    snap = svc.build_hive_snapshot(
                        session_id=sid,
                        conversation_id=conv,
                        since_event_seq=since_ev,
                        refresh_providers=refresh,
                        view_as_agent_id=view_as,
                    )
                    etag = compute_etag(snap)
                    full_snap = {"etag": etag, **snap}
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

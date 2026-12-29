#!/usr/bin/env python3
"""Sidecar JSON bridge CLI and importable helper for Agora Hive & Swarm board.

Usage:
  python -B server/sidecar_api.py snapshot [--session-id X] [--conversation-id C]
      [--since-event-seq N] [--refresh-providers] [--data-dir D]
  python -B server/sidecar_api.py action [--data-dir D]
      (reads JSON {"tool": "...", "args": {...}, "conversation_id": "..."} from stdin)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from server.hive_db import get_default_data_dir  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402


def resolve_data_dir(explicit: str = "") -> Path:
    raw = (
        (explicit or "").strip()
        or os.environ.get("AGORA_DATA_DIR", "").strip()
        or os.environ.get("PLUGIN_DATA", "").strip()
    )
    if raw:
        p = Path(raw).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return get_default_data_dir()


def compute_etag(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def get_snapshot(
    data_dir: str | Path = "",
    *,
    session_id: str = "",
    conversation_id: str = "",
    since_event_seq: int = 0,
    refresh_providers: bool = False,
) -> dict[str, Any]:
    svc = AgoraService(resolve_data_dir(str(data_dir or "")))
    snap = svc.build_hive_snapshot(
        session_id=session_id,
        conversation_id=conversation_id,
        since_event_seq=since_event_seq,
        refresh_providers=refresh_providers,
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


def _emit_json(payload: dict[str, Any]) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agora sidecar JSON bridge")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="Emit Hive snapshot JSON with etag.")
    p_snap.add_argument("--session-id", default="")
    p_snap.add_argument("--conversation-id", default="")
    p_snap.add_argument("--since-event-seq", type=int, default=0)
    p_snap.add_argument("--refresh-providers", action="store_true")
    p_snap.add_argument("--data-dir", default="")

    p_act = sub.add_parser("action", help="Execute an Agora tool call from JSON on stdin.")
    p_act.add_argument("--data-dir", default="")

    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            out = get_snapshot(
                args.data_dir,
                session_id=str(args.session_id or ""),
                conversation_id=str(args.conversation_id or ""),
                since_event_seq=int(args.since_event_seq or 0),
                refresh_providers=bool(args.refresh_providers),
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

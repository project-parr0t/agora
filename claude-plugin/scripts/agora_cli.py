#!/usr/bin/env python3
"""Pure-Python stdlib CLI backend for the Agora Claude Code plugin.

Works both in-repository (`claude-plugin/scripts/agora_cli.py`) and from a
synced standalone plugin directory where `server/` sits alongside `scripts/`.
Always emits a single clean JSON object to stdout.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

sys.dont_write_bytecode = True


def _resolve_runtime_root() -> Path:
    here = Path(__file__).resolve().parent
    candidates = (here.parent, here.parent.parent)
    for root in candidates:
        if (root / "server" / "mcp_server.py").is_file():
            return root
    raise RuntimeError(f"Could not locate Agora server/mcp_server.py relative to {here}")


RUNTIME_ROOT = _resolve_runtime_root()
if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

from server.mcp_server import AgoraService  # noqa: E402
from server.sidecar_api import resolve_data_dir  # noqa: E402
from server.web_board import (  # noqa: E402
    build_board_url,
    detached_start,
    detached_status,
    detached_stop,
    validate_loopback_host,
)

DISALLOWED_GENERIC_PREFIX = "agora_app_"


def _emit(payload: dict[str, Any]) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _load_json_arg(
    *,
    input_path: str = "",
    inline_json: str = "",
    allow_stdin: bool = False,
) -> dict[str, Any]:
    raw = ""
    if input_path:
        raw = Path(input_path).read_text(encoding="utf-8")
    elif inline_json:
        raw = inline_json
    elif allow_stdin and not sys.stdin.isatty():
        raw = sys.stdin.read()
    raw = raw.strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON input must be an object.")
    return parsed


def _format_tool_result(command: str, tool: str, res: dict[str, Any]) -> tuple[dict[str, Any], int]:
    is_error = bool(res.get("isError", False))
    content = res.get("content") or []
    summary = ""
    if content and isinstance(content[0], dict):
        summary = str(content[0].get("text") or "")
    data = res.get("structuredContent")
    if not isinstance(data, dict):
        data = {}
    out: dict[str, Any] = {
        "ok": not is_error,
        "isError": is_error,
        "command": command,
        "tool": tool,
        "summary": summary,
        "data": data,
    }
    return out, (1 if is_error else 0)


def _service(data_dir: str) -> AgoraService:
    return AgoraService(resolve_data_dir(str(data_dir or os.environ.get("AGORA_DATA_DIR") or "")))


def _conv(explicit: str) -> str:
    val = str(explicit or os.environ.get("AGORA_CONVERSATION_ID") or "").strip()
    return val


def _handle_bootstrap(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    payload = _load_json_arg(
        input_path=str(args.input or ""),
        inline_json=str(args.json or ""),
        allow_stdin=True,
    )
    if args.preset and "preset" not in payload:
        payload["preset"] = args.preset
    if args.title and "title" not in payload:
        payload["title"] = args.title
    if args.opening_post and "opening_post" not in payload:
        payload["opening_post"] = args.opening_post
    conv = _conv(args.conversation_id)
    if conv and "conversation_id" not in payload:
        payload["conversation_id"] = conv
    if args.no_autonomous:
        payload["start_autonomous"] = False
    elif "start_autonomous" not in payload:
        # CLI one-shot process exits immediately; default off unless caller opts in or payload sets it.
        payload["start_autonomous"] = False

    svc = _service(args.data_dir)
    out, rc = _format_tool_result("bootstrap", "agora_session_bootstrap", svc.call_tool("agora_session_bootstrap", payload))
    if rc == 0 and args.web:
        sid = str(out["data"].get("session_id") or (out["data"].get("session") or {}).get("session_id") or "")
        effective_conv = str(out["data"].get("conversation_id") or payload.get("conversation_id") or conv or "")
        web = detached_start(
            svc.data_dir,
            port=int(args.web_port or 0),
            session_id=sid,
            conversation_id=effective_conv,
            wait_sec=float(args.web_wait_sec or 5.0),
        )
        out["data"]["web_board"] = web
        if web.get("ok") and web.get("url"):
            out["data"]["web_board_url"] = web["url"]
            out["web_board_url"] = web["url"]
            out["summary"] = (out["summary"] + f"\nWeb Board: {web['url']}").strip()
        else:
            out["ok"] = False
            out["isError"] = True
            return out, 1
    return out, rc


def _handle_board(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    if args.board_cmd == "read":
        call_args: dict[str, Any] = {
            "session_id": args.session_id,
            "since_seq": int(args.since_seq or 0),
            "limit": int(args.limit or 50),
        }
        if args.channel:
            call_args["channel"] = args.channel
        if args.viewer:
            call_args["viewer_agent_id"] = args.viewer
        if args.ack:
            call_args["ack_agent_id"] = args.ack
        return _format_tool_result("board read", "agora_read_board", svc.call_tool("agora_read_board", call_args))

    if args.board_cmd == "post":
        call_args = {
            "session_id": args.session_id,
            "channel": args.channel,
            "body": args.body,
        }
        if args.author:
            call_args["author_agent_id"] = args.author
        if args.author_kind:
            call_args["author_kind"] = args.author_kind
        if args.post_type:
            call_args["post_type"] = args.post_type
        if args.reply_to_seq is not None:
            call_args["reply_to_seq"] = int(args.reply_to_seq)
        if args.combat_json:
            combat = json.loads(args.combat_json)
            if not isinstance(combat, dict):
                raise ValueError("--combat-json must be a JSON object.")
            call_args["combat"] = combat
        return _format_tool_result("board post", "agora_post", svc.call_tool("agora_post", call_args))

    raise ValueError(f"Unknown board subcommand: {args.board_cmd!r}")


def _handle_expert(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    sub = args.expert_cmd
    payload = _load_json_arg(
        input_path=str(getattr(args, "input", "") or ""),
        inline_json=str(getattr(args, "json", "") or ""),
    )
    if args.session_id and "session_id" not in payload:
        payload["session_id"] = args.session_id

    if sub == "assign-role":
        if args.agent_id:
            payload["agent_id"] = args.agent_id
        if args.role:
            payload["role"] = args.role
        tool = "agora_expert_assign_role"
    elif sub == "work-create":
        tool = "agora_expert_work_create"
    elif sub == "lease":
        payload["work_id"] = args.work_id
        if args.agent_id:
            payload["agent_id"] = args.agent_id
        payload["action"] = args.action
        if args.ttl_sec is not None:
            payload["ttl_sec"] = int(args.ttl_sec)
        tool = "agora_expert_work_lease"
    elif sub == "artifact":
        payload["work_id"] = args.work_id
        payload["title"] = args.title
        if args.author:
            payload["author_agent_id"] = args.author
        if args.ref_path:
            payload["ref_path"] = args.ref_path
        if args.summary:
            payload["summary"] = args.summary
        if args.revision:
            payload["revision"] = args.revision
        if args.kind:
            payload["artifact_kind"] = args.kind
        tool = "agora_expert_artifact_submit"
    elif sub == "review":
        payload["work_id"] = args.work_id
        payload["reviewer_agent_id"] = args.reviewer
        payload["verdict"] = args.verdict
        if args.artifact_id:
            payload["artifact_id"] = args.artifact_id
        review_notes = args.notes or args.comments
        if review_notes:
            payload["notes"] = review_notes
        elif "comments" in payload and "notes" not in payload:
            payload["notes"] = payload.pop("comments")
        tool = "agora_expert_review_submit"
    elif sub == "escalate":
        tool = "agora_expert_decision_escalate"
    elif sub == "resolve":
        tool = "agora_expert_decision_resolve"
    elif sub == "budget":
        tool = "agora_expert_budget_set"
    else:
        raise ValueError(f"Unknown expert subcommand: {sub!r}")
    return _format_tool_result(f"expert {sub}", tool, svc.call_tool(tool, payload))


def _handle_audit(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    sub = args.audit_cmd
    payload = _load_json_arg(
        input_path=str(getattr(args, "input", "") or ""),
        inline_json=str(getattr(args, "json", "") or ""),
    )
    if args.session_id and "session_id" not in payload:
        payload["session_id"] = args.session_id
    tool_map = {
        "finding-submit": "agora_finding_submit",
        "finding-respond": "agora_finding_respond",
        "finding-adjudicate": "agora_finding_adjudicate",
        "gate-set": "agora_quality_gate_set",
        "claim-submit": "agora_claim_submit",
        "claim-review": "agora_claim_review",
    }
    tool = tool_map.get(sub)
    if not tool:
        raise ValueError(f"Unknown audit subcommand: {sub!r}")
    return _format_tool_result(f"audit {sub}", tool, svc.call_tool(tool, payload))


def _handle_plan(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    return _format_tool_result(
        "plan",
        "agora_expert_dispatch_plan",
        svc.call_tool("agora_expert_dispatch_plan", {"session_id": args.session_id}),
    )


def _handle_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    call_args: dict[str, Any] = {
        "session_id": args.session_id,
        "include_board": bool(args.include_board),
        "include_dogfight": bool(args.include_dogfight),
        "include_wakeups": bool(args.include_wakeups),
    }
    out, rc = _format_tool_result("status", "agora_autonomous_status", svc.call_tool("agora_autonomous_status", call_args))
    if args.include_web:
        out["data"]["web_board"] = detached_status(svc.data_dir)
    return out, rc


def _handle_providers(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    if args.providers_cmd == "probe":
        return _format_tool_result("providers probe", "agora_probe_providers", svc.call_tool("agora_probe_providers", {}))
    if args.providers_cmd == "models":
        return _format_tool_result(
            "providers models",
            "agora_list_models",
            svc.call_tool("agora_list_models", {"refresh": bool(args.refresh)}),
        )
    raise ValueError(f"Unknown providers subcommand: {args.providers_cmd!r}")


def _handle_close(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    svc = _service(args.data_dir)
    call_args: dict[str, Any] = {"session_id": args.session_id}
    if args.reason:
        call_args["reason"] = args.reason
    out, rc = _format_tool_result("close", "agora_session_close", svc.call_tool("agora_session_close", call_args))
    if not args.keep_web:
        st = detached_status(svc.data_dir)
        if st.get("running"):
            bound_sid = str(st.get("session_id") or "").strip()
            if not bound_sid or bound_sid == args.session_id:
                out["data"]["web_board_stop"] = detached_stop(svc.data_dir)
    return out, rc


def _handle_web_board(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    data_dir = resolve_data_dir(str(args.data_dir or os.environ.get("AGORA_DATA_DIR") or ""))
    sub = args.web_cmd
    if sub == "start":
        validate_loopback_host(args.host)
        conv = _conv(args.conversation_id)
        web = detached_start(
            data_dir,
            port=int(args.port or 0),
            session_id=str(args.session_id or ""),
            conversation_id=conv,
            wait_sec=float(args.wait_sec or 5.0),
        )
        ok = bool(web.get("ok"))
        summary = f"Web Board running at {web.get('url')}" if ok else str(web.get("error") or "Web Board failed to start.")
        return {
            "ok": ok,
            "isError": not ok,
            "command": "web-board start",
            "summary": summary,
            "data": web,
        }, (0 if ok else 1)

    if sub == "status":
        web = detached_status(data_dir)
        running = bool(web.get("running"))
        summary = f"Web Board running at {web.get('url')}" if running else "Web Board is not running."
        return {
            "ok": True,
            "isError": False,
            "command": "web-board status",
            "summary": summary,
            "data": web,
        }, 0

    if sub == "stop":
        web = detached_stop(data_dir, wait_sec=float(args.wait_sec or 4.0))
        ok = bool(web.get("ok"))
        summary = "Web Board stopped." if web.get("stopped") else "Web Board was not running."
        return {
            "ok": ok,
            "isError": not ok,
            "command": "web-board stop",
            "summary": summary,
            "data": web,
        }, (0 if ok else 1)

    raise ValueError(f"Unknown web-board subcommand: {sub!r}")


def _handle_call(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    tool = str(args.tool or "").strip()
    if tool.startswith(DISALLOWED_GENERIC_PREFIX):
        return {
            "ok": False,
            "isError": True,
            "command": "call",
            "tool": tool,
            "summary": f"PERMISSION_DENIED: Internal UI tool '{tool}' is not permitted via Claude CLI.",
            "data": {"error": "PERMISSION_DENIED", "tool": tool},
        }, 1
    payload = _load_json_arg(
        input_path=str(args.input or ""),
        inline_json=str(args.json or ""),
        allow_stdin=True,
    )
    if tool == "agora_hive_reset" and payload.get("confirm_request_only") is not True:
        return {
            "ok": False,
            "isError": True,
            "command": "call",
            "tool": tool,
            "summary": "PERMISSION_DENIED: CLI may only submit confirm_request_only Hive reset requests.",
            "data": {"error": "PERMISSION_DENIED", "tool": tool},
        }, 1
    conv = _conv(args.conversation_id)
    if conv and "conversation_id" not in payload:
        payload["conversation_id"] = conv
    svc = _service(args.data_dir)
    return _format_tool_result(f"call {tool}", tool, svc.call_tool(tool, payload))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agora Claude Code plugin pure-Python CLI.")
    parser.add_argument("--data-dir", default="", help="Override Agora data directory.")
    parser.add_argument("--conversation-id", default="", help="Optional conversation scope ID.")
    sub = parser.add_subparsers(dest="command", required=True)

    # bootstrap
    p_boot = sub.add_parser("bootstrap", help="Bootstrap an Agora session atomically.")
    p_boot.add_argument("--input", default="", help="Path to JSON bootstrap payload file.")
    p_boot.add_argument("--json", default="", help="Inline JSON bootstrap payload.")
    p_boot.add_argument("--preset", default="", help="Session preset override.")
    p_boot.add_argument("--title", default="", help="Session title override.")
    p_boot.add_argument("--opening-post", default="", help="Opening #public post.")
    p_boot.add_argument("--no-autonomous", action="store_true")
    p_boot.add_argument("--web", action="store_true", help="Start standalone loopback Web Board and print its URL.")
    p_boot.add_argument("--web-port", type=int, default=0, help="Port for --web (default 0 = ephemeral).")
    p_boot.add_argument("--web-wait-sec", type=float, default=5.0)

    # board
    p_board = sub.add_parser("board", help="Read or post on Agora boards.")
    b_sub = p_board.add_subparsers(dest="board_cmd", required=True)
    p_br = b_sub.add_parser("read", help="Read board posts.")
    p_br.add_argument("--session-id", required=True)
    p_br.add_argument("--channel", default="")
    p_br.add_argument("--since-seq", type=int, default=0)
    p_br.add_argument("--limit", type=int, default=50)
    p_br.add_argument("--viewer", default="")
    p_br.add_argument("--ack", default="")
    p_bp = b_sub.add_parser("post", help="Post a message to a board channel.")
    p_bp.add_argument("--session-id", required=True)
    p_bp.add_argument("--channel", default="#public")
    p_bp.add_argument("--author", default="")
    p_bp.add_argument("--author-kind", default="")
    p_bp.add_argument("--post-type", default="")
    p_bp.add_argument("--body", required=True)
    p_bp.add_argument("--reply-to-seq", type=int, default=None)
    p_bp.add_argument("--combat-json", default="")

    # expert
    p_exp = sub.add_parser("expert", help="Manage Expert System roles, work DAG, leases, artifacts, reviews, and budgets.")
    e_sub = p_exp.add_subparsers(dest="expert_cmd", required=True)

    p_er = e_sub.add_parser("assign-role")
    p_er.add_argument("--session-id", required=True)
    p_er.add_argument("--agent-id", default="")
    p_er.add_argument("--role", default="")
    p_er.add_argument("--input", default="")
    p_er.add_argument("--json", default="")

    p_ew = e_sub.add_parser("work-create")
    p_ew.add_argument("--session-id", required=True)
    p_ew.add_argument("--input", default="")
    p_ew.add_argument("--json", default="")

    p_el = e_sub.add_parser("lease")
    p_el.add_argument("--session-id", required=True)
    p_el.add_argument("--work-id", required=True)
    p_el.add_argument("--agent-id", default="")
    p_el.add_argument("--action", choices=("claim", "release"), default="claim")
    p_el.add_argument("--ttl-sec", type=int, default=None)
    p_el.add_argument("--input", default="")
    p_el.add_argument("--json", default="")

    p_ea = e_sub.add_parser("artifact")
    p_ea.add_argument("--session-id", required=True)
    p_ea.add_argument("--work-id", required=True)
    p_ea.add_argument("--title", required=True)
    p_ea.add_argument("--author", default="")
    p_ea.add_argument("--ref-path", default="")
    p_ea.add_argument("--summary", default="")
    p_ea.add_argument("--revision", default="r1")
    p_ea.add_argument("--kind", default="deliverable")
    p_ea.add_argument("--input", default="")
    p_ea.add_argument("--json", default="")

    p_erv = e_sub.add_parser("review")
    p_erv.add_argument("--session-id", required=True)
    p_erv.add_argument("--work-id", required=True)
    p_erv.add_argument("--reviewer", required=True)
    p_erv.add_argument("--verdict", required=True)
    p_erv.add_argument("--artifact-id", default="")
    p_erv.add_argument("--notes", default="")
    p_erv.add_argument("--comments", default="")
    p_erv.add_argument("--input", default="")
    p_erv.add_argument("--json", default="")

    for simple_name in ("escalate", "resolve", "budget"):
        p_s = e_sub.add_parser(simple_name)
        p_s.add_argument("--session-id", required=True)
        p_s.add_argument("--input", default="")
        p_s.add_argument("--json", default="")

    # plan
    p_plan = sub.add_parser("plan", help="Inspect Expert System dispatch plan.")
    p_plan.add_argument("--session-id", required=True)

    # audit
    p_aud = sub.add_parser("audit", help="Findings, quality gates, and claims.")
    a_sub = p_aud.add_subparsers(dest="audit_cmd", required=True)
    for a_name in (
        "finding-submit",
        "finding-respond",
        "finding-adjudicate",
        "gate-set",
        "claim-submit",
        "claim-review",
    ):
        p_a = a_sub.add_parser(a_name)
        p_a.add_argument("--session-id", required=True)
        p_a.add_argument("--input", default="")
        p_a.add_argument("--json", default="")

    # status
    p_st = sub.add_parser("status", help="Inspect session status, board, dogfight, wakeups, and optional Web Board.")
    p_st.add_argument("--session-id", required=True)
    p_st.add_argument("--include-board", action="store_true")
    p_st.add_argument("--include-dogfight", action="store_true")
    p_st.add_argument("--include-wakeups", action="store_true")
    p_st.add_argument("--include-web", action="store_true")

    # providers
    p_prov = sub.add_parser("providers", help="Inspect connected model providers and models.")
    pr_sub = p_prov.add_subparsers(dest="providers_cmd", required=True)
    pr_sub.add_parser("probe")
    p_lm = pr_sub.add_parser("models")
    p_lm.add_argument("--refresh", action="store_true")

    # close
    p_cl = sub.add_parser("close", help="Close an Agora session read-only and stop its Web Board if running.")
    p_cl.add_argument("--session-id", required=True)
    p_cl.add_argument("--reason", default="")
    p_cl.add_argument("--keep-web", action="store_true")

    # web-board
    p_wb = sub.add_parser("web-board", help="Start, inspect, or stop the standalone loopback Web Board viewer.")
    w_sub = p_wb.add_subparsers(dest="web_cmd", required=True)
    p_ws = w_sub.add_parser("start")
    p_ws.add_argument("--host", default="127.0.0.1")
    p_ws.add_argument("--port", type=int, default=0)
    p_ws.add_argument("--session-id", default="")
    p_ws.add_argument("--wait-sec", type=float, default=5.0)
    w_sub.add_parser("status")
    p_wstop = w_sub.add_parser("stop")
    p_wstop.add_argument("--wait-sec", type=float, default=4.0)

    # call
    p_call = sub.add_parser("call", help="Invoke a non-internal Agora tool with JSON arguments.")
    p_call.add_argument("tool")
    p_call.add_argument("--input", default="")
    p_call.add_argument("--json", default="")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        dispatch = {
            "bootstrap": _handle_bootstrap,
            "board": _handle_board,
            "expert": _handle_expert,
            "plan": _handle_plan,
            "audit": _handle_audit,
            "status": _handle_status,
            "providers": _handle_providers,
            "close": _handle_close,
            "web-board": _handle_web_board,
            "call": _handle_call,
        }
        handler = dispatch[args.command]
        out, rc = handler(args)
        _emit(out)
        return rc
    except Exception as exc:
        _emit(
            {
                "ok": False,
                "isError": True,
                "command": getattr(args, "command", ""),
                "summary": f"ERROR: {type(exc).__name__}: {exc}",
                "data": {"error": type(exc).__name__, "message": str(exc)},
            }
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())

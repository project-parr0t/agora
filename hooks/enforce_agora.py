#!/usr/bin/env python3
"""Agora Mechanical Lifecycle Hook Enforcer.

Enforces:
- Anti-tampering on agora.sqlite3, backups/, hooks/enforce_agora.py, hooks.json
- Hard block on LLM calls to app-only tools (agora_app_*)
- Dual gate on agora_hive_reset requiring explicit user One time / At this session grant
- Headless verified chat grant fallback (unquoted, non-negated user reply only)
- Stop check preventing false Hive reset completion claims while pending
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Any

sys.dont_write_bytecode = True

_PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent).resolve()
_DB_HELPERS: dict[str, Any] | None = None


def _load_db_helpers() -> dict[str, Any]:
    """Lazy-import SQLite helpers so fast-path PreToolUse calls never pay import/DB overhead."""
    global _DB_HELPERS
    if _DB_HELPERS is None:
        if str(_PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_ROOT))
        from server.auth_gate import get_active_grant_status, resolve_reset_request
        from server.hive_db import connect_db, db_path_for_dir, get_default_data_dir, get_hive_meta, init_db, set_hive_meta

        _DB_HELPERS = {
            "get_active_grant_status": get_active_grant_status,
            "resolve_reset_request": resolve_reset_request,
            "connect_db": connect_db,
            "db_path_for_dir": db_path_for_dir,
            "get_default_data_dir": get_default_data_dir,
            "get_hive_meta": get_hive_meta,
            "init_db": init_db,
            "set_hive_meta": set_hive_meta,
        }
    return _DB_HELPERS


def _existing_db_path() -> Path | None:
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        base = Path(env_dir)
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "agora-plugin"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "agora-plugin"
    candidate = base / "agora.sqlite3"
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate.resolve()
    except OSError:
        return None
    return None

PROTECTED_MARKERS = (
    "agora.sqlite3",
    "agora.sqlite3-wal",
    "agora.sqlite3-shm",
    "enforce_agora.py",
    "hooks.json",
    "hive_reset_grants",
    "/agora/backups/",
    "agora/backups",
)
MUTATING_SHELL_RE = re.compile(
    r"(?:\b(?:rm|del|erase|rmdir|mv|move|cp|copy|touch|truncate|Remove-Item|Set-Content|Add-Content|Out-File|Clear-Content|Move-Item|Copy-Item|New-Item|sed\s+-i|tee|python|python3|py|sqlite3|node|powershell|pwsh|cmd|bash|sh|icacls|chmod|chown|attrib)\b|(?:^|[^0-9&])>>?(?!=)\s*\S+)",
    re.IGNORECASE,
)
NEGATION_RE = re.compile(
    r"(?:\b(?:do\s+not|don't|never|deny|reject|cancel|no|refuse|without)\b|하지\s*말|하지\s*마|거부|취소|금지|안\s*돼|아니)",
    re.IGNORECASE,
)
RESET_INTENT_RE = re.compile(
    r"(?:\b(?:reset\s+(?:the\s+)?hive|hive\s+reset|clear\s+(?:the\s+)?hive)\b|하이브\s*초기화|hive\s*초기화|전체\s*초기화)",
    re.IGNORECASE,
)
APPROVE_ONE_TIME_RE = re.compile(
    r"(?:\bone[- ]?time\b|\bonce\b|이번\s*1회|1회만|한\s*번만|한번만)",
    re.IGNORECASE,
)
APPROVE_SESSION_RE = re.compile(
    r"(?:\bat\s+this\s+session\b|\bfor\s+this\s+session\b|\bthis\s+session\b|이\s*세션\s*동안|이번\s*세션\s*동안|세션\s*허용)",
    re.IGNORECASE,
)
RESET_DONE_CLAIM_RE = re.compile(
    r"(?:하이브(?:가|를)?\s*초기화\s*(?:완료|했습니다|되었습니다)|\bhive\s+(?:has\s+been\s+)?reset\s*(?:complete|successfully|done))",
    re.IGNORECASE,
)


def _strip_quoted(text: str) -> str:
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is None:
            if ch in ('"', "'"):
                quote = ch
                out.append(" ")
            else:
                out.append(ch)
        else:
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                i += 1
            elif ch == quote:
                quote = None
        i += 1
    return "".join(out)


def _get_db_path() -> Path:
    h = _load_db_helpers()
    data_dir = h["get_default_data_dir"]()
    db_path = h["db_path_for_dir"](data_dir)
    if not db_path.exists() or db_path.stat().st_size == 0:
        h["init_db"](db_path)
    return db_path


def _persist_active_conversation_id(payload: dict[str, Any]) -> None:
    conv = str(payload.get("conversationId") or "").strip()
    if not conv:
        return
    h = _load_db_helpers()
    db_path = _get_db_path()
    conn = h["connect_db"](db_path)
    try:
        if h["get_hive_meta"](conn, "active_conversation_id", "") != conv:
            h["set_hive_meta"](conn, "active_conversation_id", conv)
    finally:
        conn.close()


def _extract_path(args: dict[str, Any]) -> str:
    for key in ("Path", "path", "TargetFile", "targetFile", "file_path", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_cmd(args: dict[str, Any]) -> str:
    for key in ("CommandLine", "commandLine", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_mcp_tool(tool_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tn = tool_name.lower()
    if tn == "call_mcp_tool":
        raw_inner = args.get("ToolName") if "ToolName" in args else args.get("toolName")
        if not isinstance(raw_inner, str) or not raw_inner.strip():
            raise ValueError("call_mcp_tool requires a non-empty string ToolName.")
        raw_inner_args = args.get("Arguments") if "Arguments" in args else args.get("arguments")
        if raw_inner_args is not None and not isinstance(raw_inner_args, dict):
            raise ValueError("call_mcp_tool Arguments must be an object.")
        return raw_inner.strip().lower(), (raw_inner_args if raw_inner_args is not None else {})
    return tn, args


def _touches_protected_path(path_str: str) -> bool:
    if not path_str:
        return False
    norm = path_str.replace("\\", "/").lower()
    if any(m in norm for m in PROTECTED_MARKERS):
        return True
    if "/agora/backups/" in norm or norm.endswith("/agora/hooks.json"):
        return True
    return False


def _handle_session_start(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        "[Agora Active] Use Agora MCP tools for Hive/Cluster/Team/N-way orchestration. "
                        "Hive resets ALWAYS require explicit user approval (One time or At this session). "
                        "Never silently substitute disconnected model providers."
                    )
                }
            }
        ]
    }


def _handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    invocation_num = int(payload.get("invocationNum") or 0)
    if invocation_num != 0:
        return {}
    db_path = _existing_db_path()
    if db_path is None:
        return {}
    conv = str(payload.get("conversationId") or "default")
    user_input = str(payload.get("lastUserInput") or "")
    h = _load_db_helpers()
    conn = h["connect_db"](db_path)
    notices: list[str] = []
    try:
        status = h["get_active_grant_status"](conn, conv)
        pending = [r for r in status.get("pending_requests") or [] if r.get("conversation_id") == conv]
        if pending and user_input.strip():
            unquoted = _strip_quoted(user_input)
            if not NEGATION_RE.search(unquoted):
                req_id = str(pending[0]["request_id"])
                if APPROVE_SESSION_RE.search(unquoted):
                    h["resolve_reset_request"](conn, req_id, "session", granted_via="headless_chat_verified")
                    notices.append(f"Verified user grant for Hive reset {req_id}: scope=session (At this session).")
                    pending = []
                elif APPROVE_ONE_TIME_RE.search(unquoted):
                    h["resolve_reset_request"](conn, req_id, "one_time", granted_via="headless_chat_verified")
                    notices.append(f"Verified user grant for Hive reset {req_id}: scope=one_time (One time).")
                    pending = []
        if pending:
            notices.append(
                f"Pending Hive Reset request ({pending[0]['request_id']}): awaiting explicit user One time / At this session approval."
            )
    finally:
        conn.close()

    if not notices:
        return {}
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "[Agora Enforcer] " + " | ".join(notices)
                }
            }
        ]
    }


def _handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {
            "decision": "deny",
            "reason": "AGORA ENFORCER: Invalid PreToolUse toolCall.",
        }
    raw_name = tool_call.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return {
            "decision": "deny",
            "reason": "AGORA ENFORCER: Tool name must be a non-empty string.",
        }
    tool_name = raw_name.strip()
    raw_args = tool_call.get("args")
    if raw_args is not None and not isinstance(raw_args, dict):
        return {
            "decision": "deny",
            "reason": "AGORA ENFORCER: toolCall.args must be an object.",
        }
    args: dict[str, Any] = raw_args if raw_args is not None else {}
    conv = str(payload.get("conversationId") or "default")
    user_input = str(payload.get("lastUserInput") or "")

    tn_lower = tool_name.lower()
    if tn_lower == "call_mcp_tool" and not isinstance(raw_args, dict):
        return {
            "decision": "deny",
            "reason": "AGORA ENFORCER: call_mcp_tool requires an args object.",
        }

    # 1. Hard block file edits targeting immutable Agora DB / hook / grant paths.
    if tn_lower in ("write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
        target = _extract_path(args)
        if _touches_protected_path(target):
            return {
                "decision": "deny",
                "reason": "AGORA ANTI-TAMPERING: Direct edits to Agora SQLite DB, backups, or hook guards are forbidden.",
            }

    # 2. Hard block shell mutations targeting Agora DB / hook / backup paths.
    #    Match against raw command (not quote-stripped) so `python -c "...sqlite3..."`
    #    and `sqlite3 agora.sqlite3 "DELETE ..."` cannot bypass the check.
    if tn_lower == "run_command":
        cmd = _extract_cmd(args)
        cmd_norm = cmd.replace("\\", "/").lower()
        if any(m in cmd_norm for m in PROTECTED_MARKERS) and MUTATING_SHELL_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": "AGORA ANTI-TAMPERING: Shell mutation against Agora DB/hooks/backups/grants is forbidden.",
            }

    # 3. Block LLM access to app-only MCP tools + enforce CEO/Hive Reset gates.
    try:
        inner_name, inner_args = _resolve_mcp_tool(tool_name, args)
    except ValueError as exc:
        return {
            "decision": "deny",
            "reason": f"AGORA ENFORCER: {exc}",
        }
    if inner_name.startswith("agora_app_") or inner_name.endswith("__agora_app_sync") or "__agora_app_" in inner_name:
        return {
            "decision": "deny",
            "reason": f"AGORA ACCESS CONTROL: '{inner_name}' is UI app-only and cannot be called by a model.",
        }

    if inner_name == "agora_expert_decision_resolve" or inner_name.endswith("__agora_expert_decision_resolve"):
        return {
            "decision": "force_ask",
            "reason": "CEO decision resolution requires explicit user confirmation (approve in Agora UI or confirm this call).",
        }

    if inner_name == "agora_hive_reset" or inner_name.endswith("__agora_hive_reset"):
        if inner_args.get("confirm_request_only"):
            return {"decision": "allow"}
        h = _load_db_helpers()
        db_path = _get_db_path()
        conn = h["connect_db"](db_path)
        try:
            st = h["get_active_grant_status"](conn, conv)
        finally:
            conn.close()
        if st["mode"] in ("one_time", "session"):
            return {"decision": "allow"}
        unquoted = _strip_quoted(user_input)
        if unquoted and RESET_INTENT_RE.search(unquoted) and not NEGATION_RE.search(unquoted):
            return {
                "decision": "force_ask",
                "reason": (
                    "Hive Reset requires explicit user permission (One time or At this session). "
                    "Approve here or via the Agora UI banner."
                ),
            }
        return {
            "decision": "deny",
            "reason": (
                "HIVE RESET BLOCKED: No active One time / At this session grant. "
                "Create a ticket with confirm_request_only=true and request explicit user approval first."
            ),
        }

    return {"decision": "allow"}


def _handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    return {}


def _handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("continuationActive"):
        return {"decision": "stop"}
    db_path = _existing_db_path()
    if db_path is None:
        return {"decision": "stop"}
    conv = str(payload.get("conversationId") or "default")
    transcript_path = str(payload.get("transcriptPath") or "")
    h = _load_db_helpers()
    conn = h["connect_db"](db_path)
    try:
        st = h["get_active_grant_status"](conn, conv)
        pending = [r for r in st.get("pending_requests") or [] if r.get("conversation_id") == conv]
    finally:
        conn.close()
    if not pending or not transcript_path or not Path(transcript_path).is_file():
        return {"decision": "stop"}
    try:
        lines = Path(transcript_path).read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        latest = ""
        for line in reversed(lines):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("role") == "assistant" or rec.get("type") == "PLANNER_RESPONSE":
                c = rec.get("content")
                if isinstance(c, str) and c.strip():
                    latest = c
                    break
        if latest and RESET_DONE_CLAIM_RE.search(latest):
            return {
                "decision": "continue",
                "reason": (
                    f"Hive Reset request {pending[0]['request_id']} is still PENDING approval. "
                    "Do not claim the Hive was reset until the user approves and execution returns RESET_COMPLETE."
                ),
            }
    except OSError:
        pass
    return {"decision": "stop"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}

    event = str(payload.get("hookEventName") or "")
    try:
        if event in ("SessionStart", "PreToolUse"):
            _persist_active_conversation_id(payload)
        if event == "SessionStart":
            out = _handle_session_start(payload)
        elif event == "PreInvocation":
            out = _handle_pre_invocation(payload)
        elif event == "PreToolUse":
            out = _handle_pre_tool_use(payload)
        elif event == "PostToolUse":
            out = _handle_post_tool_use(payload)
        elif event == "Stop":
            out = _handle_stop(payload)
        else:
            out = {}
    except Exception as exc:
        # Fail-closed for PreToolUse; fail-open for non-PreToolUse lifecycle events.
        out = (
            {"decision": "deny", "reason": f"AGORA ENFORCER FAIL-CLOSED: {exc}"}
            if event == "PreToolUse"
            else {}
        )

    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

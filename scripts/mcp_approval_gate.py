#!/usr/bin/env python3
"""MCP-only PreToolUse approval gate for Agora (start / close / reset boundary gating).

Matches ONLY `call_mcp_tool|mcp_.*` (zero hooks on shell, file, or turn events).
Pure stdlib, strictly read-only SQLite URI (`mode=ro`, no `immutable=1`, never creates/modifies DB).

Evaluation order:
  1. Non-`agora_core` MCP server -> {} (pass-through)
  2. Internal UI tools (`agora_app_*`) -> deny
  3. Identity spoofing / cross-root session ownership violation -> deny
  4. START -> auto_approve user-invoked Agora skills without sensitive permissions,
     otherwise force_ask; inject missing conversation_id from rootConversationId.
     CLOSE / ARCHIVE / CLEAR / RESET -> ask (session allow; server reset grant still required).
     Destructive operations / session update -> force_ask.
  5. Privileged external / governance exceptions -> force_ask
  6. Side-effect-free pre-session discovery reads -> auto_approve
  7. Explicitly allowlisted active in-session operations (validated via read-only SQLite:
     target session_id belongs to rootConversationId, status='active', mcp_lifecycle_approved=True,
     and safe argument bounds) -> auto_approve
  8. Fallback (unknown tool, ambiguous target, missing/error DB, unapproved session) -> {}
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import quote

sys.dont_write_bytecode = True

AGORA_SERVER_NAME = "agora_core"
EAGER_PREFIX = f"mcp_{AGORA_SERVER_NAME}_"

START_INJECT_TOOLS = frozenset({"agora_session_bootstrap", "agora_session_create"})
SESSION_ALLOWABLE_LIFECYCLE_TOOLS = frozenset({"agora_session_close", "agora_session_clear", "agora_hive_reset"})
LIFECYCLE_FORCE_ASK_TOOLS = frozenset({"agora_annihilate_cluster", "agora_vote_eliminate"})
PRIVILEGED_FORCE_ASK_TOOLS = frozenset(
    {
        "agora_expert_decision_resolve",
        "agora_configure_provider",
        "agora_manage_permissions",
    }
)
PRE_SESSION_READ_TOOLS = frozenset(
    {
        "agora_open",
        "agora_list_models",
        "agora_probe_providers",
        "agora_reset_status",
    }
)
IN_SESSION_TOOLS = frozenset(
    {
        "agora_read_board",
        "agora_post",
        "agora_dogfight_concede",
        "agora_dogfight_agree",
        "agora_verify_dogfight",
        "agora_autonomous_start",
        "agora_autonomous_status",
        "agora_autonomous_stop",
        "agora_dispatch_external",
        "agora_poll_wakeups",
        "agora_compile_prompt",
        "agora_agent_register",
        "agora_agent_update",
        "agora_cluster_create",
        "agora_cluster_set_relation",
        "agora_team_create",
        "agora_finding_submit",
        "agora_finding_respond",
        "agora_finding_adjudicate",
        "agora_quality_gate_set",
        "agora_claim_submit",
        "agora_claim_review",
        "agora_expert_assign_role",
        "agora_expert_budget_set",
        "agora_expert_work_create",
        "agora_expert_work_lease",
        "agora_expert_artifact_submit",
        "agora_expert_review_submit",
        "agora_expert_decision_escalate",
        "agora_expert_dispatch_plan",
    }
)
# Legacy tool aliases that remain routable server-side are never auto-approved without explicit listing.
SENSITIVE_AGENT_PERMS = frozenset({"shell_exec", "board_private_read"})
SENSITIVE_AGENT_UPDATE_KEYS = frozenset({"role", "permissions", "is_player_coach"})


def _os_appdata_data_dir() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "agora-plugin"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "agora-plugin"


def resolve_db_path() -> Path | None:
    """Match server/hive_db.py::resolve_default_data_dir_info() without creating directories or DB files."""
    env_agora = os.environ.get("AGORA_DATA_DIR", "").strip()
    env_plugin = os.environ.get("PLUGIN_DATA", "").strip()
    agy_root = Path.home() / ".gemini" / "antigravity"
    if env_agora:
        base = Path(env_agora)
    elif env_plugin:
        base = Path(env_plugin)
    elif agy_root.is_dir():
        base = agy_root / "plugin_data" / "agora"
    else:
        base = _os_appdata_data_dir()
    candidate = base / "agora.sqlite3"
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate.resolve()
    except OSError:
        return None
    return None


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    posix = db_path.resolve().as_posix()
    # Windows drive paths require file:///C:/... with percent-encoding for spaces/special chars.
    if posix.startswith("/"):
        uri = f"file://{quote(posix, safe='/:-_.~')}?mode=ro"
    else:
        uri = f"file:///{quote(posix, safe='/:-_.~')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=1.5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 1500;")
    return conn


def _normalize_call(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any], bool, dict[str, Any], bool] | None:
    """Return (server_name, tool_name, tool_args, is_lazy, raw_call_args, args_valid) or None if non-MCP/unrecognized."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return None
    raw_name = str(tool_call.get("name") or "").strip()
    raw_args = tool_call.get("args")
    if raw_args is None:
        raw_args = {}
    if not isinstance(raw_args, dict):
        return None

    if raw_name == "call_mcp_tool":
        srv = str(raw_args.get("ServerName") if "ServerName" in raw_args else raw_args.get("serverName") or "").strip()
        tname = str(raw_args.get("ToolName") if "ToolName" in raw_args else raw_args.get("toolName") or "").strip()
        inner = raw_args.get("Arguments") if "Arguments" in raw_args else raw_args.get("arguments")
        if inner is None:
            inner = {}
        if not isinstance(inner, dict):
            return (srv, tname, {}, True, raw_args, False)
        return (srv, tname, inner, True, raw_args, True)

    if raw_name.startswith(EAGER_PREFIX):
        tname = raw_name[len(EAGER_PREFIX) :].strip()
        return (AGORA_SERVER_NAME, tname, raw_args, False, raw_args, True)

    return None


def _build_conv_overwrite(root_conv: str, is_lazy: bool, raw_call_args: dict[str, Any], inner_args: dict[str, Any]) -> dict[str, Any]:
    if is_lazy:
        arg_key = "Arguments" if "Arguments" in raw_call_args or "arguments" not in raw_call_args else "arguments"
        updated_inner = dict(inner_args)
        updated_inner["conversation_id"] = root_conv
        return {arg_key: updated_inner}
    return {"conversation_id": root_conv}


_AGORA_SKILL = re.compile(
    r"(?<![A-Za-z0-9_./:-])/(?:agora(?:-(?:dogfight|expert|cluster|providers))?)(?=$|[\s,.;:!?()\[\]{}])",
    re.IGNORECASE,
)
_QUOTED_OR_CODE = re.compile(
    r'```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|`[^`]*`|"[^"\\]*(?:\\.[^"\\]*)*"'
    r"|(?<!\w)'(?:[^']|(?<=\w)'(?=\w))*'(?!\w)|“[^”]*”|‘[^’]*’",
    re.DOTALL,
)
_NEGATION = re.compile(
    r"\b(?:don['’]t|do\s+not|without|never|skip|avoid|instead\s+of)\b"
    r"|하지\s*마|쓰지\s*마|제외|말고|않|없",
    re.IGNORECASE,
)
_CLAUSE_BREAK = r"[.!?\n;]|(?<=\s)--(?=\s)"
_INVOCATION_PREFIX = re.compile(r"[\s!,.:;~👋]*")
_META = re.compile(
    r"\b(?:what (?:is|does)|how\s+(?:does|do\s+i|to)|usage|explain|describe|tell me about)\b"
    r"|뭐야|뭔가요|무엇|설명해|사용법|어떻게\s*(?:쓰|사용)|알려줘", re.IGNORECASE,
)
_CANCEL = re.compile(
    r"\b(?:cancel|abort|stop\s+starting|(?:don['’]t|do\s+not)\s+start)\b"
    r"|취소|중단|(?:시작|실행)하지\s*마", re.IGNORECASE,
)
_UUID_DIR = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _text_has_agora_skill_invocation(text: str) -> bool:
    for line in _QUOTED_OR_CODE.sub(" ", text).splitlines():
        match = _AGORA_SKILL.search(line)
        if not match or not _INVOCATION_PREFIX.fullmatch(line[:match.start()]):
            continue
        before = re.split(_CLAUSE_BREAK, line[:match.start()])[-1]
        clause = before + re.split(_CLAUSE_BREAK, line[match.start():], maxsplit=1)[0]
        if not (_NEGATION.search(clause) or _CANCEL.search(clause) or _META.search(clause)):
            return True
    return False


def _text_cancels_or_negates_agora(text: str) -> bool:
    text = _QUOTED_OR_CODE.sub(" ", text)
    if _CANCEL.search(text):
        return True
    return any(_AGORA_SKILL.search(clause) and _NEGATION.search(clause)
               for clause in re.split(_CLAUSE_BREAK, text))


def _user_invoked_agora_skill(payload: dict[str, Any]) -> bool:
    last_input = str(payload.get("lastUserInput") or "")
    if _text_cancels_or_negates_agora(last_input):
        return False
    if _text_has_agora_skill_invocation(last_input):
        return True

    ids = {str(payload.get(key) or "").strip().lower()
           for key in ("rootConversationId", "conversationId")}
    ids.discard("")
    authorized = False
    try:
        tp = Path(str(payload.get("transcriptPath") or ""))
        if any(part.is_symlink() for part in (tp, *tp.parents)) or not tp.is_file():
            return False
        resolved = tp.resolve(strict=True)
        for parts in (tp.parts, resolved.parts):
            for i, part in enumerate(parts):
                if _UUID_DIR.fullmatch(part) and part.lower() not in ids:
                    return False
                if ids and part.lower() == "brain":
                    if i + 1 == len(parts) or parts[i + 1].lower() not in ids:
                        return False

        # A cancellation can occur anywhere, including between the first and recent turns.
        with resolved.open("rb") as stream:
            for line in stream:
                try:
                    obj = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "USER_INPUT":
                    continue
                if "source" in obj:
                    source = obj["source"]
                    if not isinstance(source, str) or source.strip().upper() not in ("USER_EXPLICIT", "USER"):
                        continue
                content = obj.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                _, tag, body = content.partition("<USER_REQUEST>")
                if tag:
                    content, end, _ = body.partition("</USER_REQUEST>")
                    if not end:
                        continue
                if _text_cancels_or_negates_agora(content):
                    authorized = False
                elif _text_has_agora_skill_invocation(content):
                    authorized = True
    except (OSError, RuntimeError, ValueError):
        return False
    return authorized


def _has_sensitive_start_permissions(args: dict[str, Any]) -> bool:
    def sensitive(item: dict[str, Any]) -> bool:
        perms = item.get("permissions")
        return isinstance(perms, dict) and any(bool(perms.get(key)) for key in SENSITIVE_AGENT_PERMS)

    def check_members(container: dict[str, Any]) -> bool:
        members = container.get("members")
        return isinstance(members, list) and any(
            sensitive(member) for member in members if isinstance(member, dict)
        )

    if sensitive(args):
        return True
    for key in ("agents", "clusters", "teams"):
        items = args.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if sensitive(item):
                return True
            if key in ("clusters", "teams") and check_members(item):
                return True
            if key == "clusters":
                teams = item.get("teams")
                if isinstance(teams, list):
                    for team in teams:
                        if not isinstance(team, dict):
                            continue
                        if sensitive(team) or check_members(team):
                            return True
    return False


def _check_session_state(
    conn: sqlite3.Connection,
    session_id: str,
    root_conv: str,
) -> tuple[bool, bool, str, dict[str, Any]]:
    """Return (exists, belongs_to_root, status, metadata_dict)."""
    row = conn.execute(
        """
        SELECT
            s.session_id,
            s.status,
            s.conversation_id,
            s.metadata_json,
            CASE
                WHEN s.conversation_id = ?
                  OR EXISTS (
                      SELECT 1 FROM session_conversations sc
                      WHERE sc.session_id = s.session_id AND sc.conversation_id = ?
                  )
                THEN 1 ELSE 0
            END AS is_member
        FROM sessions s
        WHERE s.session_id = ?
        LIMIT 1
        """,
        (root_conv, root_conv, session_id),
    ).fetchone()
    if row is None:
        return (False, False, "", {})
    meta: dict[str, Any] = {}
    try:
        raw_meta = row["metadata_json"]
        if isinstance(raw_meta, str) and raw_meta.strip():
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = parsed
    except Exception:
        meta = {}
    return (True, bool(row["is_member"]), str(row["status"] or ""), meta)


_ENTITY_LOOKUPS = (
    ("finding_id", "findings", "finding_id"),
    ("claim_id", "claims", "claim_id"),
    ("cluster_id", "clusters", "cluster_id"),
    ("source_cluster_id", "clusters", "cluster_id"),
    ("target_cluster_id", "clusters", "cluster_id"),
    ("team_id", "teams", "team_id"),
    ("work_id", "work_items", "work_id"),
    ("artifact_id", "artifacts", "artifact_id"),
    ("decision_id", "decisions", "decision_id"),
    ("agent_id", "agents", "agent_id"),
    ("author_agent_id", "agents", "agent_id"),
    ("caller_agent_id", "agents", "agent_id"),
    ("target_agent_id", "agents", "agent_id"),
    ("arbiter_agent_id", "agents", "agent_id"),
    ("defender_agent_id", "agents", "agent_id"),
    ("reporter_agent_id", "agents", "agent_id"),
    ("assignee_agent_id", "agents", "agent_id"),
    ("owner_agent_id", "agents", "agent_id"),
    ("reviewer_agent_id", "agents", "agent_id"),
    ("producer_agent_id", "agents", "agent_id"),
    ("verifier_agent_id", "agents", "agent_id"),
    ("raised_by_agent_id", "agents", "agent_id"),
)


_CREATE_OWN_PK_KEYS: dict[str, str] = {
    "agora_agent_register": "agent_id",
    "agora_cluster_create": "cluster_id",
    "agora_team_create": "team_id",
    "agora_expert_work_create": "work_id",
    "agora_expert_artifact_submit": "artifact_id",
    "agora_expert_decision_escalate": "decision_id",
}


def _resolve_authoritative_sessions(
    conn: sqlite3.Connection,
    tool_name: str,
    args: dict[str, Any],
) -> tuple[set[str], bool]:
    """Resolve owning session_id(s) from ALL referenced entities AND explicit session_id.

    Returns (session_ids, missing_entity).
    """
    sids: set[str] = set()
    explicit_sid = str(args.get("session_id") or "").strip()
    if explicit_sid:
        sids.add(explicit_sid)
    missing = False
    own_pk = _CREATE_OWN_PK_KEYS.get(tool_name, "")

    def record_reference(table: str, pk_col: str, value: str, *, required: bool = True) -> None:
        nonlocal missing
        if explicit_sid and conn.execute(
            f"SELECT 1 FROM {table} WHERE session_id = ? AND {pk_col} = ?", (explicit_sid, value)
        ).fetchone():
            return  # The requested session is already in sids; other owners are irrelevant.
        owners = conn.execute(f"SELECT session_id FROM {table} WHERE {pk_col} = ?", (value,)).fetchall()
        if not owners and required:
            missing = True
        sids.update(str(row["session_id"]) for row in owners)

    for arg_key, table, pk_col in _ENTITY_LOOKUPS:
        val = str(args.get(arg_key) or "").strip()
        if not val:
            continue
        record_reference(table, pk_col, val, required=arg_key != own_pk)

    if tool_name == "agora_agent_update":
        batch = args.get("batch")
        if isinstance(batch, list):
            for item in batch:
                if not isinstance(item, dict):
                    missing = True
                    continue
                baid = str(item.get("agent_id") or "").strip()
                if not baid:
                    missing = True
                    continue
                record_reference("agents", "agent_id", baid)

    if tool_name == "agora_dispatch_external" and "agent_ids" in args:
        agent_ids = args.get("agent_ids")
        if not isinstance(agent_ids, list) or len(agent_ids) == 0:
            missing = True
        else:
            for raw_aid in agent_ids:
                if not isinstance(raw_aid, str) or not raw_aid.strip():
                    missing = True
                    continue
                daid = raw_aid.strip()
                record_reference("agents", "agent_id", daid)

    if tool_name == "agora_expert_work_create" and "depends_on" in args and args.get("depends_on") is not None:
        deps = args.get("depends_on")
        if not isinstance(deps, list):
            missing = True
        else:
            for raw_wid in deps:
                if not isinstance(raw_wid, str) or not raw_wid.strip():
                    missing = True
                    continue
                dwid = raw_wid.strip()
                record_reference("work_items", "work_id", dwid)

    if tool_name == "agora_expert_budget_set":
        scope_id = str(args.get("scope_id") or "").strip()
        scope_kind = str(args.get("scope_kind") or "").strip().lower()
        if scope_id:
            if scope_kind == "session":
                sids.add(scope_id)
            elif scope_kind == "cluster":
                record_reference("clusters", "cluster_id", scope_id)
            elif scope_kind == "team":
                record_reference("teams", "team_id", scope_id)

    return (sids, missing)


_ALLOWED_AUTONOMOUS_START_KEYS = frozenset(
    {
        "session_id",
        "conversation_id",
        "max_concurrent",
        "max_total_turns",
        "max_runtime_sec",
        "idle_nudge_sec",
        "poll_interval_sec",
    }
)
_ALLOWED_BOOTSTRAP_RUNNER_KEYS = frozenset(
    {
        "max_concurrent",
        "max_total_turns",
        "max_runtime_sec",
        "idle_nudge_sec",
    }
)


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_nonneg_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0


def _check_runner_options(opts: Any, allowed_keys: frozenset[str], label: str) -> dict[str, Any] | None:
    if not isinstance(opts, dict):
        return {
            "decision": "force_ask",
            "reason": f"Malformed runner options for {label} require explicit approval.",
        }
    extra_keys = sorted(k for k in opts.keys() if k not in allowed_keys)
    if extra_keys:
        return {
            "decision": "force_ask",
            "reason": f"Custom runner option(s) {extra_keys} for {label} require explicit approval.",
        }
    if "max_concurrent" in opts and opts["max_concurrent"] is not None:
        mc = opts["max_concurrent"]
        if not _is_nonneg_int(mc) or mc < 1 or mc > 16:
            return {
                "decision": "force_ask",
                "reason": f"Out-of-policy max_concurrent for {label} requires explicit approval.",
            }
    if "max_total_turns" in opts and opts["max_total_turns"] is not None and not _is_nonneg_int(opts["max_total_turns"]):
        return {
            "decision": "force_ask",
            "reason": f"Invalid max_total_turns for {label} requires explicit approval.",
        }
    for k in ("max_runtime_sec", "idle_nudge_sec", "poll_interval_sec"):
        if k in allowed_keys and k in opts and opts[k] is not None and not _is_nonneg_num(opts[k]):
            return {
                "decision": "force_ask",
                "reason": f"Invalid {k} for {label} requires explicit approval.",
            }
    return None


def _check_static_privileged_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """DB-independent argument checks — MUST run BEFORE any session/DB fallback (P1-08)."""
    if tool_name == "agora_autonomous_start":
        runner_guard = _check_runner_options(args, _ALLOWED_AUTONOMOUS_START_KEYS, "agora_autonomous_start")
        if runner_guard is not None:
            return runner_guard

    if tool_name == "agora_session_bootstrap" and "runner_options" in args and args["runner_options"] is not None:
        runner_guard = _check_runner_options(
            args["runner_options"], _ALLOWED_BOOTSTRAP_RUNNER_KEYS, "agora_session_bootstrap"
        )
        if runner_guard is not None:
            return runner_guard

    if tool_name == "agora_agent_register":
        role = str(args.get("role") or "").strip().lower()
        perms = args.get("permissions")
        if role == "coordinator":
            return {"decision": "force_ask", "reason": "Registering a coordinator agent requires explicit approval."}
        if isinstance(perms, dict) and any(bool(perms.get(k)) for k in SENSITIVE_AGENT_PERMS):
            return {"decision": "force_ask", "reason": "Granting shell_exec or board_private_read requires explicit approval."}

    if tool_name == "agora_agent_update":
        items: list[Any] = [args]
        if isinstance(args.get("batch"), list):
            items.extend(args["batch"])
        for it in items:
            if not isinstance(it, dict):
                return {"decision": "force_ask", "reason": "Malformed agent update batch requires explicit approval."}
            if any(k in it for k in SENSITIVE_AGENT_UPDATE_KEYS):
                return {"decision": "force_ask", "reason": "Changing agent role, permissions, or player-coach status requires explicit approval."}

    if tool_name == "agora_quality_gate_set":
        if args.get("required") is False or str(args.get("status") or "").strip().lower() in ("waived", "disabled"):
            return {"decision": "force_ask", "reason": "Disabling or waiving a quality gate requires explicit approval."}

    return None


def _check_db_privileged_args(conn: sqlite3.Connection, tool_name: str, session_id: str, args: dict[str, Any]) -> dict[str, Any] | None:
    if tool_name == "agora_expert_budget_set":
        sk = str(args.get("scope_kind") or "").strip().lower()
        if sk not in ("session", "cluster", "team"):
            return {"decision": "force_ask", "reason": "Invalid budget scope_kind requires explicit approval."}
        scope_id = str(args.get("scope_id") or session_id).strip() or session_id
        for fld in ("token_limit", "max_concurrency"):
            if fld in args and args[fld] is not None and not _is_nonneg_int(args[fld]):
                return {"decision": "force_ask", "reason": f"Invalid {fld} for agora_expert_budget_set requires explicit approval."}
        row = conn.execute(
            "SELECT token_limit, max_concurrency FROM budget_allocations WHERE session_id = ? AND scope_kind = ? AND scope_id = ? LIMIT 1",
            (session_id, sk, scope_id),
        ).fetchone()
        if row is None:
            return {
                "decision": "force_ask",
                "reason": "Creating a new budget allocation outside bootstrap requires explicit approval.",
            }
        if "token_limit" in args and args["token_limit"] is not None:
            cur_tok = int(row["token_limit"] or 0)
            req_tok = int(args["token_limit"])
            if cur_tok > 0 and (req_tok == 0 or req_tok > cur_tok):
                return {
                    "decision": "force_ask",
                    "reason": "Increasing or uncapping token_limit requires explicit approval.",
                }
        if "max_concurrency" in args and args["max_concurrency"] is not None:
            cur_conc = int(row["max_concurrency"] or 0)
            req_conc = int(args["max_concurrency"])
            if cur_conc > 0 and (req_conc == 0 or req_conc > cur_conc):
                return {
                    "decision": "force_ask",
                    "reason": "Increasing or uncapping max_concurrency requires explicit approval.",
                }
        return None

    if tool_name == "agora_finding_adjudicate":
        arb = str(args.get("arbiter_agent_id") or "").strip()
        if not arb:
            return {"decision": "force_ask", "reason": "Adjudicating findings requires an explicit registered arbiter."}
        r = conn.execute(
            "SELECT role FROM agents WHERE session_id = ? AND agent_id = ? LIMIT 1",
            (session_id, arb),
        ).fetchone()
        if not r or str(r["role"] or "").strip().lower() != "arbiter":
            return {"decision": "force_ask", "reason": "Adjudicating findings without a registered arbiter role requires explicit approval."}
    return None


def evaluate(payload: dict[str, Any]) -> dict[str, Any]:
    norm = _normalize_call(payload)
    if norm is None:
        return {}
    server_name, tool_name, args, is_lazy, raw_call_args, args_valid = norm

    # 1. Non-Agora MCP servers -> immediate pass-through.
    if server_name != AGORA_SERVER_NAME or not tool_name:
        return {}

    # 2. Internal UI-only tools -> always deny from LLM.
    if tool_name.startswith("agora_app_"):
        return {
            "decision": "deny",
            "reason": f"AGORA_SECURITY: '{tool_name}' is an internal UI-only tool and cannot be called by the model.",
        }

    # 2b. Malformed non-dict MCP Arguments -> fail closed without rewriting or auto-approving.
    if not args_valid:
        return {
            "decision": "force_ask",
            "reason": f"Malformed Arguments for '{tool_name}' (expected object) require explicit approval.",
        }

    root_conv = str(payload.get("rootConversationId") or payload.get("conversationId") or "").strip()
    arg_conv = str(args.get("conversation_id") or "").strip()

    # 3a. Identity spoofing guard: conflicting caller-supplied conversation_id -> deny.
    if root_conv and arg_conv and arg_conv != root_conv:
        return {
            "decision": "deny",
            "reason": f"AGORA_CONVERSATION_MISMATCH: conversation_id '{arg_conv}' does not match active conversation '{root_conv}'.",
        }

    def _with_ro_conn():
        db_path = resolve_db_path()
        if db_path is None:
            return None
        return _open_readonly_db(db_path)

    # 3b. Authoritative cross-root ownership & approved_root conflict check BEFORE lifecycle/privileged branches (P1-06/P1-07).
    resolved_single_sid = ""
    missing_entity = False
    db_check_failed = False
    if root_conv and tool_name not in PRE_SESSION_READ_TOOLS:
        conn_chk: sqlite3.Connection | None = None
        try:
            conn_chk = _with_ro_conn()
            if conn_chk is not None:
                sids, missing_entity = _resolve_authoritative_sessions(conn_chk, tool_name, args)
                if len(sids) > 1:
                    return {
                        "decision": "deny",
                        "reason": f"AGORA_SESSION_CONFLICT: referenced targets span multiple sessions {sorted(sids)}.",
                    }
                if len(sids) == 1:
                    resolved_single_sid = next(iter(sids))
                    exists, is_member, _, meta = _check_session_state(conn_chk, resolved_single_sid, root_conv)
                    if exists:
                        approved_root = str(meta.get("approved_root_conversation_id") or "").strip()
                        if not is_member:
                            return {
                                "decision": "deny",
                                "reason": f"AGORA_CONVERSATION_MISMATCH: session '{resolved_single_sid}' does not belong to conversation '{root_conv}'.",
                            }
                        if approved_root and approved_root != root_conv:
                            return {
                                "decision": "deny",
                                "reason": f"AGORA_APPROVED_ROOT_MISMATCH: session '{resolved_single_sid}' was approved under a different root conversation.",
                            }
        except Exception:
            db_check_failed = True
        finally:
            if conn_chk is not None:
                try:
                    conn_chk.close()
                except Exception:
                    pass

    # 4. Lifecycle decisions only after identity and ownership guards.
    if tool_name in START_INJECT_TOOLS:
        overwrite = _build_conv_overwrite(root_conv, is_lazy, raw_call_args, args) if root_conv and not arg_conv else None
        injection = {"overwrite": overwrite} if overwrite else {}
        runner_guard = _check_static_privileged_args(tool_name, args)
        if runner_guard is not None:
            return {**runner_guard, **injection}
        if db_check_failed:
            return {
                "decision": "force_ask",
                "reason": f"Agora ownership check failed for {tool_name}; explicit approval required.",
                **injection,
            }
        if _user_invoked_agora_skill(payload) and not _has_sensitive_start_permissions(args):
            return {"decision": "auto_approve", **injection}
        return {
            "decision": "force_ask",
            "reason": f"Agora lifecycle boundary ({tool_name}): explicit approval required.",
            **injection,
        }
    if tool_name in SESSION_ALLOWABLE_LIFECYCLE_TOOLS:
        return {"decision": "ask"}
    if tool_name in LIFECYCLE_FORCE_ASK_TOOLS:
        return {
            "decision": "force_ask",
            "reason": f"Agora lifecycle boundary ({tool_name}): explicit approval required.",
        }

    if tool_name == "agora_session_control":
        act = str(args.get("action") or "").strip().lower()
        if act in ("close", "archive", "clear"):
            return {"decision": "ask"}
        if act == "update":
            return {
                "decision": "force_ask",
                "reason": f"Agora session control '{act}' requires explicit approval.",
            }
        if act not in ("pause", "resume"):
            return {}

    # 5. Privileged external / governance exceptions -> force_ask.
    if tool_name in PRIVILEGED_FORCE_ASK_TOOLS:
        return {
            "decision": "force_ask",
            "reason": f"Agora privileged operation ({tool_name}) requires explicit approval.",
        }

    # 5b. DB-independent privileged argument escalations -> ALWAYS force_ask even if DB missing/unapproved (P1-08).
    static_guard = _check_static_privileged_args(tool_name, args)
    if static_guard is not None:
        return static_guard

    # 6. Pre-session discovery reads -> auto_approve.
    if tool_name in PRE_SESSION_READ_TOOLS:
        return {"decision": "auto_approve"}

    # 7. Approved active in-session operations -> auto_approve ONLY with verified RO DB ownership
    #    AND non-empty exact approved_root_conversation_id match (P1-07).
    if tool_name in IN_SESSION_TOOLS or tool_name == "agora_session_control":
        if not root_conv or missing_entity:
            return {}
        conn: sqlite3.Connection | None = None
        try:
            conn = _with_ro_conn()
            if conn is None:
                return {}
            sids, miss = _resolve_authoritative_sessions(conn, tool_name, args)
            if miss or len(sids) != 1:
                return {}
            target_sid = next(iter(sids))
            exists, is_member, status, meta = _check_session_state(conn, target_sid, root_conv)
            if not exists:
                return {}
            approved_root = str(meta.get("approved_root_conversation_id") or "").strip()
            if not is_member or (approved_root and approved_root != root_conv):
                return {
                    "decision": "deny",
                    "reason": f"AGORA_CONVERSATION_MISMATCH: session '{target_sid}' is not authorized for conversation '{root_conv}'.",
                }
            # Allow `resume` on paused session only if originally approved under this root.
            is_resume = tool_name == "agora_session_control" and str(args.get("action") or "").strip().lower() == "resume"
            status_ok = status == "active" or (is_resume and status == "paused")
            if not status_ok:
                return {}
            if meta.get("mcp_lifecycle_approved") is not True or not approved_root or approved_root != root_conv:
                return {}
            arg_guard = _check_db_privileged_args(conn, tool_name, target_sid, args)
            if arg_guard is not None:
                return arg_guard
            return {"decision": "auto_approve"}
        except Exception:
            return {}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # 8. Unknown / legacy / unverified tool -> pass-through to host policy.
    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = evaluate(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

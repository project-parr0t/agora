"""Multi-provider registry with dynamic model discovery and No-Silent-Fallback enforcement."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any, Callable

from ..expert_system import AUDIT_AUTHORITY_ROLES
from ..hive_db import append_event, connect_db, json_dumps, json_loads, new_id, utc_now, write_transaction
from ..permissions import resolve_effective_permissions
from ..prompt_compiler import compile_agent_prompt
from .agy_native import AgyNativeAdapter
from .base import (
    ProviderAdapter,
    ProviderStatus,
    ProviderTurnResult,
    ProviderUnavailableError,
    redact_diagnostic_text,
)
from .claude_cli_adapter import ClaudeCliAdapter
from .codex_oauth_adapter import CodexOAuthAdapter
from .opencodex_adapter import OpenCodexAdapter

sys.dont_write_bytecode = True


def _check_token_budget(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str | None,
    provider_id: str,
    provider_cfg: dict[str, Any],
) -> tuple[str, int, int] | None:
    """Return ``(scope_label, used, budget)`` if any token budget is reached/exceeded."""
    srow = conn.execute(
        "SELECT token_budget, tokens_used FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if srow:
        s_budget = int(srow["token_budget"] or 0)
        if s_budget > 0:
            s_run_sum = conn.execute(
                "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS s FROM provider_runs WHERE session_id = ?",
                (session_id,),
            ).fetchone()["s"]
            s_used = max(int(srow["tokens_used"] or 0), int(s_run_sum or 0))
            if s_used >= s_budget:
                return f"session:{session_id}", s_used, s_budget

    if cluster_id:
        crow = conn.execute(
            "SELECT token_budget, tokens_used FROM clusters WHERE cluster_id = ? AND session_id = ?",
            (cluster_id, session_id),
        ).fetchone()
        if crow:
            c_budget = int(crow["token_budget"] or 0)
            if c_budget > 0:
                c_run_sum = conn.execute(
                    """
                    SELECT COALESCE(SUM(pr.input_tokens + pr.output_tokens), 0) AS s
                    FROM provider_runs pr
                    JOIN agents a ON a.session_id = pr.session_id AND a.agent_id = pr.agent_id
                    WHERE pr.session_id = ? AND a.cluster_id = ?
                    """,
                    (session_id, cluster_id),
                ).fetchone()["s"]
                c_used = max(int(crow["tokens_used"] or 0), int(c_run_sum or 0))
                if c_used >= c_budget:
                    return f"cluster:{cluster_id}", c_used, c_budget

    p_budget = int(provider_cfg.get("max_total_tokens") or 0)
    if p_budget > 0:
        p_run_sum = conn.execute(
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS s FROM provider_runs WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()["s"]
        p_used = int(p_run_sum or 0)
        if p_used >= p_budget:
            return f"provider:{provider_id}", p_used, p_budget

    return None


def _strict_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or (isinstance(val, float) and not val.is_integer()):
        if isinstance(val, str):
            raise ValueError(f"'{name}' must be an integer, not string.")
        raise ValueError(f"'{name}' must be an integer.")
    return int(val)


def _strict_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"'{name}' must be a boolean (true/false).")
    return val


def _is_fatal_dispatch_error(res: dict[str, Any]) -> bool:
    if res.get("budget_exceeded") or res.get("stale_generation"):
        return True
    err = str(res.get("error") or "")
    fatal_markers = (
        "BUDGET_EXCEEDED",
        "PROVIDER_UNAVAILABLE",
        "MODEL_MISMATCH",
        "Unknown provider",
        "not active on this connection",
        "disabled by user configuration",
        "Use invoke_subagent",
        "DOGFIGHT_CONCLUDED",
        "FIGHTER_ALREADY_SURRENDERED",
        "SESSION_CLOSED",
        "NATIVE_BOARD_TOOLS_UNSUPPORTED",
        "TOOL_DEPTH_EXHAUSTED",
    )
    return any(m in err for m in fatal_markers)


def _scan_visible_posts(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    since_seq: int,
    limit: int,
    *,
    channel: str | None = None,
) -> tuple[list[sqlite3.Row], bool, int]:
    """Scan posts in ordered chunks until `limit` visible rows or end of board."""
    from ..topology import authorize_channel_access

    out: list[sqlite3.Row] = []
    cursor = since_seq
    chunk = max(limit * 2, 40)
    has_more = False
    while True:
        if channel:
            rows = conn.execute(
                "SELECT seq, channel, author_agent_id, author_display, post_type, body, metadata_json "
                "FROM posts WHERE session_id = ? AND channel = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (session_id, channel, cursor, chunk),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT seq, channel, author_agent_id, author_display, post_type, body, metadata_json "
                "FROM posts WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (session_id, cursor, chunk),
            ).fetchall()
        if not rows:
            break
        for r in rows:
            r_seq = int(r["seq"])
            cursor = r_seq
            ok_r, _, _ = authorize_channel_access(conn, session_id, agent_id, "agent", str(r["channel"]), action="read")
            if not ok_r:
                continue
            if len(out) >= limit:
                has_more = True
                break
            out.append(r)
        if has_more or len(rows) < chunk:
            break
    next_cursor = int(out[-1]["seq"]) if out else since_seq
    return out, has_more, next_cursor


def _release_agent_lease(session_id: str, conn: sqlite3.Connection, agent_id: str, lease_id: str, now: str) -> None:
    """Release an agent lease conditionally, restoring working->idle while preserving terminal states."""
    if not lease_id:
        return
    conn.execute(
        """
        UPDATE agents
        SET status = CASE WHEN status = 'working' AND lease_id = ? THEN 'idle' ELSE status END,
            lease_id = CASE WHEN lease_id = ? THEN '' ELSE lease_id END,
            updated_at = ?
        WHERE agent_id = ? AND session_id = ? AND lease_id = ?
        """,
        (lease_id, lease_id, now, agent_id, session_id, lease_id),
    )


def _looks_like_tool_obj(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    name = obj.get("name")
    if isinstance(name, str) and name.strip() and (
        name.strip().startswith("agora_") or "arguments" in obj or "parameters" in obj
    ):
        return True
    fn = obj.get("function")
    if isinstance(fn, dict) and _looks_like_tool_obj(fn):
        return True
    tcs = obj.get("tool_calls")
    if isinstance(tcs, list) and tcs and all(_looks_like_tool_obj(x) for x in tcs):
        return True
    return False


def _is_tool_artifact_text(raw_text: str) -> bool:
    """Classify synthetic tool-completion placeholders and raw/fenced/nested tool-call JSON."""
    s = (raw_text or "").strip()
    if not s:
        return True
    low = s.lower()
    if (low.startswith("[completed ") and "tool action" in low) or "<tool_call" in low or "<|tool_call" in low:
        return True
    check = s
    if check.startswith("```") and check.endswith("```") and len(check) >= 6:
        inner = check[3:-3].strip()
        if inner.lower().startswith(("json", "tool")):
            parts = inner.split(None, 1)
            if len(parts) == 2 and parts[0].lower() in ("json", "tool"):
                inner = parts[1].strip()
        check = inner
    if check.startswith(("{", "[")):
        try:
            parsed = json.loads(check)
        except ValueError:
            return False
        if isinstance(parsed, dict):
            return _looks_like_tool_obj(parsed)
        if isinstance(parsed, list) and parsed:
            return all(_looks_like_tool_obj(x) for x in parsed)
    return False


EXPERT_REVIEWER_ROLES = AUDIT_AUTHORITY_ROLES | frozenset(
    {"team_lead", "cluster_lead", "coordinator"}
)


def _supports_autonomous_board_tools(provider_id: str) -> bool:
    return str(provider_id or "").strip() == "opencodex"


def _resolve_effective_agent_role(conn: sqlite3.Connection, session_id: str, agent_id: str, fallback_role: str) -> str:
    role = str(fallback_role or "worker").strip().lower()
    try:
        ra = conn.execute(
            "SELECT role FROM role_assignments WHERE session_id = ? AND agent_id = ? LIMIT 1",
            (session_id, agent_id),
        ).fetchone()
        if ra and ra["role"]:
            role = str(ra["role"]).strip().lower()
    except sqlite3.OperationalError:
        pass
    return role


def _build_agora_board_tools(
    db_path: Path,
    session_id: str,
    agent_id: str,
    cluster_id: str | None,
    is_dogfight: bool,
    *,
    is_expert: bool = False,
    agent_role: str = "worker",
    expected_generation: int | None = None,
    expected_lease_id: str | None = None,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[list[dict[str, Any]], Callable[[str, dict[str, Any]], str], list[dict[str, Any]]]:
    """Build native Agora board/dogfight function tools for external agents (server-bound identity)."""
    recorded_actions: list[dict[str, Any]] = []
    norm_role = str(agent_role or "worker").strip().lower()
    can_review_expert = norm_role in EXPERT_REVIEWER_ROLES
    chan_hint = f"'#public' or '#cluster:{cluster_id}'" if cluster_id else "'#public'"
    post_desc = (
        (
            f"Post a message to {chan_hint}. Use '#cluster:{cluster_id}' for internal team memos/strategy "
            "(no combat metadata, no enemy @mentions). Use '#public' for cross-faction attacks/defenses/counters/proposals "
            "with combat metadata."
            if is_dogfight and cluster_id
            else (
                "Post a message to '#public' with optional combat metadata."
                if is_dogfight
                else (
                    f"Post a message to {chan_hint}. Use '#cluster:{cluster_id}' for internal coordination "
                    "and '#public' for cross-cluster updates."
                    if cluster_id
                    else "Post a message to '#public'."
                )
            )
        )
    )
    post_props: dict[str, Any] = {
        "channel": {"type": "string", "description": f"REQUIRED target channel: {chan_hint}."},
        "body": {"type": "string", "description": "Message body. Cite prior posts as #<seq>."},
        "reply_to_seq": {"type": "integer", "description": "Optional #<seq> being replied to."},
    }
    if is_dogfight:
        post_props["body"]["description"] = (
            "Message body. Cite prior posts as #<seq>. Never @mention enemies inside private rooms."
        )
        post_props["combat"] = {
            "type": "object",
            "description": (
                "Optional Dogfight combat metadata (VALID ONLY on #public; FORBIDDEN on #cluster:*). "
                "For attack/defense/counter, target_cluster_id or target_agent_id MUST be an opposing faction/fighter."
            ),
            "properties": {
                "action": {"type": "string", "enum": ["attack", "defense", "counter", "proposal"]},
                "target_cluster_id": {"type": "string"},
                "target_agent_id": {"type": "string"},
                "reply_to_seq": {"type": "integer"},
            },
        }
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": "agora_read_board",
            "description": (
                f"Read visible Agora board posts ({chan_hint}). "
                + ("Enemy private rooms are blocked. " if is_dogfight else "Only channels you are authorized to read are visible. ")
                + "Acknowledges unread mentions only for delivered posts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": f"Optional channel filter ({chan_hint})."},
                    "since_seq": {"type": "integer", "description": "Return posts with seq > since_seq (default 0)."},
                    "limit": {"type": "integer", "description": "Max posts to return (default 20, max 50)."},
                },
            },
        },
        {
            "type": "function",
            "name": "agora_post",
            "description": post_desc,
            "parameters": {
                "type": "object",
                "properties": post_props,
                "required": ["channel", "body"],
            },
        },
    ]
    if is_dogfight:
        tools.extend(
            [
                {
                    "type": "function",
                    "name": "agora_dogfight_concede",
                    "description": (
                        "Voluntarily surrender ONLY when your faction's core thesis has genuinely collapsed. "
                        "Posts [굴복] to #public permanently."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "reason": {"type": "string", "description": "Concrete reason why your core thesis collapsed."},
                            "reply_to_seq": {"type": "integer", "description": "Optional #public seq that broke your thesis."},
                        },
                        "required": ["reason"],
                    },
                },
                {
                    "type": "function",
                    "name": "agora_dogfight_agree",
                    "description": (
                        "Explicitly accept (or withdraw acceptance of) an open formal #public proposal (combat.action='proposal'). "
                        "Unanimous agreement across all standing fighters ends the brawl in CONVERGENCE."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "proposal_seq": {"type": "integer", "description": "Exact #<seq> of the formal #public proposal post."},
                            "withdraw": {"type": "boolean", "description": "Set true to withdraw a prior agreement."},
                        },
                        "required": ["proposal_seq"],
                    },
                },
            ]
        )
    if is_expert:
        tools.extend(
            [
                {
                    "type": "function",
                    "name": "agora_expert_dispatch_plan",
                    "description": "Inspect the live Expert System Work DAG (ready/blocked/in_review items, leases, pending CEO decisions, recommendations).",
                    "parameters": {"type": "object", "properties": {}},
                },
                {
                    "type": "function",
                    "name": "agora_expert_work_lease",
                    "description": "Claim or release an atomic lease on a ready work item as yourself.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "work_id": {"type": "string"},
                            "action": {"type": "string", "enum": ["claim", "release"]},
                        },
                        "required": ["work_id"],
                    },
                },
                {
                    "type": "function",
                    "name": "agora_expert_artifact_submit",
                    "description": "Submit a deliverable artifact linked to your leased in_progress work item and move it to in_review.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "work_id": {"type": "string"},
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "ref_path": {"type": "string"},
                            "revision": {"type": "string"},
                        },
                        "required": ["work_id", "title", "summary"],
                    },
                },
            ]
        )
        if norm_role not in AUDIT_AUTHORITY_ROLES:
            tools.append(
                {
                    "type": "function",
                    "name": "agora_expert_plan_submit",
                    "description": "Submit a Management plan artifact (work_kind='plan') for independent Audit approval. Pass supersede=true to revise an approved plan and re-gate downstream execution.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "work_id": {"type": "string"},
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "ref_path": {"type": "string"},
                            "revision": {"type": "string"},
                            "supersede": {"type": "boolean"},
                        },
                        "required": ["work_id", "title", "summary"],
                    },
                }
            )
        if can_review_expert:
            tools.extend(
                [
                    {
                        "type": "function",
                        "name": "agora_expert_plan_review",
                        "description": "Submit an independent Audit review on a plan/audit item with an explicit artifact_id.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "work_id": {"type": "string"},
                                "artifact_id": {"type": "string"},
                                "verdict": {"type": "string", "enum": ["approved", "changes_requested", "rejected"]},
                                "notes": {"type": "string"},
                            },
                            "required": ["work_id", "artifact_id", "verdict", "notes"],
                        },
                    },
                    {
                        "type": "function",
                        "name": "agora_expert_review_submit",
                        "description": "Submit an independent review (approved | changes_requested | rejected) on an in_review work item. Self-approval is rejected. Approving promotes unblocked downstream items to ready.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "work_id": {"type": "string"},
                                "verdict": {"type": "string", "enum": ["approved", "changes_requested", "rejected"]},
                                "notes": {"type": "string"},
                                "artifact_id": {"type": "string"},
                            },
                            "required": ["work_id", "verdict", "notes"],
                        },
                    },
                    {
                        "type": "function",
                        "name": "agora_quality_gate_set",
                        "description": "Update a required quality gate status (pending | running | passed | failed) as independent verifier.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "cluster_id": {"type": "string"},
                                "gate_name": {"type": "string"},
                                "status": {"type": "string", "enum": ["pending", "running", "passed", "failed"]},
                                "notes": {"type": "string"},
                                "producer_agent_id": {"type": "string"},
                                "evidence_ref": {"type": "string"},
                            },
                            "required": ["cluster_id", "gate_name", "status"],
                        },
                    },
                ]
            )

    def _check_generation(conn: sqlite3.Connection) -> str:
        if cancel_event is not None and cancel_event.is_set():
            return "CANCELLED: autonomous runner stopped."
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return "DEADLINE_EXCEEDED: max_runtime_sec reached."
        srow = conn.execute(
            "SELECT status, execution_generation FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not srow:
            return "SESSION_NOT_FOUND"
        if str(srow["status"] or "") in ("closed", "archived", "paused"):
            return f"SESSION_{str(srow['status']).upper()}"
        if expected_generation is not None and int(srow["execution_generation"] or 1) != expected_generation:
            return "STALE_GENERATION: session was stopped or reset."
        if expected_lease_id:
            arow = conn.execute(
                "SELECT lease_id FROM agents WHERE agent_id = ? AND session_id = ?",
                (agent_id, session_id),
            ).fetchone()
            if not arow or str(arow["lease_id"] or "") != expected_lease_id:
                return "STALE_LEASE: agent lease was superseded."
        return ""

    def _executor(fname: str, fargs: dict[str, Any]) -> str:
        from ..dogfight import agree_proposal, concede_fighter, validate_and_prepare_combat_metadata
        from ..topology import authorize_channel_access, mark_mentions_acknowledged, post_message

        if not isinstance(fargs, dict):
            return "ERROR: INVALID_TOOL_ARGUMENTS: expected JSON object."

        conn = connect_db(db_path)
        try:
            if fname == "agora_read_board":
                ch = str(fargs.get("channel") or "").strip()
                raw_since = fargs.get("since_seq")
                since = _strict_int(raw_since, "since_seq") if raw_since is not None else 0
                raw_lim = fargs.get("limit")
                limit = max(1, min(50, _strict_int(raw_lim, "limit") if raw_lim is not None else 20))
                with write_transaction(conn):
                    gen_err = _check_generation(conn)
                    if gen_err:
                        return f"ERROR: {gen_err}"
                    canon_ch: str | None = None
                    if ch:
                        ok_ch, deny_reason, ch_info = authorize_channel_access(
                            conn, session_id, agent_id, "agent", ch, action="read"
                        )
                        if not ok_ch:
                            return f"ERROR: PERMISSION_DENIED: {deny_reason}"
                        canon_ch = str(ch_info["canonical"])
                    rows, has_more, next_cursor = _scan_visible_posts(
                        conn, session_id, agent_id, since, limit, channel=canon_ch
                    )
                    out_posts: list[dict[str, Any]] = []
                    delivered_seqs: list[int] = []
                    for r in rows:
                        meta = json_loads(r["metadata_json"], {})
                        rseq = int(r["seq"])
                        delivered_seqs.append(rseq)
                        item: dict[str, Any] = {
                            "seq": rseq,
                            "channel": str(r["channel"]),
                            "author_agent_id": str(r["author_agent_id"] or "system"),
                            "author_display": str(r["author_display"] or ""),
                            "post_type": str(r["post_type"] or "message"),
                            "body": str(r["body"] or ""),
                        }
                        if isinstance(meta, dict) and isinstance(meta.get("combat"), dict):
                            item["combat"] = meta["combat"]
                        out_posts.append(item)
                    acked = mark_mentions_acknowledged(
                        conn,
                        session_id,
                        agent_id,
                        post_seqs=delivered_seqs,
                        advance_last_read=not bool(canon_ch),
                    )
                return json.dumps(
                    {
                        "ok": True,
                        "posts": out_posts,
                        "returned_count": len(out_posts),
                        "has_more": has_more,
                        "next_cursor": next_cursor,
                        "acked_mentions": acked,
                    },
                    ensure_ascii=False,
                )

            if fname == "agora_post":
                raw_ch = fargs.get("channel")
                if not isinstance(raw_ch, str) or not raw_ch.strip():
                    return f"ERROR: INVALID_TOOL_ARGUMENTS: 'channel' is required ({chan_hint})."
                ch = raw_ch.strip()
                raw_body = fargs.get("body")
                if not isinstance(raw_body, str) or not raw_body.strip():
                    return "ERROR: body must not be empty."
                body = raw_body.strip()
                raw_reply = fargs.get("reply_to_seq")
                eff_reply_in = _strict_int(raw_reply, "reply_to_seq") if raw_reply is not None else None
                raw_combat = fargs.get("combat")
                if raw_combat is not None and not is_dogfight:
                    return "ERROR: combat metadata is valid only in dogfight sessions."
                with write_transaction(conn):
                    gen_err = _check_generation(conn)
                    if gen_err:
                        return f"ERROR: {gen_err}"
                    combat_meta, inferred_pt = validate_and_prepare_combat_metadata(
                        conn,
                        session_id,
                        agent_id,
                        "agent",
                        ch,
                        raw_combat,
                        reply_to_seq=eff_reply_in,
                    )
                    extra_meta = {"combat": combat_meta} if combat_meta else None
                    eff_pt = inferred_pt or "message"
                    eff_reply = (
                        combat_meta.get("reply_to_seq")
                        if combat_meta and combat_meta.get("reply_to_seq") is not None
                        else eff_reply_in
                    )
                    posted = post_message(
                        conn,
                        session_id=session_id,
                        channel=ch,
                        author_agent_id=agent_id,
                        author_kind="agent",
                        body=body,
                        post_type=eff_pt,
                        reply_to_seq=eff_reply,
                        metadata=extra_meta,
                    )
                recorded_actions.append(
                    {
                        "tool": "agora_post",
                        "seq": int(posted["seq"]),
                        "channel": str(posted["channel"]),
                        "post_type": eff_pt,
                    }
                )
                return json.dumps(
                    {
                        "ok": True,
                        "seq": int(posted["seq"]),
                        "channel": str(posted["channel"]),
                        "post_type": eff_pt,
                        "mentions_routed": len(posted.get("mentions") or []),
                    },
                    ensure_ascii=False,
                )

            if fname == "agora_dogfight_concede":
                if not is_dogfight:
                    return "ERROR: agora_dogfight_concede is valid only in dogfight sessions."
                reason = str(fargs.get("reason") or "").strip()
                raw_reply = fargs.get("reply_to_seq")
                reply_seq = _strict_int(raw_reply, "reply_to_seq") if raw_reply is not None else None
                with write_transaction(conn):
                    gen_err = _check_generation(conn)
                    if gen_err:
                        return f"ERROR: {gen_err}"
                    res = concede_fighter(
                        conn,
                        session_id=session_id,
                        agent_id=agent_id,
                        reason=reason,
                        caller_agent_id=agent_id,
                        reply_to_seq=reply_seq,
                    )
                recorded_actions.append(
                    {
                        "tool": "agora_dogfight_concede",
                        "seq": int(res["conceded_seq"]),
                        "channel": "#public",
                        "faction_eliminated": bool(res.get("faction_eliminated")),
                    }
                )
                ver = res.get("verification") or {}
                return json.dumps(
                    {
                        "ok": True,
                        "conceded_seq": int(res["conceded_seq"]),
                        "faction_eliminated": bool(res.get("faction_eliminated")),
                        "status": ver.get("status"),
                    },
                    ensure_ascii=False,
                )

            if fname == "agora_dogfight_agree":
                if not is_dogfight:
                    return "ERROR: agora_dogfight_agree is valid only in dogfight sessions."
                if "proposal_seq" not in fargs:
                    return "ERROR: INVALID_TOOL_ARGUMENTS: 'proposal_seq' is required."
                pseq = _strict_int(fargs.get("proposal_seq"), "proposal_seq")
                withdraw = _strict_bool(fargs.get("withdraw"), "withdraw") if "withdraw" in fargs else False
                with write_transaction(conn):
                    gen_err = _check_generation(conn)
                    if gen_err:
                        return f"ERROR: {gen_err}"
                    res = agree_proposal(
                        conn,
                        session_id=session_id,
                        agent_id=agent_id,
                        proposal_seq=pseq,
                        caller_agent_id=agent_id,
                        withdraw=withdraw,
                    )
                recorded_actions.append(
                    {
                        "tool": "agora_dogfight_agree",
                        "proposal_seq": pseq,
                        "withdraw": withdraw,
                        "channel": "#public",
                    }
                )
                ver = res.get("verification") or {}
                return json.dumps(
                    {
                        "ok": True,
                        "proposal_seq": pseq,
                        "withdraw": withdraw,
                        "status": ver.get("status"),
                    },
                    ensure_ascii=False,
                )

            if is_expert and fname in (
                "agora_expert_dispatch_plan",
                "agora_expert_work_lease",
                "agora_expert_artifact_submit",
                "agora_expert_plan_submit",
                "agora_expert_plan_review",
                "agora_expert_review_submit",
                "agora_quality_gate_set",
            ):
                from ..expert_system import (
                    claim_work_lease,
                    compute_expert_dispatch_plan,
                    release_work_lease,
                    review_plan,
                    submit_artifact,
                    submit_plan,
                    submit_review,
                )
                from ..verification_engine import set_quality_gate

                if fname == "agora_expert_dispatch_plan":
                    # Read-only deferred snapshot: consistent across queries without holding a write lock.
                    conn.execute("BEGIN")
                    try:
                        gen_err = _check_generation(conn)
                        if gen_err:
                            return f"ERROR: {gen_err}"
                        plan = compute_expert_dispatch_plan(conn, session_id)
                    finally:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                    return json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)

                with write_transaction(conn):
                    gen_err = _check_generation(conn)
                    if gen_err:
                        return f"ERROR: {gen_err}"
                    if fname == "agora_expert_work_lease":
                        wid = str(fargs.get("work_id") or "").strip()
                        act = str(fargs.get("action") or "claim").strip().lower()
                        if not wid:
                            return "ERROR: INVALID_TOOL_ARGUMENTS: 'work_id' is required."
                        if act == "release":
                            out = release_work_lease(conn, session_id, wid, agent_id)
                        elif act == "claim":
                            out = claim_work_lease(conn, session_id, wid, agent_id)
                        else:
                            return f"ERROR: INVALID_TOOL_ARGUMENTS: invalid lease action '{act}'."
                        recorded_actions.append({"tool": fname, "work_id": wid, "action": act})
                        return json.dumps({"ok": True, "lease": out}, ensure_ascii=False)
                    if fname == "agora_expert_artifact_submit":
                        wid = str(fargs.get("work_id") or "").strip()
                        title = str(fargs.get("title") or "").strip()
                        summary = str(fargs.get("summary") or "").strip()
                        ref_path = str(fargs.get("ref_path") or "#public").strip()
                        rev = str(fargs.get("revision") or "r1").strip()
                        if not wid or not title:
                            return "ERROR: INVALID_TOOL_ARGUMENTS: 'work_id' and 'title' are required."
                        out = submit_artifact(
                            conn,
                            session_id,
                            wid,
                            title,
                            author_agent_id=agent_id,
                            ref_path=ref_path,
                            revision=rev,
                            summary=summary,
                        )
                        recorded_actions.append({"tool": fname, "work_id": wid, "artifact_id": out.get("artifact_id")})
                        return json.dumps({"ok": True, "artifact": out}, ensure_ascii=False)
                    if fname == "agora_expert_plan_submit":
                        if norm_role in AUDIT_AUTHORITY_ROLES:
                            return f"ERROR: PERMISSION_DENIED: audit role '{norm_role}' cannot submit plans."
                        wid = str(fargs.get("work_id") or "").strip()
                        title = str(fargs.get("title") or "").strip()
                        summary = str(fargs.get("summary") or "").strip()
                        ref_path = str(fargs.get("ref_path") or "#public").strip()
                        rev = str(fargs.get("revision") or "r1").strip()
                        supersede = bool(fargs.get("supersede", False))
                        if not wid or not title:
                            return "ERROR: INVALID_TOOL_ARGUMENTS: 'work_id' and 'title' are required."
                        out = submit_plan(
                            conn,
                            session_id,
                            wid,
                            title,
                            author_agent_id=agent_id,
                            revision=rev,
                            ref_path=ref_path,
                            summary=summary,
                            supersede=supersede,
                        )
                        recorded_actions.append({"tool": fname, "work_id": wid, "artifact_id": out.get("artifact_id")})
                        return json.dumps({"ok": True, "artifact": out}, ensure_ascii=False)
                    if fname == "agora_expert_plan_review":
                        if not can_review_expert:
                            return f"ERROR: PERMISSION_DENIED: role '{norm_role}' cannot review plans."
                        wid = str(fargs.get("work_id") or "").strip()
                        aid_opt = str(fargs.get("artifact_id") or "").strip()
                        verdict = str(fargs.get("verdict") or "").strip().lower()
                        notes = str(fargs.get("notes") or "").strip()
                        if not wid or not aid_opt or not verdict:
                            return "ERROR: INVALID_TOOL_ARGUMENTS: 'work_id', 'artifact_id', and 'verdict' are required."
                        out = review_plan(
                            conn,
                            session_id,
                            wid,
                            agent_id,
                            verdict,
                            artifact_id=aid_opt,
                            notes=notes,
                        )
                        recorded_actions.append({"tool": fname, "work_id": wid, "verdict": verdict})
                        return json.dumps({"ok": True, "review": out}, ensure_ascii=False)
                    if fname == "agora_expert_review_submit":
                        if not can_review_expert:
                            return f"ERROR: PERMISSION_DENIED: role '{norm_role}' cannot submit reviews."
                        wid = str(fargs.get("work_id") or "").strip()
                        verdict = str(fargs.get("verdict") or "").strip().lower()
                        notes = str(fargs.get("notes") or "").strip()
                        aid_opt = str(fargs.get("artifact_id") or "").strip() or None
                        if not wid or not verdict:
                            return "ERROR: INVALID_TOOL_ARGUMENTS: 'work_id' and 'verdict' are required."
                        out = submit_review(
                            conn,
                            session_id,
                            wid,
                            agent_id,
                            verdict,
                            artifact_id=aid_opt,
                            notes=notes,
                        )
                        recorded_actions.append({"tool": fname, "work_id": wid, "verdict": verdict})
                        return json.dumps({"ok": True, "review": out}, ensure_ascii=False)
                    if fname == "agora_quality_gate_set":
                        if not can_review_expert:
                            return f"ERROR: PERMISSION_DENIED: role '{norm_role}' cannot update quality gates."
                        cid = str(fargs.get("cluster_id") or "").strip()
                        gname = str(fargs.get("gate_name") or "").strip()
                        gstatus = str(fargs.get("status") or "").strip().lower()
                        if gstatus not in ("pending", "running", "passed", "failed"):
                            return "ERROR: INVALID_TOOL_ARGUMENTS: gate status must be pending|running|passed|failed."
                        notes = str(fargs.get("notes") or "").strip()
                        prod = str(fargs.get("producer_agent_id") or "").strip()
                        evidence_ref = str(fargs.get("evidence_ref") or "").strip()
                        out = set_quality_gate(
                            conn,
                            session_id,
                            cid,
                            gname,
                            gstatus,
                            required=True,
                            evidence_ref=evidence_ref,
                            producer_agent_id=prod,
                            verifier_agent_id=agent_id,
                            notes=notes,
                        )
                        recorded_actions.append({"tool": fname, "cluster_id": cid, "gate_name": gname, "status": gstatus})
                        return json.dumps({"ok": True, "gate": out}, ensure_ascii=False)

            return f"ERROR: unsupported Agora tool '{fname}'."
        except (PermissionError, ValueError, TypeError) as exc:
            return f"ERROR: {redact_diagnostic_text(exc)}"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {redact_diagnostic_text(exc)}"
        finally:
            conn.close()

    return tools, _executor, recorded_actions


ALLOWED_PROVIDER_CONFIG_KEYS = frozenset(
    {
        "url",
        "api_mode",
        "max_concurrent",
        "max_total_tokens",
        "timeout_sec",
        "custom_models",
        "cli_path",
        "extra_args",
    }
)


def _validate_provider_config_patch(config_patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config_patch, dict):
        raise ValueError("Provider config must be a JSON object.")
    cleaned: dict[str, Any] = {}
    for k, v in config_patch.items():
        if k not in ALLOWED_PROVIDER_CONFIG_KEYS:
            hint = ""
            if k in ("token_budget", "token_cap", "max_tokens", "budget", "token_limit"):
                hint = " Did you mean 'max_total_tokens'? (0 = unlimited)"
            raise ValueError(
                f"Unknown provider config key {k!r}.{hint} Allowed keys: {sorted(ALLOWED_PROVIDER_CONFIG_KEYS)}."
            )
        if k == "max_total_tokens":
            ival = _strict_int(v, "max_total_tokens")
            if ival < 0:
                raise ValueError("'max_total_tokens' must be >= 0 (0 = unlimited).")
            cleaned[k] = ival
        elif k == "max_concurrent":
            ival = _strict_int(v, "max_concurrent")
            if ival < 1:
                raise ValueError("'max_concurrent' must be >= 1.")
            cleaned[k] = ival
        elif k == "timeout_sec":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                raise ValueError("'timeout_sec' must be a positive number.")
            cleaned[k] = float(v)
        elif k == "custom_models":
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError("'custom_models' must be a list of strings.")
            cleaned[k] = [x.strip() for x in v if x.strip()]
        elif k == "extra_args":
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError("'extra_args' must be a list of strings.")
            cleaned[k] = list(v)
        else:
            if not isinstance(v, str):
                raise ValueError(f"Provider config key {k!r} must be a string.")
            cleaned[k] = v.strip()
    return cleaned


class ProviderRegistry:
    def __init__(self, adapters: list[ProviderAdapter] | None = None) -> None:
        items = adapters or [
            AgyNativeAdapter(),
            OpenCodexAdapter(),
            CodexOAuthAdapter(),
            ClaudeCliAdapter(),
        ]
        self._adapters: dict[str, ProviderAdapter] = {a.provider_id: a for a in items}

    def list_provider_ids(self) -> list[str]:
        return list(self._adapters.keys())

    def get_provider_row(self, conn: sqlite3.Connection, provider_id: str) -> tuple[bool, dict[str, Any]]:
        row = conn.execute(
            "SELECT enabled, config_json FROM provider_configs WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()
        if not row:
            return True, {}
        return bool(row["enabled"]), json_loads(row["config_json"], {})

    def configure_provider(
        self,
        conn: sqlite3.Connection,
        provider_id: str,
        *,
        enabled: bool | None = None,
        config_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if provider_id not in self._adapters:
            raise ValueError(f"Unknown provider_id: {provider_id}")
        cur_enabled, cur_cfg = self.get_provider_row(conn, provider_id)
        new_enabled = cur_enabled if enabled is None else bool(enabled)
        new_cfg = dict(cur_cfg)
        if config_patch is not None:
            new_cfg.update(_validate_provider_config_patch(config_patch))
        now = utc_now()
        conn.execute(
            """
            INSERT INTO provider_configs (provider_id, enabled, config_json, last_probe_json, updated_at)
            VALUES (?, ?, ?, '{}', ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                enabled = excluded.enabled,
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            (provider_id, 1 if new_enabled else 0, json_dumps(new_cfg), now),
        )
        status = self.probe_one(conn, provider_id)
        used_global = int(
            conn.execute(
                "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS s FROM provider_runs WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()["s"]
        )
        eff_cfg = {k: v for k, v in new_cfg.items() if k in ALLOWED_PROVIDER_CONFIG_KEYS}
        status["effective_config"] = eff_cfg
        status["used_global"] = used_global
        append_event(conn, "", "provider_updated", {"provider_id": provider_id, "enabled": new_enabled, "status": status["status"]})
        return status

    def _probe_provider_ids_parallel(self, conn: sqlite3.Connection, provider_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Probe unique provider_ids concurrently without sharing the SQLite connection across threads."""
        unique_pids: list[str] = []
        seen: set[str] = set()
        for pid in provider_ids:
            if pid not in self._adapters:
                raise ValueError(f"Unknown provider_id: {pid}")
            if pid not in seen:
                seen.add(pid)
                unique_pids.append(pid)
        if not unique_pids:
            return {}

        probe_inputs: list[tuple[str, bool, dict[str, Any]]] = []
        for pid in unique_pids:
            enabled, cfg = self.get_provider_row(conn, pid)
            probe_inputs.append((pid, enabled, cfg))

        def _do_probe(item: tuple[str, bool, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
            pid, enabled, cfg = item
            adapter = self._adapters[pid]
            st: ProviderStatus = adapter.probe(cfg, enabled=enabled)
            data = st.to_dict()
            data["config"] = cfg
            return pid, data

        results: dict[str, dict[str, Any]] = {}
        if len(probe_inputs) == 1:
            pid, data = _do_probe(probe_inputs[0])
            results[pid] = data
        else:
            with ThreadPoolExecutor(max_workers=len(probe_inputs)) as pool:
                futs = [pool.submit(_do_probe, item) for item in probe_inputs]
                for fut in as_completed(futs):
                    pid, data = fut.result()
                    results[pid] = data

        now = utc_now()
        with write_transaction(conn):
            for pid in unique_pids:
                conn.execute(
                    "UPDATE provider_configs SET last_probe_json = ?, updated_at = ? WHERE provider_id = ?",
                    (json_dumps(results[pid]), now, pid),
                )
        return results

    def probe_one(self, conn: sqlite3.Connection, provider_id: str) -> dict[str, Any]:
        return self._probe_provider_ids_parallel(conn, [provider_id])[provider_id]

    def probe_all(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        pids = list(self._adapters.keys())
        probed = self._probe_provider_ids_parallel(conn, pids)
        results = [probed[pid] for pid in pids]
        append_event(
            conn,
            "",
            "providers_probed",
            {p["provider_id"]: {"status": p["status"], "active_models": p["active_model_count"]} for p in results},
        )
        return results

    def get_cached_statuses(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        cached_map: dict[str, dict[str, Any]] = {}
        missing_pids: list[str] = []
        for pid in self._adapters:
            row = conn.execute(
                "SELECT enabled, config_json, last_probe_json FROM provider_configs WHERE provider_id = ?",
                (pid,),
            ).fetchone()
            cached = json_loads(row["last_probe_json"], {}) if row else {}
            if cached and cached.get("provider_id") == pid:
                cached["enabled"] = bool(row["enabled"])
                cached["config"] = json_loads(row["config_json"], {})
                cached_map[pid] = cached
            else:
                missing_pids.append(pid)
        if missing_pids:
            probed = self._probe_provider_ids_parallel(conn, missing_pids)
            cached_map.update(probed)
        return [cached_map[pid] for pid in self._adapters]

    def list_models(
        self,
        conn: sqlite3.Connection,
        *,
        available_only: bool = True,
        refresh: bool = False,
    ) -> dict[str, Any]:
        statuses = self.probe_all(conn) if refresh else self.get_cached_statuses(conn)
        active_models: list[dict[str, Any]] = []
        unavailable_providers: list[dict[str, Any]] = []
        for st in statuses:
            is_ready = st.get("enabled") and st.get("status") == "connected"
            if is_ready:
                for m in st.get("models") or []:
                    if m.get("available"):
                        active_models.append(m)
            else:
                unavailable_providers.append(
                    {
                        "provider_id": st["provider_id"],
                        "display_name": st["display_name"],
                        "status": st["status"],
                        "reason": st.get("detail", ""),
                    }
                )
        result: dict[str, Any] = {
            "active_models": active_models,
            "active_count": len(active_models),
            "unavailable_providers": unavailable_providers,
        }
        if not available_only:
            result["providers"] = statuses
        return result

    def assert_model_available(
        self,
        conn: sqlite3.Connection,
        provider_id: str,
        model_id: str,
        *,
        preprobed: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enforce No Silent Fallback: fail fast if provider is not connected/enabled."""
        if provider_id not in self._adapters:
            raise ProviderUnavailableError(f"Unknown provider: {provider_id}")
        st = preprobed if preprobed is not None else self.probe_one(conn, provider_id)
        if not st.get("enabled"):
            raise ProviderUnavailableError(f"Provider '{provider_id}' is disabled by user configuration.")
        if st.get("status") != "connected":
            raise ProviderUnavailableError(
                f"Provider '{provider_id}' is not connected (status={st.get('status')}): {st.get('detail', '')}"
            )
        model_ids = {m["model_id"] for m in st.get("models") or [] if m.get("available")}
        if model_id not in model_ids:
            raise ProviderUnavailableError(
                f"Model '{provider_id}:{model_id}' is not active on this connection. "
                f"Available models: {sorted(model_ids)}"
            )
        return st

    def dispatch_one_external_agent(
        self,
        db_path: Path,
        session_id: str,
        agent_id: str,
        receipts_dir: Path,
        *,
        task_prompt: str = "",
        channel: str = "#public",
        auto_post: bool = True,
        enable_board_tools: bool = True,
        preprobed: dict[str, Any] | None = None,
        expected_generation: int | None = None,
        cancel_event: threading.Event | None = None,
        deadline_monotonic: float | None = None,
        require_board_tools: bool = False,
    ) -> dict[str, Any]:
        """Thread-safe single external agent turn with generation fencing, atomic lease, and native board tools."""
        from ..dogfight import is_dogfight_session
        from ..topology import authorize_channel_access, mark_mentions_acknowledged, post_message

        if cancel_event is not None and cancel_event.is_set():
            return {"agent_id": agent_id, "ok": False, "error": "CANCELLED: autonomous runner stopped."}
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return {"agent_id": agent_id, "ok": False, "error": "DEADLINE_EXCEEDED: max_runtime_sec reached."}

        lease_id = new_id("lease")
        claimed = False
        exec_gen = 1
        conn = connect_db(db_path)
        try:
            with write_transaction(conn):
                session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
                if not session:
                    return {"agent_id": agent_id, "ok": False, "error": f"Session not found: {session_id}"}
                s_status = str(session["status"] or "")
                if s_status in ("closed", "archived", "paused"):
                    return {"agent_id": agent_id, "ok": False, "error": f"SESSION_{s_status.upper()}: Session is {s_status}."}
                exec_gen = int(session["execution_generation"] or 1) if "execution_generation" in session.keys() else 1
                if expected_generation is not None and exec_gen != expected_generation:
                    return {"agent_id": agent_id, "ok": False, "stale_generation": True, "error": "STALE_GENERATION: session was stopped or reset."}

                is_df = is_dogfight_session(conn, session_id)
                is_expert = str(session["preset"] or "").strip().lower() == "expert_system"
                if is_df:
                    df_st = conn.execute(
                        "SELECT terminal_status FROM dogfight_state WHERE session_id = ?", (session_id,)
                    ).fetchone()
                    term = str(df_st["terminal_status"]) if df_st else "IN_PROGRESS"
                    if term != "IN_PROGRESS":
                        return {"agent_id": agent_id, "ok": False, "error": f"DOGFIGHT_CONCLUDED: {term}"}

                agent = conn.execute(
                    "SELECT * FROM agents WHERE agent_id = ? AND session_id = ?",
                    (agent_id, session_id),
                ).fetchone()
                if not agent:
                    return {"agent_id": agent_id, "ok": False, "error": "Agent not found."}
                if agent["status"] in ("eliminated", "retired", "killed"):
                    return {"agent_id": agent_id, "ok": False, "error": f"Agent is {agent['status']}."}
                if agent["status"] == "working":
                    return {"agent_id": agent_id, "ok": False, "busy": True, "error": "AGENT_BUSY: agent is already working."}
                if is_df:
                    frow = conn.execute(
                        "SELECT combat_status FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
                        (session_id, agent_id),
                    ).fetchone()
                    if frow and str(frow["combat_status"]) != "active":
                        return {"agent_id": agent_id, "ok": False, "error": "FIGHTER_ALREADY_SURRENDERED"}

                pid = str(agent["provider_id"])
                if pid == "agy-native":
                    return {
                        "agent_id": agent_id,
                        "ok": False,
                        "error": "Use invoke_subagent/send_message for agy-native agents.",
                    }
                if pid not in self._adapters:
                    return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": f"Unknown provider: {pid}"}

                use_board_tools = bool(enable_board_tools and pid == "opencodex")
                if require_board_tools and not use_board_tools:
                    return {
                        "agent_id": agent_id,
                        "ok": False,
                        "provider_id": pid,
                        "error": f"NATIVE_BOARD_TOOLS_UNSUPPORTED: provider '{pid}' lacks native Agora board tools for autonomous dispatch.",
                    }
                if auto_post and not use_board_tools:
                    can_w, deny_reason, _ = authorize_channel_access(
                        conn, session_id, agent_id, "agent", channel, action="write"
                    )
                    if not can_w:
                        return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": f"PERMISSION_DENIED: {deny_reason}"}

                try:
                    st = self.assert_model_available(conn, pid, str(agent["model_id"]), preprobed=preprobed)
                except ProviderUnavailableError as exc:
                    return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": f"PROVIDER_UNAVAILABLE: {redact_diagnostic_text(exc)}"}

                _, cfg = self.get_provider_row(conn, pid)
                cluster_id = agent["cluster_id"]
                budget_hit = _check_token_budget(conn, session_id, cluster_id, pid, cfg)
                if budget_hit is not None:
                    scope, used, budget = budget_hit
                    msg = f"BUDGET_EXCEEDED: {scope} token budget reached ({used}/{budget})"
                    append_event(
                        conn,
                        session_id,
                        "budget_exceeded",
                        {
                            "phase": "pre_dispatch",
                            "scope": scope,
                            "used": used,
                            "budget": budget,
                            "agent_id": agent_id,
                            "cluster_id": cluster_id,
                            "provider_id": pid,
                        },
                    )
                    return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": msg, "budget_exceeded": True}

                now_claim = utc_now()
                cur_claim = conn.execute(
                    """
                    UPDATE agents
                    SET status = 'working', lease_id = ?, last_woken_at = ?, updated_at = ?
                    WHERE agent_id = ? AND session_id = ? AND status IN ('idle','waiting')
                    """,
                    (lease_id, now_claim, now_claim, agent_id, session_id),
                )
                if cur_claim.rowcount != 1:
                    return {"agent_id": agent_id, "ok": False, "busy": True, "error": "AGENT_BUSY: concurrent claim failed."}
                claimed = True

                perms = resolve_effective_permissions(conn, agent_id, session_id=session_id)["effective"]
                agent_role = _resolve_effective_agent_role(conn, session_id, agent_id, str(agent["role"] or "worker"))
                compiled = compile_agent_prompt(
                    conn, agent_id, provider_capabilities=st.get("capabilities"), session_id=session_id
                )
                # Revalidate stored paths (including legacy rows) at the dispatch boundary.
                from ..hive_db import resolve_safe_workspace_root
                data_dir = Path(db_path).resolve().parent
                ws_root = resolve_safe_workspace_root(str(session["workspace_root"] or ""), data_dir=data_dir)
                if ws_root and agent["workspace_path"]:
                    ws_root = resolve_safe_workspace_root(str(agent["workspace_path"]), data_dir=data_dir)

                last_read = int(agent["last_read_seq"] or 0)
                recent_posts, _, max_seen_seq = _scan_visible_posts(conn, session_id, agent_id, last_read, 25)

                ctx_lines: list[str] = []
                for r in recent_posts:
                    meta = json_loads(r["metadata_json"], {})
                    combat = meta.get("combat") if isinstance(meta, dict) and isinstance(meta.get("combat"), dict) else {}
                    c_tag = ""
                    if combat:
                        c_tgt = combat.get("target_agent_id") or combat.get("target_cluster_id") or ""
                        c_tag = f" [combat={combat.get('action')}" + (f"->{c_tgt}" if c_tgt else "") + "]"
                    ctx_lines.append(
                        f"#{r['seq']} [{r['channel']}] {r['author_agent_id'] or r['author_display']} ({r['post_type']}){c_tag}: {r['body']}"
                    )

                df_state_block = ""
                if is_df:
                    frows = conn.execute(
                        "SELECT agent_id, cluster_id, combat_status FROM dogfight_fighters WHERE session_id = ? ORDER BY cluster_id, agent_id",
                        (session_id,),
                    ).fetchall()
                    standing_map: dict[str, list[str]] = {}
                    elim_list: list[str] = []
                    for fr in frows:
                        if str(fr["combat_status"]) == "active":
                            standing_map.setdefault(str(fr["cluster_id"]), []).append(str(fr["agent_id"]))
                        else:
                            elim_list.append(str(fr["agent_id"]))
                    standing_txt = "; ".join(f"{cid}: [{', '.join(ids)}]" for cid, ids in sorted(standing_map.items()))
                    props = conn.execute(
                        "SELECT seq, author_agent_id FROM posts WHERE session_id = ? AND channel = '#public' AND post_type = 'proposal' ORDER BY seq ASC",
                        (session_id,),
                    ).fetchall()
                    prop_txt = ", ".join(f"#{p['seq']}({p['author_agent_id']})" for p in props) if props else "none"
                    df_state_block = (
                        "Live Dogfight State:\n"
                        f"- Standing fighters: {standing_txt}\n"
                        f"- Eliminated: {', '.join(elim_list) if elim_list else 'none'}\n"
                        f"- Open formal #public proposals: {prop_txt}\n"
                    )
                    if cluster_id:
                        teammates = [
                            str(r["agent_id"])
                            for r in conn.execute(
                                "SELECT agent_id FROM agents WHERE session_id = ? AND cluster_id = ? AND agent_id != ? AND status NOT IN ('eliminated','retired','killed') ORDER BY agent_id",
                                (session_id, cluster_id, agent_id),
                            ).fetchall()
                        ]
                        if teammates:
                            df_state_block += f"- Your teammates in #cluster:{cluster_id}: {', '.join(teammates)}\n"

                expert_state_block = ""
                if is_expert:
                    wi_rows = conn.execute(
                        "SELECT work_id, status, owner_agent_id, title, current_artifact_id FROM work_items "
                        "WHERE session_id = ? ORDER BY priority ASC, created_at ASC, work_id ASC",
                        (session_id,),
                    ).fetchall()
                    qg_rows = conn.execute(
                        "SELECT cluster_id, gate_name, status FROM quality_gates "
                        "WHERE session_id = ? ORDER BY cluster_id ASC, gate_name ASC",
                        (session_id,),
                    ).fetchall()
                    peer_rows = conn.execute(
                        "SELECT agent_id, display_name, role, provider_id, status FROM agents "
                        "WHERE session_id = ? ORDER BY agent_id ASC",
                        (session_id,),
                    ).fetchall()
                    wi_lines = [
                        f"  - {r['work_id']} [{r['status']}] owner={r['owner_agent_id'] or 'unassigned'} art={r['current_artifact_id'] or '-'} :: {r['title']}"
                        for r in wi_rows
                    ] or ["  - (none)"]
                    qg_lines = [
                        f"  - {r['cluster_id']}/{r['gate_name']} = {r['status']}"
                        for r in qg_rows
                    ] or ["  - (none)"]
                    peer_lines = [
                        f"  - @agent:{r['agent_id']} ({r['display_name']}, role={r['role']}, provider={r['provider_id']}, status={r['status']})"
                        for r in peer_rows
                    ]
                    expert_state_block = (
                        "Live Expert System State:\n"
                        "Work DAG:\n" + "\n".join(wi_lines) + "\n"
                        "Quality Gates:\n" + "\n".join(qg_lines) + "\n"
                        "Team Peers:\n" + "\n".join(peer_lines) + "\n"
                    )

                board_ctx = "\n".join(ctx_lines)
                system_prompt = compiled["compiled_prompt"]
                if use_board_tools:
                    priv_note = f" or '#cluster:{cluster_id}'" if cluster_id else ""
                    if is_df:
                        system_prompt += (
                            "\n\n## [Native Agora Tools]\n"
                            f"You have direct tool access to: agora_read_board, agora_post(channel='#public'{priv_note}), "
                            "agora_dogfight_concede, agora_dogfight_agree. "
                            "Choose autonomously whether to coordinate in your private #cluster room, act on #public (with structured combat metadata), or both. "
                            "Unread board updates and live state are ALREADY provided below; call agora_read_board only if you need older history. "
                            "Plain assistant text is NOT auto-posted; always invoke agora_post explicitly with channel."
                        )
                    elif is_expert:
                        plan_tool_hint = (
                            ", agora_expert_plan_submit"
                            if agent_role not in AUDIT_AUTHORITY_ROLES
                            else ""
                        )
                        rev_tool_hint = (
                            ", agora_expert_plan_review, agora_expert_review_submit, agora_quality_gate_set"
                            if agent_role in EXPERT_REVIEWER_ROLES
                            else ""
                        )
                        rev_guidance = (
                            "If an 'in_review' work item awaits independent review (and you are NOT its owner/author), review its latest explicit artifact_id via agora_expert_plan_review (for work_kind='plan') or agora_expert_review_submit (approved or changes_requested), update applicable quality gates if verified, and @agent:<next_owner> on #public. "
                            if agent_role in EXPERT_REVIEWER_ROLES
                            else ""
                        )
                        system_prompt += (
                            "\n\n## [Native Agora Autonomous Expert Tools]\n"
                            f"You have direct tool access to: agora_read_board, agora_post(channel='#public'{priv_note}), "
                            "agora_expert_dispatch_plan, agora_expert_work_lease, agora_expert_artifact_submit"
                            f"{plan_tool_hint}{rev_tool_hint}. "
                            "Act autonomously based on the live Work DAG below — DO NOT wait for coordinator dispatch. "
                            "If a work item assigned to you is 'ready', claim its lease, do your work, submit artifact, and @agent:<reviewer> on #public. "
                            f"{rev_guidance}"
                            "Never approve your own work or steal work assigned to another agent. "
                            "Unread board updates and live DAG state are provided below. "
                            "Plain assistant text is NOT auto-posted; always invoke agora_post explicitly with channel when posting. Keep posts concise and in character."
                        )
                    else:
                        system_prompt += (
                            "\n\n## [Native Agora Tools]\n"
                            f"You have direct tool access to: agora_read_board, agora_post(channel='#public'{priv_note}). "
                            "Unread board updates are provided below; call agora_read_board only if you need older history. "
                            "Plain assistant text is NOT auto-posted; always invoke agora_post explicitly with channel."
                        )

                full_user_prompt = (
                    (df_state_block + "\n" if df_state_block else "")
                    + (expert_state_block + "\n" if expert_state_block else "")
                    + (f"Unread Agora Board Updates:\n{board_ctx}\n\n" if board_ctx else "")
                    + (f"Task:\n{task_prompt}" if task_prompt else "Act autonomously on the Agora board and Work DAG using your tools.")
                )
                model_id = str(agent["model_id"])
                effort = str(agent["effort"] or "medium")
                session_handle = str(agent["runtime_handle"] or "")
        finally:
            conn.close()

        extra_tools: list[dict[str, Any]] | None = None
        extra_exec: Callable[[str, dict[str, Any]], str] | None = None
        board_actions: list[dict[str, Any]] = []
        conn2: sqlite3.Connection | None = None
        try:
            if use_board_tools:
                extra_tools, extra_exec, board_actions = _build_agora_board_tools(
                    db_path,
                    session_id,
                    agent_id,
                    str(cluster_id) if cluster_id else None,
                    is_df,
                    is_expert=is_expert,
                    agent_role=agent_role,
                    expected_generation=exec_gen,
                    expected_lease_id=lease_id,
                    cancel_event=cancel_event,
                    deadline_monotonic=deadline_monotonic,
                )

            delivered_seqs = [int(r["seq"]) for r in recent_posts]
            adapter = self._adapters[pid]
            try:
                if pid == "opencodex":
                    res = adapter.run_turn(
                        model_id=model_id,
                        system_prompt=system_prompt,
                        user_prompt=full_user_prompt,
                        effort=effort,
                        permissions=perms,
                        workspace_root=ws_root,
                        session_handle=session_handle,
                        config=cfg,
                        receipts_dir=receipts_dir,
                        extra_tools=extra_tools,
                        extra_tool_executor=extra_exec,
                        cancel_event=cancel_event,
                        deadline_monotonic=deadline_monotonic,
                    )
                else:
                    res = adapter.run_turn(
                        model_id=model_id,
                        system_prompt=system_prompt,
                        user_prompt=full_user_prompt,
                        effort=effort,
                        permissions=perms,
                        workspace_root=ws_root,
                        session_handle=session_handle,
                        config=cfg,
                        receipts_dir=receipts_dir,
                    )
            except Exception as exc:
                res = ProviderTurnResult(
                    ok=False,
                    provider_id=pid,
                    requested_model=model_id,
                    reported_model="",
                    text="",
                    error=f"{type(exc).__name__}: {redact_diagnostic_text(exc)}",
                )

            conn2 = connect_db(db_path)
            with write_transaction(conn2):
                now = utc_now()
                if cancel_event is not None and cancel_event.is_set():
                    if claimed:
                        _release_agent_lease(session_id, conn2, agent_id, lease_id, now)
                    return {
                        "agent_id": agent_id,
                        "ok": False,
                        "provider_id": pid,
                        "cancelled": True,
                        "board_actions": board_actions,
                        "error": "CANCELLED: autonomous runner stopped while turn was in flight.",
                    }
                s_chk = conn2.execute(
                    "SELECT status, execution_generation FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                cur_gen = int(s_chk["execution_generation"] or 1) if s_chk and "execution_generation" in s_chk.keys() else -1
                if not s_chk or cur_gen != exec_gen:
                    if claimed:
                        _release_agent_lease(session_id, conn2, agent_id, lease_id, now)
                    return {
                        "agent_id": agent_id,
                        "ok": False,
                        "provider_id": pid,
                        "stale_generation": True,
                        "board_actions": board_actions,
                        "error": "STALE_GENERATION: session was stopped or reset while turn was in flight.",
                    }

                cur_a = conn2.execute(
                    "SELECT status, lease_id FROM agents WHERE agent_id = ? AND session_id = ?",
                    (agent_id, session_id),
                ).fetchone()
                if not cur_a or str(cur_a["lease_id"] or "") != lease_id:
                    return {
                        "agent_id": agent_id,
                        "ok": False,
                        "provider_id": pid,
                        "stale_lease": True,
                        "board_actions": board_actions,
                        "error": "STALE_LEASE: agent lease was superseded before turn finalization.",
                    }

                run_id = new_id("run")
                safe_err = redact_diagnostic_text(res.error) if res.error else ""
                conn2.execute(
                    """
                    INSERT INTO provider_runs
                        (run_id, session_id, agent_id, provider_id, model_id, model_verified, status,
                         receipt_sha256, receipt_path, input_tokens, output_tokens, elapsed_ms, error, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        session_id,
                        agent_id,
                        pid,
                        res.reported_model or model_id,
                        1 if res.model_verified else 0,
                        "ok" if res.ok else "error",
                        res.receipt_sha256,
                        res.receipt_path,
                        res.input_tokens,
                        res.output_tokens,
                        res.elapsed_ms,
                        safe_err,
                        now,
                    ),
                )
                total_tok = res.input_tokens + res.output_tokens
                if res.ok:
                    cur_status = str(cur_a["status"])
                    next_status = cur_status if cur_status in ("eliminated", "retired", "killed") else "waiting"
                    cur_upd = conn2.execute(
                        """
                        UPDATE agents
                        SET status = ?,
                            lease_id = '',
                            runtime_handle = ?,
                            tokens_used = tokens_used + ?,
                            last_read_seq = MAX(last_read_seq, ?),
                            last_active_at = ?,
                            updated_at = ?
                        WHERE agent_id = ? AND session_id = ? AND lease_id = ?
                        """,
                        (next_status, res.session_handle, total_tok, max_seen_seq, now, now, agent_id, session_id, lease_id),
                    )
                    if cur_upd.rowcount != 1:
                        return {
                            "agent_id": agent_id,
                            "ok": False,
                            "provider_id": pid,
                            "stale_lease": True,
                            "board_actions": board_actions,
                            "error": "STALE_LEASE: conditional agent update failed.",
                        }
                    if delivered_seqs:
                        mark_mentions_acknowledged(conn2, session_id, agent_id, post_seqs=delivered_seqs, advance_last_read=True)
                    conn2.execute(
                        "UPDATE sessions SET tokens_used = tokens_used + ?, updated_at = ? WHERE session_id = ?",
                        (total_tok, now, session_id),
                    )
                    if cluster_id:
                        conn2.execute(
                            "UPDATE clusters SET tokens_used = tokens_used + ?, updated_at = ? WHERE session_id = ? AND cluster_id = ?",
                            (total_tok, now, session_id, cluster_id),
                        )

                    post_budget_hit = _check_token_budget(conn2, session_id, cluster_id, pid, cfg)
                    if post_budget_hit is not None:
                        scope, used, budget = post_budget_hit
                        msg = f"BUDGET_EXCEEDED: {scope} token budget reached ({used}/{budget})"
                        append_event(
                            conn2,
                            session_id,
                            "budget_exceeded",
                            {
                                "phase": "post_dispatch",
                                "scope": scope,
                                "used": used,
                                "budget": budget,
                                "agent_id": agent_id,
                                "cluster_id": cluster_id,
                                "provider_id": pid,
                                "run_id": run_id,
                            },
                        )
                        return {
                            "agent_id": agent_id,
                            "ok": False,
                            "provider_id": pid,
                            "model_id": res.reported_model,
                            "receipt_sha256": res.receipt_sha256,
                            "tokens": total_tok,
                            "elapsed_ms": res.elapsed_ms,
                            "budget_exceeded": True,
                            "board_actions": board_actions,
                            "error": msg,
                        }

                    post_seq: int | None = None
                    cleaned_text = (res.text or "").strip()
                    posted_via_tool = any(act.get("tool") == "agora_post" for act in board_actions)
                    allow_auto_fallback = (
                        not posted_via_tool
                        and (not use_board_tools or not (is_df or is_expert))
                        and auto_post
                        and not _is_tool_artifact_text(cleaned_text)
                        and next_status == "waiting"
                    )
                    if allow_auto_fallback:
                        can_fallback = str(s_chk["status"] or "") not in ("closed", "archived", "paused")
                        if can_fallback and is_df:
                            df_chk = conn2.execute(
                                "SELECT terminal_status FROM dogfight_state WHERE session_id = ?", (session_id,)
                            ).fetchone()
                            if df_chk and str(df_chk["terminal_status"]) != "IN_PROGRESS":
                                can_fallback = False
                        if can_fallback:
                            posted = post_message(
                                conn2,
                                session_id=session_id,
                                channel=channel,
                                author_agent_id=agent_id,
                                author_kind="agent",
                                body=cleaned_text,
                                post_type="message",
                                metadata={
                                    "provider_id": pid,
                                    "model_id": res.reported_model,
                                    "model_verified": res.model_verified,
                                    "receipt_sha256": res.receipt_sha256,
                                    "run_id": run_id,
                                },
                            )
                            post_seq = int(posted["seq"])
                    elif board_actions:
                        for act in reversed(board_actions):
                            if act.get("seq") is not None:
                                post_seq = int(act["seq"])
                                break

                    return {
                        "agent_id": agent_id,
                        "ok": True,
                        "provider_id": pid,
                        "model_id": res.reported_model,
                        "model_verified": res.model_verified,
                        "post_seq": post_seq,
                        "board_actions": board_actions,
                        "receipt_sha256": res.receipt_sha256,
                        "tokens": total_tok,
                        "elapsed_ms": res.elapsed_ms,
                    }

                _release_agent_lease(session_id, conn2, agent_id, lease_id, now)
                return {
                    "agent_id": agent_id,
                    "ok": False,
                    "provider_id": pid,
                    "board_actions": board_actions,
                    "error": safe_err,
                }
        except Exception as exc:
            if claimed:
                try:
                    conn_clean = connect_db(db_path)
                    try:
                        with write_transaction(conn_clean):
                            _release_agent_lease(session_id, conn_clean, agent_id, lease_id, utc_now())
                    finally:
                        conn_clean.close()
                except Exception as clean_exc:
                    print(
                        f"[agora] lease cleanup failed for {agent_id}/{lease_id}: {clean_exc}",
                        file=sys.stderr,
                    )
            return {
                "agent_id": agent_id,
                "ok": False,
                "provider_id": pid,
                "board_actions": board_actions,
                "error": f"{type(exc).__name__}: {redact_diagnostic_text(exc)}",
            }
        finally:
            if conn2 is not None:
                conn2.close()

    def dispatch_external_agents(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        agent_ids: list[str],
        task_prompt: str,
        receipts_dir: Path,
        *,
        channel: str = "#public",
        auto_post: bool = True,
        enable_board_tools: bool = True,
    ) -> list[dict[str, Any]]:
        """Execute unique external provider workers in bounded parallel with atomic claims and isolated errors."""
        session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        db_row = conn.execute("PRAGMA database_list").fetchone()
        db_file = Path(str(db_row[2])).resolve() if db_row and db_row[2] else None
        if db_file is None or not db_file.is_file():
            raise ValueError("Cannot resolve SQLite db_path for parallel dispatch.")

        unique_ids: list[str] = []
        seen_ids: set[str] = set()
        for aid in agent_ids:
            s = str(aid)
            if s and s not in seen_ids:
                seen_ids.add(s)
                unique_ids.append(s)

        eligible_pids: list[str] = []
        for aid in unique_ids:
            arow = conn.execute(
                "SELECT provider_id, status FROM agents WHERE agent_id = ? AND session_id = ?",
                (aid, session_id),
            ).fetchone()
            if (
                arow
                and arow["status"] not in ("eliminated", "retired", "killed")
                and str(arow["provider_id"]) != "agy-native"
                and str(arow["provider_id"]) in self._adapters
            ):
                eligible_pids.append(str(arow["provider_id"]))
        probed_map = self._probe_provider_ids_parallel(conn, eligible_pids) if eligible_pids else {}

        max_workers = max(1, min(len(unique_ids) or 1, int(session["max_concurrent_active"] or 4)))
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {}
            for aid in unique_ids:
                arow = conn.execute(
                    "SELECT provider_id FROM agents WHERE agent_id = ? AND session_id = ?",
                    (aid, session_id),
                ).fetchone()
                pid = str(arow["provider_id"]) if arow else ""
                futs[
                    pool.submit(
                        self.dispatch_one_external_agent,
                        db_file,
                        session_id,
                        aid,
                        receipts_dir,
                        task_prompt=task_prompt,
                        channel=channel,
                        auto_post=auto_post,
                        enable_board_tools=enable_board_tools,
                        preprobed=probed_map.get(pid),
                    )
                ] = aid
            for fut in as_completed(futs):
                aid = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as exc:
                    results.append(
                        {"agent_id": aid, "ok": False, "error": f"{type(exc).__name__}: {redact_diagnostic_text(exc)}"}
                    )
        return results


class AutonomousSessionRunner:
    """Event-driven asynchronous autonomous runner for external Agora agents.

    Zero rounds, zero coordinator directives, and UNLIMITED turns/runtime by default
    (subject to session termination, stop requests, budgets, and stall breakers).
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        db_path: Path,
        receipts_dir: Path,
        session_id: str,
        *,
        max_concurrent: int = 8,
        max_total_turns: int | None = None,
        max_runtime_sec: float | None = None,
        idle_nudge_sec: float = 10.0,
        max_idle_nudges: int = 3,
        native_wait_timeout_sec: float = 180.0,
        no_progress_timeout_sec: float | None = 300.0,
        poll_interval_sec: float = 0.6,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.registry = registry
        self.db_path = Path(db_path).resolve()
        self.receipts_dir = Path(receipts_dir).resolve()
        self.session_id = session_id
        self.max_concurrent = max(1, int(max_concurrent))
        raw_turns = int(max_total_turns) if max_total_turns is not None else 0
        raw_rt = float(max_runtime_sec) if max_runtime_sec is not None else 0.0
        self.max_total_turns: int | None = raw_turns if raw_turns > 0 else None
        self.max_runtime_sec: float | None = raw_rt if raw_rt > 0 else None
        self.idle_nudge_sec = max(2.0, float(idle_nudge_sec))
        self.max_idle_nudges = max(0, int(max_idle_nudges))
        self.native_wait_timeout_sec = max(0.0, float(native_wait_timeout_sec))
        timeout = float(no_progress_timeout_sec) if no_progress_timeout_sec is not None else 0.0
        self.no_progress_timeout_sec = None if timeout <= 0 else max(0.05, timeout)
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.on_event = on_event

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False
        self.stopping = False
        self.stopped_reason = ""
        self.turns_completed = 0
        self.turns_failed = 0
        self.in_flight_ids: list[str] = []
        self._in_flight_futures: dict[str, Future[dict[str, Any]]] = {}
        self.started_at = 0.0
        self.last_progress_at = 0.0
        self.last_error = ""
        self.consecutive_failures: int = 0
        self.last_error_at: str = ""
        self.consecutive_nudges: int = 0
        self.agent_errors: dict[str, str] = {}
        self.disabled_agents: dict[str, str] = {}
        self.retry_after_sec: dict[str, float] = {}
        self._expected_generation: int | None = None
        self._starting = False

    def start(self) -> None:
        with self._lock:
            if self.running or self._starting:
                return
            self._starting = True
            try:
                self._stop_event.clear()
                self.running = True
                self.stopping = False
                self.stopped_reason = ""
                self.last_error = ""
                self.consecutive_failures = 0
                self.last_error_at = ""
                self.consecutive_nudges = 0
                self.agent_errors.clear()
                self.disabled_agents.clear()
                self.retry_after_sec.clear()
                self.started_at = time.monotonic()
                self.last_progress_at = self.started_at
                self._thread = threading.Thread(
                    target=self._loop,
                    name=f"agora-auto-{self.session_id}",
                    daemon=True,
                )
                self._thread.start()
            except Exception:
                self.running = False
                self.stopping = False
                raise
            finally:
                self._starting = False

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self.stopping = True
            t = self._thread
        self._stop_event.set()
        if t and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=timeout)
        with self._lock:
            alive = [aid for aid, f in self._in_flight_futures.items() if not f.done()]
            t_alive = self._thread is not None and self._thread.is_alive()
            self.in_flight_ids = sorted(alive)
            if not alive and not t_alive:
                self.running = False
                self.stopping = False

    def is_drained(self) -> bool:
        with self._lock:
            alive = any(not f.done() for f in self._in_flight_futures.values())
            t_alive = self._thread is not None and self._thread.is_alive()
            return not self._starting and not self.running and not alive and not t_alive

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_m = time.monotonic()
            t_alive = self._thread is not None and self._thread.is_alive()
            alive_ids = sorted(aid for aid, f in self._in_flight_futures.items() if not f.done())
            if alive_ids != self.in_flight_ids:
                self.in_flight_ids = alive_ids
            if not alive_ids and not t_alive and not self._starting:
                self.running = False
                self.stopping = False
            is_stopping = bool((self.stopping and (t_alive or bool(alive_ids))) or (not self.running and bool(alive_ids)))
            elapsed = round(now_m - self.started_at, 1) if self.started_at else 0.0
            idle_sec = round(now_m - self.last_progress_at, 1) if self.last_progress_at else 0.0
            retry_map = {
                aid: round(max(0.0, ts - now_m), 1)
                for aid, ts in self.retry_after_sec.items()
                if ts > now_m
            }
            return {
                "session_id": self.session_id,
                "running": self.running,
                "stopping": is_stopping,
                "workers_alive": len(alive_ids),
                "stopped_reason": self.stopped_reason,
                "turns_completed": self.turns_completed,
                "turns_failed": self.turns_failed,
                "in_flight": list(alive_ids),
                "max_concurrent": self.max_concurrent,
                "max_total_turns": self.max_total_turns,
                "max_runtime_sec": self.max_runtime_sec,
                "no_progress_timeout_sec": self.no_progress_timeout_sec,
                "elapsed_sec": elapsed,
                "idle_sec": idle_sec,
                "last_error": self.last_error,
                "last_error_at": self.last_error_at,
                "consecutive_failures": self.consecutive_failures,
                "consecutive_nudges": self.consecutive_nudges,
                "agent_errors": dict(self.agent_errors),
                "disabled_agents": dict(self.disabled_agents),
                "retry_after_sec": retry_map,
            }

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(payload)
            except Exception:
                pass

    def _loop(self) -> None:
        from ..dogfight import compute_active_proposal_status, is_dogfight_session
        from ..topology import compute_wakeup_plan

        in_flight: dict[str, Future[dict[str, Any]]] = {}
        review_claims: dict[tuple[str, str], str] = {}
        abandoned_retries: dict[tuple[str, str], int] = {}
        last_activity_ts = time.monotonic()
        previous_progress = None
        last_protocol_progress_ts = time.monotonic()
        native_block_since: float | None = None
        retry_deadlines: dict[str, float] = {}
        fail_counts: dict[str, int] = {}
        disabled: dict[str, str] = {}
        probed_cache: dict[str, dict[str, Any]] = {}
        probed_at = 0.0
        deadline_m: float | None = (
            self.started_at + self.max_runtime_sec if self.max_runtime_sec is not None else None
        )

        def _retry_ready(aid: str, now_m: float) -> bool:
            if aid in disabled:
                return False
            dl = retry_deadlines.get(aid, 0.0)
            return now_m >= dl

        pool = ThreadPoolExecutor(max_workers=self.max_concurrent)
        try:
            while not self._stop_event.is_set():
                done_ids = [aid for aid, fut in in_flight.items() if fut.done()]
                budget_stop = False
                for aid in done_ids:
                    fut = in_flight.pop(aid)
                    for rk in [k for k, v in review_claims.items() if v == aid]:
                        review_claims.pop(rk, None)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"agent_id": aid, "ok": False, "error": f"{type(exc).__name__}: {redact_diagnostic_text(exc)}"}
                    now_done = time.monotonic()
                    last_activity_ts = now_done
                    if res.get("ok"):
                        fail_counts.pop(aid, None)
                        retry_deadlines.pop(aid, None)
                        with self._lock:
                            self.turns_completed += 1
                            self.consecutive_failures = 0
                            self.last_progress_at = now_done
                            self.agent_errors.pop(aid, None)
                            self.retry_after_sec.pop(aid, None)
                    else:
                        err_txt = redact_diagnostic_text(res.get("error") or "unknown error")
                        with self._lock:
                            self.turns_failed += 1
                            self.consecutive_failures += 1
                            self.last_error_at = utc_now()
                            self.last_error = err_txt
                            self.agent_errors[aid] = err_txt
                        if res.get("budget_exceeded"):
                            self.stopped_reason = "BUDGET_EXCEEDED"
                            budget_stop = True
                        elif _is_fatal_dispatch_error(res):
                            disabled[aid] = err_txt
                            with self._lock:
                                self.disabled_agents[aid] = err_txt
                        elif not res.get("busy"):
                            fc = fail_counts.get(aid, 0) + 1
                            fail_counts[aid] = fc
                            backoff = min(60.0, 10.0 * (2 ** min(fc - 1, 3)))
                            dl = now_done + backoff
                            retry_deadlines[aid] = dl
                            with self._lock:
                                self.retry_after_sec[aid] = dl
                    self._emit({"event": "turn_done", **res})

                with self._lock:
                    self._in_flight_futures = dict(in_flight)
                    self.in_flight_ids = sorted(in_flight.keys())

                if budget_stop:
                    break

                conn = connect_db(self.db_path)
                try:
                    srow = conn.execute(
                        "SELECT status, preset, execution_generation FROM sessions WHERE session_id = ?",
                        (self.session_id,),
                    ).fetchone()
                    if not srow:
                        self.stopped_reason = "SESSION_NOT_FOUND"
                        break
                    s_status = str(srow["status"] or "")
                    if s_status in ("closed", "paused", "archived"):
                        self.stopped_reason = f"SESSION_{s_status.upper()}"
                        break
                    cur_gen = int(srow["execution_generation"] or 1) if "execution_generation" in srow.keys() else 1
                    if self._expected_generation is None:
                        self._expected_generation = cur_gen
                    elif cur_gen != self._expected_generation:
                        self.stopped_reason = "SESSION_RESET"
                        break
                    is_df = is_dogfight_session(conn, self.session_id)
                    is_expert = str(srow["preset"] or "").strip().lower() == "expert_system"
                    has_pending_execution = False
                    wi_all: list[sqlite3.Row] = []
                    native_enabled_ids: set[str] = set()
                    if is_expert:
                        from ..expert_system import _expire_stale_leases

                        try:
                            with write_transaction(conn):
                                _expire_stale_leases(conn, self.session_id)
                        except Exception:
                            pass
                        wi_all = conn.execute(
                            "SELECT work_id, status, owner_agent_id, current_artifact_id FROM work_items WHERE session_id = ?",
                            (self.session_id,),
                        ).fetchall()
                        if wi_all and all(str(w["status"]) in ("done", "cancelled") for w in wi_all):
                            self.stopped_reason = "ALL_WORK_DONE"
                            break
                        native_enabled_ids = {
                            str(r["agent_id"])
                            for r in conn.execute(
                                "SELECT agent_id FROM agents WHERE session_id = ? AND provider_id = 'agy-native' "
                                "AND status NOT IN ('eliminated','retired','killed')",
                                (self.session_id,),
                            ).fetchall()
                        }
                        # Only treat work as actively pending when owned by an enabled agy-native agent
                        # OR currently executing in_flight. Abandoned external in_progress items must NOT
                        # permanently suppress recovery or anti-stall checks.
                        has_pending_execution = any(
                            (
                                str(w["status"]) == "in_progress"
                                and (
                                    str(w["owner_agent_id"] or "") in native_enabled_ids
                                    or str(w["owner_agent_id"] or "") in in_flight
                                )
                            )
                            or (
                                str(w["status"]) == "ready"
                                and str(w["owner_agent_id"] or "") in native_enabled_ids
                            )
                            for w in wi_all
                        )
                        active_ip_keys = {
                            (str(w["work_id"]), str(w["owner_agent_id"] or ""))
                            for w in wi_all
                            if str(w["status"]) == "in_progress"
                        }
                        for ak in [k for k in abandoned_retries.keys() if k not in active_ip_keys]:
                            abandoned_retries.pop(ak, None)
                        # Drop review claims whose work item left in_review or moved to a new artifact.
                        active_review_keys = {
                            (str(w["work_id"]), str(w["current_artifact_id"] or ""))
                            for w in wi_all
                            if str(w["status"]) == "in_review"
                        }
                        for rk in [k for k in review_claims.keys() if k not in active_review_keys]:
                            review_claims.pop(rk, None)
                    blocked_on_native_votes = False
                    if is_df:
                        df_row = conn.execute(
                            "SELECT terminal_status FROM dogfight_state WHERE session_id = ?", (self.session_id,)
                        ).fetchone()
                        term = str(df_row["terminal_status"]) if df_row else "IN_PROGRESS"
                        if term != "IN_PROGRESS":
                            self.stopped_reason = term
                            break
                        proposal = compute_active_proposal_status(conn, self.session_id)
                        agreements = tuple(sorted(
                            (aid, seq) for seq, voters in proposal["votes_by_seq"].items() for aid in voters
                        ))
                        pending = {proposal["providers"][aid] for aid in proposal["pending_voters"]}
                        blocked_on_native_votes = pending == {"agy-native"}
                        latest_proposal_seq = conn.execute(
                            "SELECT COALESCE(MAX(seq), 0) FROM posts WHERE session_id = ? "
                            "AND LOWER(post_type) = 'proposal' AND LOWER(channel) IN ('#public','#main','#arena')",
                            (self.session_id,),
                        ).fetchone()[0]
                        progress = (term, proposal["leading_proposal_seq"], latest_proposal_seq,
                                    agreements, proposal["fighter_statuses"])
                    else:
                        progress = (s_status, tuple(sorted((w["work_id"], w["status"]) for w in wi_all)))

                    if progress != previous_progress:
                        now_m = time.monotonic()
                        last_protocol_progress_ts = now_m
                        with self._lock:
                            self.consecutive_nudges = 0
                        native_block_since = None
                        previous_progress = progress
                    if not blocked_on_native_votes:
                        native_block_since = None
                    elif native_block_since is None:
                        native_block_since = time.monotonic()
                    if self.max_total_turns is not None and (self.turns_completed + self.turns_failed) >= self.max_total_turns:
                        self.stopped_reason = "MAX_TOTAL_TURNS"
                        break
                    if deadline_m is not None and time.monotonic() >= deadline_m:
                        self.stopped_reason = "MAX_RUNTIME_SEC"
                        break

                    if not probed_cache or (time.monotonic() - probed_at) >= 60.0:
                        ext_pids = [
                            str(r["provider_id"])
                            for r in conn.execute(
                                "SELECT DISTINCT provider_id FROM agents WHERE session_id = ? AND provider_id != 'agy-native'",
                                (self.session_id,),
                            ).fetchall()
                            if str(r["provider_id"]) in self.registry._adapters
                        ]
                        if ext_pids:
                            probed_cache = self.registry._probe_provider_ids_parallel(conn, ext_pids)
                        probed_at = time.monotonic()
                        if self._stop_event.is_set():
                            break
                        if deadline_m is not None and time.monotonic() >= deadline_m:
                            self.stopped_reason = "MAX_RUNTIME_SEC"
                            break

                    plan = compute_wakeup_plan(conn, self.session_id)
                    ext_w = list(plan.get("external_wakeups") or [])
                    agy_w = plan.get("agy_native_wakeups") or []
                    if is_expert:
                        mention_ext_ids = {str(it.get("target_agent_id") or "") for it in ext_w}
                        seen_ext = set(mention_ext_ids)
                        idle_ext = {
                            str(r["agent_id"]): (
                                str(r["provider_id"]),
                                _resolve_effective_agent_role(conn, self.session_id, str(r["agent_id"]), str(r["role"] or "")),
                            )
                            for r in conn.execute(
                                "SELECT agent_id, provider_id, role FROM agents "
                                "WHERE session_id = ? AND provider_id != 'agy-native' AND status IN ('idle','waiting')",
                                (self.session_id,),
                            ).fetchall()
                        }
                        ready_ext_owners = {
                            str(w["owner_agent_id"] or "")
                            for w in wi_all
                            if str(w["status"]) == "ready" and str(w["owner_agent_id"] or "") in idle_ext
                        }
                        # 1) Wake external owner of any 'ready' work item.
                        for oid in sorted(ready_ext_owners):
                            if oid not in seen_ext:
                                ext_w.append({"target_agent_id": oid, "provider_id": idle_ext[oid][0], "reason": "work_ready"})
                                seen_ext.add(oid)
                        # 1b) Bounded recovery wakeup for abandoned external 'in_progress' items (owner idle, not in_flight).
                        recovery_keys_by_agent: dict[str, list[tuple[str, str]]] = {}
                        for w in wi_all:
                            if str(w["status"]) != "in_progress":
                                continue
                            wid = str(w["work_id"])
                            oid = str(w["owner_agent_id"] or "")
                            if not oid or oid not in idle_ext or oid in in_flight or oid in disabled:
                                continue
                            akey = (wid, oid)
                            tries = abandoned_retries.get(akey, 0)
                            if tries >= 2:
                                continue
                            recovery_keys_by_agent.setdefault(oid, []).append(akey)
                            if oid not in seen_ext:
                                ext_w.append({"target_agent_id": oid, "provider_id": idle_ext[oid][0], "reason": "work_in_progress_recovery"})
                                seen_ext.add(oid)
                        # 2) Single-flight reviewer routing for 'in_review' items missing a review on current_artifact_id.
                        claimed_reviewers: set[str] = set()
                        pending_review_count = 0
                        for w in wi_all:
                            if str(w["status"]) != "in_review":
                                continue
                            wid = str(w["work_id"])
                            cur_art = str(w["current_artifact_id"] or "")
                            oid = str(w["owner_agent_id"] or "")
                            art_author = ""
                            if cur_art:
                                ar = conn.execute(
                                    "SELECT author_agent_id FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                                    (self.session_id, cur_art),
                                ).fetchone()
                                art_author = str(ar["author_agent_id"] or "") if ar else ""
                                already_rev = conn.execute(
                                    "SELECT COUNT(*) AS c FROM reviews WHERE session_id = ? AND work_id = ? AND artifact_id = ?",
                                    (self.session_id, wid, cur_art),
                                ).fetchone()["c"]
                                if int(already_rev) > 0:
                                    review_claims.pop((wid, cur_art), None)
                                    continue
                            pending_review_count += 1
                            rkey = (wid, cur_art)
                            existing_claim = review_claims.get(rkey, "")
                            if existing_claim:
                                if existing_claim in in_flight:
                                    claimed_reviewers.add(existing_claim)
                                    continue
                                if existing_claim in idle_ext and existing_claim not in disabled:
                                    claimed_reviewers.add(existing_claim)
                                    if existing_claim not in seen_ext:
                                        ext_w.append({"target_agent_id": existing_claim, "provider_id": idle_ext[existing_claim][0], "reason": "work_in_review"})
                                        seen_ext.add(existing_claim)
                                    continue
                                review_claims.pop(rkey, None)
                            eligible = [
                                (aid_c, pid_c, role_c)
                                for aid_c, (pid_c, role_c) in sorted(idle_ext.items())
                                if _supports_autonomous_board_tools(pid_c)
                                and role_c in EXPERT_REVIEWER_ROLES
                                and aid_c != oid
                                and aid_c != art_author
                                and aid_c not in in_flight
                                and aid_c not in disabled
                                and aid_c not in claimed_reviewers
                            ]
                            if not eligible:
                                continue
                            role_rank = {"reviewer": 0, "verifier": 1, "team_lead": 2, "cluster_lead": 3, "coordinator": 4, "arbiter": 5}
                            picked_aid, picked_pid, _ = min(
                                eligible,
                                key=lambda x: (0 if x[0] in mention_ext_ids else 1, role_rank.get(x[2], 9), x[0]),
                            )
                            review_claims[rkey] = picked_aid
                            claimed_reviewers.add(picked_aid)
                            if picked_aid not in seen_ext:
                                ext_w.append({"target_agent_id": picked_aid, "provider_id": picked_pid, "reason": "work_in_review"})
                                seen_ext.add(picked_aid)
                        # Defer redundant external reviewers/managers when an in_review item already has a single-flight reviewer
                        # and the other manager owns no ready work item.
                        if claimed_reviewers and pending_review_count <= len(claimed_reviewers):
                            ext_w = [
                                it
                                for it in ext_w
                                if (
                                    str(it.get("target_agent_id") or "") in claimed_reviewers
                                    or str(it.get("target_agent_id") or "") in ready_ext_owners
                                    or str(it.get("target_agent_id") or "") in recovery_keys_by_agent
                                    or str(it.get("reason") or "") == "work_in_progress_recovery"
                                    or idle_ext.get(str(it.get("target_agent_id") or ""), ("", ""))[1] not in EXPERT_REVIEWER_ROLES
                                )
                            ]
                    else:
                        recovery_keys_by_agent = {}
                    plan_slots = int(plan.get("available_slots") or 0)
                    free_slots = min(max(0, self.max_concurrent - len(in_flight)), max(0, plan_slots))
                    if self.max_total_turns is not None:
                        rem_turns = self.max_total_turns - (self.turns_completed + self.turns_failed + len(in_flight))
                        free_slots = min(free_slots, max(0, rem_turns))
                    now_m = time.monotonic()

                    if native_block_since is not None and now_m - native_block_since >= self.native_wait_timeout_sec:
                        self.stopped_reason = "BLOCKED_ON_NATIVE_VOTERS"
                        break

                    if (
                        is_df
                        and not blocked_on_native_votes
                        and self.no_progress_timeout_sec is not None
                        and (now_m - last_protocol_progress_ts) >= self.no_progress_timeout_sec
                    ):
                        self.stopped_reason = "STALLED_NO_PROGRESS"
                        break

                    submitted: list[str] = []
                    for item in ext_w:
                        if free_slots <= 0:
                            break
                        aid = str(item["target_agent_id"])
                        if aid in in_flight or not _retry_ready(aid, now_m):
                            continue
                        pid = str(item.get("provider_id") or "")
                        if pid != "opencodex":
                            reason = f"NATIVE_BOARD_TOOLS_UNSUPPORTED: provider '{pid}' lacks native board tools for autonomous dispatch."
                            disabled[aid] = reason
                            with self._lock:
                                self.disabled_agents[aid] = reason
                                self.agent_errors[aid] = reason
                                self.last_error = reason
                            continue
                        in_flight[aid] = pool.submit(
                            self.registry.dispatch_one_external_agent,
                            self.db_path,
                            self.session_id,
                            aid,
                            self.receipts_dir,
                            task_prompt="",
                            auto_post=True,
                            enable_board_tools=True,
                            preprobed=probed_cache.get(pid),
                            expected_generation=self._expected_generation,
                            cancel_event=self._stop_event,
                            deadline_monotonic=deadline_m,
                            require_board_tools=True,
                        )
                        submitted.append(aid)
                        for akey in recovery_keys_by_agent.get(aid, ()):
                            abandoned_retries[akey] = abandoned_retries.get(akey, 0) + 1
                        free_slots -= 1

                    # Nudge only when truly idle and not awaiting native votes.
                    if (
                        not blocked_on_native_votes
                        and not in_flight
                        and not ext_w
                        and not agy_w
                        and not has_pending_execution
                        and (now_m - last_activity_ts) >= self.idle_nudge_sec
                        and free_slots > 0
                    ):
                        if self.consecutive_nudges >= self.max_idle_nudges:
                            self.stopped_reason = "STALLED_NO_PROGRESS"
                            break
                        cands = conn.execute(
                            """
                            SELECT a.agent_id, a.provider_id
                            FROM agents a
                            LEFT JOIN dogfight_fighters f
                              ON f.session_id = a.session_id AND f.agent_id = a.agent_id
                            WHERE a.session_id = ?
                              AND a.provider_id != 'agy-native'
                              AND a.status IN ('idle','waiting')
                              AND (? = 0 OR f.combat_status = 'active')
                            ORDER BY a.last_active_at ASC, a.last_woken_at ASC, a.agent_id ASC
                            """,
                            (self.session_id, 1 if is_df else 0),
                        ).fetchall()
                        for cand in cands:
                            aid = str(cand["agent_id"])
                            pid = str(cand["provider_id"])
                            if pid != "opencodex":
                                if aid not in disabled:
                                    reason = f"NATIVE_BOARD_TOOLS_UNSUPPORTED: provider '{pid}' lacks native board tools for autonomous dispatch."
                                    disabled[aid] = reason
                                    with self._lock:
                                        self.disabled_agents[aid] = reason
                                        self.agent_errors[aid] = reason
                                continue
                            if not _retry_ready(aid, now_m):
                                continue
                            in_flight[aid] = pool.submit(
                                self.registry.dispatch_one_external_agent,
                                self.db_path,
                                self.session_id,
                                aid,
                                self.receipts_dir,
                                task_prompt="",
                                auto_post=True,
                                enable_board_tools=True,
                                preprobed=probed_cache.get(pid),
                                expected_generation=self._expected_generation,
                                cancel_event=self._stop_event,
                                deadline_monotonic=deadline_m,
                                require_board_tools=True,
                            )
                            submitted.append(aid)
                            with self._lock:
                                self.consecutive_nudges += 1
                            last_activity_ts = now_m
                            break

                    if submitted:
                        last_activity_ts = time.monotonic()
                        with self._lock:
                            self._in_flight_futures = dict(in_flight)
                            self.in_flight_ids = sorted(in_flight.keys())
                        self._emit({"event": "dispatched", "agent_ids": submitted})
                    elif not in_flight and not agy_w:
                        active_ext = [
                            str(r["agent_id"])
                            for r in conn.execute(
                                """
                                SELECT a.agent_id
                                FROM agents a
                                LEFT JOIN dogfight_fighters f
                                  ON f.session_id = a.session_id AND f.agent_id = a.agent_id
                                WHERE a.session_id = ?
                                  AND a.provider_id != 'agy-native'
                                  AND a.status IN ('idle','waiting')
                                  AND (? = 0 OR f.combat_status = 'active')
                                """,
                                (self.session_id, 1 if is_df else 0),
                            ).fetchall()
                        ]
                        if active_ext and all(aid in disabled for aid in active_ext):
                            self.stopped_reason = "ALL_EXTERNAL_AGENTS_DISABLED"
                            break
                finally:
                    conn.close()

                self._stop_event.wait(self.poll_interval_sec)
        except Exception as exc:
            self.stopped_reason = f"ERROR: {type(exc).__name__}: {redact_diagnostic_text(exc)}"
            with self._lock:
                self.last_error = self.stopped_reason
            self._emit({"event": "error", "error": self.stopped_reason})
        finally:
            if not self.stopped_reason and self._stop_event.is_set():
                self.stopped_reason = "EXPLICIT_STOP"
            for fut in in_flight.values():
                if not fut.done():
                    fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            with self._lock:
                self._in_flight_futures = dict(in_flight)
                alive = sorted(aid for aid, f in in_flight.items() if not f.done())
                self.in_flight_ids = alive
                self.stopping = bool(alive)
                self.running = False
            self._emit({"event": "stopped", "reason": self.stopped_reason, "workers_alive": len(alive)})

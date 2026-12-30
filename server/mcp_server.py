#!/usr/bin/env python3
"""Agora standalone MCP server (pure Python stdlib, newline-delimited JSON-RPC 2.0 over stdio)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
import traceback
from typing import Any

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from server.auth_gate import (  # noqa: E402
    execute_hive_reset,
    get_active_grant_status,
    grant_direct_scope,
    request_hive_reset,
    resolve_reset_request,
    revoke_session_grants,
)
from server.expert_system import (  # noqa: E402
    VALID_BUDGET_SCOPES,
    VALID_DECISION_RESOLUTIONS,
    VALID_REVIEW_VERDICTS,
    VALID_WORK_KINDS,
    add_work_dependency,
    assign_role,
    claim_work_lease,
    compute_expert_dispatch_plan,
    create_work_item,
    escalate_decision,
    get_plan_approval_status,
    release_work_lease,
    resolve_decision,
    review_plan,
    set_budget_allocation,
    submit_artifact,
    submit_plan,
    submit_review,
)
from server.verification_engine import (  # noqa: E402
    VALID_CLAIM_STATUSES,
    VALID_ELIMINATION_MODES,
    VALID_FINDING_CATEGORIES,
    VALID_FINDING_VERDICTS,
    VALID_GATE_STATUSES,
    VALID_SEVERITIES,
    adjudicate_finding,
    annihilate_cluster,
    cast_elimination_vote,
    compute_cluster_verification_summary,
    normalize_elimination_mode,
    respond_to_finding,
    review_claim,
    set_quality_gate,
    submit_claim,
    submit_finding,
)
from server.dogfight import (  # noqa: E402
    DOGFIGHT_PUBLIC_ACTIONS,
    agree_proposal,
    assert_not_dogfight_adjudication,
    assert_role_allowed_in_dogfight,
    build_dogfight_snapshot,
    concede_fighter,
    ensure_dogfight_state,
    is_dogfight_session,
    mark_dogfight_stopped,
    register_dogfight_fighter,
    reset_dogfight_state,
    validate_and_prepare_combat_metadata,
    verify_dogfight,
)
from server.hive_db import (  # noqa: E402
    append_event,
    compute_plugin_build_id,
    connect_db,
    db_path_for_dir,
    get_default_data_dir,
    resolve_safe_workspace_root as _resolve_safe_workspace_root,
    get_hive_meta,
    init_db,
    json_dumps,
    json_loads,
    list_hive_backups,
    new_id,
    resolve_default_data_dir_info,
    utc_now,
    write_transaction,
)
from server.permissions import (  # noqa: E402
    DEFAULT_PERMISSIONS,
    IMMUTABLE_DENIED_TARGETS,
    manage_permissions,
    resolve_effective_permissions,
    unique_target_session,
)
from server.prompt_compiler import compile_agent_prompt  # noqa: E402
from server.providers.base import (  # noqa: E402
    ProviderUnavailableError,
    redact_diagnostic_text,
    sanitize_diagnostic_obj,
    truncate_utf8_bytes,
)
from server.providers.registry import (  # noqa: E402
    ALLOWED_PROVIDER_CONFIG_KEYS,
    AutonomousSessionRunner,
    ProviderRegistry,
    _check_token_budget,
)
from server.topology import (  # noqa: E402
    authorize_channel_access,
    can_agent_view_channel,
    compute_wakeup_plan,
    mark_mentions_acknowledged,
    post_message,
    verify_nway_panel,
)
from server.worktree import create_cluster_worktree, is_strictly_inside  # noqa: E402

APP_URI = "ui://agora/app.html"
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agora", "version": "0.1.0"}

# Sidecar (`sidecars/agora_board/sidecar.json`) owns the single aux_pane UI plugin entrypoint;
# keep `agora_open` inline-only so AGY never shows duplicate "Agora" entries in Plugins.
PANE_META = {"ui": {"resourceUri": APP_URI}}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
MODEL_ONLY_META = {"ui": {"visibility": ["model"]}}


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": True}
    if required:
        s["required"] = required
    return s


def _tool_result(summary_text: str, data: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": summary_text}],
        "structuredContent": data,
        "isError": is_error,
    }


def session_belongs_to_conversation(conn: sqlite3.Connection, session_id: str, conversation_id: str) -> bool:
    """Return True when session_id belongs to conversation_id directly or via session_conversations."""
    sid = (session_id or "").strip()
    conv = (conversation_id or "").strip()
    if not sid or not conv:
        return False
    row = conn.execute(
        """
        SELECT 1 FROM sessions
        WHERE session_id = ?
          AND (
            conversation_id = ?
            OR session_id IN (SELECT session_id FROM session_conversations WHERE conversation_id = ?)
          )
        LIMIT 1
        """,
        (sid, conv, conv),
    ).fetchone()
    return row is not None


def _default_annotations(name: str) -> dict[str, bool]:
    read_only = {
        "agora_open",
        "agora_compile_prompt",
        "agora_verify_dogfight",
        "agora_autonomous_status",
        "agora_poll_wakeups",
        "agora_reset_status",
        "agora_expert_dispatch_plan",
        "agora_app_sync",
    }
    destructive = {
        "agora_hive_reset",
        "agora_session_clear",
        "agora_annihilate_cluster",
        "agora_vote_eliminate",
    }
    idempotent = read_only | {
        "agora_cluster_set_relation",
        "agora_autonomous_stop",
    }
    open_world = {
        "agora_open",
        "agora_app_sync",
        "agora_probe_providers",
        "agora_list_models",
        "agora_configure_provider",
        "agora_session_bootstrap",
        "agora_dispatch_external",
        "agora_autonomous_start",
        "agora_app_configure_provider",
    }
    return {
        "readOnlyHint": name in read_only,
        "destructiveHint": name in destructive,
        "idempotentHint": name in idempotent,
        "openWorldHint": name in open_world,
    }


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class AgoraService:
    def __init__(self, data_dir: str | Path, registry: ProviderRegistry | None = None) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path_for_dir(self.data_dir)
        self.backup_dir = self.data_dir / "backups"
        self.receipts_dir = self.data_dir / "receipts"
        self.worktrees_dir = self.data_dir / "worktrees"
        init_db(self.db_path)
        self.registry = registry or ProviderRegistry()
        self._lock = threading.RLock()
        self._autonomous_runners: dict[str, AutonomousSessionRunner] = {}

    def _conn(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _default_conversation_id(self, explicit: str = "", *, fallback_default: bool = False) -> str:
        val = (explicit or "").strip()
        if val:
            return val
        env_val = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if env_val:
            return env_val
        return "default" if fallback_default else ""

    def can_recycle_worker(self) -> bool:
        """Return True when no autonomous runner is currently running or draining."""
        with self._lock:
            for runner in self._autonomous_runners.values():
                if runner.running or not runner.is_drained():
                    return False
        return True

    def read_app_html(self) -> str:
        # Native Sidecar (sidecars/agora_board/) is the single canonical UI;
        # keep the MCP App inline resource as a tiny static launcher card (< 4 KB).
        return (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Agora</title>"
            "<style>"
            "body{margin:0;font-family:system-ui,-apple-system,sans-serif;padding:20px;"
            "background:var(--background,#f7f7f8);color:var(--foreground,#1f2328)}"
            ".card{max-width:460px;margin:0 auto;padding:18px 20px;border-radius:12px;"
            "border:1px solid rgba(128,128,128,.25);background:var(--card,#fff)}"
            "h2{margin:0 0 8px;font-size:16px}"
            "p{margin:0 0 12px;font-size:13px;line-height:1.5;opacity:.85}"
            "a{display:inline-block;padding:7px 14px;border-radius:8px;text-decoration:none;"
            "font-size:13px;font-weight:600;background:#2563eb;color:#fff}"
            "code{font-family:ui-monospace,monospace;font-size:12px}"
            "</style></head><body><div class=\"card\">"
            "<h2>Agora Board</h2>"
            "<p>The interactive Agora Hive &amp; Brawl board runs in the native Antigravity Sidecar pane.</p>"
            "<a href=\"sidecar://agora/agora_board/\">Open Agora Sidecar</a>"
            "</div></body></html>"
        )

    def build_hive_snapshot(
        self,
        session_id: str = "",
        conversation_id: str = "",
        since_event_seq: int = 0,
        refresh_providers: bool = False,
        view_as_agent_id: str = "",
    ) -> dict[str, Any]:
        conv = self._default_conversation_id(conversation_id, fallback_default=False)
        reset_conv = conv or "default"
        view_as = (view_as_agent_id or "").strip()
        conn = self._conn()
        try:
            mismatch_error = ""
            req_sid = (session_id or "").strip()
            if conv:
                sessions = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT * FROM sessions
                        WHERE conversation_id = ?
                           OR session_id IN (SELECT session_id FROM session_conversations WHERE conversation_id = ?)
                        ORDER BY updated_at DESC, session_id DESC
                        """,
                        (conv, conv),
                    ).fetchall()
                ]
                if req_sid and not session_belongs_to_conversation(conn, req_sid, conv):
                    active_sid = ""
                    mismatch_error = f"CONVERSATION_MISMATCH: session_id '{req_sid}' does not belong to conversation '{conv}'."
                else:
                    active_sid = req_sid
                    if not active_sid and sessions:
                        running = [s for s in sessions if s["status"] == "active"]
                        active_sid = (running[0] if running else sessions[0])["session_id"]
            elif req_sid:
                s_only = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (req_sid,)).fetchone()
                sessions = [dict(s_only)] if s_only else []
                active_sid = req_sid
            else:
                sessions = []
                active_sid = ""

            session_detail: dict[str, Any] | None = None
            clusters: list[dict[str, Any]] = []
            relations: list[dict[str, Any]] = []
            teams: list[dict[str, Any]] = []
            agents: list[dict[str, Any]] = []
            posts: list[dict[str, Any]] = []
            findings: list[dict[str, Any]] = []
            quality_gates: list[dict[str, Any]] = []
            claims: list[dict[str, Any]] = []
            votes: list[dict[str, Any]] = []
            role_assignments: list[dict[str, Any]] = []
            work_items: list[dict[str, Any]] = []
            work_dependencies: list[dict[str, Any]] = []
            task_leases: list[dict[str, Any]] = []
            artifacts: list[dict[str, Any]] = []
            reviews: list[dict[str, Any]] = []
            decisions: list[dict[str, Any]] = []
            budget_allocations: list[dict[str, Any]] = []
            expert_plan: dict[str, Any] = {}
            events: list[dict[str, Any]] = []
            wakeup_plan: dict[str, Any] = {}
            perm_audit: list[dict[str, Any]] = []
            runs: list[dict[str, Any]] = []

            if active_sid:
                srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (active_sid,)).fetchone()
                if srow:
                    session_detail = dict(srow)
                    for cr in conn.execute(
                        "SELECT * FROM clusters WHERE session_id = ? ORDER BY created_at ASC", (active_sid,)
                    ).fetchall():
                        cd = dict(cr)
                        cd.pop("integrity_hp", None)
                        cd.pop("max_integrity_hp", None)
                        cd["permissions"] = json_loads(cd.pop("permissions_json", "{}"), {})
                        cd["artifacts"] = json_loads(cd.pop("artifacts_json", "[]"), [])
                        cd["metadata"] = json_loads(cd.pop("metadata_json", "{}"), {})
                        vsum = compute_cluster_verification_summary(conn, active_sid, str(cd["cluster_id"]))
                        cd["verification_status"] = vsum["verification_status"]
                        cd["verification_summary"] = vsum
                        clusters.append(cd)
                    relations = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM cluster_relations WHERE session_id = ? ORDER BY source_cluster_id, target_cluster_id",
                            (active_sid,),
                        ).fetchall()
                    ]
                    for tr in conn.execute(
                        "SELECT * FROM teams WHERE session_id = ? ORDER BY created_at ASC", (active_sid,)
                    ).fetchall():
                        td = dict(tr)
                        td["alignment"] = json_loads(td.pop("alignment_json", "{}"), {})
                        td["permissions"] = json_loads(td.pop("permissions_json", "{}"), {})
                        td["metadata"] = json_loads(td.pop("metadata_json", "{}"), {})
                        teams.append(td)
                    for ar in conn.execute(
                        "SELECT * FROM agents WHERE session_id = ? ORDER BY created_at ASC", (active_sid,)
                    ).fetchall():
                        ad = dict(ar)
                        ad["permission_overrides"] = json_loads(ad.pop("permissions_json", "{}"), {})
                        ad["metadata"] = json_loads(ad.pop("metadata_json", "{}"), {})
                        try:
                            ad["effective_permissions"] = resolve_effective_permissions(
                                conn, ad["agent_id"], session_id=active_sid
                            )["effective"]
                        except Exception:
                            ad["effective_permissions"] = dict(DEFAULT_PERMISSIONS)
                        try:
                            compiled = compile_agent_prompt(conn, ad["agent_id"], session_id=active_sid)
                            ad["prompt_layers"] = compiled["layers"]
                            ad["prompt_sha256"] = compiled["sha256"]
                            ad["topology_kind"] = compiled["topology_kind"]
                        except Exception:
                            ad["prompt_layers"] = {}
                            ad["prompt_sha256"] = ""
                            ad["topology_kind"] = "solo"
                        unread = conn.execute(
                            "SELECT COUNT(*) AS c FROM mentions WHERE session_id = ? AND target_agent_id = ? AND status = 'unread'",
                            (active_sid, ad["agent_id"]),
                        ).fetchone()["c"]
                        ad["unread_mentions"] = int(unread)
                        agents.append(ad)
                    for pr in conn.execute(
                        "SELECT * FROM posts WHERE session_id = ? ORDER BY seq ASC LIMIT 400", (active_sid,)
                    ).fetchall():
                        if view_as and not can_agent_view_channel(conn, active_sid, view_as, str(pr["channel"])):
                            continue
                        pd = dict(pr)
                        pd["citations"] = json_loads(pd.pop("citations_json", "[]"), [])
                        pd["metadata"] = json_loads(pd.pop("metadata_json", "{}"), {})
                        if isinstance(pd["metadata"].get("combat"), dict):
                            pd["combat"] = pd["metadata"]["combat"]
                        mrows = conn.execute(
                            "SELECT target_agent_id, raw_token, mention_kind, status FROM mentions WHERE post_seq = ?",
                            (pd["seq"],),
                        ).fetchall()
                        pd["mentions"] = [dict(m) for m in mrows]
                        posts.append(pd)
                    findings = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM findings WHERE session_id = ? ORDER BY created_at DESC", (active_sid,)
                        ).fetchall()
                    ]
                    quality_gates = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM quality_gates WHERE session_id = ? ORDER BY cluster_id, gate_name", (active_sid,)
                        ).fetchall()
                    ]
                    claims = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM claims WHERE session_id = ? ORDER BY created_at DESC", (active_sid,)
                        ).fetchall()
                    ]
                    votes = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM elimination_votes WHERE session_id = ? ORDER BY created_at DESC",
                            (active_sid,),
                        ).fetchall()
                    ]
                    role_assignments = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM role_assignments WHERE session_id = ? ORDER BY agent_id",
                            (active_sid,),
                        ).fetchall()
                    ]
                    work_items = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM work_items WHERE session_id = ? ORDER BY priority ASC, created_at ASC",
                            (active_sid,),
                        ).fetchall()
                    ]
                    work_dependencies = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM work_dependencies WHERE session_id = ?",
                            (active_sid,),
                        ).fetchall()
                    ]
                    task_leases = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM task_leases WHERE session_id = ? ORDER BY leased_at DESC LIMIT 200",
                            (active_sid,),
                        ).fetchall()
                    ]
                    artifacts = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM artifacts WHERE session_id = ? ORDER BY created_at DESC LIMIT 200",
                            (active_sid,),
                        ).fetchall()
                    ]
                    reviews = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM reviews WHERE session_id = ? ORDER BY created_at DESC LIMIT 200",
                            (active_sid,),
                        ).fetchall()
                    ]
                    pending_decisions = [
                        {**dict(r), "options": json_loads(r["options_json"], [])}
                        for r in conn.execute(
                            "SELECT * FROM decisions WHERE session_id = ? AND status = 'pending_ceo' "
                            "ORDER BY created_at DESC, decision_id ASC",
                            (active_sid,),
                        ).fetchall()
                    ]
                    resolved_decisions = [
                        {**dict(r), "options": json_loads(r["options_json"], [])}
                        for r in conn.execute(
                            "SELECT * FROM decisions WHERE session_id = ? AND status != 'pending_ceo' "
                            "ORDER BY COALESCE(resolved_at, created_at) DESC, decision_id ASC LIMIT 100",
                            (active_sid,),
                        ).fetchall()
                    ]
                    decisions = pending_decisions + resolved_decisions
                    for d_item in decisions:
                        d_item.pop("options_json", None)
                    budget_allocations = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM budget_allocations WHERE session_id = ?",
                            (active_sid,),
                        ).fetchall()
                    ]
                    if work_items or decisions or str(srow["preset"] or "").lower() == "expert_system":
                        expert_plan = compute_expert_dispatch_plan(conn, active_sid)
                    raw_events = conn.execute(
                        "SELECT * FROM events WHERE (session_id = ? OR session_id = '') AND event_seq > ? ORDER BY event_seq ASC LIMIT 500",
                        (active_sid, int(since_event_seq or 0)),
                    ).fetchall()
                    for r in raw_events:
                        epayload = json_loads(r["payload_json"], {})
                        if view_as and r["event_type"] == "post_created":
                            ech = str(epayload.get("channel") or "#public")
                            if not can_agent_view_channel(conn, active_sid, view_as, ech):
                                continue
                        events.append(
                            {
                                "event_seq": int(r["event_seq"]),
                                "session_id": r["session_id"],
                                "event_type": r["event_type"],
                                "payload": epayload,
                                "created_at": r["created_at"],
                            }
                        )
                    wakeup_plan = compute_wakeup_plan(conn, active_sid)
                    perm_audit = [
                        {
                            "audit_id": r["audit_id"],
                            "target_kind": r["target_kind"],
                            "target_id": r["target_id"],
                            "action": r["action"],
                            "permissions": json_loads(r["permissions_json"], {}),
                            "actor": r["actor"],
                            "reason": r["reason"],
                            "created_at": r["created_at"],
                        }
                        for r in conn.execute(
                            "SELECT * FROM permission_audit_log WHERE session_id = ? ORDER BY audit_id DESC LIMIT 40",
                            (active_sid,),
                        ).fetchall()
                    ]
                    runs = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM provider_runs WHERE session_id = ? ORDER BY created_at DESC LIMIT 40",
                            (active_sid,),
                        ).fetchall()
                    ]

            models_bundle = self.registry.list_models(conn, available_only=False, refresh=refresh_providers)
            latest_ev = conn.execute("SELECT COALESCE(MAX(event_seq), 0) AS m FROM events").fetchone()["m"]
            dogfight_bundle = build_dogfight_snapshot(conn, active_sid) if active_sid else None
            diagnostics: dict[str, Any] | None = None
            if conv and not sessions:
                unbound_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM sessions WHERE TRIM(COALESCE(conversation_id, '')) = '' AND status = 'active'"
                ).fetchone()["c"]
                if int(unbound_cnt) > 0:
                    diagnostics = {
                        "code": "LEGACY_UNBOUND_SESSIONS",
                        "unbound_session_count": int(unbound_cnt),
                    }
            default_info = resolve_default_data_dir_info()
            storage_info = {
                "source": default_info["source"] if str(self.data_dir) == default_info["data_dir"] else "explicit",
                "data_dir": str(self.data_dir),
                "db_path": str(self.db_path),
                "legacy_db_present": bool(default_info.get("legacy_db_present", False))
                if str(self.data_dir) == default_info["data_dir"]
                else False,
            }

            return {
                "hive": {
                    "reset_epoch": int(get_hive_meta(conn, "reset_epoch", "1") or "1"),
                    "last_reset_at": get_hive_meta(conn, "last_reset_at", ""),
                    "last_event_seq": int(latest_ev),
                    "build_id": compute_plugin_build_id(_PLUGIN_ROOT),
                    "data_dir": str(self.data_dir),
                    "storage": storage_info,
                    "backups": list_hive_backups(self.backup_dir),
                },
                "conversation_id": conv,
                "view_as_agent_id": view_as,
                "reset_auth": get_active_grant_status(conn, reset_conv),
                "sessions": sessions,
                "active_session_id": active_sid,
                **({"error": "CONVERSATION_MISMATCH", "error_detail": mismatch_error} if mismatch_error else {}),
                **({"diagnostics": diagnostics} if diagnostics else {}),
                "session": session_detail,
                "dogfight": dogfight_bundle,
                "clusters": clusters,
                "relations": relations,
                "teams": teams,
                "agents": agents,
                "posts": posts,
                "findings": findings,
                "quality_gates": quality_gates,
                "claims": claims,
                "votes": votes,
                "role_assignments": role_assignments,
                "work_items": work_items,
                "work_dependencies": work_dependencies,
                "task_leases": task_leases,
                "artifacts": artifacts,
                "reviews": reviews,
                "decisions": decisions,
                "budget_allocations": budget_allocations,
                "expert_plan": expert_plan,
                "events": events,
                "wakeup_plan": wakeup_plan,
                "permission_audit": perm_audit,
                "provider_runs": runs,
                "providers": models_bundle.get("providers", []),
                "active_models": models_bundle.get("active_models", []),
                "unavailable_providers": models_bundle.get("unavailable_providers", []),
                "default_permissions": dict(DEFAULT_PERMISSIONS),
                "immutable_denied_targets": list(IMMUTABLE_DENIED_TARGETS),
            }
        finally:
            conn.close()

    def tool_definitions(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            {
                "name": "agora_open",
                "title": "Agora",
                "description": "Return the native Agora Sidecar launcher link (sidecar://agora/agora_board/) and live session status.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string", "description": "Optional session ID to focus."},
                        "refresh_providers": {"type": "boolean", "description": "Probe connected providers before rendering."},
                        "open_web_board": {"type": "boolean", "default": False, "description": "Optionally start the loopback-only standalone Web Board (127.0.0.1) and return its URL."},
                        "web_board_port": {"type": "integer", "default": 0, "description": "Optional loopback port for the standalone Web Board (0 = ephemeral)."},
                    }
                ),
                "_meta": PANE_META,
            },
            {
                "name": "agora_probe_providers",
                "description": "Probe AGY Native, OpenCodex, Codex OAuth, and Claude CLI connections and refresh dynamic model catalogs.",
                "inputSchema": _schema({}),
            },
            {
                "name": "agora_list_models",
                "description": "List dynamically activated models from currently connected and enabled providers (No Silent Fallback).",
                "inputSchema": _schema(
                    {
                        "available_only": {"type": "boolean", "default": True},
                        "refresh": {"type": "boolean", "default": False},
                    }
                ),
            },
            {
                "name": "agora_configure_provider",
                "description": "Enable/disable a provider or update its endpoint, concurrency, or opt-in token cap (max_total_tokens: 0 = unlimited).",
                "inputSchema": _schema(
                    {
                        "provider_id": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "config": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "url": {"type": "string"},
                                "api_mode": {"type": "string"},
                                "max_concurrent": {"type": "integer", "minimum": 1},
                                "max_total_tokens": {"type": "integer", "minimum": 0, "description": "0 = unlimited (default)."},
                                "timeout_sec": {"type": "number", "exclusiveMinimum": 0},
                                "custom_models": {"type": "array", "items": {"type": "string"}},
                                "cli_path": {"type": "string"},
                                "extra_args": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                    ["provider_id"],
                ),
            },
            {
                "name": "agora_session_bootstrap",
                "description": (
                    "Atomically create a full Agora session (session, clusters, teams, relations, agents, "
                    "optional opening #public post, compiled prompts, and optional autonomous runner start) "
                    "in a single MCP call with single-pass parallel provider probing and zero partial rows on failure."
                ),
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "title": {"type": "string"},
                        "goal": {"type": "string"},
                        "preset": {"type": "string", "default": "freeform"},
                        "workspace_root": {"type": "string"},
                        "max_concurrent_active": {"type": "integer", "default": 6},
                        "max_mentions_per_post": {"type": "integer", "default": 6},
                        "allow_adversarial": {"type": "boolean"},
                        "verification_mode": {"type": "string", "enum": ["findings_gates", "claims_findings"]},
                        "elimination_mode": {"type": "string", "enum": list(VALID_ELIMINATION_MODES)},
                        "defense_window_turns": {"type": "integer"},
                        "vote_quorum_ratio": {"type": "number"},
                        "read_only": {"type": "boolean"},
                        "token_budget": {"type": "integer"},
                        "clusters": {"type": "array", "items": {"type": "object"}},
                        "relations": {"type": "array", "items": {"type": "object"}},
                        "agents": {"type": "array", "items": {"type": "object"}},
                        "opening_post": {"type": ["string", "object"]},
                        "role_assignments": {"type": "array", "items": {"type": "object"}},
                        "work_items": {"type": "array", "items": {"type": "object"}},
                        "quality_gates": {"type": "array", "items": {"type": "object"}},
                        "budgets": {"type": "array", "items": {"type": "object"}},
                        "compile_prompts": {"type": "boolean", "default": True},
                        "include_native_prompts_in_text": {"type": "boolean", "default": True},
                        "start_autonomous": {
                            "type": "boolean",
                            "description": "Defaults to true for dogfight and expert_system presets (auto-starts AutonomousSessionRunner); false otherwise. Pass explicit false to opt out.",
                        },
                        "runner_options": {"type": "object"},
                        "skip_model_check": {"type": "boolean", "default": False},
                        "open_web_board": {"type": "boolean", "default": False, "description": "Optionally start the loopback-only standalone Web Board (127.0.0.1) and return its URL."},
                        "web_board_port": {"type": "integer", "default": 0, "description": "Optional loopback port for the standalone Web Board (0 = ephemeral)."},
                    },
                    ["title"],
                ),
            },
            {
                "name": "agora_session_create",
                "description": "Create a new Agora Hive session (freeform, collaborative, trustworthy_audit, dogfight, cluster_warfare, or expert_system).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "title": {"type": "string"},
                        "goal": {"type": "string"},
                        "preset": {"type": "string"},
                        "workspace_root": {"type": "string"},
                        "max_concurrent_active": {"type": "integer"},
                        "max_mentions_per_post": {"type": "integer"},
                        "allow_adversarial": {"type": "boolean"},
                        "verification_mode": {"type": "string", "enum": ["findings_gates", "claims_findings"]},
                        "elimination_mode": {
                            "type": "string",
                            "enum": list(VALID_ELIMINATION_MODES),
                        },
                        "defense_window_turns": {"type": "integer"},
                        "vote_quorum_ratio": {"type": "number"},
                        "read_only": {"type": "boolean"},
                        "token_budget": {"type": "integer"},
                    },
                    ["title"],
                ),
            },
            {
                "name": "agora_session_control",
                "description": "Pause, resume, update settings, or archive an Agora session.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["pause", "resume", "archive", "update"]},
                        "updates": {"type": "object"},
                    },
                    ["session_id", "action"],
                ),
            },
            {
                "name": "agora_session_close",
                "description": "Close an Agora session (freezes board read-only, marks active workers stopped, returns AGY handles to kill, expires session grants).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "summary": {"type": "string"},
                        "conversation_id": {"type": "string"},
                    },
                    ["session_id"],
                ),
            },
            {
                "name": "agora_session_clear",
                "description": "Clear an Agora session board or execution history with pre-clear snapshot (scopes: board_only, board_and_memory, full_session).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "scope": {"type": "string", "enum": ["board_only", "board_and_memory", "full_session"]},
                        "reason": {"type": "string"},
                    },
                    ["session_id"],
                ),
            },
            {
                "name": "agora_cluster_create",
                "description": "Create or update a Cluster unit (isolated, collaborative, or adversarial posture) inside a session.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "name": {"type": "string"},
                        "mission": {"type": "string"},
                        "posture_mode": {"type": "string", "enum": ["isolated", "collaborative", "adversarial"]},
                        "dispatch_policy": {"type": "string", "enum": ["lead_only", "all_leads", "all_active"]},
                        "workspace_policy": {"type": "string", "enum": ["inherit", "share", "worktree"]},
                        "workspace_root": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "token_budget": {"type": "integer"},
                        "permissions": {"type": "object"},
                    },
                    ["session_id", "name"],
                ),
            },
            {
                "name": "agora_cluster_set_relation",
                "description": "Set diplomatic/operational relation between two clusters for N-way collaboration or warfare.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "source_cluster_id": {"type": "string"},
                        "target_cluster_id": {"type": "string"},
                        "relation": {"type": "string", "enum": ["isolated", "allied", "collaborative", "rival", "hostile"]},
                        "bidirectional": {"type": "boolean", "default": True},
                        "notes": {"type": "string"},
                    },
                    ["session_id", "source_cluster_id", "target_cluster_id", "relation"],
                ),
            },
            {
                "name": "agora_team_create",
                "description": "Create a Team unit with teamwork alignment profile and group mention policy.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "team_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "name": {"type": "string"},
                        "alignment": {"type": "object"},
                        "mention_policy": {"type": "string", "enum": ["all", "lead_only", "quorum_k", "idle_only"]},
                        "quorum_k": {"type": "integer"},
                        "private_room_enabled": {"type": "boolean"},
                        "permissions": {"type": "object"},
                    },
                    ["session_id", "name"],
                ),
            },
            {
                "name": "agora_agent_register",
                "description": "Register an agent in a session (optionally under a cluster/team). Validates that provider:model is currently connected (No Silent Fallback).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "team_id": {"type": "string"},
                        "role": {"type": "string"},
                        "provider_id": {"type": "string"},
                        "model_id": {"type": "string"},
                        "effort": {"type": "string"},
                        "brief": {"type": "string"},
                        "runtime_handle": {"type": "string"},
                        "workspace_mode": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "permissions": {"type": "object"},
                        "skip_model_check": {"type": "boolean"},
                    },
                    ["session_id", "display_name", "provider_id", "model_id"],
                ),
            },
            {
                "name": "agora_agent_update",
                "description": "Update one agent (agent_id + updates) or multiple agents atomically (batch: [{agent_id, updates}]). updates.model_id and optional provider_id require a non-working agent with no posts.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "updates": {"type": "object"},
                        "batch": {
                            "type": "array",
                            "items": _schema(
                                {"agent_id": {"type": "string"}, "updates": {"type": "object"}},
                                ["agent_id", "updates"],
                            ),
                        },
                    }
                ),
            },
            {
                "name": "agora_manage_permissions",
                "description": "Dynamically grant, revoke, set, create_custom, delete_custom, or inspect permissions on an agent, team, or cluster.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "target_kind": {"type": "string", "enum": ["agent", "team", "cluster"]},
                        "target_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["grant", "revoke", "set", "create_custom", "delete_custom", "inspect"]},
                        "permissions": {"type": "object"},
                        "actor": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    ["target_kind", "target_id", "action"],
                ),
            },
            {
                "name": "agora_compile_prompt",
                "description": "Compile the 4-layer prompt (L0 Swarm Base -> L1 Team/Cluster Doctrine -> L2 Role -> L3 Brief/Capabilities) for an agent.",
                "inputSchema": _schema({"session_id": {"type": "string"}, "agent_id": {"type": "string"}}, ["agent_id"]),
            },
            {
                "name": "agora_post",
                "description": "Post a message to an Agora board channel with automatic @agent/@team/@cluster/@role/@faction/@allies/@opponents/@all routing.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "channel": {"type": "string", "default": "#public"},
                        "author_agent_id": {"type": "string"},
                        "author_kind": {"type": "string", "enum": ["agent", "user", "system"], "default": "agent"},
                        "post_type": {"type": "string", "default": "message"},
                        "body": {"type": "string"},
                        "reply_to_seq": {"type": "integer"},
                        "combat": {
                            "type": "object",
                            "description": "Optional nested JSON combat object (NEVER pass a quoted string). Required target_cluster_id or target_agent_id for attack/defense/counter.",
                            "additionalProperties": False,
                            "required": ["action"],
                            "properties": {
                                "action": {"type": "string", "enum": list(DOGFIGHT_PUBLIC_ACTIONS)},
                                "target_agent_id": {"type": "string"},
                                "target_cluster_id": {"type": "string"},
                                "reply_to_seq": {"type": "integer"},
                            },
                        },
                    },
                    ["session_id", "body"],
                ),
            },
            {
                "name": "agora_dogfight_concede",
                "description": "Voluntarily concede an active fighter in an unmediated dogfight session. Server posts [굴복], auto-eliminates factions at 0 standing, and locks SURRENDER_VICTORY when 1 faction remains.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "reason": {"type": "string"},
                        "reply_to_seq": {"type": "integer"},
                        "caller_agent_id": {"type": "string", "description": "Required matching fighter identity asserting voluntary self-concession."},
                    },
                    ["session_id", "agent_id", "reason", "caller_agent_id"],
                ),
            },
            {
                "name": "agora_dogfight_agree",
                "description": "Record or withdraw explicit acceptance of a specific public proposal post in a dogfight session. Unanimous active-fighter agreement ends the brawl in CONVERGENCE.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "proposal_seq": {"type": "integer"},
                        "withdraw": {"type": "boolean", "default": False},
                        "caller_agent_id": {"type": "string", "description": "Required matching fighter identity asserting voluntary agreement/withdrawal."},
                    },
                    ["session_id", "agent_id", "proposal_seq", "caller_agent_id"],
                ),
            },
            {
                "name": "agora_verify_dogfight",
                "description": "Read-only authoritative status of an unmediated dogfight session (IN_PROGRESS, SURRENDER_VICTORY, CONVERGENCE, or STOPPED) and standing roster counts.",
                "inputSchema": _schema({"session_id": {"type": "string"}}, ["session_id"]),
            },
            {
                "name": "agora_read_board",
                "description": "Read board posts by session/channel/since_seq and optionally acknowledge unread mentions for an agent.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "channel": {"type": "string"},
                        "since_seq": {"type": "integer", "default": 0},
                        "limit": {"type": "integer", "default": 50},
                        "viewer_agent_id": {"type": "string"},
                        "viewer_kind": {"type": "string", "enum": ["agent", "user"]},
                        "ack_agent_id": {"type": "string"},
                    },
                    ["session_id"],
                ),
            },
            {
                "name": "agora_poll_wakeups",
                "description": "Compute fair N-way LRU wakeup queues split into agy_native_wakeups and external_wakeups.",
                "inputSchema": _schema({"session_id": {"type": "string"}}, ["session_id"]),
            },
            {
                "name": "agora_dispatch_external",
                "description": "Dispatch one or more external provider agents (OpenCodex / Codex OAuth / Claude CLI) in bounded parallel and post their replies.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_ids": {"type": "array", "items": {"type": "string"}},
                        "task_prompt": {"type": "string"},
                        "channel": {"type": "string", "default": "#public"},
                        "auto_post": {"type": "boolean", "default": True},
                        "enable_board_tools": {"type": "boolean", "default": True},
                    },
                    ["session_id", "agent_ids"],
                ),
            },
            {
                "name": "agora_autonomous_start",
                "description": (
                    "Start the built-in event-driven asynchronous autonomous runner for external agents "
                    "(zero rounds, zero coordinator directives, unlimited turns/runtime by default). "
                    "NEVER invent max_total_turns or max_runtime_sec unless the user explicitly requested a cap."
                ),
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "max_concurrent": {"type": "integer", "default": 8},
                        "max_total_turns": {
                            "type": "integer",
                            "default": 0,
                            "description": "Omit or 0 = unlimited until conclusion or explicit stop. Only set >0 if user asked.",
                        },
                        "max_runtime_sec": {
                            "type": "number",
                            "default": 0,
                            "description": "Omit or 0 = unlimited until conclusion or explicit stop. Only set >0 if user asked.",
                        },
                        "idle_nudge_sec": {"type": "number", "default": 10},
                    },
                    ["session_id"],
                ),
            },
            {
                "name": "agora_autonomous_status",
                "description": "Read-only status of a session's autonomous runner, optionally bundling dogfight verification, wakeup plan, and recent board posts in 1 call (never acks mentions).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "include_dogfight": {"type": "boolean", "default": False},
                        "include_wakeups": {"type": "boolean", "default": False},
                        "include_board": {"type": "boolean", "default": False},
                        "viewer_agent_id": {"type": "string", "description": "Optional agent_id whose board visibility to enforce when include_board=true. Omit for #public only."},
                        "since_seq": {"type": "integer", "default": 0},
                        "limit": {"type": "integer", "default": 20},
                    },
                    ["session_id"],
                ),
            },
            {
                "name": "agora_autonomous_stop",
                "description": "Stop a session's built-in autonomous runner cleanly.",
                "inputSchema": _schema({"session_id": {"type": "string"}}, ["session_id"]),
            },
            {
                "name": "agora_finding_submit",
                "description": "Submit an evidence-backed Finding (defect, counterexample, design_refutation, security, etc.) against a cluster onto #public.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "target_cluster_id": {"type": "string"},
                        "reporter_cluster_id": {"type": "string"},
                        "reporter_agent_id": {"type": "string"},
                        "category": {"type": "string", "enum": list(VALID_FINDING_CATEGORIES)},
                        "severity": {"type": "string", "enum": list(VALID_SEVERITIES), "default": "major"},
                        "title": {"type": "string"},
                        "target_artifact_id": {"type": "string"},
                        "target_revision": {"type": "string"},
                        "evidence_ref": {"type": "string"},
                        "reproduction_ref": {"type": "string"},
                    },
                    ["session_id", "target_cluster_id", "category", "evidence_ref"],
                ),
            },
            {
                "name": "agora_finding_respond",
                "description": "Respond to an open Finding with a rebuttal or a patch reference on #public.",
                "inputSchema": _schema(
                    {
                        "finding_id": {"type": "string"},
                        "defender_agent_id": {"type": "string"},
                        "response_type": {"type": "string", "enum": ["rebuttal", "patch"], "default": "rebuttal"},
                        "response_text": {"type": "string"},
                        "patch_ref": {"type": "string"},
                    },
                    ["finding_id", "response_text"],
                ),
            },
            {
                "name": "agora_finding_adjudicate",
                "description": "Adjudicate a Finding (confirmed, dismissed, resolved, retest_failed) with neutral arbiter verification and decoupled disposition.",
                "inputSchema": _schema(
                    {
                        "finding_id": {"type": "string"},
                        "arbiter_id": {"type": "string"},
                        "verdict": {"type": "string", "enum": list(VALID_FINDING_VERDICTS)},
                        "severity": {"type": "string", "enum": list(VALID_SEVERITIES)},
                        "rationale": {"type": "string"},
                        "verification_ref": {"type": "string"},
                        "trigger_disposition": {"type": "boolean", "default": False},
                    },
                    ["finding_id", "verdict"],
                ),
            },
            {
                "name": "agora_quality_gate_set",
                "description": "Set or update a Quality Gate on a cluster (enforces no-self-approval when marking passed).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "gate_name": {"type": "string"},
                        "status": {"type": "string", "enum": list(VALID_GATE_STATUSES)},
                        "required": {"type": "boolean", "default": True},
                        "evidence_ref": {"type": "string"},
                        "producer_agent_id": {"type": "string"},
                        "verifier_agent_id": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    ["session_id", "cluster_id", "gate_name", "status"],
                ),
            },
            {
                "name": "agora_claim_submit",
                "description": "Submit a hypothesis/Claim for N-way design/research evaluation on #public.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "author_agent_id": {"type": "string"},
                        "statement": {"type": "string"},
                        "evidence_ref": {"type": "string"},
                    },
                    ["session_id", "cluster_id", "statement"],
                ),
            },
            {
                "name": "agora_claim_review",
                "description": "Update a Claim status (under_review, supported, inconclusive, refuted, revised).",
                "inputSchema": _schema(
                    {
                        "claim_id": {"type": "string"},
                        "status": {"type": "string", "enum": list(VALID_CLAIM_STATUSES)},
                        "reviewer_id": {"type": "string"},
                        "rationale": {"type": "string"},
                        "evidence_ref": {"type": "string"},
                    },
                    ["claim_id", "status"],
                ),
            },
            {
                "name": "agora_vote_eliminate",
                "description": "Cast an elimination or spare vote on a cluster (triggers annihilation on quorum in vote_elimination mode).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "target_cluster_id": {"type": "string"},
                        "voter_id": {"type": "string"},
                        "vote": {"type": "string", "enum": ["eliminate", "spare"]},
                        "reason": {"type": "string"},
                    },
                    ["session_id", "target_cluster_id", "voter_id", "vote"],
                ),
            },
            {
                "name": "agora_annihilate_cluster",
                "description": "Annihilate a cluster safely (archive, absorb, or purge_worktree strictly inside plugin temp worktrees).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "disposition": {"type": "string", "enum": ["archive", "absorb", "purge_worktree"], "default": "archive"},
                        "victor_cluster_id": {"type": "string"},
                        "reason": {"type": "string"},
                        "actor": {"type": "string"},
                    },
                    ["session_id", "cluster_id"],
                ),
            },
            # ---- Expert System Tools ----
            {
                "name": "agora_expert_assign_role",
                "description": "Assign a corporate role (and optional player-coach coding flag) to an agent in an expert_system session.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "role": {"type": "string"},
                        "department_cluster_id": {"type": "string"},
                        "team_id": {"type": "string"},
                        "is_player_coach": {"type": "boolean", "default": False},
                        "title": {"type": "string"},
                    },
                    ["session_id", "agent_id", "role"],
                ),
            },
            {
                "name": "agora_expert_work_create",
                "description": "Create a work item in the session DAG (with cycle-checked depends_on links).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "title": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "team_id": {"type": "string"},
                        "owner_agent_id": {"type": "string"},
                        "description": {"type": "string"},
                        "acceptance_criteria": {"type": "string"},
                        "priority": {"type": "integer", "default": 2},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "requires_ceo": {"type": "boolean", "default": False},
                        "estimated_tokens": {"type": "integer", "default": 0},
                        "work_kind": {"type": "string", "enum": list(VALID_WORK_KINDS), "default": "task"},
                        "requires_audit_approval": {"type": "boolean"},
                        "plan_revision": {"type": "string", "default": ""},
                    },
                    ["session_id", "title"],
                ),
            },
            {
                "name": "agora_expert_plan_submit",
                "description": "Submit a Management plan artifact (work_kind='plan') for independent Audit approval. Pass supersede=true to revise a previously approved plan and re-gate downstream items.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "work_id": {"type": "string"},
                        "title": {"type": "string"},
                        "author_agent_id": {"type": "string"},
                        "revision": {"type": "string", "default": "r1"},
                        "ref_path": {"type": "string"},
                        "summary": {"type": "string"},
                        "supersede": {"type": "boolean", "default": False},
                    },
                    ["session_id", "work_id", "title", "author_agent_id"],
                ),
            },
            {
                "name": "agora_expert_plan_review",
                "description": "Submit an independent Audit decision on a plan/audit work item (requires explicit artifact_id; rejects self-approval, non-audit roles, and stale revisions).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "work_id": {"type": "string"},
                        "reviewer_agent_id": {"type": "string"},
                        "verdict": {"type": "string", "enum": list(VALID_REVIEW_VERDICTS)},
                        "artifact_id": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    ["session_id", "work_id", "reviewer_agent_id", "verdict", "artifact_id"],
                ),
            },
            {
                "name": "agora_expert_work_lease",
                "description": "Claim or release an atomic lease on a ready work item (enforces unfinished dependencies & lease conflict).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "work_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["claim", "release"], "default": "claim"},
                        "ttl_sec": {"type": "integer", "default": 1800},
                    },
                    ["session_id", "work_id"],
                ),
            },
            {
                "name": "agora_expert_artifact_submit",
                "description": "Submit a deliverable artifact linked to a work item and transition it to in_review.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "work_id": {"type": "string"},
                        "title": {"type": "string"},
                        "author_agent_id": {"type": "string"},
                        "artifact_kind": {"type": "string", "default": "deliverable"},
                        "ref_path": {"type": "string"},
                        "revision": {"type": "string", "default": "r1"},
                        "summary": {"type": "string"},
                    },
                    ["session_id", "work_id", "title"],
                ),
            },
            {
                "name": "agora_expert_review_submit",
                "description": "Submit an independent review on a work item/artifact (no self-approval; approved promotes unblocked downstream items).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "work_id": {"type": "string"},
                        "reviewer_agent_id": {"type": "string"},
                        "verdict": {"type": "string", "enum": list(VALID_REVIEW_VERDICTS)},
                        "artifact_id": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    ["session_id", "work_id", "reviewer_agent_id", "verdict"],
                ),
            },
            {
                "name": "agora_expert_decision_escalate",
                "description": "Escalate an exception-only policy/budget/scope decision to the CEO (user).",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "title": {"type": "string"},
                        "summary": {"type": "string"},
                        "work_id": {"type": "string"},
                        "cluster_id": {"type": "string"},
                        "raised_by_agent_id": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                    },
                    ["session_id", "title", "summary"],
                ),
            },
            {
                "name": "agora_expert_decision_resolve",
                "description": "Resolve a pending CEO escalation (approved or rejected) and update linked work item status.",
                "inputSchema": _schema(
                    {
                        "decision_id": {"type": "string"},
                        "resolution": {"type": "string", "enum": list(VALID_DECISION_RESOLUTIONS)},
                        "resolved_by": {"type": "string", "default": "ceo_user"},
                        "rationale": {"type": "string"},
                    },
                    ["decision_id", "resolution"],
                ),
            },
            {
                "name": "agora_expert_budget_set",
                "description": "Set token_limit and max_concurrency budget allocation for a session, cluster, or team.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "scope_kind": {"type": "string", "enum": list(VALID_BUDGET_SCOPES)},
                        "scope_id": {"type": "string"},
                        "token_limit": {"type": "integer", "default": 0},
                        "max_concurrency": {"type": "integer", "default": 0},
                    },
                    ["session_id", "scope_kind", "scope_id"],
                ),
            },
            {
                "name": "agora_expert_dispatch_plan",
                "description": "Compute deterministic on-demand dispatch plan (ready/blocked items, leases, CEO decisions, recommendations).",
                "inputSchema": _schema({"session_id": {"type": "string"}}, ["session_id"]),
            },
            {
                "name": "agora_hive_reset",
                "description": "Reset the entire Hive. ALWAYS requires an explicit user grant (One time or At this session). Without a valid grant, creates a pending approval ticket instead.",
                "inputSchema": _schema(
                    {
                        "conversation_id": {"type": "string"},
                        "request_id": {"type": "string"},
                        "mode": {"type": "string", "enum": ["snapshot_reset", "hard_purge"], "default": "snapshot_reset"},
                        "reason": {"type": "string"},
                        "confirm_request_only": {"type": "boolean", "default": False},
                    }
                ),
            },
            {
                "name": "agora_reset_status",
                "description": "Check current Hive Reset authorization status (none, one_time, or session) and pending reset requests.",
                "inputSchema": _schema({"conversation_id": {"type": "string"}}),
            },
            # ---- App-Only Tools (NEVER visible to LLM models) ----
            {
                "name": "agora_app_sync",
                "description": "App-only incremental Hive state sync.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "since_event_seq": {"type": "integer"},
                        "refresh_providers": {"type": "boolean"},
                        "view_as_agent_id": {"type": "string"},
                    }
                ),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_resolve_reset",
                "description": "App-only user approval/denial for a Hive Reset request (One time / At this session / Deny).",
                "inputSchema": _schema(
                    {
                        "request_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "scope": {"type": "string", "enum": ["one_time", "session", "deny"]},
                    },
                    ["scope"],
                ),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_revoke_reset_grant",
                "description": "App-only revoke of active Hive Reset grants for the current conversation.",
                "inputSchema": _schema({"conversation_id": {"type": "string"}}),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_post_user",
                "description": "App-only user message post directly onto an Agora board channel.",
                "inputSchema": _schema(
                    {
                        "session_id": {"type": "string"},
                        "channel": {"type": "string"},
                        "body": {"type": "string"},
                        "reply_to_seq": {"type": "integer"},
                    },
                    ["session_id", "body"],
                ),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_control_session",
                "description": "App-only session pause/resume/clear/close/create trigger.",
                "inputSchema": _schema(
                    {
                        "action": {"type": "string", "enum": ["pause", "resume", "clear", "close", "create", "annihilate"]},
                        "session_id": {"type": "string"},
                        "payload": {"type": "object"},
                    },
                    ["action"],
                ),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_manage_entity",
                "description": "App-only cluster/team/agent/permission CRUD helper.",
                "inputSchema": _schema(
                    {
                        "action": {"type": "string"},
                        "payload": {"type": "object"},
                    },
                    ["action", "payload"],
                ),
                "_meta": APP_ONLY_META,
            },
            {
                "name": "agora_app_configure_provider",
                "description": "App-only provider probe or config update.",
                "inputSchema": _schema(
                    {
                        "action": {"type": "string", "enum": ["probe_all", "configure"]},
                        "provider_id": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "config": {"type": "object"},
                    },
                    ["action"],
                ),
                "_meta": APP_ONLY_META,
            },
        ]
        for t in tools:
            if "annotations" not in t:
                t["annotations"] = _default_annotations(t["name"])
        return tools

    def call_tool(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        params = args if isinstance(args, dict) else {}
        with self._lock:
            try:
                return self._dispatch_tool(name, params)
            except ProviderUnavailableError as exc:
                return _tool_result(f"PROVIDER_UNAVAILABLE: {exc}", {"error": "PROVIDER_UNAVAILABLE", "message": str(exc)}, True)
            except PermissionError as exc:
                return _tool_result(str(exc), {"error": "PERMISSION_DENIED", "message": str(exc)}, True)
            except Exception as exc:
                return _tool_result(f"ERROR ({name}): {exc}", {"error": type(exc).__name__, "message": str(exc)}, True)

    def _dispatch_tool(self, name: str, p: dict[str, Any]) -> dict[str, Any]:
        if name == "agora_open":
            snap = self.build_hive_snapshot(
                session_id=str(p.get("session_id") or ""),
                conversation_id=str(p.get("conversation_id") or ""),
                refresh_providers=bool(p.get("refresh_providers", False)),
            )
            active = snap["active_session_id"] or "none"
            msg = f"Agora Sidecar: [Agora](sidecar://agora/agora_board/) (session={active}, epoch={snap['hive']['reset_epoch']}, active_models={len(snap['active_models'])})."
            if bool(p.get("open_web_board", False)):
                from server.web_board import ensure_web_board_running

                conv_wb = self._default_conversation_id(str(p.get("conversation_id") or ""))
                wb_info = ensure_web_board_running(
                    str(self.data_dir),
                    session_id=str(snap["active_session_id"] or p.get("session_id") or ""),
                    conversation_id=conv_wb,
                    port=int(p.get("web_board_port") or 0),
                    service=self,
                )
                snap["web_board"] = wb_info
                if wb_info.get("url"):
                    msg += f"\nWeb Board: {wb_info['url']}"
            return _tool_result(msg, snap)

        if name == "agora_app_sync":
            snap = self.build_hive_snapshot(
                session_id=str(p.get("session_id") or ""),
                conversation_id=str(p.get("conversation_id") or ""),
                since_event_seq=int(p.get("since_event_seq") or 0),
                refresh_providers=bool(p.get("refresh_providers", False)),
                view_as_agent_id=str(p.get("view_as_agent_id") or ""),
            )
            return _tool_result("ok", snap)

        if name == "agora_probe_providers":
            conn = self._conn()
            try:
                statuses = self.registry.probe_all(conn)
                bundle = self.registry.list_models(conn, available_only=True, refresh=False)
                default_info = resolve_default_data_dir_info()
                storage_info = {
                    "source": default_info["source"] if str(self.data_dir) == default_info["data_dir"] else "explicit",
                    "data_dir": str(self.data_dir),
                    "db_path": str(self.db_path),
                    "legacy_db_present": bool(default_info.get("legacy_db_present", False))
                    if str(self.data_dir) == default_info["data_dir"]
                    else False,
                }
                statuses = sanitize_diagnostic_obj(statuses)
                bundle = sanitize_diagnostic_obj(bundle)
                lines = [f"Probed {len(statuses)} providers; {bundle['active_count']} active model(s)."]
                for st in statuses:
                    avail = [str(m.get("model_id")) for m in (st.get("models") or []) if m.get("available")]
                    mtxt = ", ".join(avail) if avail else redact_diagnostic_text(st.get("detail") or "none", 300)
                    lines.append(f"- {st['provider_id']} (status={st['status']}, enabled={st['enabled']}): {mtxt}")
                return _tool_result(
                    "\n".join(lines),
                    {"providers": statuses, "storage": storage_info, **bundle},
                )
            finally:
                conn.close()

        if name == "agora_list_models":
            conn = self._conn()
            try:
                bundle = self.registry.list_models(
                    conn,
                    available_only=bool(p.get("available_only", True)),
                    refresh=bool(p.get("refresh", False)),
                )
                bundle = sanitize_diagnostic_obj(bundle)
                by_pid: dict[str, list[str]] = {}
                for m in bundle.get("active_models") or []:
                    by_pid.setdefault(str(m.get("provider_id") or "?"), []).append(str(m.get("model_id") or "?"))
                lines = [f"{bundle['active_count']} model(s) currently active; {len(bundle['unavailable_providers'])} provider(s) unavailable."]
                for pid, mids in sorted(by_pid.items()):
                    lines.append(f"- {pid}: {', '.join(mids)}")
                for up in bundle.get("unavailable_providers") or []:
                    lines.append(f"- UNAVAILABLE {up['provider_id']} ({up['status']}): {redact_diagnostic_text(up.get('reason') or '', 300)}")
                return _tool_result("\n".join(lines), bundle)
            finally:
                conn.close()

        if name == "agora_configure_provider":
            conn = self._conn()
            try:
                st = self.registry.configure_provider(
                    conn,
                    str(p["provider_id"]),
                    enabled=p.get("enabled"),
                    config_patch=p.get("config"),
                )
                eff_cfg = st.get("effective_config") or {}
                cap = int(eff_cfg.get("max_total_tokens") or 0)
                cap_lbl = "0 (unlimited)" if cap == 0 else str(cap)
                used_g = int(st.get("used_global") or 0)
                return _tool_result(
                    f"Provider {st['provider_id']}: status={st['status']}, enabled={st['enabled']}, "
                    f"active_models={st['active_model_count']}, max_total_tokens={cap_lbl}, used_global={used_g}.",
                    st,
                )
            finally:
                conn.close()

        if name == "agora_session_bootstrap":
            t0 = time.perf_counter()
            conn = self._conn()
            try:
                sid = str(p.get("session_id") or new_id("sess")).strip()
                conv_id = self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=False)
                now = utc_now()
                preset = str(p.get("preset") or "freeform")
                is_df = preset.strip().lower() == "dogfight"
                allow_adv = 1 if p.get("allow_adversarial", preset in ("cluster_warfare", "dogfight")) else 0
                elim_mode = normalize_elimination_mode(
                    str(p.get("elimination_mode") or ("voluntary_surrender" if is_df else "manual_approval"))
                )
                ver_mode = str(p.get("verification_mode") or ("claims_findings" if preset == "nway_competition" else "findings_gates"))
                ws_root_default = _resolve_safe_workspace_root(str(p.get("workspace_root") or ""))
                compile_prompts = bool(p.get("compile_prompts", True))
                include_native_prompts_in_text = bool(p.get("include_native_prompts_in_text", True))
                is_expert = preset.strip().lower() == "expert_system"
                skip_model_check = bool(p.get("skip_model_check", False))
                raw_start_auto = p.get("start_autonomous")
                if raw_start_auto is None:
                    start_autonomous = (
                        preset.strip().lower() in ("dogfight", "expert_system")
                        and not skip_model_check
                    )
                else:
                    start_autonomous = bool(raw_start_auto)
                raw_role_assignments = p.get("role_assignments") if isinstance(p.get("role_assignments"), list) else []
                raw_work_items = p.get("work_items") if isinstance(p.get("work_items"), list) else []
                raw_quality_gates = p.get("quality_gates") if isinstance(p.get("quality_gates"), list) else []
                raw_budgets = p.get("budgets") if isinstance(p.get("budgets"), list) else []
                raw_runner_options = p.get("runner_options")
                if raw_runner_options is not None and not isinstance(raw_runner_options, dict):
                    raise ValueError("INVALID_RUNNER_OPTIONS: runner_options must be an object.")
                runner_options = raw_runner_options if isinstance(raw_runner_options, dict) else {}
                allowed_runner_keys = {"max_concurrent", "max_total_turns", "max_runtime_sec", "idle_nudge_sec"}
                if "session_id" in runner_options:
                    raise ValueError("INVALID_RUNNER_OPTIONS: 'session_id' cannot be overridden via runner_options.")
                bad_runner_keys = sorted(k for k in runner_options.keys() if k not in allowed_runner_keys)
                if bad_runner_keys:
                    raise ValueError(
                        f"INVALID_RUNNER_OPTIONS: unsupported key(s) {bad_runner_keys}; allowed: {sorted(allowed_runner_keys)}."
                    )
                validated_runner_options = {k: runner_options[k] for k in allowed_runner_keys if k in runner_options}

                raw_clusters = p.get("clusters") if isinstance(p.get("clusters"), list) else []
                raw_relations = p.get("relations") if isinstance(p.get("relations"), list) else []
                raw_top_agents = p.get("agents") if isinstance(p.get("agents"), list) else []

                # Flatten specs cleanly so we probe each unique provider ONCE before any DB writes.
                cluster_specs: list[dict[str, Any]] = []
                team_specs: list[dict[str, Any]] = []
                agent_specs: list[dict[str, Any]] = []
                cluster_id_set: set[str] = set()
                cluster_name_map: dict[str, str] = {}
                ambiguous_cluster_names: set[str] = set()

                for c_in in raw_clusters:
                    if not isinstance(c_in, dict):
                        continue
                    c_name = str(c_in["name"])
                    cid = str(c_in.get("cluster_id") or new_id("cls")).strip()
                    if cid in cluster_id_set:
                        raise ValueError(f"Duplicate cluster_id in bootstrap: {cid!r}")
                    cluster_id_set.add(cid)
                    if c_name in cluster_name_map and cluster_name_map[c_name] != cid:
                        ambiguous_cluster_names.add(c_name)
                    else:
                        cluster_name_map[c_name] = cid
                    cluster_specs.append({**c_in, "_cid": cid, "_name": c_name})
                    for t_in in c_in.get("teams") or []:
                        if not isinstance(t_in, dict):
                            continue
                        tid = str(t_in.get("team_id") or new_id("tm")).strip()
                        team_specs.append({**t_in, "_tid": tid, "_cid": cid})
                        for m_in in t_in.get("members") or []:
                            if isinstance(m_in, dict):
                                agent_specs.append({**m_in, "_cid": cid, "_tid": tid})
                    for m_in in c_in.get("members") or []:
                        if isinstance(m_in, dict):
                            agent_specs.append({**m_in, "_cid": cid, "_tid": m_in.get("team_id") or None})

                def _resolve_cluster_ref(raw_ref: Any) -> str:
                    ref = str(raw_ref or "").strip()
                    if ref in cluster_id_set:
                        return ref
                    if ref in ambiguous_cluster_names:
                        raise ValueError(f"Ambiguous cluster name {ref!r}; reference by exact cluster_id.")
                    return cluster_name_map.get(ref, ref)

                for m_in in raw_top_agents:
                    if isinstance(m_in, dict):
                        raw_c = m_in.get("cluster_id")
                        resolved_c = _resolve_cluster_ref(raw_c) if raw_c else None
                        agent_specs.append({**m_in, "_cid": resolved_c, "_tid": m_in.get("team_id") or None})

                # Pre-probe & validate EVERY agent model BEFORE opening the write transaction (zero partial rows).
                if is_df:
                    for a_spec in agent_specs:
                        assert_role_allowed_in_dogfight(preset, str(a_spec.get("role") or "worker"))
                probed_map: dict[str, dict[str, Any]] = {}
                if not skip_model_check and agent_specs:
                    unique_pids = [str(a["provider_id"]) for a in agent_specs]
                    probed_map = self.registry._probe_provider_ids_parallel(conn, unique_pids)
                    for a_spec in agent_specs:
                        self.registry.assert_model_available(
                            conn,
                            str(a_spec["provider_id"]),
                            str(a_spec["model_id"]),
                            preprobed=probed_map.get(str(a_spec["provider_id"])),
                        )

                created_clusters: list[dict[str, Any]] = []
                created_teams: list[dict[str, Any]] = []
                created_relations: list[dict[str, Any]] = []
                created_agents: list[dict[str, Any]] = []
                created_role_assignments: list[dict[str, Any]] = []
                created_work_items: list[dict[str, Any]] = []
                created_quality_gates: list[dict[str, Any]] = []
                created_budgets: list[dict[str, Any]] = []
                opening_post_seq: int | None = None

                meta_init = (
                    {"mcp_lifecycle_approved": True, "approved_root_conversation_id": conv_id}
                    if conv_id
                    else {}
                )
                with write_transaction(conn):
                    conn.execute(
                        """
                        INSERT INTO sessions
                            (session_id, title, goal, preset, status, revision, workspace_root, conversation_id,
                             max_concurrent_active, max_mentions_per_post, allow_adversarial,
                             verification_mode, elimination_mode, defense_window_turns, vote_quorum_ratio, read_only,
                             token_budget, metadata_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 'active', 'r1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid, str(p["title"]), str(p.get("goal") or ""), preset, ws_root_default, conv_id,
                            int(p.get("max_concurrent_active") or 6), int(p["max_mentions_per_post"]) if p.get("max_mentions_per_post") is not None else 6,
                            allow_adv, ver_mode, elim_mode, int(p.get("defense_window_turns") or 2),
                            float(p.get("vote_quorum_ratio") or 0.66), 1 if p.get("read_only") else 0,
                            int(p.get("token_budget") or 0), json_dumps(meta_init), now, now,
                        ),
                    )
                    if conv_id:
                        conn.execute(
                            "INSERT OR IGNORE INTO session_conversations (session_id, conversation_id, role, created_at) VALUES (?, ?, 'coordinator', ?)",
                            (sid, conv_id, now),
                        )
                    append_event(conn, sid, "session_created", {"session_id": sid, "title": p["title"], "preset": preset, "bootstrap": True})
                    if is_df:
                        ensure_dogfight_state(conn, sid)

                    for cs in cluster_specs:
                        cid = cs["_cid"]
                        ws_policy = str(cs.get("workspace_policy") or "inherit")
                        ws_path = str(cs.get("workspace_path") or "").strip()
                        if ws_policy == "worktree" and not ws_path:
                            cand_root = _resolve_safe_workspace_root(str(cs.get("workspace_root") or ws_root_default))
                            if not cand_root:
                                raise ValueError("A safe workspace_root is required for worktree creation.")
                            ws_path = create_cluster_worktree(cand_root, self.worktrees_dir, sid, cid)
                        conn.execute(
                            """
                            INSERT INTO clusters
                                (cluster_id, session_id, name, mission, workspace_policy, workspace_path,
                                 posture_mode, dispatch_policy, verification_status,
                                 token_budget, status, permissions_json, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unverified', ?, 'active', ?, ?, ?)
                            """,
                            (
                                cid, sid, cs["_name"], str(cs.get("mission") or ""), ws_policy, ws_path,
                                str(cs.get("posture_mode") or "isolated"), str(cs.get("dispatch_policy") or "lead_only"),
                                int(cs.get("token_budget") or 0), json_dumps(cs.get("permissions") or {}), now, now,
                            ),
                        )
                        append_event(conn, sid, "cluster_created", {"cluster_id": cid, "name": cs["_name"]})
                        crow = dict(conn.execute("SELECT * FROM clusters WHERE session_id = ? AND cluster_id = ?", (sid, cid)).fetchone())
                        crow.pop("integrity_hp", None)
                        crow.pop("max_integrity_hp", None)
                        created_clusters.append(crow)

                    for ts in team_specs:
                        tid = ts["_tid"]
                        cid = ts["_cid"]
                        conn.execute(
                            """
                            INSERT INTO teams
                                (team_id, session_id, cluster_id, name, alignment_json, mention_policy,
                                 quorum_k, private_room_enabled, status, permissions_json, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                            """,
                            (
                                tid, sid, cid, str(ts["name"]), json_dumps(ts.get("alignment") or {}),
                                str(ts.get("mention_policy") or "all"), int(ts.get("quorum_k") or 2),
                                1 if ts.get("private_room_enabled", True) else 0,
                                json_dumps(ts.get("permissions") or {}), now, now,
                            ),
                        )
                        append_event(conn, sid, "team_created", {"team_id": tid, "cluster_id": cid, "name": ts["name"]})
                        created_teams.append(dict(conn.execute("SELECT * FROM teams WHERE session_id = ? AND team_id = ?", (sid, tid)).fetchone()))

                    for rel in raw_relations:
                        if not isinstance(rel, dict):
                            continue
                        src = _resolve_cluster_ref(rel.get("source") or rel.get("source_cluster_id") or "")
                        dst = _resolve_cluster_ref(rel.get("target") or rel.get("target_cluster_id") or "")
                        r_kind = str(rel["relation"])
                        r_notes = str(rel.get("notes") or "")
                        pairs = [(src, dst)]
                        if rel.get("bidirectional", True):
                            pairs.append((dst, src))
                        for a, b in pairs:
                            conn.execute(
                                """
                                INSERT INTO cluster_relations (session_id, source_cluster_id, target_cluster_id, relation, notes, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(session_id, source_cluster_id, target_cluster_id)
                                DO UPDATE SET relation = excluded.relation, notes = excluded.notes, updated_at = excluded.updated_at
                                """,
                                (sid, a, b, r_kind, r_notes, now),
                            )
                        append_event(conn, sid, "relation_updated", {"source": src, "target": dst, "relation": r_kind})
                        created_relations.append({"source": src, "target": dst, "relation": r_kind})

                    for a_spec in agent_specs:
                        aid = str(a_spec.get("agent_id") or new_id("ag")).strip()
                        pid = str(a_spec["provider_id"])
                        mid = str(a_spec["model_id"])
                        role = str(a_spec.get("role") or "worker")
                        cid = a_spec["_cid"]
                        tid = a_spec["_tid"]
                        conn.execute(
                            """
                            INSERT INTO agents
                                (agent_id, session_id, cluster_id, team_id, display_name, role,
                                 provider_id, model_id, effort, brief, runtime_handle,
                                 workspace_mode, workspace_path, status, permissions_json, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?)
                            """,
                            (
                                aid, sid, cid, tid, str(a_spec["display_name"]), role,
                                pid, mid, str(a_spec.get("effort") or "medium"), str(a_spec.get("brief") or ""),
                                str(a_spec.get("runtime_handle") or ""), str(a_spec.get("workspace_mode") or "inherit"),
                                str(a_spec.get("workspace_path") or ""), json_dumps(a_spec.get("permissions") or {}), now, now,
                            ),
                        )
                        if cid and role == "cluster_lead":
                            conn.execute("UPDATE clusters SET lead_agent_id = ? WHERE session_id = ? AND cluster_id = ?", (aid, sid, cid))
                        if tid and role == "team_lead":
                            conn.execute("UPDATE teams SET lead_agent_id = ? WHERE session_id = ? AND team_id = ?", (aid, sid, tid))
                        if is_df:
                            register_dogfight_fighter(conn, sid, aid, cid, role)
                        append_event(conn, sid, "agent_registered", {"agent_id": aid, "provider_id": pid, "model_id": mid, "cluster_id": cid, "team_id": tid})
                        entry: dict[str, Any] = {
                            "agent": dict(conn.execute("SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (sid, aid)).fetchone())
                        }
                        if compile_prompts and not is_expert:
                            entry["compiled_prompt"] = compile_agent_prompt(
                                conn, aid, provider_capabilities=probed_map.get(pid, {}).get("capabilities"), session_id=sid
                            )
                        created_agents.append(entry)

                    if is_expert:
                        explicit_ra_map = {
                            str(ra.get("agent_id") or "").strip(): ra
                            for ra in raw_role_assignments
                            if isinstance(ra, dict) and str(ra.get("agent_id") or "").strip()
                        }
                        for a_spec, ca in zip(agent_specs, created_agents):
                            ag = ca["agent"]
                            aid = str(ag["agent_id"])
                            ra_in = explicit_ra_map.pop(aid, {})
                            r_role = str(ra_in.get("role") or ag["role"] or "worker")
                            r_cid = _resolve_cluster_ref(ra_in["cluster_id"]) if ra_in.get("cluster_id") else ag["cluster_id"]
                            r_tid = str(ra_in["team_id"]) if ra_in.get("team_id") else ag["team_id"]
                            r_pc = bool(ra_in.get("is_player_coach", a_spec.get("is_player_coach", False)))
                            r_title = str(ra_in.get("title") or a_spec.get("title") or "")
                            created_role_assignments.append(
                                assign_role(
                                    conn, sid, aid, r_role,
                                    department_cluster_id=r_cid, team_id=r_tid,
                                    is_player_coach=r_pc, title=r_title,
                                )
                            )
                        for aid_rem, ra_in in explicit_ra_map.items():
                            created_role_assignments.append(
                                assign_role(
                                    conn, sid, aid_rem,
                                    str(ra_in.get("role") or "worker"),
                                    department_cluster_id=_resolve_cluster_ref(ra_in["cluster_id"]) if ra_in.get("cluster_id") else None,
                                    team_id=str(ra_in.get("team_id") or "") or None,
                                    is_player_coach=bool(ra_in.get("is_player_coach", False)),
                                    title=str(ra_in.get("title") or ""),
                                )
                            )

                    team_name_map = {str(t["name"]): str(t["team_id"]) for t in created_teams}
                    def _resolve_team_ref(raw_ref: Any) -> str | None:
                        ref = str(raw_ref or "").strip()
                        if not ref:
                            return None
                        return team_name_map.get(ref, ref)

                    for b_in in raw_budgets:
                        if not isinstance(b_in, dict):
                            continue
                        sk = str(b_in.get("scope_kind") or "session").strip().lower()
                        raw_sc_id = str(b_in.get("scope_id") or "").strip()
                        if sk == "session":
                            sc_id = sid
                        elif sk == "cluster":
                            sc_id = _resolve_cluster_ref(raw_sc_id) if raw_sc_id else ""
                        elif sk == "team":
                            sc_id = _resolve_team_ref(raw_sc_id) or ""
                        else:
                            sc_id = raw_sc_id
                        created_budgets.append(
                            set_budget_allocation(
                                conn, sid, sk, sc_id,
                                token_limit=int(b_in.get("token_limit") or 0),
                                max_concurrency=int(b_in.get("max_concurrency") or 0),
                            )
                        )

                    for w_in in raw_work_items:
                        if not isinstance(w_in, dict) or not str(w_in.get("title") or "").strip():
                            continue
                        w_cid = _resolve_cluster_ref(w_in["cluster_id"]) if w_in.get("cluster_id") else None
                        w_tid = _resolve_team_ref(w_in.get("team_id"))
                        w_deps = [str(d).strip() for d in (w_in.get("depends_on") or []) if str(d).strip()]
                        created_work_items.append(
                            create_work_item(
                                conn, sid, str(w_in["title"]),
                                cluster_id=w_cid,
                                team_id=w_tid,
                                owner_agent_id=str(w_in.get("owner_agent_id") or ""),
                                description=str(w_in.get("description") or ""),
                                acceptance_criteria=str(w_in.get("acceptance_criteria") or ""),
                                priority=int(w_in.get("priority") if w_in.get("priority") is not None else 2),
                                depends_on=w_deps,
                                requires_ceo=bool(w_in.get("requires_ceo", False)),
                                estimated_tokens=int(w_in.get("estimated_tokens") or 0),
                                work_id=str(w_in.get("work_id") or ""),
                                work_kind=str(w_in.get("work_kind") or "task"),
                                requires_audit_approval=(
                                    bool(w_in["requires_audit_approval"])
                                    if w_in.get("requires_audit_approval") is not None
                                    else None
                                ),
                                plan_revision=str(w_in.get("plan_revision") or ""),
                            )
                        )

                    for g_in in raw_quality_gates:
                        if not isinstance(g_in, dict) or not str(g_in.get("gate_name") or "").strip():
                            continue
                        g_cid = _resolve_cluster_ref(g_in.get("cluster_id") or "")
                        created_quality_gates.append(
                            set_quality_gate(
                                conn, sid, g_cid, str(g_in["gate_name"]),
                                str(g_in.get("status") or "pending"),
                                required=bool(g_in.get("required", True)),
                                evidence_ref=str(g_in.get("evidence_ref") or ""),
                                producer_agent_id=str(g_in.get("producer_agent_id") or ""),
                                verifier_agent_id=str(g_in.get("verifier_agent_id") or ""),
                                notes=str(g_in.get("notes") or ""),
                            )
                        )

                    if is_expert and compile_prompts:
                        # Compile prompts once after role/player-coach assignments are persisted (B1).
                        for ca in created_agents:
                            aid_c = str(ca["agent"]["agent_id"])
                            pid_c = str(ca["agent"]["provider_id"])
                            ca["agent"] = dict(conn.execute("SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (sid, aid_c)).fetchone())
                            ca["compiled_prompt"] = compile_agent_prompt(
                                conn, aid_c, provider_capabilities=probed_map.get(pid_c, {}).get("capabilities"), session_id=sid
                            )

                    op = p.get("opening_post")
                    if isinstance(op, str) and op.strip():
                        posted = post_message(conn, session_id=sid, channel="#public", author_agent_id="", author_kind="system", body=op.strip(), post_type="system")
                        opening_post_seq = posted["seq"]
                    elif isinstance(op, dict) and str(op.get("body") or "").strip():
                        posted = post_message(
                            conn,
                            session_id=sid,
                            channel=str(op.get("channel") or "#public"),
                            author_agent_id="",
                            author_kind="system",
                            body=str(op["body"]).strip(),
                            post_type=str(op.get("post_type") or "system"),
                        )
                        opening_post_seq = posted["seq"]

                sdict = dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone())
                active_models: list[dict[str, Any]] = []
                for st in probed_map.values():
                    if st.get("enabled") and st.get("status") == "connected":
                        active_models.extend([m for m in st.get("models") or [] if m.get("available")])
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                summary_lines = [
                    f"Bootstrapped Agora session {sid} (preset={sdict['preset']}, {len(created_clusters)} clusters, "
                    f"{len(created_teams)} teams, {len(created_agents)} agents, {len(created_relations)} relations, "
                    f"opening_post_seq={opening_post_seq}) in {elapsed_ms} ms."
                ]
                if created_clusters:
                    summary_lines.append("Clusters: " + ", ".join(f"{c['cluster_id']} ({c['name']})" for c in created_clusters))
                for ca in created_agents:
                    ag = ca.get("agent") or ca
                    type_hint = ""
                    if ag.get("provider_id") == "agy-native":
                        ag_role = str(ag.get("role") or "worker").lower()
                        is_pc = any(
                            ra.get("agent_id") == ag.get("agent_id") and bool(ra.get("is_player_coach"))
                            for ra in created_role_assignments
                        )
                        needs_write = (not is_df) and (
                            is_pc or ag_role in ("worker", "implementer", "specialist")
                        )
                        type_hint = f" [subagent={ 'agora-coder' if needs_write else 'agora-worker' }]"
                    summary_lines.append(
                        f"- {ag.get('agent_id')} | cluster={ag.get('cluster_id') or '-'} | role={ag.get('role')} | {ag.get('provider_id')}:{ag.get('model_id')}{type_hint}"
                    )
                if created_work_items or created_quality_gates or created_budgets:
                    summary_lines.append(
                        f"Expert setup: {len(created_role_assignments)} role_assignments, "
                        f"{len(created_work_items)} work_items, {len(created_quality_gates)} quality_gates, "
                        f"{len(created_budgets)} budgets."
                    )
                if compile_prompts and include_native_prompts_in_text:
                    native_entries = [ca for ca in created_agents if (ca.get("agent") or {}).get("provider_id") == "agy-native" and ca.get("compiled_prompt")]
                    if native_entries:
                        if preset.strip().lower() in ("dogfight", "expert_system"):
                            summary_lines.append(
                                "\nAutonomy hint: Spawn one `agora-monitor` subagent with session_id="
                                f"{sid} to wake sleeping agy-native workers via send_message (zero coordinator polling)."
                            )
                        summary_lines.append("\nAGY-Native Compiled Prompts (ready for invoke_subagent):")
                        used_bytes = len("\n".join(summary_lines).encode("utf-8"))
                        max_boot_bytes = 24000
                        for ne in native_entries:
                            ag = ne["agent"]
                            cp = str(ne["compiled_prompt"].get("compiled_prompt") or "")
                            block = f"\n--- [{ag['agent_id']}] ({ag['model_id']}, effort={ag['effort']}) ---\n{cp}"
                            blen = len(block.encode("utf-8"))
                            if used_bytes + blen <= max_boot_bytes:
                                summary_lines.append(block)
                                used_bytes += blen
                            else:
                                avail = max(0, max_boot_bytes - used_bytes - 120)
                                if avail > 200:
                                    cut, _ = truncate_utf8_bytes(block, avail)
                                    summary_lines.append(cut + "\n... (truncated; full prompt in structuredContent.agents)")
                                break
                runner_out: dict[str, Any] | None = None
                if start_autonomous:
                    ext_cnt = sum(1 for ca in created_agents if (ca.get("agent") or {}).get("provider_id") != "agy-native")
                    if ext_cnt > 0:
                        r_res = self._dispatch_tool(
                            "agora_autonomous_start",
                            {**validated_runner_options, "session_id": sid},
                        )
                        runner_out = {
                            "ok": not bool(r_res.get("isError")),
                            "summary": (r_res.get("content") or [{}])[0].get("text", ""),
                            "data": r_res.get("structuredContent") or {},
                        }
                        summary_lines.append("\nAutonomous runner: " + runner_out["summary"])
                summary_lines.append("Board UI: [Agora](sidecar://agora/agora_board/)")
                out_payload: dict[str, Any] = {
                    "session": sdict,
                    "clusters": created_clusters,
                    "teams": created_teams,
                    "relations": created_relations,
                    "agents": created_agents,
                    "role_assignments": created_role_assignments,
                    "work_items": created_work_items,
                    "quality_gates": created_quality_gates,
                    "budgets": created_budgets,
                    "opening_post_seq": opening_post_seq,
                    "active_models": active_models,
                    "elapsed_ms": elapsed_ms,
                }
                if runner_out is not None:
                    out_payload["autonomous_runner"] = runner_out
                if bool(p.get("open_web_board", False)):
                    from server.web_board import ensure_web_board_running

                    wb_info = ensure_web_board_running(
                        str(self.data_dir),
                        session_id=sid,
                        conversation_id=str(sdict.get("conversation_id") or ""),
                        port=int(p.get("web_board_port") or 0),
                        service=self,
                    )
                    out_payload["web_board"] = wb_info
                    if wb_info.get("url"):
                        summary_lines.append(f"Web Board: {wb_info['url']}")
                return _tool_result("\n".join(summary_lines), out_payload)
            finally:
                conn.close()

        if name == "agora_session_create":
            conn = self._conn()
            try:
                sid = str(p.get("session_id") or new_id("sess")).strip()
                conv_id = self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=False)
                now = utc_now()
                preset = str(p.get("preset") or "freeform")
                is_df = preset.strip().lower() == "dogfight"
                allow_adv = 1 if p.get("allow_adversarial", preset in ("cluster_warfare", "dogfight")) else 0
                elim_mode = normalize_elimination_mode(
                    str(p.get("elimination_mode") or ("voluntary_surrender" if is_df else "manual_approval"))
                )
                ver_mode = str(p.get("verification_mode") or ("claims_findings" if preset == "nway_competition" else "findings_gates"))
                meta_init = (
                    {"mcp_lifecycle_approved": True, "approved_root_conversation_id": conv_id}
                    if conv_id
                    else {}
                )
                conn.execute(
                    """
                    INSERT INTO sessions
                        (session_id, title, goal, preset, status, revision, workspace_root, conversation_id,
                         max_concurrent_active, max_mentions_per_post, allow_adversarial,
                         verification_mode, elimination_mode, defense_window_turns, vote_quorum_ratio, read_only,
                         token_budget, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'active', 'r1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        str(p["title"]),
                        str(p.get("goal") or ""),
                        preset,
                        _resolve_safe_workspace_root(str(p.get("workspace_root") or "")),
                        conv_id,
                        int(p.get("max_concurrent_active") or 6),
                        int(p["max_mentions_per_post"]) if p.get("max_mentions_per_post") is not None else 6,
                        allow_adv,
                        ver_mode,
                        elim_mode,
                        int(p.get("defense_window_turns") or 2),
                        float(p.get("vote_quorum_ratio") or 0.66),
                        1 if p.get("read_only") else 0,
                        int(p.get("token_budget") or 0),
                        json_dumps(meta_init),
                        now,
                        now,
                    ),
                )
                if conv_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO session_conversations (session_id, conversation_id, role, created_at) VALUES (?, ?, 'coordinator', ?)",
                        (sid, conv_id, now),
                    )
                append_event(conn, sid, "session_created", {"session_id": sid, "title": p["title"], "preset": preset})
                if is_df:
                    ensure_dogfight_state(conn, sid)
                sdict = dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone())
                return _tool_result(f"Created Agora session {sid} ({p['title']}).", sdict)
            finally:
                conn.close()

        if name == "agora_session_control":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                act = str(p["action"])
                now = utc_now()
                stop_runner: AutonomousSessionRunner | None = None
                with write_transaction(conn):
                    if act == "pause":
                        conn.execute(
                            "UPDATE sessions SET status = 'paused', execution_generation = execution_generation + 1, updated_at = ? WHERE session_id = ?",
                            (now, sid),
                        )
                    elif act == "resume":
                        conn.execute("UPDATE sessions SET status = 'active', updated_at = ? WHERE session_id = ?", (now, sid))
                    elif act == "archive":
                        arow = conn.execute("SELECT metadata_json FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                        ameta = json_loads(arow["metadata_json"], {}) if arow else {}
                        ameta["mcp_lifecycle_approved"] = False
                        conn.execute(
                            "UPDATE sessions SET status = 'archived', metadata_json = ?, execution_generation = execution_generation + 1, updated_at = ? WHERE session_id = ?",
                            (json_dumps(ameta), now, sid),
                        )
                    elif act == "update":
                        upd = p.get("updates") or {}
                        allowed = {
                            "title", "goal", "revision", "max_concurrent_active", "max_mentions_per_post",
                            "allow_adversarial", "verification_mode", "elimination_mode", "defense_window_turns", "vote_quorum_ratio",
                            "read_only", "token_budget",
                        }
                        cols, vals = [], []
                        for k, v in upd.items():
                            if k in allowed:
                                if k == "elimination_mode":
                                    v = normalize_elimination_mode(str(v))
                                cols.append(f"{k} = ?")
                                vals.append(int(v) if isinstance(v, bool) else v)
                        if cols:
                            cols.append("updated_at = ?")
                            vals.extend([now, sid])
                            conn.execute(f"UPDATE sessions SET {', '.join(cols)} WHERE session_id = ?", vals)
                    append_event(conn, sid, f"session_{act}", {"session_id": sid})
                    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                    if not srow:
                        raise ValueError(f"Session not found: {sid}")
                    sdict = dict(srow)
                if act in ("pause", "archive"):
                    with self._lock:
                        stop_runner = self._autonomous_runners.get(sid)
                    if stop_runner is not None:
                        stop_runner.stop()
                        if stop_runner.is_drained():
                            with self._lock:
                                if self._autonomous_runners.get(sid) is stop_runner:
                                    self._autonomous_runners.pop(sid, None)
                return _tool_result(f"Session {sid}: {act} complete (status={sdict['status']}).", sdict)
            finally:
                conn.close()

        if name == "agora_session_close":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                with write_transaction(conn):
                    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                    if not srow:
                        raise ValueError(f"Session not found: {sid}")
                    now = utc_now()
                    hrows = conn.execute(
                        "SELECT agent_id, provider_id, runtime_handle FROM agents WHERE session_id = ? AND status NOT IN ('retired','killed','eliminated')",
                        (sid,),
                    ).fetchall()
                    agy_handles = [str(r["runtime_handle"]) for r in hrows if r["provider_id"] == "agy-native" and r["runtime_handle"]]
                    ext_ids = [str(r["agent_id"]) for r in hrows if r["provider_id"] != "agy-native"]
                    summary = str(p.get("summary") or "Session closed.")
                    conn.execute(
                        "UPDATE agents SET status = 'retired', updated_at = ? WHERE session_id = ? AND status NOT IN ('eliminated','killed')",
                        (now, sid),
                    )
                    conn.execute(
                        "UPDATE mentions SET status = 'cancelled' WHERE session_id = ? AND status = 'unread'",
                        (sid,),
                    )
                    post_message(
                        conn, session_id=sid, channel="#public", author_agent_id="",
                        author_kind="system", body=f"[SESSION CLOSED] {summary}", post_type="system",
                    )
                    cmeta = json_loads(srow["metadata_json"], {})
                    cmeta["mcp_lifecycle_approved"] = False
                    conn.execute(
                        "UPDATE sessions SET status = 'closed', summary = ?, closed_at = ?, metadata_json = ?, execution_generation = execution_generation + 1, updated_at = ? WHERE session_id = ?",
                        (summary, now, json_dumps(cmeta), now, sid),
                    )
                    mark_dogfight_stopped(conn, sid)
                    conv = self._default_conversation_id(str(p.get("conversation_id") or ""))
                    revoked = revoke_session_grants(conn, conv, actor="session_close")
                with self._lock:
                    runner = self._autonomous_runners.get(sid)
                runner_drained = True
                workers_alive = 0
                if runner is not None:
                    runner.stop()
                    rst = runner.status()
                    workers_alive = int(rst.get("workers_alive") or 0)
                    runner_drained = runner.is_drained()
                    if runner_drained:
                        with self._lock:
                            if self._autonomous_runners.get(sid) is runner:
                                self._autonomous_runners.pop(sid, None)
                wb_stopped = False
                if "server.web_board" in sys.modules or (self.data_dir / "web_board.json").is_file():
                    try:
                        from server import web_board as wb_mod

                        wb_res = wb_mod.stop_web_board_for_session(sid, data_dir=str(self.data_dir))
                        wb_stopped = bool(isinstance(wb_res, dict) and wb_res.get("stopped"))
                    except Exception:
                        wb_stopped = False
                append_event(conn, sid, "session_closed", {"session_id": sid, "summary": summary, "workers_alive": workers_alive, "web_board_stopped": wb_stopped})
                close_lines = [
                    f"Session {sid} closed. {len(agy_handles)} AGY handle(s) to stop; {len(ext_ids)} external agent(s) "
                    + ("stopped" if runner_drained else f"stopping ({workers_alive} worker(s) still draining)")
                    + f"; reset grant revoked={revoked['revoked_count']}.",
                    f"agy_handles_to_kill: {', '.join(agy_handles) if agy_handles else 'none'}",
                    f"external_agent_ids_stopped: {', '.join(ext_ids) if ext_ids else 'none'}",
                ]
                return _tool_result(
                    "\n".join(close_lines),
                    {
                        "session_id": sid,
                        "status": "closed",
                        "summary": summary,
                        "agy_handles_to_kill": agy_handles,
                        "external_agent_ids_stopped": ext_ids,
                        "runner_drained": runner_drained,
                        "workers_alive": workers_alive,
                        "revoked_reset_grants": revoked["revoked_count"],
                        "web_board_stopped": wb_stopped,
                    },
                )
            finally:
                conn.close()

        if name == "agora_session_clear":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                scope = str(p.get("scope") or "board_only")
                if scope not in ("board_only", "board_and_memory", "full_session"):
                    raise ValueError(f"Unsupported clear scope: {scope}")
                srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                if not srow:
                    raise ValueError(f"Session not found: {sid}")
                from server.hive_db import create_hive_backup

                epoch = int(get_hive_meta(conn, "reset_epoch", "1") or "1")
                snap_path = create_hive_backup(self.db_path, self.backup_dir, epoch)
                now = utc_now()
                with write_transaction(conn):
                    conn.execute("DELETE FROM mentions WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM posts WHERE session_id = ?", (sid,))
                    if scope in ("board_and_memory", "full_session"):
                        conn.execute(
                            "UPDATE agents SET last_read_seq = 0, runtime_handle = CASE WHEN provider_id='agy-native' THEN runtime_handle ELSE '' END, updated_at = ? WHERE session_id = ?",
                            (now, sid),
                        )
                    if scope == "full_session":
                        for tbl in (
                            "reviews",
                            "artifacts",
                            "task_leases",
                            "work_dependencies",
                            "decisions",
                            "work_items",
                            "budget_allocations",
                            "role_assignments",
                            "findings",
                            "quality_gates",
                            "claims",
                            "attacks",
                            "elimination_votes",
                            "provider_runs",
                        ):
                            conn.execute(f"DELETE FROM {tbl} WHERE session_id = ?", (sid,))
                        conn.execute("UPDATE clusters SET status = 'active', verification_status = 'unverified', tokens_used = 0, updated_at = ? WHERE session_id = ?", (now, sid))
                        conn.execute("UPDATE teams SET status = 'active', updated_at = ? WHERE session_id = ?", (now, sid))
                        conn.execute("UPDATE agents SET status = 'idle', lease_id = '', tokens_used = 0, updated_at = ? WHERE session_id = ?", (now, sid))
                        clmeta = json_loads(srow["metadata_json"], {})
                        clmeta["mcp_lifecycle_approved"] = False
                        conn.execute(
                            "UPDATE sessions SET tokens_used = 0, status = 'active', metadata_json = ?, execution_generation = execution_generation + 1, updated_at = ? WHERE session_id = ?",
                            (json_dumps(clmeta), now, sid),
                        )
                        reset_dogfight_state(conn, sid)
                    else:
                        conn.execute(
                            "UPDATE sessions SET execution_generation = execution_generation + 1, updated_at = ? WHERE session_id = ?",
                            (now, sid),
                        )
                with self._lock:
                    runner = self._autonomous_runners.get(sid)
                if runner is not None:
                    runner.stop()
                    if runner.is_drained():
                        with self._lock:
                            if self._autonomous_runners.get(sid) is runner:
                                self._autonomous_runners.pop(sid, None)
                append_event(conn, sid, "session_cleared", {"session_id": sid, "scope": scope, "snapshot_path": snap_path, "reason": str(p.get("reason") or "")})
                return _tool_result(
                    f"Session {sid} cleared (scope={scope}). Backup saved to {snap_path}.",
                    {"session_id": sid, "scope": scope, "snapshot_path": snap_path},
                )
            finally:
                conn.close()

        if name == "agora_cluster_create":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                cid = str(p.get("cluster_id") or new_id("cls")).strip()
                now = utc_now()
                ws_policy = str(p.get("workspace_policy") or "inherit")
                ws_path = str(p.get("workspace_path") or "").strip()
                if ws_policy == "worktree" and not ws_path:
                    srow = conn.execute(
                        "SELECT workspace_root FROM sessions WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    candidate_root = _resolve_safe_workspace_root(
                        str(p.get("workspace_root") or (srow["workspace_root"] if srow else "") or "")
                    )
                    if not candidate_root:
                        raise ValueError("A safe workspace_root is required for worktree creation.")
                    ws_path = create_cluster_worktree(candidate_root, self.worktrees_dir, sid, cid)
                conn.execute(
                    """
                    INSERT INTO clusters
                        (cluster_id, session_id, name, mission, workspace_policy, workspace_path,
                         posture_mode, dispatch_policy, verification_status,
                         token_budget, status, permissions_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unverified', ?, 'active', ?, ?, ?)
                    ON CONFLICT(session_id, cluster_id) DO UPDATE SET
                        name = excluded.name,
                        mission = excluded.mission,
                        posture_mode = excluded.posture_mode,
                        dispatch_policy = excluded.dispatch_policy,
                        workspace_policy = excluded.workspace_policy,
                        workspace_path = excluded.workspace_path,
                        permissions_json = excluded.permissions_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cid,
                        sid,
                        str(p["name"]),
                        str(p.get("mission") or ""),
                        ws_policy,
                        ws_path,
                        str(p.get("posture_mode") or "isolated"),
                        str(p.get("dispatch_policy") or "lead_only"),
                        int(p.get("token_budget") or 0),
                        json_dumps(p.get("permissions") or {}),
                        now,
                        now,
                    ),
                )
                append_event(conn, sid, "cluster_created", {"cluster_id": cid, "name": p["name"]})
                crow = dict(conn.execute("SELECT * FROM clusters WHERE session_id = ? AND cluster_id = ?", (sid, cid)).fetchone())
                crow.pop("integrity_hp", None)
                crow.pop("max_integrity_hp", None)
                return _tool_result(f"Cluster {cid} ({p['name']}) ready.", crow)
            finally:
                conn.close()

        if name == "agora_cluster_set_relation":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                src = str(p["source_cluster_id"])
                dst = str(p["target_cluster_id"])
                rel = str(p["relation"])
                notes = str(p.get("notes") or "")
                now = utc_now()
                pairs = [(src, dst)]
                if p.get("bidirectional", True):
                    pairs.append((dst, src))
                for a, b in pairs:
                    conn.execute(
                        """
                        INSERT INTO cluster_relations (session_id, source_cluster_id, target_cluster_id, relation, notes, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id, source_cluster_id, target_cluster_id)
                        DO UPDATE SET relation = excluded.relation, notes = excluded.notes, updated_at = excluded.updated_at
                        """,
                        (sid, a, b, rel, notes, now),
                    )
                append_event(conn, sid, "relation_updated", {"source": src, "target": dst, "relation": rel})
                return _tool_result(f"Relation {src} <-> {dst} set to {rel}.", {"source": src, "target": dst, "relation": rel})
            finally:
                conn.close()

        if name == "agora_team_create":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                tid = str(p.get("team_id") or new_id("tm")).strip()
                now = utc_now()
                conn.execute(
                    """
                    INSERT INTO teams
                        (team_id, session_id, cluster_id, name, alignment_json, mention_policy,
                         quorum_k, private_room_enabled, status, permissions_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    ON CONFLICT(session_id, team_id) DO UPDATE SET
                        cluster_id = excluded.cluster_id,
                        name = excluded.name,
                        alignment_json = excluded.alignment_json,
                        mention_policy = excluded.mention_policy,
                        quorum_k = excluded.quorum_k,
                        private_room_enabled = excluded.private_room_enabled,
                        permissions_json = excluded.permissions_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        tid,
                        sid,
                        p.get("cluster_id") or None,
                        str(p["name"]),
                        json_dumps(p.get("alignment") or {}),
                        str(p.get("mention_policy") or "all"),
                        int(p.get("quorum_k") or 2),
                        1 if p.get("private_room_enabled", True) else 0,
                        json_dumps(p.get("permissions") or {}),
                        now,
                        now,
                    ),
                )
                append_event(conn, sid, "team_created", {"team_id": tid, "cluster_id": p.get("cluster_id"), "name": p["name"]})
                return _tool_result(
                    f"Team {tid} ({p['name']}) ready.",
                    dict(conn.execute("SELECT * FROM teams WHERE session_id = ? AND team_id = ?", (sid, tid)).fetchone()),
                )
            finally:
                conn.close()

        if name == "agora_agent_register":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                pid = str(p["provider_id"])
                mid = str(p["model_id"])
                if not p.get("skip_model_check"):
                    self.registry.assert_model_available(conn, pid, mid)
                aid = str(p.get("agent_id") or new_id("ag")).strip()
                now = utc_now()
                role = str(p.get("role") or "worker")
                cid = p.get("cluster_id") or None
                tid = p.get("team_id") or None
                srow_reg = conn.execute("SELECT preset FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                is_df_reg = bool(srow_reg and str(srow_reg["preset"] or "").strip().lower() == "dogfight")
                if is_df_reg:
                    assert_role_allowed_in_dogfight("dogfight", role)
                with write_transaction(conn):
                    if is_df_reg and role.strip().lower() != "coordinator" and cid:
                        st_chk = ensure_dogfight_state(conn, sid)
                        if str(st_chk.get("terminal_status") or "IN_PROGRESS") != "IN_PROGRESS":
                            raise ValueError("DOGFIGHT_CONCLUDED: Cannot register fighters after conclusion.")
                        if int(st_chk.get("roster_sealed") or 0) == 1:
                            raise ValueError("DOGFIGHT_ROSTER_SEALED: Cannot add fighters after combat has started.")
                    conn.execute(
                        """
                        INSERT INTO agents
                            (agent_id, session_id, cluster_id, team_id, display_name, role,
                             provider_id, model_id, effort, brief, runtime_handle,
                             workspace_mode, workspace_path, status, permissions_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?)
                        """,
                        (
                            aid, sid, cid, tid, str(p["display_name"]), role,
                            pid, mid, str(p.get("effort") or "medium"), str(p.get("brief") or ""),
                            str(p.get("runtime_handle") or ""), str(p.get("workspace_mode") or "inherit"),
                            str(p.get("workspace_path") or ""), json_dumps(p.get("permissions") or {}), now, now,
                        ),
                    )
                    if cid and role == "cluster_lead":
                        conn.execute("UPDATE clusters SET lead_agent_id = ? WHERE session_id = ? AND cluster_id = ?", (aid, sid, cid))
                    if tid and role == "team_lead":
                        conn.execute("UPDATE teams SET lead_agent_id = ? WHERE session_id = ? AND team_id = ?", (aid, sid, tid))
                    register_dogfight_fighter(conn, sid, aid, cid, role)
                    compiled = compile_agent_prompt(conn, aid, session_id=sid)
                    append_event(conn, sid, "agent_registered", {"agent_id": aid, "provider_id": pid, "model_id": mid, "cluster_id": cid, "team_id": tid})
                    agent_row_dict = dict(conn.execute("SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (sid, aid)).fetchone())
                return _tool_result(
                    f"Registered {aid} ({p['display_name']}) on {pid}:{mid} (topology={compiled['topology_kind']}).",
                    {
                        "agent": agent_row_dict,
                        "compiled_prompt": compiled,
                    },
                )
            finally:
                conn.close()

        if name == "agora_agent_update":
            conn = self._conn()
            try:
                allowed = {"display_name", "role", "cluster_id", "team_id", "effort", "brief", "runtime_handle",
                           "status", "workspace_mode", "workspace_path", "model_id", "provider_id"}
                raw_batch = p.get("batch")
                if raw_batch is not None:
                    if not isinstance(raw_batch, list) or not raw_batch:
                        raise ValueError("'batch' must be a non-empty list of {agent_id, updates}.")
                    items = raw_batch
                else:
                    if not p.get("agent_id") or not isinstance(p.get("updates"), dict):
                        raise ValueError("Provide either (agent_id, updates) or non-empty batch=[{agent_id, updates}].")
                    items = [{"agent_id": p["agent_id"], "updates": p["updates"]}]

                # Validate every item before writing so batch updates are atomic.
                prepared: list[tuple[str, dict[str, Any], sqlite3.Row]] = []
                for it in items:
                    if not isinstance(it, dict):
                        raise ValueError("Each batch entry must be an object with agent_id and updates.")
                    aid = str(it.get("agent_id") or "").strip()
                    upd = it.get("updates")
                    if not aid or not isinstance(upd, dict) or not upd:
                        raise ValueError(f"Agent update for {aid or '?'} requires a non-empty updates object.")
                    bad_keys = sorted(k for k in upd if k not in allowed)
                    if bad_keys:
                        raise ValueError(f"Unsupported agent update key(s) for {aid}: {bad_keys}. Allowed: {sorted(allowed)}.")
                    sid = str(p.get("session_id") or "").strip() or unique_target_session(conn, "agent", aid)
                    arow_upd = conn.execute(
                        "SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (sid, aid)
                    ).fetchone()
                    if not arow_upd:
                        raise ValueError(f"Agent not found: {aid}")
                    if "role" in upd and is_dogfight_session(conn, str(arow_upd["session_id"])):
                        assert_role_allowed_in_dogfight("dogfight", str(upd["role"]))
                    prepared.append((aid, upd, arow_upd))

                # Probe any requested provider:model pairs OUTSIDE the write transaction so
                # external network/CLI calls never hold a SQLite BEGIN IMMEDIATE lock.
                probed_models: dict[tuple[str, str], tuple[str, str]] = {}
                for aid, upd, arow_upd in prepared:
                    if "model_id" in upd or "provider_id" in upd:
                        sid = str(arow_upd["session_id"])
                        if arow_upd["status"] == "working":
                            raise ValueError(f"Cannot change model while agent {aid} is working.")
                        if conn.execute(
                            "SELECT COUNT(*) FROM posts WHERE session_id = ? AND author_agent_id = ?",
                            (sid, aid),
                        ).fetchone()[0]:
                            raise ValueError(f"Cannot change model after agent {aid} has posted.")
                        pid = str(upd.get("provider_id", arow_upd["provider_id"]) or "").strip()
                        mid = str(upd.get("model_id") or "").strip()
                        if not pid or not mid:
                            raise ValueError("Model changes require a nonempty provider and model_id.")
                        pair_key = (pid, mid)
                        if pair_key not in probed_models.values():
                            self.registry.assert_model_available(conn, pid, mid)
                        probed_models[(sid, aid)] = pair_key

                now = utc_now()
                updated_rows: list[dict[str, Any]] = []
                with write_transaction(conn):
                    for aid, upd, arow_upd in prepared:
                        sid = str(arow_upd["session_id"])
                        if "model_id" in upd or "provider_id" in upd:
                            current = conn.execute(
                                "SELECT provider_id, status FROM agents WHERE session_id = ? AND agent_id = ?",
                                (sid, aid),
                            ).fetchone()
                            if not current or current["status"] == "working" or arow_upd["status"] == "working":
                                raise ValueError(f"Cannot change model while agent {aid} is working.")
                            if conn.execute(
                                "SELECT COUNT(*) FROM posts WHERE session_id = ? AND author_agent_id = ?",
                                (sid, aid),
                            ).fetchone()[0]:
                                raise ValueError(f"Cannot change model after agent {aid} has posted.")
                            pid = str(upd.get("provider_id", current["provider_id"]) or "").strip()
                            mid = str(upd.get("model_id") or "").strip()
                            if not pid or not mid:
                                raise ValueError("Model changes require a nonempty provider and model_id.")
                            if probed_models.get((sid, aid)) != (pid, mid):
                                raise ValueError(f"Agent {aid} provider/model changed concurrently; please retry update.")
                            upd = {**upd, "provider_id": pid, "model_id": mid}
                        cols = [f"{k} = ?" for k in upd]
                        vals = [upd[k] for k in upd]
                        cols.append("updated_at = ?")
                        vals.extend([now, sid, aid])
                        conn.execute(f"UPDATE agents SET {', '.join(cols)} WHERE session_id = ? AND agent_id = ?", vals)
                        rh = str(upd.get("runtime_handle") or "").strip()
                        if rh and str(upd.get("provider_id", arow_upd["provider_id"])) == "agy-native":
                            conn.execute(
                                "INSERT OR IGNORE INTO session_conversations (session_id, conversation_id, role, created_at) VALUES (?, ?, 'fighter', ?)",
                                (str(arow_upd["session_id"]), rh, now),
                            )
                        updated_rows.append(dict(conn.execute("SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (sid, aid)).fetchone()))

                if raw_batch is not None:
                    return _tool_result(
                        f"Updated {len(updated_rows)} agent(s): {', '.join(r['agent_id'] for r in updated_rows)}.",
                        {"agents": updated_rows, "count": len(updated_rows)},
                    )
                return _tool_result(f"Updated agent {updated_rows[0]['agent_id']}.", updated_rows[0])
            finally:
                conn.close()

        if name == "agora_manage_permissions":
            conn = self._conn()
            try:
                res = manage_permissions(
                    conn,
                    session_id=str(p.get("session_id") or ""),
                    target_kind=str(p["target_kind"]),
                    target_id=str(p["target_id"]),
                    action=str(p["action"]),
                    permissions=p.get("permissions"),
                    actor=str(p.get("actor") or "coordinator"),
                    reason=str(p.get("reason") or ""),
                )
                return _tool_result(
                    f"Permissions {res['action']} on {res['target_kind']}:{res['target_id']} applied.",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_compile_prompt":
            conn = self._conn()
            try:
                compiled = compile_agent_prompt(conn, str(p["agent_id"]), session_id=p.get("session_id"))
                max_prompt_bytes = 8000
                header = f"Compiled {compiled['topology_kind']} prompt for {compiled['agent_id']} (sha256={compiled['sha256'][:12]}).\n\n"
                suffix = "\n... (truncated at 8000 UTF-8 bytes; full prompt in structuredContent)"
                full_body = str(compiled["compiled_prompt"] or "")
                hdr_bytes = len(header.encode("utf-8"))
                if hdr_bytes + len(full_body.encode("utf-8")) <= max_prompt_bytes:
                    summary_txt = header + full_body
                else:
                    avail = max(0, max_prompt_bytes - hdr_bytes - len(suffix.encode("utf-8")))
                    ptxt, _ = truncate_utf8_bytes(full_body, avail)
                    summary_txt = header + ptxt + suffix
                    if len(summary_txt.encode("utf-8")) > max_prompt_bytes:
                        summary_txt, _ = truncate_utf8_bytes(summary_txt, max_prompt_bytes)
                return _tool_result(summary_txt, compiled)
            finally:
                conn.close()

        if name == "agora_post":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                ch = str(p.get("channel") or "#public")
                author_id = str(p.get("author_agent_id") or "")
                author_kind = str(p.get("author_kind") or "agent")
                combat_meta, inferred_pt = validate_and_prepare_combat_metadata(
                    conn,
                    sid,
                    author_id,
                    author_kind,
                    ch,
                    p.get("combat"),
                    reply_to_seq=p.get("reply_to_seq"),
                )
                extra_meta = {"combat": combat_meta} if combat_meta else None
                eff_post_type = inferred_pt or str(p.get("post_type") or "message")
                eff_reply = combat_meta.get("reply_to_seq") if combat_meta and combat_meta.get("reply_to_seq") is not None else p.get("reply_to_seq")
                res = post_message(
                    conn,
                    session_id=sid,
                    channel=ch,
                    author_agent_id=author_id,
                    author_kind=author_kind,
                    body=str(p["body"]),
                    post_type=eff_post_type,
                    reply_to_seq=eff_reply,
                    metadata=extra_meta,
                )
                if combat_meta:
                    res["combat"] = combat_meta
                return _tool_result(
                    f"Posted #{res['seq']} to {res['channel']} (routed {len(res['mentions'])} mention(s)).",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_dogfight_concede":
            conn = self._conn()
            try:
                res = concede_fighter(
                    conn,
                    session_id=str(p["session_id"]),
                    agent_id=str(p["agent_id"]),
                    reason=str(p["reason"]),
                    reply_to_seq=p.get("reply_to_seq"),
                    caller_agent_id=str(p.get("caller_agent_id") or ""),
                )
                ver = res["verification"]
                return _tool_result(
                    f"Fighter {res['agent_id']} conceded at #{res['conceded_seq']} "
                    f"(faction_eliminated={res['faction_eliminated']}, status={ver['status']}).",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_dogfight_agree":
            conn = self._conn()
            try:
                res = agree_proposal(
                    conn,
                    session_id=str(p["session_id"]),
                    agent_id=str(p["agent_id"]),
                    proposal_seq=int(p["proposal_seq"]),
                    withdraw=bool(p.get("withdraw", False)),
                    caller_agent_id=str(p.get("caller_agent_id") or ""),
                )
                ver = res["verification"]
                return _tool_result(
                    f"Agreement updated for {res['agent_id']} (status={ver['status']}).",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_verify_dogfight":
            conn = self._conn()
            try:
                res = verify_dogfight(conn, str(p["session_id"]))
                lines = [
                    f"Dogfight verification: {res['status']} (terminal={res['terminal']}, "
                    f"factions={res['active_factions']}/{res['total_factions']}, standing={res['active_fighters']}/{res['total_fighters']})."
                ]
                if res.get("victor"):
                    v = res["victor"]
                    lines.append(f"Victor: {v.get('name')} ({v.get('cluster_id')})")
                if res.get("proposal_seq") is not None:
                    lines.append(f"Proposal seq: #{res['proposal_seq']}")
                for f in res.get("factions") or []:
                    standing_ids = [x["agent_id"] for x in (f.get("fighters") or []) if x.get("combat_status") == "active"]
                    surr_ids = [x["agent_id"] for x in (f.get("fighters") or []) if x.get("combat_status") != "active"]
                    lines.append(
                        f"- {f['cluster_id']} ({f['name']}): {f['combat_status']} {f['standing']}/{f['roster_size']} "
                        f"standing=[{', '.join(standing_ids)}]"
                        + (f" surrendered=[{', '.join(surr_ids)}]" if surr_ids else "")
                    )
                if res.get("agreements"):
                    lines.append("Agreements: " + ", ".join(f"#{k}=[{', '.join(v)}]" for k, v in res["agreements"].items()))
                return _tool_result("\n".join(lines), res)
            finally:
                conn.close()

        if name == "agora_read_board":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                since = int(p.get("since_seq") or 0)
                limit = max(1, min(200, int(p.get("limit") or 50)))
                ch = str(p.get("channel") or "").strip()
                viewer = str(p.get("viewer_agent_id") or p.get("ack_agent_id") or "").strip()
                viewer_kind = str(p.get("viewer_kind") or ("agent" if viewer else "user")).strip().lower()
                canon_ch: str | None = None
                if ch:
                    ok_ch, deny_reason, ch_info = authorize_channel_access(conn, sid, viewer, viewer_kind, ch, action="read")
                    if not ok_ch:
                        raise PermissionError(f"PERMISSION_DENIED: {deny_reason}")
                    canon_ch = str(ch_info["canonical"])

                # Scan in ordered chunks until `limit` visible posts or true end of board (CA-10/CA-11).
                posts: list[dict[str, Any]] = []
                cursor = since
                chunk = max(limit * 2, 50)
                has_more = False
                while True:
                    if canon_ch:
                        rows = conn.execute(
                            "SELECT * FROM posts WHERE session_id = ? AND channel = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                            (sid, canon_ch, cursor, chunk),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM posts WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                            (sid, cursor, chunk),
                        ).fetchall()
                    if not rows:
                        break
                    for r in rows:
                        cursor = int(r["seq"])
                        ok_r, _, _ = authorize_channel_access(conn, sid, viewer, viewer_kind, str(r["channel"]), action="read")
                        if not ok_r:
                            continue
                        if len(posts) >= limit:
                            has_more = True
                            break
                        pd = dict(r)
                        pd["citations"] = json_loads(pd.pop("citations_json", "[]"), [])
                        pd["metadata"] = json_loads(pd.pop("metadata_json", "{}"), {})
                        if isinstance(pd["metadata"].get("combat"), dict):
                            pd["combat"] = pd["metadata"]["combat"]
                        posts.append(pd)
                    if has_more or len(rows) < chunk:
                        break

                # Render complete UTF-8-byte-bounded text (incl. header, newlines, suffixes) BEFORE acknowledging mentions (CA-11).
                rendered_posts: list[dict[str, Any]] = []
                delivered_seqs: list[int] = []
                summary_body: list[str] = []
                max_bytes = 12000
                header_reserve = len(f"Read {len(posts)} post(s) (acked=999999, has_more=True, next_cursor=999999999).".encode("utf-8"))
                footer_reserve = len(f"\n... (truncated at {max_bytes} UTF-8 bytes; pass since_seq=999999999 to page)".encode("utf-8"))
                first_suffix = " ... [truncated; full body in structuredContent.posts[0].body]"
                first_suffix_bytes = len(first_suffix.encode("utf-8"))
                budget_for_lines = max(0, max_bytes - header_reserve - footer_reserve)
                total_bytes = 0
                text_truncated = False
                first_post_truncated = False
                for pd in posts:
                    cobj = pd.get("combat") if isinstance(pd.get("combat"), dict) else {}
                    ctag = ""
                    if cobj.get("action"):
                        tgt = cobj.get("target_agent_id") or cobj.get("target_cluster_id") or ""
                        ctag = f" [combat={cobj['action']}" + (f"->{tgt}" if tgt else "") + "]"
                    line = f"#{pd['seq']} [{pd['channel']}] {pd.get('author_agent_id') or pd.get('author_display') or 'system'} ({pd.get('post_type')}){ctag}: {pd.get('body') or ''}"
                    line_bytes = len(line.encode("utf-8", errors="replace")) + 1  # account for leading '\n'
                    if not rendered_posts and line_bytes > budget_for_lines:
                        avail_first = max(0, budget_for_lines - first_suffix_bytes - 1)
                        cut_line, _ = truncate_utf8_bytes(line, avail_first)
                        summary_body.append(cut_line + first_suffix)
                        rendered_posts.append(pd)
                        delivered_seqs.append(int(pd["seq"]))
                        text_truncated = True
                        first_post_truncated = True
                        if len(posts) > 1:
                            has_more = True
                        break
                    if total_bytes + line_bytes > budget_for_lines:
                        text_truncated = True
                        has_more = True
                        break
                    summary_body.append(line)
                    total_bytes += line_bytes
                    rendered_posts.append(pd)
                    delivered_seqs.append(int(pd["seq"]))

                next_cursor = delivered_seqs[-1] if delivered_seqs else since
                acked = 0
                if p.get("ack_agent_id"):
                    acked = mark_mentions_acknowledged(
                        conn,
                        sid,
                        str(p["ack_agent_id"]),
                        post_seqs=delivered_seqs,
                        advance_last_read=not bool(canon_ch),
                    )
                header = f"Read {len(rendered_posts)} post(s) (acked={acked}, has_more={has_more}, next_cursor={next_cursor})."
                summary_lines = [header, *summary_body]
                if text_truncated:
                    summary_lines.append(f"... (truncated at {max_bytes} UTF-8 bytes; pass since_seq={next_cursor} to page)")
                final_text = "\n".join(summary_lines)
                if len(final_text.encode("utf-8")) > max_bytes:
                    final_text, _ = truncate_utf8_bytes(final_text, max_bytes)
                return _tool_result(
                    final_text,
                    {
                        "posts": rendered_posts,
                        "returned_count": len(rendered_posts),
                        "has_more": has_more,
                        "next_cursor": next_cursor,
                        "text_truncated": text_truncated,
                        "truncated_first_post": first_post_truncated,
                        "acked_mentions": acked,
                    },
                )
            finally:
                conn.close()

        if name == "agora_poll_wakeups":
            conn = self._conn()
            try:
                plan = compute_wakeup_plan(conn, str(p["session_id"]))
                wlines = [
                    f"Wakeup plan: agy={len(plan['agy_native_wakeups'])}, external={len(plan['external_wakeups'])}, slots={plan['available_slots']}."
                ]
                for w in plan.get("agy_native_wakeups") or []:
                    wlines.append(
                        f"- AGY {w.get('target_agent_id')} (handle={w.get('runtime_handle') or '-'}, unread={w.get('unread_count')}, channels={w.get('channels')})"
                    )
                for w in plan.get("external_wakeups") or []:
                    wlines.append(
                        f"- EXT {w.get('target_agent_id')} ({w.get('provider_id')}:{w.get('model_id')}, unread={w.get('unread_count')}, channels={w.get('channels')})"
                    )
                for alert in plan.get("alerts") or []:
                    wlines.append(f"- alert: {alert.get('kind')} agent={alert.get('agent_id', '')}")
                return _tool_result("\n".join(wlines), plan)
            finally:
                conn.close()

        if name == "agora_dispatch_external":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                session = conn.execute("SELECT workspace_root FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                if not session:
                    raise ValueError(f"Session not found: {sid}")
                # The registry resolves workspace access per turn; empty means board-only.
                results = self.registry.dispatch_external_agents(
                    conn,
                    session_id=sid,
                    agent_ids=[str(x) for x in (p.get("agent_ids") or [])],
                    task_prompt=str(p.get("task_prompt") or ""),
                    receipts_dir=self.receipts_dir,
                    channel=str(p.get("channel") or "#public"),
                    auto_post=bool(p.get("auto_post", True)),
                    enable_board_tools=bool(p.get("enable_board_tools", True)),
                )
                results = sanitize_diagnostic_obj(results)
                ok_count = sum(1 for r in results if r.get("ok"))
                budget_err = next((redact_diagnostic_text(r.get("error") or "") for r in results if r.get("budget_exceeded")), "")
                is_err = bool(results) and ok_count == 0
                dlines = [f"Dispatched {len(results)} external worker(s): {ok_count} succeeded."]
                if budget_err:
                    dlines.append(f"Budget alert: {budget_err}")
                for r in results:
                    acts = r.get("board_actions") or []
                    atxt = ",".join(f"{a.get('tool')}@{a.get('channel')}#{a.get('seq', a.get('proposal_seq', '?'))}" for a in acts)
                    err_part = f" err={redact_diagnostic_text(r.get('error'), 300)}" if r.get("error") else ""
                    dlines.append(
                        f"- {r.get('agent_id')} ok={r.get('ok')} model={r.get('model_id') or '-'} "
                        f"post_seq={r.get('post_seq')} actions=[{atxt}]{err_part}"
                    )
                return _tool_result("\n".join(dlines), {"results": results}, is_error=is_err)
            finally:
                conn.close()

        if name == "agora_autonomous_start":
            sid = str(p["session_id"])
            conn = self._conn()
            try:
                srow = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                if not srow:
                    raise ValueError(f"Session not found: {sid}")
                s_status = str(srow["status"] or "")
                if s_status in ("closed", "archived", "paused"):
                    raise ValueError(f"SESSION_{s_status.upper()}: Cannot start autonomous runner on {s_status} session.")
                if is_dogfight_session(conn, sid):
                    df_r = conn.execute("SELECT terminal_status FROM dogfight_state WHERE session_id = ?", (sid,)).fetchone()
                    if df_r and str(df_r["terminal_status"]) != "IN_PROGRESS":
                        raise ValueError(f"DOGFIGHT_CONCLUDED: {df_r['terminal_status']}")
                # Pre-check budgets for external agents so dead runners fail fast with exact cause.
                ext_rows = conn.execute(
                    "SELECT agent_id, cluster_id, provider_id FROM agents WHERE session_id = ? AND provider_id != 'agy-native' AND status NOT IN ('retired','killed','eliminated')",
                    (sid,),
                ).fetchall()
                if ext_rows:
                    blocked_errs: list[str] = []
                    runnable = 0
                    for er in ext_rows:
                        _, p_cfg = self.registry.get_provider_row(conn, str(er["provider_id"]))
                        b_hit = _check_token_budget(conn, sid, er["cluster_id"], str(er["provider_id"]), p_cfg)
                        if b_hit:
                            scope, used, bud = b_hit
                            msg = f"{er['agent_id']}: {scope} ({used}/{bud})"
                            if msg not in blocked_errs:
                                blocked_errs.append(msg)
                        else:
                            runnable += 1
                    if runnable == 0:
                        raise ValueError(
                            "BUDGET_EXCEEDED: All external agents are blocked before start: "
                            + "; ".join(blocked_errs[:5])
                            + ". Raise or set max_total_tokens=0 via agora_configure_provider."
                        )
            finally:
                conn.close()
            raw_turns = p.get("max_total_turns")
            raw_rt = p.get("max_runtime_sec")
            raw_nudge = p.get("idle_nudge_sec")
            eff_turns = int(raw_turns) if raw_turns is not None and int(raw_turns) > 0 else None
            eff_rt = float(raw_rt) if raw_rt is not None and float(raw_rt) > 0 else None
            eff_nudge = float(raw_nudge) if raw_nudge is not None else 10.0
            with self._lock:
                existing = self._autonomous_runners.get(sid)
                if existing is not None and (existing.running or not existing.is_drained()):
                    st = existing.status()
                    label = "draining" if not existing.running else "active"
                    return _tool_result(
                        f"Autonomous runner already {label} for {sid} (turns={st['turns_completed']}, in_flight={st['in_flight']}, workers_alive={st['workers_alive']}).",
                        st,
                    )
                runner = AutonomousSessionRunner(
                    self.registry,
                    self.db_path,
                    self.receipts_dir,
                    sid,
                    max_concurrent=int(p.get("max_concurrent") or 8),
                    max_total_turns=eff_turns,
                    max_runtime_sec=eff_rt,
                    idle_nudge_sec=eff_nudge,
                )
                self._autonomous_runners[sid] = runner
                try:
                    runner.start()
                except Exception:
                    if self._autonomous_runners.get(sid) is runner:
                        self._autonomous_runners.pop(sid, None)
                    raise
                st = runner.status()
            cap_txt = f"max_total_turns={st['max_total_turns'] or 'unlimited'}, max_runtime_sec={st['max_runtime_sec'] or 'unlimited'}"
            return _tool_result(
                f"Started autonomous runner for {sid} (max_concurrent={st['max_concurrent']}, {cap_txt}).",
                st,
            )

        if name == "agora_autonomous_status":
            sid = str(p["session_id"])
            inc_df = bool(p.get("include_dogfight", False))
            inc_wk = bool(p.get("include_wakeups", False))
            inc_bd = bool(p.get("include_board", False))
            with self._lock:
                runner = self._autonomous_runners.get(sid)
            if runner is None:
                st: dict[str, Any] = {"session_id": sid, "running": False, "stopping": False, "workers_alive": 0}
                lines = [f"No autonomous runner active for {sid}. running=False"]
            else:
                st = runner.status()
                extra = ""
                if st.get("disabled_agents"):
                    extra += f", disabled={list(st['disabled_agents'].keys())}"
                if st.get("last_error"):
                    label = "last_error(recovered)" if st.get("consecutive_failures") == 0 else "last_error"
                    extra += f", {label}={redact_diagnostic_text(st['last_error'], 200)}"
                lines = [
                    f"Autonomous runner {sid}: running={st['running']}, stopping={st['stopping']}, workers_alive={st['workers_alive']}, "
                    f"turns={st['turns_completed']}, failed={st['turns_failed']}, in_flight={st['in_flight']}, idle_sec={st['idle_sec']}, "
                    f"reason={st['stopped_reason'] or '-'}{extra}."
                ]
            conn = self._conn()
            try:
                session = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                if not session:
                    raise ValueError(f"Session not found: {sid}")
                st["session_status"] = session["status"]
                lines.append(f"Session: status={st['session_status']}")
                if inc_df or inc_wk or inc_bd:
                    if inc_df and is_dogfight_session(conn, sid):
                        df_res = verify_dogfight(conn, sid)
                        st["dogfight"] = df_res
                        lines.append(
                            f"Dogfight: {df_res['status']} (terminal={df_res['terminal']}, "
                            f"factions={df_res['active_factions']}/{df_res['total_factions']}, standing={df_res['active_fighters']}/{df_res['total_fighters']})."
                        )
                        if df_res.get("pending_voters"):
                            if df_res.get("leading_proposal_seq"):
                                lines[-1] += f" proposal=#{df_res['leading_proposal_seq']}"
                            lines[-1] += " pending_voters=" + ",".join(df_res["pending_voters"])
                    if inc_wk:
                        wk_res = compute_wakeup_plan(conn, sid)
                        st["wakeup_plan"] = wk_res
                        lines.append(
                            f"Wakeups: agy={len(wk_res['agy_native_wakeups'])}, external={len(wk_res['external_wakeups'])}, slots={wk_res['available_slots']}."
                        )
                        for wake in wk_res["agy_native_wakeups"]:
                            if not wake["delivery_ready"] or not str(wake.get("runtime_handle") or "").strip():
                                continue
                            lines.append(
                                f"- agy wakeup: agent={wake.get('target_agent_id', '')} handle={wake.get('runtime_handle', '')} "
                                f"reason={wake.get('reason') or 'unread_mentions'} unread={wake.get('unread_count', 0)} "
                                f"seqs={wake.get('first_seq', 0)}..{wake.get('last_seq', 0)}"
                            )
                        for alert in wk_res.get("alerts") or []:
                            lines.append(f"- alert: {alert.get('kind')} agent={alert.get('agent_id', '')}")
                    if inc_bd:
                        req_viewer = str(p.get("viewer_agent_id") or "").strip()
                        req_since = int(p.get("since_seq") or 0)
                        req_limit = max(1, min(200, int(p.get("limit") or 20)))
                        if req_viewer:
                            b_res = self._dispatch_tool(
                                "agora_read_board",
                                {
                                    "session_id": sid,
                                    "since_seq": req_since,
                                    "limit": req_limit,
                                    "viewer_agent_id": req_viewer,
                                    "viewer_kind": "agent",
                                },
                            )
                            st["board"] = b_res.get("structuredContent") or {}
                            b_txt = (b_res.get("content") or [{}])[0].get("text", "")
                            if b_txt:
                                lines.append(b_txt)
                        else:
                            rows = conn.execute(
                                "SELECT * FROM posts WHERE session_id = ? AND channel = '#public' AND seq > ? ORDER BY seq ASC LIMIT ?",
                                (sid, req_since, req_limit + 1),
                            ).fetchall()
                            has_more = len(rows) > req_limit
                            pub_posts: list[dict[str, Any]] = []
                            for r in rows[:req_limit]:
                                pd = dict(r)
                                pd["citations"] = json_loads(pd.pop("citations_json", "[]"), [])
                                pd["metadata"] = json_loads(pd.pop("metadata_json", "{}"), {})
                                if isinstance(pd["metadata"].get("combat"), dict):
                                    pd["combat"] = pd["metadata"]["combat"]
                                pub_posts.append(pd)
                            next_cursor = int(pub_posts[-1]["seq"]) if pub_posts else req_since
                            st["board"] = {
                                "session_id": sid,
                                "channel": "#public",
                                "posts": pub_posts,
                                "acked": 0,
                                "has_more": has_more,
                                "next_cursor": next_cursor,
                            }
                            if pub_posts:
                                lines.append(f"Public board: {len(pub_posts)} post(s) (has_more={has_more}, next_cursor={next_cursor}).")
                                for pd in pub_posts[-5:]:
                                    lines.append(
                                        f"#{pd['seq']} [#public] {pd.get('author_agent_id') or pd.get('author_display') or 'system'} "
                                        f"({pd.get('post_type')}): {str(pd.get('body') or '')[:240]}"
                                    )
            finally:
                conn.close()
            return _tool_result("\n".join(lines), st)

        if name == "agora_autonomous_stop":
            sid = str(p["session_id"])
            with self._lock:
                runner = self._autonomous_runners.get(sid)
            if runner is None:
                return _tool_result(f"No autonomous runner active for {sid}.", {"session_id": sid, "stopped": False, "workers_alive": 0})
            runner.stop()
            st = runner.status()
            drained = runner.is_drained()
            if drained:
                with self._lock:
                    if self._autonomous_runners.get(sid) is runner:
                        self._autonomous_runners.pop(sid, None)
            state_lbl = "Stopped" if drained else f"Stopping ({st['workers_alive']} worker(s) still draining)"
            return _tool_result(
                f"{state_lbl} autonomous runner for {sid} (turns={st['turns_completed']}, reason={st['stopped_reason'] or 'EXPLICIT_STOP'}).",
                {"stopped": drained, **st},
            )

        if name == "agora_finding_submit":
            conn = self._conn()
            try:
                res = submit_finding(
                    conn,
                    session_id=str(p["session_id"]),
                    target_cluster_id=str(p["target_cluster_id"]),
                    category=str(p["category"]),
                    evidence_ref=str(p["evidence_ref"]),
                    reporter_cluster_id=str(p.get("reporter_cluster_id") or ""),
                    reporter_agent_id=str(p.get("reporter_agent_id") or ""),
                    severity=str(p.get("severity") or "major"),
                    title=str(p.get("title") or ""),
                    target_artifact_id=str(p.get("target_artifact_id") or ""),
                    target_revision=str(p.get("target_revision") or ""),
                    reproduction_ref=str(p.get("reproduction_ref") or ""),
                )
                return _tool_result(f"Finding {res['finding_id']} submitted against {res['target_cluster_id']} ({res['severity']}).", res)
            finally:
                conn.close()

        if name == "agora_finding_respond":
            conn = self._conn()
            try:
                res = respond_to_finding(
                    conn,
                    finding_id=str(p["finding_id"]),
                    defender_agent_id=str(p.get("defender_agent_id") or ""),
                    response_text=str(p["response_text"]),
                    response_type=str(p.get("response_type") or "rebuttal"),
                    patch_ref=str(p.get("patch_ref") or ""),
                )
                return _tool_result(f"Response ({res['status']}) recorded for finding {res['finding_id']}.", res)
            finally:
                conn.close()

        if name == "agora_finding_adjudicate":
            conn = self._conn()
            try:
                frow_chk = conn.execute("SELECT session_id FROM findings WHERE finding_id = ?", (str(p["finding_id"]),)).fetchone()
                if frow_chk:
                    assert_not_dogfight_adjudication(conn, str(frow_chk["session_id"]), name)
                res = adjudicate_finding(
                    conn,
                    finding_id=str(p["finding_id"]),
                    arbiter_id=str(p.get("arbiter_id") or "arbiter"),
                    verdict=str(p["verdict"]),
                    severity=p.get("severity"),
                    rationale=str(p.get("rationale") or ""),
                    verification_ref=str(p.get("verification_ref") or ""),
                    trigger_disposition=bool(p.get("trigger_disposition", False)),
                    plugin_data_dir=self.data_dir,
                )
                return _tool_result(f"Finding {res['finding_id']} adjudicated: {res['verdict']} (verification={res['verification_status']}).", res)
            finally:
                conn.close()

        if name == "agora_quality_gate_set":
            conn = self._conn()
            try:
                res = set_quality_gate(
                    conn,
                    session_id=str(p["session_id"]),
                    cluster_id=str(p["cluster_id"]),
                    gate_name=str(p["gate_name"]),
                    status=str(p["status"]),
                    required=bool(p.get("required", True)),
                    evidence_ref=str(p.get("evidence_ref") or ""),
                    producer_agent_id=str(p.get("producer_agent_id") or ""),
                    verifier_agent_id=str(p.get("verifier_agent_id") or ""),
                    notes=str(p.get("notes") or ""),
                )
                return _tool_result(f"Quality gate {res['gate_name']}={res['status']} on {res['cluster_id']}.", res)
            finally:
                conn.close()

        if name == "agora_claim_submit":
            conn = self._conn()
            try:
                res = submit_claim(
                    conn,
                    session_id=str(p["session_id"]),
                    cluster_id=str(p["cluster_id"]),
                    statement=str(p["statement"]),
                    author_agent_id=str(p.get("author_agent_id") or ""),
                    evidence_ref=str(p.get("evidence_ref") or ""),
                )
                return _tool_result(f"Claim {res['claim_id']} submitted for {res['cluster_id']}.", res)
            finally:
                conn.close()

        if name == "agora_claim_review":
            conn = self._conn()
            try:
                crow_chk = conn.execute("SELECT session_id FROM claims WHERE claim_id = ?", (str(p["claim_id"]),)).fetchone()
                if crow_chk:
                    assert_not_dogfight_adjudication(conn, str(crow_chk["session_id"]), name)
                res = review_claim(
                    conn,
                    claim_id=str(p["claim_id"]),
                    status=str(p["status"]),
                    reviewer_id=str(p.get("reviewer_id") or ""),
                    rationale=str(p.get("rationale") or ""),
                    evidence_ref=str(p.get("evidence_ref") or ""),
                )
                return _tool_result(f"Claim {res['claim_id']} -> {res['status']}.", res)
            finally:
                conn.close()

        if name == "agora_cluster_attack":
            conn = self._conn()
            try:
                res = submit_finding(
                    conn,
                    session_id=str(p["session_id"]),
                    target_cluster_id=str(p["target_cluster_id"]),
                    reporter_cluster_id=str(p["attacker_cluster_id"]),
                    reporter_agent_id=str(p.get("attacker_agent_id") or ""),
                    category=str(p["attack_type"]),
                    severity=str(p.get("severity") or "major"),
                    target_artifact_id=str(p.get("target_ref") or ""),
                    evidence_ref=str(p["evidence"]),
                )
                return _tool_result(f"Challenge finding {res['finding_id']} submitted against {res['target_cluster_id']}.", res)
            finally:
                conn.close()

        if name == "agora_cluster_defend":
            conn = self._conn()
            try:
                fid = str(p.get("finding_id") or p.get("attack_id") or "")
                res = respond_to_finding(
                    conn,
                    finding_id=fid,
                    defender_agent_id=str(p.get("defender_agent_id") or ""),
                    response_text=str(p["defense_text"]),
                    response_type=str(p.get("response_type") or "rebuttal"),
                    patch_ref=str(p.get("patch_ref") or ""),
                )
                return _tool_result(f"Response recorded for finding {res['finding_id']}.", res)
            finally:
                conn.close()

        if name == "agora_adjudicate_attack":
            conn = self._conn()
            try:
                fid = str(p.get("finding_id") or p.get("attack_id") or "")
                frow_chk = conn.execute("SELECT session_id FROM findings WHERE finding_id = ?", (fid,)).fetchone()
                if frow_chk:
                    assert_not_dogfight_adjudication(conn, str(frow_chk["session_id"]), name)
                res = adjudicate_finding(
                    conn,
                    finding_id=fid,
                    arbiter_id=str(p.get("arbiter_id") or "arbiter"),
                    verdict=str(p["verdict"]),
                    severity=p.get("severity"),
                    rationale=str(p.get("rationale") or ""),
                    trigger_disposition=bool(p.get("trigger_disposition", False)),
                    plugin_data_dir=self.data_dir,
                )
                return _tool_result(f"Finding {res['finding_id']} adjudicated: {res['verdict']} (verification={res['verification_status']}).", res)
            finally:
                conn.close()

        if name == "agora_vote_eliminate":
            conn = self._conn()
            try:
                assert_not_dogfight_adjudication(conn, str(p["session_id"]), name)
                res = cast_elimination_vote(
                    conn,
                    session_id=str(p["session_id"]),
                    target_cluster_id=str(p["target_cluster_id"]),
                    voter_id=str(p["voter_id"]),
                    vote=str(p["vote"]),
                    reason=str(p.get("reason") or ""),
                    plugin_data_dir=self.data_dir,
                )
                return _tool_result(
                    f"Vote recorded on {res['target_cluster_id']} ({res['elim_votes']}/{res['required_votes']} eliminate).",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_annihilate_cluster":
            conn = self._conn()
            try:
                res = annihilate_cluster(
                    conn,
                    session_id=str(p["session_id"]),
                    cluster_id=str(p["cluster_id"]),
                    disposition=str(p.get("disposition") or "archive"),
                    reason=str(p.get("reason") or ""),
                    actor=str(p.get("actor") or "coordinator"),
                    victor_cluster_id=str(p.get("victor_cluster_id") or ""),
                    plugin_data_dir=self.data_dir,
                )
                return _tool_result(f"Cluster {res['cluster_id']}: {res['status']} ({res.get('disposition_detail', '')}).", res)
            finally:
                conn.close()

        if name == "agora_verify_nway":
            conn = self._conn()
            try:
                sid = str(p["session_id"])
                if is_dogfight_session(conn, sid):
                    df_res = verify_dogfight(conn, sid)
                    legacy_map = {
                        "IN_PROGRESS": "INCOMPLETE",
                        "SURRENDER_VICTORY": "ELIMINATION_END",
                        "CONVERGENCE": "COMPLETE",
                        "STOPPED": "INCOMPLETE",
                    }
                    wrapped = {
                        **df_res,
                        "status": legacy_map.get(df_res["status"], "INCOMPLETE"),
                        "dogfight_status": df_res["status"],
                        "surviving_clusters": [f for f in df_res["factions"] if f["combat_status"] == "active"],
                        "eliminated_clusters": [f for f in df_res["factions"] if f["combat_status"] == "eliminated"],
                    }
                    return _tool_result(f"N-way verification (dogfight): {wrapped['status']} ({df_res['status']}).", wrapped)
                res = verify_nway_panel(conn, sid)
                return _tool_result(f"N-way verification: {res['status']}.", res)
            finally:
                conn.close()

        # ---- Expert System handlers ----
        if name == "agora_expert_assign_role":
            conn = self._conn()
            try:
                res = assign_role(
                    conn,
                    str(p["session_id"]),
                    str(p["agent_id"]),
                    str(p["role"]),
                    department_cluster_id=p.get("department_cluster_id"),
                    team_id=p.get("team_id"),
                    is_player_coach=bool(p.get("is_player_coach", False)),
                    title=str(p.get("title") or ""),
                )
                return _tool_result(f"Assigned role '{res['role']}' to {res['agent_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_work_create":
            conn = self._conn()
            try:
                res = create_work_item(
                    conn,
                    str(p["session_id"]),
                    str(p["title"]),
                    cluster_id=p.get("cluster_id"),
                    team_id=p.get("team_id"),
                    owner_agent_id=str(p.get("owner_agent_id") or ""),
                    description=str(p.get("description") or ""),
                    acceptance_criteria=str(p.get("acceptance_criteria") or ""),
                    priority=int(p["priority"]) if p.get("priority") is not None else 2,
                    depends_on=[str(x) for x in (p.get("depends_on") or [])],
                    requires_ceo=bool(p.get("requires_ceo", False)),
                    estimated_tokens=int(p.get("estimated_tokens") or 0),
                    work_kind=str(p.get("work_kind") or "task"),
                    requires_audit_approval=(
                        bool(p["requires_audit_approval"])
                        if p.get("requires_audit_approval") is not None
                        else None
                    ),
                    plan_revision=str(p.get("plan_revision") or ""),
                )
                return _tool_result(f"Work item {res['work_id']} created ({res['status']}).", res)
            finally:
                conn.close()

        if name == "agora_expert_plan_submit":
            conn = self._conn()
            try:
                res = submit_plan(
                    conn,
                    str(p["session_id"]),
                    str(p["work_id"]),
                    str(p["title"]),
                    author_agent_id=str(p.get("author_agent_id") or ""),
                    revision=str(p.get("revision") or "r1"),
                    ref_path=str(p.get("ref_path") or ""),
                    summary=str(p.get("summary") or ""),
                    supersede=bool(p.get("supersede", False)),
                )
                return _tool_result(f"Plan artifact {res['artifact_id']} ({res['revision']}) submitted for {res['work_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_plan_review":
            conn = self._conn()
            try:
                res = review_plan(
                    conn,
                    str(p["session_id"]),
                    str(p["work_id"]),
                    str(p["reviewer_agent_id"]),
                    str(p["verdict"]),
                    artifact_id=str(p.get("artifact_id") or ""),
                    notes=str(p.get("notes") or ""),
                )
                status_info = get_plan_approval_status(conn, str(p["session_id"]), str(p["work_id"]))
                res["plan_approval"] = status_info
                return _tool_result(f"Plan review {res['review_id']} ({res['verdict']}) recorded for {res['work_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_work_lease":
            conn = self._conn()
            try:
                act = str(p.get("action") or "claim").strip().lower()
                if act == "release":
                    res = release_work_lease(conn, str(p["session_id"]), str(p["work_id"]), str(p.get("agent_id") or ""))
                    return _tool_result(f"Released lease(s) on {res['work_id']} ({res['released_count']}).", res)
                res = claim_work_lease(
                    conn,
                    str(p["session_id"]),
                    str(p["work_id"]),
                    str(p["agent_id"]),
                    ttl_sec=int(p.get("ttl_sec") or 1800),
                )
                return _tool_result(f"Lease {res['lease_id']} claimed by {res['agent_id']} for {res['work_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_artifact_submit":
            conn = self._conn()
            try:
                res = submit_artifact(
                    conn,
                    str(p["session_id"]),
                    str(p["work_id"]),
                    str(p["title"]),
                    author_agent_id=str(p.get("author_agent_id") or ""),
                    artifact_kind=str(p.get("artifact_kind") or "deliverable"),
                    ref_path=str(p.get("ref_path") or ""),
                    revision=str(p.get("revision") or "r1"),
                    summary=str(p.get("summary") or ""),
                )
                return _tool_result(f"Artifact {res['artifact_id']} submitted for {res['work_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_review_submit":
            conn = self._conn()
            try:
                res = submit_review(
                    conn,
                    str(p["session_id"]),
                    str(p["work_id"]),
                    str(p["reviewer_agent_id"]),
                    str(p["verdict"]),
                    artifact_id=p.get("artifact_id"),
                    notes=str(p.get("notes") or ""),
                )
                return _tool_result(f"Review {res['review_id']} ({res['verdict']}) recorded for {res['work_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_decision_escalate":
            conn = self._conn()
            try:
                res = escalate_decision(
                    conn,
                    str(p["session_id"]),
                    str(p["title"]),
                    str(p["summary"]),
                    work_id=p.get("work_id"),
                    cluster_id=p.get("cluster_id"),
                    raised_by_agent_id=str(p.get("raised_by_agent_id") or ""),
                    options=[str(o) for o in (p.get("options") or ["Approve", "Reject"])],
                )
                return _tool_result(f"CEO decision {res['decision_id']} escalated.", res)
            finally:
                conn.close()

        if name == "agora_expert_decision_resolve":
            conn = self._conn()
            try:
                res = resolve_decision(
                    conn,
                    str(p["decision_id"]),
                    str(p["resolution"]),
                    resolved_by=str(p.get("resolved_by") or "ceo_user"),
                    rationale=str(p.get("rationale") or ""),
                )
                return _tool_result(f"CEO decision {res['decision_id']} resolved: {res['resolution']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_budget_set":
            conn = self._conn()
            try:
                res = set_budget_allocation(
                    conn,
                    str(p["session_id"]),
                    str(p["scope_kind"]),
                    str(p["scope_id"]),
                    token_limit=int(p.get("token_limit") or 0),
                    max_concurrency=int(p.get("max_concurrency") or 0),
                )
                return _tool_result(f"Budget updated for {res['scope_kind']}:{res['scope_id']}.", res)
            finally:
                conn.close()

        if name == "agora_expert_dispatch_plan":
            conn = self._conn()
            try:
                res = compute_expert_dispatch_plan(conn, str(p["session_id"]))
                return _tool_result(
                    f"Expert dispatch plan: ready={res['summary']['ready']}, blocked={res['summary']['blocked']}, pending_ceo={res['summary']['pending_ceo_decisions']}.",
                    res,
                )
            finally:
                conn.close()

        if name == "agora_reset_status":
            conn = self._conn()
            try:
                st = get_active_grant_status(conn, self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=True))
                return _tool_result(f"Hive reset grant mode={st['mode']}, pending={len(st['pending_requests'])}.", st)
            finally:
                conn.close()

        if name == "agora_hive_reset":
            res = execute_hive_reset(
                self.db_path,
                self.backup_dir,
                conversation_id=self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=True),
                request_id=str(p.get("request_id") or ""),
                mode=str(p.get("mode") or "snapshot_reset"),
                reason=str(p.get("reason") or ""),
                confirm_request_only=bool(p.get("confirm_request_only", False)),
            )
            return _tool_result(
                f"Hive reset status: {res['status']}.",
                res,
                is_error=(res["status"] == "APPROVAL_REQUIRED" and not p.get("confirm_request_only")),
            )

        # ---- App-only handlers ----
        if name == "agora_app_resolve_reset":
            conn = self._conn()
            try:
                req_id = str(p.get("request_id") or "").strip()
                scope = str(p["scope"])
                if req_id:
                    res = resolve_reset_request(conn, req_id, scope, granted_via="app_ui")
                elif scope in ("one_time", "session"):
                    res = grant_direct_scope(conn, self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=True), scope, granted_via="app_ui")
                else:
                    res = revoke_session_grants(conn, self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=True), actor="app_ui")
                return _tool_result(f"Reset grant updated: {scope}", res)
            finally:
                conn.close()

        if name == "agora_app_revoke_reset_grant":
            conn = self._conn()
            try:
                res = revoke_session_grants(conn, self._default_conversation_id(str(p.get("conversation_id") or ""), fallback_default=True), actor="app_ui")
                return _tool_result("Revoked active reset grants.", res)
            finally:
                conn.close()

        if name == "agora_app_post_user":
            conn = self._conn()
            try:
                res = post_message(
                    conn,
                    session_id=str(p["session_id"]),
                    channel=str(p.get("channel") or "#public"),
                    author_agent_id="",
                    author_kind="user",
                    body=str(p["body"]),
                    reply_to_seq=p.get("reply_to_seq"),
                    author_display="User",
                )
                return _tool_result(f"User posted #{res['seq']}.", res)
            finally:
                conn.close()

        if name == "agora_app_control_session":
            act = str(p["action"])
            payload = dict(p.get("payload") or {})
            sid = str(p.get("session_id") or payload.get("session_id") or "")
            if act in ("pause", "resume"):
                return self._dispatch_tool("agora_session_control", {"session_id": sid, "action": act})
            if act == "clear":
                return self._dispatch_tool("agora_session_clear", {"session_id": sid, "scope": payload.get("scope", "board_only"), "reason": "user_ui"})
            if act == "close":
                return self._dispatch_tool("agora_session_close", {"session_id": sid, "summary": payload.get("summary", "Closed from Agora UI.")})
            if act == "create":
                return self._dispatch_tool("agora_session_create", payload)
            if act == "annihilate":
                return self._dispatch_tool(
                    "agora_annihilate_cluster",
                    {
                        "session_id": sid,
                        "cluster_id": payload.get("cluster_id"),
                        "disposition": payload.get("disposition", "archive"),
                        "reason": payload.get("reason", "Manual user approval in Agora UI"),
                        "actor": "user_ui",
                    },
                )
            raise ValueError(f"Unknown app session action: {act}")

        if name == "agora_app_manage_entity":
            act = str(p["action"])
            payload = dict(p.get("payload") or {})
            mapping = {
                "create_cluster": "agora_cluster_create",
                "create_team": "agora_team_create",
                "register_agent": "agora_agent_register",
                "manage_permissions": "agora_manage_permissions",
                "set_relation": "agora_cluster_set_relation",
                "vote_eliminate": "agora_vote_eliminate",
                "resolve_decision": "agora_expert_decision_resolve",
            }
            if act not in mapping:
                raise ValueError(f"Unsupported entity action: {act}")
            return self._dispatch_tool(mapping[act], payload)

        if name == "agora_app_configure_provider":
            if p["action"] == "probe_all":
                return self._dispatch_tool("agora_probe_providers", {})
            return self._dispatch_tool(
                "agora_configure_provider",
                {
                    "provider_id": p["provider_id"],
                    "enabled": p.get("enabled"),
                    "config": p.get("config"),
                },
            )

        raise ValueError(f"Unknown tool: {name}")


class McpStdioServer:
    def __init__(self, service: AgoraService) -> None:
        self.service = service
        self._write_lock = threading.Lock()

    def _send(self, msg: dict[str, Any]) -> None:
        raw = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()

    def _reply(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "initialize":
            self._reply(
                req_id,
                {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                },
            )
            return

        if method and method.startswith("notifications/"):
            return

        if method == "ping":
            self._reply(req_id, {})
            return

        if method == "agora/can_recycle":
            self._reply(req_id, {"can_recycle": self.service.can_recycle_worker()})
            return

        if method == "tools/list":
            self._reply(req_id, {"tools": self.service.tool_definitions()})
            return

        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            self._reply(req_id, self.service.call_tool(tname, targs))
            return

        if method == "resources/list":
            self._reply(
                req_id,
                {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "Agora Hive Board",
                            "description": "Interactive Agora Hive & Swarm UI (aux_pane & global).",
                            "mimeType": "text/html;profile=mcp-app",
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
            return

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri == APP_URI:
                self._reply(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": APP_URI,
                                "mimeType": "text/html;profile=mcp-app",
                                "text": self.service.read_app_html(),
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            else:
                self._error(req_id, -32002, f"Resource not found: {uri}")
            return

        if req_id is not None:
            self._error(req_id, -32601, f"Method not found: {method}")

    def run_forever(self) -> int:
        try:
            while True:
                line = sys.stdin.buffer.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    sys.stderr.write("agora-mcp: ignored malformed JSON line\n")
                    sys.stderr.flush()
                    continue
                if not isinstance(msg, dict):
                    continue
                try:
                    self.handle_message(msg)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    sys.stderr.flush()
                    if "id" in msg:
                        self._error(msg.get("id"), -32603, "Internal server error")
        finally:
            if "server.web_board" in sys.modules:
                try:
                    sys.modules["server.web_board"].stop_all_web_boards()
                except Exception:
                    pass
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agora MCP stdio server")
    parser.add_argument("--data-dir", default="", help="Persistent data directory (defaults to PLUGIN_DATA).")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else get_default_data_dir()
    service = AgoraService(data_dir)
    server = McpStdioServer(service)
    return server.run_forever()


if __name__ == "__main__":
    sys.exit(main())

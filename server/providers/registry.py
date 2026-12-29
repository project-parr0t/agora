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

from ..hive_db import append_event, connect_db, json_dumps, json_loads, new_id, utc_now, write_transaction
from ..permissions import resolve_effective_permissions
from ..prompt_compiler import compile_agent_prompt
from .agy_native import AgyNativeAdapter
from .base import ProviderAdapter, ProviderStatus, ProviderTurnResult, ProviderUnavailableError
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
                    JOIN agents a ON a.agent_id = pr.agent_id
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


def _build_agora_board_tools(
    db_path: Path,
    session_id: str,
    agent_id: str,
    cluster_id: str | None,
    is_dogfight: bool,
) -> tuple[list[dict[str, Any]], Callable[[str, dict[str, Any]], str], list[dict[str, Any]]]:
    """Build native Agora board/dogfight function tools for external agents (server-bound identity)."""
    recorded_actions: list[dict[str, Any]] = []
    chan_hint = f"'#public' or '#cluster:{cluster_id}'" if cluster_id else "'#public'"
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": "agora_read_board",
            "description": (
                f"Read visible Agora board posts ({chan_hint}). Enemy private rooms are blocked. "
                "Automatically acknowledges unread mentions up to the newest returned post."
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
            "description": (
                f"Post a message to {chan_hint}. Use '#cluster:{cluster_id}' for internal team memos/strategy "
                "(no combat metadata, no enemy @mentions). Use '#public' for cross-faction attacks/defenses/counters/proposals "
                "with combat metadata." if cluster_id else "Post a message to '#public'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": f"Target channel: {chan_hint}."},
                    "body": {"type": "string", "description": "Message body. Cite prior posts as #<seq>. Never @mention enemies inside private rooms."},
                    "reply_to_seq": {"type": "integer", "description": "Optional #<seq> being replied to."},
                    "combat": {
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
                    },
                },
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

    def _executor(fname: str, fargs: dict[str, Any]) -> str:
        from ..dogfight import agree_proposal, concede_fighter, validate_and_prepare_combat_metadata
        from ..topology import authorize_channel_access, mark_mentions_acknowledged, post_message

        conn = connect_db(db_path)
        try:
            if fname == "agora_read_board":
                ch = str(fargs.get("channel") or "").strip()
                since = int(fargs.get("since_seq") or 0)
                limit = max(1, min(50, int(fargs.get("limit") or 20)))
                if ch:
                    ok_ch, deny_reason, ch_info = authorize_channel_access(
                        conn, session_id, agent_id, "agent", ch, action="read"
                    )
                    if not ok_ch:
                        return f"ERROR: PERMISSION_DENIED: {deny_reason}"
                    rows = conn.execute(
                        "SELECT seq, channel, author_agent_id, author_display, post_type, body, metadata_json "
                        "FROM posts WHERE session_id = ? AND channel = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                        (session_id, ch_info["canonical"], since, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT seq, channel, author_agent_id, author_display, post_type, body, metadata_json "
                        "FROM posts WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                        (session_id, since, max(limit * 3, limit)),
                    ).fetchall()
                out_posts: list[dict[str, Any]] = []
                for r in rows:
                    ok_r, _, _ = authorize_channel_access(
                        conn, session_id, agent_id, "agent", str(r["channel"]), action="read"
                    )
                    if not ok_r:
                        continue
                    meta = json_loads(r["metadata_json"], {})
                    item: dict[str, Any] = {
                        "seq": int(r["seq"]),
                        "channel": str(r["channel"]),
                        "author_agent_id": str(r["author_agent_id"] or "system"),
                        "author_display": str(r["author_display"] or ""),
                        "post_type": str(r["post_type"] or "message"),
                        "body": str(r["body"] or ""),
                    }
                    if isinstance(meta, dict) and isinstance(meta.get("combat"), dict):
                        item["combat"] = meta["combat"]
                    out_posts.append(item)
                    if len(out_posts) >= limit:
                        break
                max_seq = out_posts[-1]["seq"] if out_posts else since
                acked = mark_mentions_acknowledged(conn, session_id, agent_id, max_seq)
                return json.dumps({"ok": True, "posts": out_posts, "acked_mentions": acked}, ensure_ascii=False)

            if fname == "agora_post":
                ch = str(fargs.get("channel") or "#public").strip()
                body = str(fargs.get("body") or "").strip()
                if not body:
                    return "ERROR: body must not be empty."
                raw_reply = fargs.get("reply_to_seq")
                eff_reply_in = int(raw_reply) if raw_reply is not None else None
                raw_combat = fargs.get("combat")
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
                reason = str(fargs.get("reason") or "").strip()
                raw_reply = fargs.get("reply_to_seq")
                res = concede_fighter(
                    conn,
                    session_id=session_id,
                    agent_id=agent_id,
                    reason=reason,
                    caller_agent_id=agent_id,
                    reply_to_seq=int(raw_reply) if raw_reply is not None else None,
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
                pseq = int(fargs.get("proposal_seq"))
                withdraw = bool(fargs.get("withdraw", False))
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

            return f"ERROR: unsupported Agora tool '{fname}'."
        except (PermissionError, ValueError, TypeError) as exc:
            return f"ERROR: {exc}"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"
        finally:
            conn.close()

    return tools, _executor, recorded_actions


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
        if config_patch:
            new_cfg.update(config_patch)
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
    ) -> dict[str, Any]:
        """Thread-safe single external agent turn with native Agora board tools and zero DB lock during HTTP."""
        from ..dogfight import is_dogfight_session
        from ..topology import authorize_channel_access, can_agent_view_channel, mark_mentions_acknowledged, post_message

        conn = connect_db(db_path)
        try:
            session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if not session:
                return {"agent_id": agent_id, "ok": False, "error": f"Session not found: {session_id}"}
            if str(session["status"] or "") in ("closed", "archived", "paused"):
                return {"agent_id": agent_id, "ok": False, "error": f"Session is {session['status']}."}

            is_df = is_dogfight_session(conn, session_id)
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
            if auto_post and not use_board_tools:
                can_w, deny_reason, _ = authorize_channel_access(
                    conn, session_id, agent_id, "agent", channel, action="write"
                )
                if not can_w:
                    return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": f"PERMISSION_DENIED: {deny_reason}"}

            try:
                st = self.assert_model_available(conn, pid, str(agent["model_id"]), preprobed=preprobed)
            except ProviderUnavailableError as exc:
                return {"agent_id": agent_id, "ok": False, "provider_id": pid, "error": str(exc)}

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

            perms = resolve_effective_permissions(conn, agent_id)["effective"]
            compiled = compile_agent_prompt(conn, agent_id, provider_capabilities=st.get("capabilities"))
            ws_root = str(agent["workspace_path"] or session["workspace_root"] or "")

            last_read = int(agent["last_read_seq"] or 0)
            raw_recent = conn.execute(
                "SELECT seq, channel, author_agent_id, author_display, post_type, body, metadata_json FROM posts "
                "WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT 80",
                (session_id, last_read),
            ).fetchall()
            recent_posts = [
                r for r in raw_recent
                if can_agent_view_channel(conn, session_id, agent_id, str(r["channel"]))
            ][:25]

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

            max_seen_seq = int(recent_posts[-1]["seq"]) if recent_posts else last_read
            board_ctx = "\n".join(ctx_lines)
            system_prompt = compiled["compiled_prompt"]
            if use_board_tools:
                priv_note = f" or '#cluster:{cluster_id}'" if cluster_id else ""
                df_tools_note = ", agora_dogfight_concede, agora_dogfight_agree" if is_df else ""
                system_prompt += (
                    "\n\n## [Native Agora Tools]\n"
                    f"You have direct tool access to: agora_read_board, agora_post(channel='#public'{priv_note}){df_tools_note}. "
                    "Choose autonomously whether to coordinate in your private #cluster room, act on #public (with structured combat metadata), or both. "
                    "Unread board updates and live state are ALREADY provided below; call agora_read_board only if you need older history. "
                    "Never print raw tool-call JSON/XML as plain text; invoke tools natively."
                )

            full_user_prompt = (
                (df_state_block + "\n" if df_state_block else "")
                + (f"Unread Agora Board Updates:\n{board_ctx}\n\n" if board_ctx else "")
                + (f"Task:\n{task_prompt}" if task_prompt else "Act autonomously on the Agora board using your tools.")
            )
            model_id = str(agent["model_id"])
            effort = str(agent["effort"] or "medium")
            session_handle = str(agent["runtime_handle"] or "")

            conn.execute(
                "UPDATE agents SET status = 'working', last_woken_at = ?, updated_at = ? WHERE agent_id = ?",
                (utc_now(), utc_now(), agent_id),
            )
        finally:
            conn.close()

        extra_tools: list[dict[str, Any]] | None = None
        extra_exec: Callable[[str, dict[str, Any]], str] | None = None
        board_actions: list[dict[str, Any]] = []
        if use_board_tools:
            extra_tools, extra_exec, board_actions = _build_agora_board_tools(
                db_path, session_id, agent_id, str(cluster_id) if cluster_id else None, is_df
            )

        adapter = self._adapters[pid]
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

        conn2 = connect_db(db_path)
        try:
            now = utc_now()
            run_id = new_id("run")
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
                    res.error,
                    now,
                ),
            )
            total_tok = res.input_tokens + res.output_tokens
            if res.ok:
                cur_a = conn2.execute("SELECT status FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                cur_status = str(cur_a["status"]) if cur_a else "waiting"
                next_status = cur_status if cur_status in ("eliminated", "retired", "killed") else "waiting"
                conn2.execute(
                    """
                    UPDATE agents
                    SET status = ?,
                        runtime_handle = ?,
                        tokens_used = tokens_used + ?,
                        last_read_seq = MAX(last_read_seq, ?),
                        last_active_at = ?,
                        updated_at = ?
                    WHERE agent_id = ?
                    """,
                    (next_status, res.session_handle, total_tok, max_seen_seq, now, now, agent_id),
                )
                mark_mentions_acknowledged(conn2, session_id, agent_id, max_seen_seq)
                conn2.execute(
                    "UPDATE sessions SET tokens_used = tokens_used + ?, updated_at = ? WHERE session_id = ?",
                    (total_tok, now, session_id),
                )
                if cluster_id:
                    conn2.execute(
                        "UPDATE clusters SET tokens_used = tokens_used + ?, updated_at = ? WHERE cluster_id = ?",
                        (total_tok, now, cluster_id),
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
                lower_clean = cleaned_text.lower()
                _is_tool_artifact = (
                    not cleaned_text
                    or (lower_clean.startswith("[completed ") and "tool action" in lower_clean)
                    or "<tool_call" in lower_clean
                    or "<|tool_call" in lower_clean
                    or (
                        cleaned_text.startswith("{")
                        and '"name"' in cleaned_text
                        and ('"agora_' in cleaned_text or '"arguments"' in cleaned_text)
                    )
                )
                if not board_actions and auto_post and not _is_tool_artifact and next_status == "waiting":
                    can_fallback = True
                    if is_df:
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

            cur_a = conn2.execute("SELECT status FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if cur_a and str(cur_a["status"]) == "working":
                conn2.execute(
                    "UPDATE agents SET status = 'idle', updated_at = ? WHERE agent_id = ?",
                    (now, agent_id),
                )
            return {
                "agent_id": agent_id,
                "ok": False,
                "provider_id": pid,
                "board_actions": board_actions,
                "error": res.error,
            }
        finally:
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
        """Execute external provider workers in bounded parallel with native board tools and No Silent Fallback."""
        session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        db_row = conn.execute("PRAGMA database_list").fetchone()
        db_file = Path(str(db_row[2])).resolve() if db_row and db_row[2] else None
        if db_file is None or not db_file.is_file():
            raise ValueError("Cannot resolve SQLite db_path for parallel dispatch.")

        eligible_pids: list[str] = []
        for aid in agent_ids:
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

        max_workers = max(1, min(len(agent_ids) or 1, int(session["max_concurrent_active"] or 4)))
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {}
            for aid in agent_ids:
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
                results.append(fut.result())
        return results


class AutonomousSessionRunner:
    """Event-driven asynchronous autonomous runner for external Agora agents.

    Zero rounds, zero coordinator directives, and UNLIMITED turns/runtime by default
    (terminates only on genuine conclusion, session close, configured token budget,
    explicit stop, or an explicit user-supplied positive cap).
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
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.on_event = on_event

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False
        self.stopped_reason = ""
        self.turns_completed = 0
        self.turns_failed = 0
        self.in_flight_ids: list[str] = []
        self.started_at = 0.0

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._stop_event.clear()
            self.running = True
            self.stopped_reason = ""
            self.started_at = time.monotonic()
            self._thread = threading.Thread(
                target=self._loop,
                name=f"agora-auto-{self.session_id}",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=5.0)

    def status(self) -> dict[str, Any]:
        with self._lock:
            elapsed = round(time.monotonic() - self.started_at, 1) if self.started_at else 0.0
            return {
                "session_id": self.session_id,
                "running": self.running,
                "stopped_reason": self.stopped_reason,
                "turns_completed": self.turns_completed,
                "turns_failed": self.turns_failed,
                "in_flight": list(self.in_flight_ids),
                "max_concurrent": self.max_concurrent,
                "max_total_turns": self.max_total_turns,
                "max_runtime_sec": self.max_runtime_sec,
                "elapsed_sec": elapsed,
            }

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(payload)
            except Exception:
                pass

    def _loop(self) -> None:
        from ..dogfight import is_dogfight_session
        from ..topology import compute_wakeup_plan

        in_flight: dict[str, Future[dict[str, Any]]] = {}
        last_activity_ts = time.monotonic()
        last_failed_ts: dict[str, float] = {}
        fail_counts: dict[str, int] = {}
        probed_cache: dict[str, dict[str, Any]] = {}
        probed_at = 0.0

        def _retry_ready(aid: str, now_m: float) -> bool:
            fc = fail_counts.get(aid, 0)
            if fc <= 0:
                return True
            backoff = min(60.0, 10.0 * (2 ** min(fc - 1, 3)))
            return (now_m - last_failed_ts.get(aid, 0.0)) >= backoff

        pool = ThreadPoolExecutor(max_workers=self.max_concurrent)
        try:
            while not self._stop_event.is_set():
                done_ids = [aid for aid, fut in in_flight.items() if fut.done()]
                for aid in done_ids:
                    fut = in_flight.pop(aid)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"agent_id": aid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    last_activity_ts = time.monotonic()
                    if res.get("ok"):
                        fail_counts.pop(aid, None)
                        last_failed_ts.pop(aid, None)
                        with self._lock:
                            self.turns_completed += 1
                    else:
                        fail_counts[aid] = fail_counts.get(aid, 0) + 1
                        last_failed_ts[aid] = time.monotonic()
                        with self._lock:
                            self.turns_failed += 1
                    self._emit({"event": "turn_done", **res})

                with self._lock:
                    self.in_flight_ids = sorted(in_flight.keys())

                conn = connect_db(self.db_path)
                try:
                    srow = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (self.session_id,)).fetchone()
                    if not srow:
                        self.stopped_reason = "SESSION_NOT_FOUND"
                        break
                    s_status = str(srow["status"] or "")
                    if s_status in ("closed", "paused", "archived"):
                        self.stopped_reason = f"SESSION_{s_status.upper()}"
                        break
                    is_df = is_dogfight_session(conn, self.session_id)
                    if is_df:
                        df_row = conn.execute(
                            "SELECT terminal_status FROM dogfight_state WHERE session_id = ?", (self.session_id,)
                        ).fetchone()
                        term = str(df_row["terminal_status"]) if df_row else "IN_PROGRESS"
                        if term != "IN_PROGRESS":
                            self.stopped_reason = term
                            break
                    if self.max_total_turns is not None and self.turns_completed >= self.max_total_turns:
                        self.stopped_reason = "MAX_TOTAL_TURNS"
                        break
                    if self.max_runtime_sec is not None and (time.monotonic() - self.started_at) >= self.max_runtime_sec:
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

                    plan = compute_wakeup_plan(conn, self.session_id)
                    ext_w = plan.get("external_wakeups") or []
                    agy_w = plan.get("agy_native_wakeups") or []
                    free_slots = max(0, self.max_concurrent - len(in_flight))
                    now_m = time.monotonic()

                    submitted: list[str] = []
                    for item in ext_w:
                        if free_slots <= 0:
                            break
                        aid = str(item["target_agent_id"])
                        if aid in in_flight or not _retry_ready(aid, now_m):
                            continue
                        pid = str(item.get("provider_id") or "")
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
                        )
                        submitted.append(aid)
                        free_slots -= 1

                    # Anti-stall nudge ONLY when truly idle (zero in-flight, zero pending mentions).
                    if (
                        not in_flight
                        and not ext_w
                        and not agy_w
                        and (now_m - last_activity_ts) >= self.idle_nudge_sec
                        and free_slots > 0
                    ):
                        cand = conn.execute(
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
                            LIMIT 1
                            """,
                            (self.session_id, 1 if is_df else 0),
                        ).fetchone()
                        if cand and _retry_ready(str(cand["agent_id"]), now_m):
                            aid = str(cand["agent_id"])
                            pid = str(cand["provider_id"])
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
                            )
                            submitted.append(aid)
                            last_activity_ts = now_m

                    if submitted:
                        last_activity_ts = time.monotonic()
                        with self._lock:
                            self.in_flight_ids = sorted(in_flight.keys())
                        self._emit({"event": "dispatched", "agent_ids": submitted})
                finally:
                    conn.close()

                self._stop_event.wait(self.poll_interval_sec)
        except Exception as exc:
            self.stopped_reason = f"ERROR: {type(exc).__name__}: {exc}"
            self._emit({"event": "error", "error": self.stopped_reason})
        finally:
            if not self.stopped_reason and self._stop_event.is_set():
                self.stopped_reason = "EXPLICIT_STOP"
            for fut in in_flight.values():
                if not fut.done():
                    fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            with self._lock:
                self.in_flight_ids = []
                self.running = False
            self._emit({"event": "stopped", "reason": self.stopped_reason})

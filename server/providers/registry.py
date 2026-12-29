"""Multi-provider registry with dynamic model discovery and No-Silent-Fallback enforcement."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import sqlite3
import sys
from typing import Any

from ..hive_db import append_event, json_dumps, json_loads, new_id, utc_now, write_transaction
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
    ) -> list[dict[str, Any]]:
        """Execute external provider workers in bounded parallel with No Silent Fallback."""
        from ..topology import authorize_channel_access, can_agent_view_channel, post_message

        session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        jobs: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []

        # Pre-probe unique eligible external providers ONCE in parallel before the loop.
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

        for aid in agent_ids:
            agent = conn.execute(
                "SELECT * FROM agents WHERE agent_id = ? AND session_id = ?",
                (aid, session_id),
            ).fetchone()
            if not agent:
                results.append({"agent_id": aid, "ok": False, "error": "Agent not found."})
                continue
            if agent["status"] in ("eliminated", "retired", "killed"):
                results.append({"agent_id": aid, "ok": False, "error": f"Agent is {agent['status']}."})
                continue
            pid = str(agent["provider_id"])
            if pid == "agy-native":
                results.append(
                    {"agent_id": aid, "ok": False, "error": "Use invoke_subagent/send_message for agy-native agents."}
                )
                continue
            if auto_post:
                can_w, deny_reason, _ = authorize_channel_access(
                    conn, session_id, aid, "agent", channel, action="write"
                )
                if not can_w:
                    results.append({"agent_id": aid, "ok": False, "provider_id": pid, "error": f"PERMISSION_DENIED: {deny_reason}"})
                    continue

            try:
                st = self.assert_model_available(conn, pid, str(agent["model_id"]), preprobed=probed_map.get(pid))
            except ProviderUnavailableError as exc:
                results.append({"agent_id": aid, "ok": False, "provider_id": pid, "error": str(exc)})
                continue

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
                        "agent_id": aid,
                        "cluster_id": cluster_id,
                        "provider_id": pid,
                    },
                )
                results.append({"agent_id": aid, "ok": False, "provider_id": pid, "error": msg, "budget_exceeded": True})
                continue

            perms = resolve_effective_permissions(conn, aid)["effective"]
            compiled = compile_agent_prompt(conn, aid, provider_capabilities=st.get("capabilities"))
            ws_root = str(agent["workspace_path"] or session["workspace_root"] or "")

            # Pull unread context summary from the board, enforcing private #team: room isolation.
            raw_recent = conn.execute(
                "SELECT seq, channel, author_display, post_type, body FROM posts "
                "WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT 60",
                (session_id, int(agent["last_read_seq"] or 0)),
            ).fetchall()
            recent_posts = [
                r for r in raw_recent
                if can_agent_view_channel(conn, session_id, aid, str(r["channel"]))
            ][:20]
            board_ctx = "\n".join(
                f"#{r['seq']} [{r['channel']}] {r['author_display']} ({r['post_type']}): {r['body']}"
                for r in recent_posts
            )
            full_user_prompt = (
                (f"Recent Agora Board Updates:\n{board_ctx}\n\n" if board_ctx else "")
                + f"Task:\n{task_prompt or 'Respond to your pending @mentions on the board.'}"
            )
            jobs.append(
                {
                    "agent_id": aid,
                    "cluster_id": cluster_id,
                    "provider_id": pid,
                    "model_id": str(agent["model_id"]),
                    "effort": str(agent["effort"] or "medium"),
                    "system_prompt": compiled["compiled_prompt"],
                    "user_prompt": full_user_prompt,
                    "permissions": perms,
                    "workspace_root": ws_root,
                    "session_handle": str(agent["runtime_handle"] or ""),
                    "config": cfg,
                    "max_seq": int(recent_posts[-1]["seq"]) if recent_posts else int(agent["last_read_seq"] or 0),
                }
            )
            conn.execute(
                "UPDATE agents SET status = 'working', last_woken_at = ?, updated_at = ? WHERE agent_id = ?",
                (utc_now(), utc_now(), aid),
            )

        if not jobs:
            return results

        max_workers = max(1, min(len(jobs), int(session["max_concurrent_active"] or 4)))

        def _run_job(job: dict[str, Any]) -> tuple[dict[str, Any], ProviderTurnResult]:
            adapter = self._adapters[job["provider_id"]]
            res = adapter.run_turn(
                model_id=job["model_id"],
                system_prompt=job["system_prompt"],
                user_prompt=job["user_prompt"],
                effort=job["effort"],
                permissions=job["permissions"],
                workspace_root=job["workspace_root"],
                session_handle=job["session_handle"],
                config=job["config"],
                receipts_dir=receipts_dir,
            )
            return job, res

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_run_job, j) for j in jobs]
            for fut in as_completed(futs):
                job, res = fut.result()
                now = utc_now()
                run_id = new_id("run")
                conn.execute(
                    """
                    INSERT INTO provider_runs
                        (run_id, session_id, agent_id, provider_id, model_id, model_verified, status,
                         receipt_sha256, receipt_path, input_tokens, output_tokens, elapsed_ms, error, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        session_id,
                        job["agent_id"],
                        job["provider_id"],
                        res.reported_model or job["model_id"],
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
                    conn.execute(
                        """
                        UPDATE agents
                        SET status = 'waiting',
                            runtime_handle = ?,
                            tokens_used = tokens_used + ?,
                            last_read_seq = MAX(last_read_seq, ?),
                            last_active_at = ?,
                            updated_at = ?
                        WHERE agent_id = ?
                        """,
                        (res.session_handle, total_tok, job["max_seq"], now, now, job["agent_id"]),
                    )
                    conn.execute(
                        "UPDATE sessions SET tokens_used = tokens_used + ?, updated_at = ? WHERE session_id = ?",
                        (total_tok, now, session_id),
                    )
                    if job.get("cluster_id"):
                        conn.execute(
                            "UPDATE clusters SET tokens_used = tokens_used + ?, updated_at = ? WHERE cluster_id = ?",
                            (total_tok, now, job["cluster_id"]),
                        )

                    post_budget_hit = _check_token_budget(
                        conn, session_id, job.get("cluster_id"), job["provider_id"], job["config"]
                    )
                    if post_budget_hit is not None:
                        scope, used, budget = post_budget_hit
                        msg = f"BUDGET_EXCEEDED: {scope} token budget reached ({used}/{budget})"
                        append_event(
                            conn,
                            session_id,
                            "budget_exceeded",
                            {
                                "phase": "post_dispatch",
                                "scope": scope,
                                "used": used,
                                "budget": budget,
                                "agent_id": job["agent_id"],
                                "cluster_id": job.get("cluster_id"),
                                "provider_id": job["provider_id"],
                                "run_id": run_id,
                            },
                        )
                        for rem in futs:
                            rem.cancel()
                        results.append(
                            {
                                "agent_id": job["agent_id"],
                                "ok": False,
                                "provider_id": job["provider_id"],
                                "model_id": res.reported_model,
                                "receipt_sha256": res.receipt_sha256,
                                "tokens": total_tok,
                                "elapsed_ms": res.elapsed_ms,
                                "budget_exceeded": True,
                                "error": msg,
                            }
                        )
                        continue

                    post_seq = None
                    if auto_post and res.text:
                        posted = post_message(
                            conn,
                            session_id=session_id,
                            channel=channel,
                            author_agent_id=job["agent_id"],
                            author_kind="agent",
                            body=res.text,
                            post_type="message",
                            metadata={
                                "provider_id": job["provider_id"],
                                "model_id": res.reported_model,
                                "model_verified": res.model_verified,
                                "receipt_sha256": res.receipt_sha256,
                                "run_id": run_id,
                            },
                        )
                        post_seq = posted["seq"]
                    results.append(
                        {
                            "agent_id": job["agent_id"],
                            "ok": True,
                            "provider_id": job["provider_id"],
                            "model_id": res.reported_model,
                            "model_verified": res.model_verified,
                            "post_seq": post_seq,
                            "receipt_sha256": res.receipt_sha256,
                            "tokens": total_tok,
                            "elapsed_ms": res.elapsed_ms,
                        }
                    )
                else:
                    conn.execute(
                        "UPDATE agents SET status = 'idle', updated_at = ? WHERE agent_id = ?",
                        (now, job["agent_id"]),
                    )
                    results.append(
                        {
                            "agent_id": job["agent_id"],
                            "ok": False,
                            "provider_id": job["provider_id"],
                            "error": res.error,
                        }
                    )
        return results

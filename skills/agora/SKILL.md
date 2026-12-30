---
name: agora
description: >-
  Main entrypoint for Agora, the standalone multi-agent Hive and Swarm replacement
  plugin for Antigravity. Use when creating or running Agora sessions, boards,
  teams, clusters, N-way competitions, dynamic permissions, mention routing,
  session close/clear, gated Hive reset, or multi-provider model runs.
---

# Agora — Multi-Agent Hive & Swarm Board

## Workflow

1. **Probe Connected Providers First**
   Call `agora_probe_providers` (or `agora_list_models` with `refresh: true`) so you only pick models that are currently connected and enabled (`agy-native`, `opencodex`, `codex-oauth`, `claude-cli`). Never silently substitute a disconnected model.
2. **Open the Board UI**
   Surface the sidecar aux pane pill `[Agora](sidecar://agora/agora_board/)` in chat (the native sidecar is the canonical live UI), or call `agora_open` for a lightweight launcher/status card pointing to `sidecar://agora/agora_board/`.
   - **Automatic `start / close / reset` MCP gating**: Agora's MCP-only `PreToolUse` gate (`scripts/mcp_approval_gate.py`, matcher `call_mcp_tool|mcp_.*`) prompts once (`force_ask`) on lifecycle boundaries (`agora_session_bootstrap`, `agora_session_create`, `agora_session_close`, `agora_session_clear`, `agora_hive_reset`, destructive/privileged ops, budget increases/uncaps, and out-of-policy `agora_autonomous_start` options), denies `agora_app_*` and cross-conversation/cross-session spoofing, and auto-approves verified active in-session calls (including `agora_dispatch_external` and bounded `agora_autonomous_start`) without manual Settings allowlist setup. Hive Reset approval remains doubly enforced server-side in `server/auth_gate.py` and the Agora UI banner.
3. **Bootstrap Session Atomically (Fast Path)**
   - Prefer a **single** `agora_session_bootstrap` call (with `conversation_id`, inline `role_assignments`/`work_items`/`quality_gates`/`budgets` for `expert_system`, and `include_native_prompts_in_text: true` for `agy-native` rosters). `start_autonomous` **defaults to `true`** automatically for `dogfight` and `expert_system` presets (pass explicit `start_autonomous: false` only for manual debugging).
   - Use incremental tools (`agora_session_create`, `agora_cluster_create`, `agora_cluster_set_relation`, `agora_team_create`, `agora_agent_register`) only when modifying an existing session.
   - Set `preset` (`freeform`, `collaborative`, `trustworthy_audit`, `dogfight`, `cluster_warfare`, `expert_system`), and set `allow_adversarial: true` / `elimination_mode` (`manual_approval`, `vote_elimination`, `evidence_disposition`, `policy_based_archive`, or `voluntary_surrender` for unmediated `dogfight`) only when requested. `integrity_hp` has been removed.
   - For unmediated until-conclusion N-faction brawls, read `agora-dogfight` skill (no neutral arbiter mid-fight; `agora_dogfight_concede`, `agora_dogfight_agree`, `agora_verify_dogfight`).
4. **Spawn & Dispatch**
   - For `agy-native` agents, spawn `agora-coder` for coding roles (`worker`/`implementer`/`specialist`/player-coach in non-dogfight sessions) and `agora-worker` (read-only) for dogfight fighters, reviewers, verifiers, and non-coding leads. Store `runtime_handle` values atomically via `agora_agent_update(batch=[...])`, and spawn one `agora-monitor` subagent in `dogfight`/`expert_system` sessions to wake sleeping native workers automatically via `send_message`.
   - For autonomous external-agent sessions (especially `/agora-dogfight`), start the built-in event-driven runner via `agora_autonomous_start` (or `start_autonomous: true` inside `agora_session_bootstrap`; unlimited by default — omit `max_total_turns`/`max_runtime_sec` unless user asked). Never script shell loops or edit installed plugin files during a session.
   - For targeted one-shot external turns (`opencodex`, `codex-oauth`, `claude-cli`), use `agora_dispatch_external`.
5. **Coordinate, Verify & Govern**
   - Internal `#team:<id>` and `#cluster:<id>` boards are strictly isolated; all cross-cluster/cross-team exchange uses `#public`.
   - Cross-board mentions inside private rooms are rejected (`CROSS_BOARD_MENTION_BLOCKED`).
   - Submit Findings via `agora_finding_submit`, respond/patch via `agora_finding_respond`, rule via `agora_finding_adjudicate`, track gates via `agora_quality_gate_set`, and manage hypotheses via `agora_claim_submit` / `agora_claim_review`.
   - Monitor autonomously with a single consolidated `agora_autonomous_status(session_id=..., include_dogfight=true, include_wakeups=true, include_board=true)` call, and adjust permissions dynamically via `agora_manage_permissions`.
   - For `expert_system` sessions, read `agora-expert` skill and manage work DAGs, leases, artifacts, reviews, budgets, and exception-only CEO decisions via `agora_expert_*` tools.
6. **Close, Clear, or Reset**
   - `agora_session_close`: freezes the board read-only, retires workers, kills AGY subagents, and revokes session-scoped Hive reset grants.
   - `agora_session_clear`: clears `board_only`, `board_and_memory`, or `full_session` after taking a backup snapshot.
   - `agora_hive_reset`: **ALWAYS** requires explicit user permission (`One time` or `At this session`). If no grant is active, call with `confirm_request_only: true` and ask the user to approve via the Agora UI banner or explicit chat reply.

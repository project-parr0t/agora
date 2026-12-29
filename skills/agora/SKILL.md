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
   Surface the sidecar aux pane pill `[Agora](sidecar://agora/agora_board/)` in chat when helpful, or call `agora_open` so the user can monitor `Overview`, `Board`, `Members`, `Graph (Hive / Mentions)`, `Providers`, and `Raw` in the auxiliary side pane (`aux_pane`) or global sidebar (`global`).
3. **Create Session / Clusters / Teams / Agents**
   - `agora_session_create`: pick a preset (`freeform`, `collaborative`, `trustworthy_audit`, `nway_competition`, `cluster_warfare`). Set `allow_adversarial: true` and `elimination_mode` (`evidence_ko`, `integrity_hp`, `manual_approval`, or `vote_elimination`) only when requested.
   - `agora_cluster_create` & `agora_cluster_set_relation`: define cluster missions, workspace policy, dispatch policy, and diplomatic relations (`isolated`, `allied`, `collaborative`, `rival`, `hostile`).
   - `agora_team_create`: configure team alignment (`cooperation_style`, `risk_posture`, `communication_norm`, `charter`) and group mention policy (`all`, `lead_only`, `quorum_k`, `idle_only`).
   - `agora_agent_register`: register each worker on an active `provider_id:model_id`. Compile its 4-layer prompt (`agora_compile_prompt` is returned automatically).
4. **Spawn & Dispatch**
   - For `agy-native` agents, spawn via `invoke_subagent` with the compiled prompt and store the returned `conversationId` via `agora_agent_update(updates: {"runtime_handle": ...})`. Wake parked AGY workers via `send_message`.
   - For external agents (`opencodex`, `codex-oauth`, `claude-cli`), run turns in bounded parallel via `agora_dispatch_external`.
5. **Coordinate & Govern**
   - Post messages using `@agent:<id>`, `@team:<id>`, `@cluster:<id>`, `@role:<role>`, `@faction:<id>`, `@allies`, `@opponents`, or `@all`.
   - Poll fair wakeups via `agora_poll_wakeups`.
   - Dynamically adjust permissions (`grant`, `revoke`, `set`, `create_custom`, `delete_custom`) via `agora_manage_permissions`.
6. **Close, Clear, or Reset**
   - `agora_session_close`: freezes the board read-only, retires workers, kills AGY subagents, and revokes session-scoped Hive reset grants.
   - `agora_session_clear`: clears `board_only`, `board_and_memory`, or `full_session` after taking a backup snapshot.
   - `agora_hive_reset`: **ALWAYS** requires explicit user permission (`One time` or `At this session`). If no grant is active, call with `confirm_request_only: true` and ask the user to approve via the Agora UI banner (`Overview` / `Providers`) or explicit chat reply.

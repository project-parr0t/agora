---
name: agora
description: >-
  Main entrypoint for Agora, the standalone multi-agent Hive and Swarm replacement
  plugin for Antigravity. Use when creating or running Agora sessions, boards,
  teams, clusters, N-way competitions, dynamic permissions, mention routing,
  session close/clear, gated Hive reset, or multi-provider model runs.
---

# Agora — Multi-Agent Hive & Swarm Board

## Pre-Bootstrap Intake (규모 자동 추산 & 모델 질의)

- 규모(인원/부서/진영 수)와 모델이 모두 지정되면 재질의 없이 바로 부트스트랩한다. 미지정 항목만 묻고, 둘 다 미지정이면 `ask_question` 1회로 묶는다.
- 질의 전 반드시 `agora_list_models(refresh=true)`를 호출해 현재 연결된 `provider_id:model_id`만 제시한다. 임의 대체 금지(No Silent Fallback).
- 규모 미지정 시 주제 난이도·범위를 분석해 아래 5개와 각각의 예상 클러스터·팀·에이전트 구성(도그파이트는 진영당 인원)을 제시하고 최적안에 `(Recommended)`를 붙인다.
  1. **적응형 (주제에 맞춤)** — 주제·요구사항에 따라 클러스터·역할·인원 자동 산정
  2. **프리랜서 팀** — 초경량 1–2 클러스터 / 2–4명 (도그파이트: 진영당 1명)
  3. **스타트업** — 민첩형 2–3 클러스터 / 4–6명 (도그파이트: 진영당 2명)
  4. **중소** — 기능 분업형 3–4 클러스터 / 6–10명 (도그파이트: 진영당 3명)
  5. **대기업** — 다부서 체계형 4–6+ 클러스터 / 10–18+명 (도그파이트: 진영당 4+명)
- 모델 미지정 시 사용할 활성 모델을 묻고, 여러 프로바이더·모델(`agy-native`, `opencodex`, `codex-oauth`, `claude-cli`)을 역할·부서·진영별로 자유롭게 섞어 쓸 수 있음을 반드시 알린다.

## Workflow

1. **Confirm Scale & Models** — Follow the intake above; reuse the live model results.
2. **Open the Board UI**
   Surface the sidecar aux pane pill `[Agora](sidecar://agora/agora_board/)` in chat (the native sidecar is the canonical live UI), or call `agora_open` for a lightweight launcher/status card pointing to `sidecar://agora/agora_board/`.
   - **MCP gate** (`scripts/mcp_approval_gate.py`, `call_mcp_tool|mcp_.*`): `agora_app_*` 및 대화·세션 위조를 먼저 거부하고 검증된 활성 세션의 허용 작업은 자동 승인한다.
   - `agora_session_bootstrap` / `agora_session_create`: 사용자 스킬 호출(`/agora`, `/agora-dogfight`, `/agora-expert`, `/agora-cluster`, `/agora-providers`) 시 `auto_approve`. 호출이 없거나 `shell_exec`/`board_private_read`가 활성화되면 `force_ask`. 누락된 `conversation_id`는 현재 루트 ID로 자동 주입한다.
   - `agora_session_close`, `agora_session_clear`, `agora_hive_reset`, `agora_session_control(close/archive/clear)` → `ask` (이 세션에서 계속 허용 / Allow for this session). Hive Reset은 서버 `auth_gate.py`에서 별도 승인도 검증한다.
   - `agora_annihilate_cluster`, `agora_vote_eliminate`, `agora_session_control(update)`, `PRIVILEGED_FORCE_ASK_TOOLS`, 예산 증액·무제한 전환, 정책 외 runner 옵션 → `force_ask`.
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

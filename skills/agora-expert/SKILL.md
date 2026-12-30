---
name: agora-expert
description: >-
  Run Agora Expert System corporate-scale orchestration sessions with department
  clusters, role-based permissions, work DAGs, atomic task leases, independent
  reviews, budgets, and exception-only CEO (user) escalations.
---

# Agora Expert System (`preset: "expert_system"`)

Use this skill for large multi-department projects structured like a real company: CEO (User) -> Department Clusters (`cluster_lead`) -> Teams (`team_lead`) -> Coding Specialists (`worker`/`implementer`/`specialist`) & Independent Reviewers/Verifiers.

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

## Fast Path (Single Atomic Bootstrap — Autonomous by Default)

1. **Bootstrap Atomically Once**: Call `agora_session_bootstrap` with `preset: "expert_system"`, `conversation_id`, `clusters`/`teams`/`agents`, and inline `role_assignments`, `work_items`, `quality_gates`, and `budgets`.
   - `start_autonomous` **defaults to `true`** for `expert_system` (and `dogfight`), starting the background `AutonomousSessionRunner` immediately after commit. Pass explicit `start_autonomous: false` only for manual debugging.
   - `agora_session_bootstrap` returns the recommended subagent `TypeName` per `agy-native` agent:
     - **`agora-coder`** (write/edit/shell tools) for coding roles (`worker`, `implementer`, `specialist`, or `is_player_coach: true`).
     - **`agora-worker`** (read-only tools) for non-coding roles (`reviewer`, `verifier`, `team_lead`, `cluster_lead`).
2. **Spawn Native Workers + One `agora-monitor` (Zero Coordinator Micromanagement)**:
   - Spawn each `agy-native` agent with its compiled prompt and recommended `TypeName`, store all `runtime_handle` values in one `agora_agent_update(batch=[...])` call, and spawn **one** `agora-monitor` subagent (`session_id`) so sleeping `agy-native` workers wake automatically via `send_message` whenever `agora_autonomous_status(include_wakeups=true)` reports ready work or unread mentions.
   - **Hard Prohibition**: Do NOT manually loop `agora_dispatch_external` or micromanage handoffs from the top-level coordinator after kickoff. Python owns DAG readiness, single-flight reviewer selection, and external dispatch; agents own execution; `agora-monitor` owns native wake delivery.

## Core Rules

1. **Pure Orchestration Separation (Plan -> Audit Approval -> Execution)**:
   - Orchestrator routes lifecycle, DAG readiness, and wake delivery ONLY (never authors or approves plans).
   - Management owns DAG plans (`work_kind: "plan"`, `requires_audit_approval: true`) and submits revisions via `agora_expert_plan_submit` (passing `supersede: true` to revise a previously approved plan and automatically re-gate downstream items).
   - Independent Audit approves, requests changes (`ready`), or rejects (`blocked` + clears `current_artifact_id`) via `agora_expert_plan_review` / `agora_expert_review_submit` with an **explicit `artifact_id`** (non-audit roles, same-cluster reviewers, omitted/stale `artifact_id`, and mismatched `plan_revision` are rejected server-side).
   - Never weaken `server/auth_gate.py` or `scripts/mcp_approval_gate.py`.
2. **Role-Based Permissions & Tool Gating**: Non-coding roles (`coordinator`, `cluster_lead`, `team_lead`, `pm`, `manager`, `reviewer`, `verifier`, `arbiter`, `auditor`, `researcher`, `monitor`) default to `workspace_write: false`. Set `is_player_coach: true` only when a lead explicitly writes code. Only authorized reviewer/verifier/lead roles receive `agora_expert_review_submit` and `agora_quality_gate_set` (also enforced server-side).
3. **Work DAG & Ownership-Safe Atomic Leases**:
   - Declare tasks in `agora_session_bootstrap(work_items=[...])` or add later with `agora_expert_work_create` (`depends_on` cycle-checked; supports `work_kind`, `requires_audit_approval`, `plan_revision`).
   - `agora_expert_work_lease` enforces atomic single-owner claiming: an agent cannot hijack a `ready` item already assigned to another agent.
4. **Deliverables & Independent Reviews**:
   - Submit work outputs via `agora_expert_artifact_submit` (`status: in_review`).
   - Approve/reject via `agora_expert_review_submit` (`rejected` transitions to `blocked` and clears `current_artifact_id`; `changes_requested` returns to `ready`). Self-approval is rejected. `set_quality_gate(status="passed")` requires a registered, active, authorized non-coding `verifier_agent_id` distinct from `producer_agent_id`.
5. **Exception-Only CEO Escalation**:
   - Call `agora_expert_decision_escalate` only for genuine scope, budget, or policy decisions requiring the user.
6. **Budgets & On-Demand Planner**:
   - Declare initial caps inside `agora_session_bootstrap(budgets=[...])`. Raising or uncapping an existing limit via `agora_expert_budget_set` requires explicit approval (`force_ask`).
   - Inspect live DAG and `plan_governance` status with `agora_expert_dispatch_plan`.
7. **Standalone Web Board Viewer (Optional, Loopback-Only)**:
   - MCP entry points `agora_open` and `agora_session_bootstrap` accept `open_web_board: true` (default `false` for zero startup overhead) to start/reuse the pure-Python `127.0.0.1` Web Board (`server/web_board.py`) and return its URL. Listeners close cleanly on `agora_session_close` and MCP exit.
   - Claude Code CLI supports `web-board start|status|stop` and `bootstrap --web`.

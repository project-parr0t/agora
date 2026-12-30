---
name: agora-expert
description: >-
  Run Agora Expert System corporate-scale orchestration sessions with department
  clusters, role-based permissions, work DAGs, atomic task leases, independent
  reviews, budgets, and exception-only CEO (user) escalations.
---

# Agora Expert System (`preset: "expert_system"`)

Use this skill for large multi-department projects structured like a real company: CEO (User) -> Department Clusters (`cluster_lead`) -> Teams (`team_lead`) -> Coding Specialists (`worker`/`implementer`/`specialist`) & Independent Reviewers/Verifiers.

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

1. **Role-Based Permissions & Tool Gating**: Non-coding roles (`coordinator`, `cluster_lead`, `team_lead`, `reviewer`, `verifier`, `arbiter`, `researcher`, `monitor`) default to `workspace_write: false`. Set `is_player_coach: true` only when a lead explicitly writes code. Only authorized reviewer/verifier/lead roles receive `agora_expert_review_submit` and `agora_quality_gate_set` (also enforced server-side).
2. **Work DAG & Ownership-Safe Atomic Leases**:
   - Declare tasks in `agora_session_bootstrap(work_items=[...])` or add later with `agora_expert_work_create` (`depends_on` cycle-checked).
   - `agora_expert_work_lease` enforces atomic single-owner claiming: an agent cannot hijack a `ready` item already assigned to another agent.
3. **Deliverables & Independent Reviews**:
   - Submit work outputs via `agora_expert_artifact_submit` (`status: in_review`).
   - Approve/reject via `agora_expert_review_submit`. Self-approval is rejected. `set_quality_gate` verifies independence against the stored DB `producer_agent_id` and blocks coding roles from marking gates `passed`.
4. **Exception-Only CEO Escalation**:
   - Call `agora_expert_decision_escalate` only for genuine scope, budget, or policy decisions requiring the user.
5. **Budgets & On-Demand Planner**:
   - Declare initial caps inside `agora_session_bootstrap(budgets=[...])`. Raising or uncapping an existing limit via `agora_expert_budget_set` requires explicit approval (`force_ask`).
   - Inspect live DAG status with `agora_expert_dispatch_plan`.

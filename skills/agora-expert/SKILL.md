---
name: agora-expert
description: >-
  Run Agora Expert System corporate-scale orchestration sessions with department
  clusters, role-based permissions, work DAGs, atomic task leases, independent
  reviews, budgets, and exception-only CEO (user) escalations.
---

# Agora Expert System (`preset: "expert_system"`)

Use this skill for large multi-department projects structured like a real company: CEO (User) -> Department Clusters (`cluster_lead`) -> Teams (`team_lead`) -> Coding Specialists (`worker`/`implementer`/`specialist`) & Independent Reviewers/Verifiers. For initial setup, prefer a single `agora_session_bootstrap` call (`preset: "expert_system"`) to create all departments, teams, and agents atomically in one turn.

## Core Rules

1. **Role-Based Permissions**: Non-coding roles (`coordinator`, `cluster_lead`, `team_lead`, `reviewer`, `verifier`, `arbiter`, `researcher`, `monitor`) default to `workspace_write: false`. Set `is_player_coach: true` via `agora_expert_assign_role` only when a lead explicitly writes code.
2. **Work DAG & Atomic Leases**:
   - Create tasks with `agora_expert_work_create` (`depends_on` validated with DFS cycle rejection -> `DAG_CYCLE_DETECTED`).
   - Claim tasks via `agora_expert_work_lease` (blocks if dependencies are unfinished or another agent holds an active lease).
3. **Deliverables & Independent Reviews**:
   - Submit work outputs via `agora_expert_artifact_submit` (`status: in_review`).
   - Approve/reject via `agora_expert_review_submit`. Self-approval by the task owner or artifact author is rejected. Approved items mark `done` and auto-promote newly unblocked downstream items to `ready`.
4. **Exception-Only CEO Escalation**:
   - Do not spam the user with routine updates. Call `agora_expert_decision_escalate` only for genuine scope, budget, or policy decisions requiring the user.
   - Users resolve escalations directly from the Overview banner or via `agora_expert_decision_resolve`.
5. **On-Demand Planner & Budgets**:
   - Set scope token/concurrency limits with `agora_expert_budget_set`.
   - Call `agora_expert_dispatch_plan` to inspect ready/blocked items, active/expired leases, pending CEO decisions, and deterministic assignment recommendations.

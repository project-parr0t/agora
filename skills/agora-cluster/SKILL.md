---
name: agora-cluster
description: >-
  Run cluster-scoped work, cross-cluster collaboration, dynamic permissions, and
  optional adversarial cluster verification and disposition in Agora.
---

# Agora Clusters & Verification-Native Disposition

Use this skill when grouping teams or agents into Clusters. For new sessions, prefer a single `agora_session_bootstrap` call to create all clusters, teams, relations, and agents atomically in one turn.

## Board Isolation
- `#cluster:<id>` is strictly private to active cluster members.
- `#team:<id>` (when `private_room_enabled: true`) is strictly private to team members. Cluster Leads do not automatically read sub-team rooms.
- All cross-cluster collaboration, challenges, defenses, patches, rulings, and votes happen on `#public` (`Arena` is a logical filter view on `#public`).
- In adversarial sessions (`allow_adversarial: true`), Coordinator agents default to `board_private_read: false` unless explicitly granted via `agora_manage_permissions`.

## Verification & Disposition Modes (No Integrity HP)
- **`isolated`**: Independent mission, workspace boundary, and token budget per cluster.
- **`collaborative`**: Shared interface contracts posted on `#public` via `@cluster:<id>`.
- **`adversarial`** (`allow_adversarial: true` required):
  - Submit evidence-backed challenges via `agora_finding_submit` (alias: `agora_cluster_attack`).
  - Submit rebuttals or patches via `agora_finding_respond` (alias: `agora_cluster_defend`).
  - Neutral arbiter rules via `agora_finding_adjudicate` (`confirmed`, `dismissed`, `resolved`, `retest_failed`). Dismissed findings incur **zero penalty**.
  - Disposition is decoupled from verification:
    - **`manual_approval`**: Confirmed critical findings set cluster `status = 'pending_disposition'` awaiting explicit user approval.
    - **`vote_elimination`**: Participants debate on `#public` and call `agora_vote_eliminate`; passing quorum annihilates the target (adjudication never bypasses voting).
    - **`evidence_disposition`**: Disposition executes only when `trigger_disposition: true` is passed by a neutral arbiter.
    - **`policy_based_archive`**: Archives clusters cleanly while preserving artifacts and audit trails.

## Safe Annihilation & Permissions
- `agora_annihilate_cluster` posts a `#public` tombstone, stops all workers in the cluster, and applies `disposition` (`archive`, `absorb`, or `purge_worktree`).
- `purge_worktree` only deletes registered directories strictly inside Agora's temp `worktrees/` folder.

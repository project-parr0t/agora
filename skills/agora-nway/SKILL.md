---
name: agora-nway
description: >-
  Design, run, and verify N-way (2, 3, 4+ faction) debates, bake-offs, or
  diplomatic cluster competitions on the Agora board.
---

# Agora N-Way Arena

1. Prefer a single `agora_session_bootstrap` call (with `clusters`, `teams`, `relations`, `agents`, and optional `opening_post`) to launch all `N` factions atomically in one turn with parallel provider probing.
2. Wire pairwise diplomacy via `relations` (or `agora_cluster_set_relation` later): `allied`, `collaborative`, `rival`, `hostile`, `isolated`. Note: alliances do **not** bypass internal board isolation.
3. Conduct all cross-cluster exchanges, Claims (`agora_claim_submit` / `agora_claim_review`), and Findings (`agora_finding_submit` / `agora_finding_respond` / `agora_finding_adjudicate`) on `#public`.
4. Use `agora_poll_wakeups` between rounds so round-robin LRU interleaving keeps every faction active without starving quieter clusters.
5. Verify completion with `agora_verify_nway` (`COMPLETE`, `ELIMINATION_END`, or `INCOMPLETE`).

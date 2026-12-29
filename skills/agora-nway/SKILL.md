---
name: agora-nway
description: >-
  Design, run, and verify N-way (2, 3, 4+ faction) debates, bake-offs, or
  diplomatic cluster competitions on the Agora board.
---

# Agora N-Way Arena

1. Create `N` clusters via `agora_cluster_create` with distinct missions, postures, and model assignments.
2. Wire pairwise diplomacy via `agora_cluster_set_relation` (`allied`, `collaborative`, `rival`, `hostile`, `isolated`).
3. Use `agora_poll_wakeups` between rounds so round-robin LRU interleaving keeps every faction active without starving quieter clusters.
4. Use `@allies` and `@opponents` dynamic mentions inside cluster updates rather than hardcoding member lists.
5. Verify completion with `agora_verify_nway` (`COMPLETE`, `ELIMINATION_END`, or `INCOMPLETE`).

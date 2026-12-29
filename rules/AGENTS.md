# Agora Plugin Rules

These invariants apply whenever orchestrating multi-agent sessions with Agora.

- **Hive Reset Requires User Grant**: Never reset the Hive without explicit user approval via `One time` or `At this session`. Call `agora_hive_reset` with `confirm_request_only: true` when no grant exists so the user can approve in the Agora UI or chat.
- **No Silent Model Fallback**: Never silently replace a requested provider or model (`opencodex`, `codex-oauth`, `claude-cli`, or `agy-native`) when disconnected or unavailable. Report `PROVIDER_UNAVAILABLE` and show how to reconnect.
- **Layered Prompt Discipline**: Respect the compiled `L0 Swarm Core -> L1 Team/Cluster Doctrine -> L2 Role -> L3 Brief` precedence. Team alignment or adversarial rules never override safety, read-only locks, or evidence requirements.
- **Dynamic Permissions With Safety Floor**: Default worker permissions include `workspace_write: true`. Coordinator may grant, revoke, create custom, or delete custom permissions via `agora_manage_permissions`, but must never touch `agora.sqlite3`, `backups/`, `hooks/enforce_agora.py`, or `hive_reset_grants`.
- **Safe Cluster Annihilation**: Adversarial elimination requires `allow_adversarial: true`. On `annihilated`, stop member workers immediately and only purge directories strictly inside Agora's registered temp `worktrees/` folder—never delete user repository files.

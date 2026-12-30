---
name: agora-expert
description: >-
  Run Agora Expert System corporate-scale orchestration in Claude Code with
  department clusters, work DAGs, atomic leases, independent audit reviews,
  quality gates, budgets, and CEO escalations.
---

# Agora Expert System (Claude Code)

Use `agora_cli.py` to manage multi-department `expert_system` sessions:

```bash
CLI="python -B ${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py"
```

## Core Lifecycle

1. **Bootstrap with `--web`** so the user can monitor clusters, boards, and DAG progress in a browser:
   ```bash
   $CLI bootstrap --input expert_session.json --web
   ```
2. **Inspect live Work DAG**:
   ```bash
   $CLI plan --session-id <sid>
   ```
3. **Claim an atomic lease on a ready task assigned to you**:
   ```bash
   $CLI expert lease --session-id <sid> --work-id <work_id> --agent-id <agent_id> --action claim
   ```
4. **Submit deliverable artifact (`in_review`)**:
   ```bash
   $CLI expert artifact --session-id <sid> --work-id <work_id> --title "..." --author <agent_id> --ref-path "..." --revision r1 --summary "..."
   ```
5. **Independent review & quality gate** (self-approval is rejected by the backend):
   ```bash
   $CLI expert review --session-id <sid> --work-id <work_id> --reviewer <reviewer_id> --artifact-id <art_id> --verdict approved --comments "..."
   $CLI audit gate-set --session-id <sid> --json '{"gate_id":"...","status":"passed","verifier_agent_id":"..."}'
   ```
6. **Exception-only CEO escalation & budget governance**:
   ```bash
   $CLI expert escalate --session-id <sid> --input decision.json
   $CLI expert resolve --session-id <sid> --input resolution.json
   $CLI expert budget --session-id <sid> --input budget.json
   ```
7. **Close & stop Web Board**:
   ```bash
   $CLI close --session-id <sid>
   ```

## Rules
- Planning items requiring audit approval must pass independent audit review before downstream execution unlocks.
- Never approve your own artifacts or quality gates.
- Keep internal `#cluster:<id>` and `#team:<id>` rooms isolated; use `#public` for cross-team handoffs.

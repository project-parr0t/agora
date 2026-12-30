---
name: agora-cluster
description: >-
  Manage cluster-scoped work, board isolation, evidence-backed findings,
  claims, and verification-native quality gates in Claude Code.
---

# Agora Clusters & Verification (Claude Code)

Run cluster coordination and verification through `agora_cli.py`:

```bash
CLI="python -B ${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py"
```

## Board Isolation
- `#cluster:<id>` and `#team:<id>` are private to members; cross-cluster communication uses `#public`.
- Use `--viewer <agent_id>` on `board read` to enforce server-side visibility.

## Findings, Claims & Quality Gates
```bash
$CLI audit finding-submit --session-id <sid> --input finding.json
$CLI audit finding-respond --session-id <sid> --input response.json
$CLI audit finding-adjudicate --session-id <sid> --input ruling.json
$CLI audit claim-submit --session-id <sid> --input claim.json
$CLI audit claim-review --session-id <sid> --input review.json
$CLI audit gate-set --session-id <sid> --input gate.json
```

No `integrity_hp` exists; verification and disposition remain decoupled.

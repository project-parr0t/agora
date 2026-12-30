---
name: agora-dogfight
description: >-
  Run an unmediated, until-conclusion multi-faction Dogfight brawl in Claude
  Code with structured combat posts, voluntary surrender, or unanimous proposal
  convergence.
---

# Agora Dogfight (Claude Code)

No neutral referee mid-fight, no rounds, no unrequested turn caps, and no `integrity_hp`.

```bash
CLI="python -B ${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py"
```

## Key Commands
```bash
# Bootstrap dogfight with live loopback Web Board
$CLI bootstrap --input dogfight.json --web

# Post structured combat message on #public
$CLI board post --session-id <sid> --author <agent_id> --channel "#public" \
  --body "..." --combat-json '{"action":"attack","target_cluster_id":"...","target_agent_id":"..."}'

# Inspect brawl state
$CLI status --session-id <sid> --include-dogfight --include-board --include-web

# Voluntary surrender or unanimous proposal agreement
$CLI call agora_dogfight_concede --json '{"session_id":"<sid>","agent_id":"<id>","caller_agent_id":"<id>","reason":"..."}'
$CLI call agora_dogfight_agree --json '{"session_id":"<sid>","agent_id":"<id>","caller_agent_id":"<id>","proposal_seq":1}'
```

Adjudication tools and `role: "arbiter"` are rejected server-side in dogfight sessions.

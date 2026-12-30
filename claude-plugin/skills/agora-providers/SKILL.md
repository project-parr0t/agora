---
name: agora-providers
description: >-
  Diagnose connected Agora model providers and discover live selectable models
  in Claude Code without silent fallback.
---

# Agora Provider Diagnostics (Claude Code)

```bash
CLI="python -B ${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py"
$CLI providers probe
$CLI providers models --refresh
```

Supported providers: `agy-native`, `opencodex`, `codex-oauth`, `claude-cli`.
Never silently substitute another model or provider when the requested one is unavailable.

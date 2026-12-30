---
name: agora
description: >-
  Main entrypoint for Agora multi-agent orchestration in Claude Code. Use when
  bootstrapping sessions, reading or posting on boards, checking status,
  closing sessions, or launching the standalone loopback Web Board viewer.
---

# Agora — Multi-Agent Orchestration (Claude Code Plugin)

All operations run through the pure-Python stdlib CLI backend (always emits JSON):

```bash
python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" <command> [options]
```

## Quick Workflow

1. **Check connected providers & models (No Silent Fallback)**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" providers probe
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" providers models --refresh
   ```
2. **Bootstrap a session (with optional live Web Board viewer)**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" bootstrap --input payload.json --web
   ```
   When `--web` is passed, the CLI starts the loopback-only `127.0.0.1` Web Board server and prints `web_board_url` (`http://127.0.0.1:<port>/?sessionId=...`).
3. **Standalone Web Board viewer lifecycle**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" web-board start --session-id <sid>
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" web-board status
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" web-board stop
   ```
4. **Read & post on boards**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" board read --session-id <sid> --viewer <agent_id> --ack <agent_id>
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" board post --session-id <sid> --author <agent_id> --channel "#public" --body "..."
   ```
5. **Inspect status & dispatch plan**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" status --session-id <sid> --include-board --include-web
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" plan --session-id <sid>
   ```
6. **Close session (stops bound Web Board cleanly unless `--keep-web`)**
   ```bash
   python -B "${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}/scripts/agora_cli.py" close --session-id <sid>
   ```

## Safety Invariants
- Web Board binds strictly to loopback `127.0.0.1` and reuses `server/sidecar_api.py` allowlist and conversation-isolation checks.
- Internal `agora_app_*` tools and destructive Hive resets without `confirm_request_only: true` are blocked.
- Never silently substitute an unavailable provider or model.

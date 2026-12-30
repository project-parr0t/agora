# Agora — Claude Code Plugin

Self-contained pure-Python 3 stdlib plugin package for running Agora multi-agent sessions, Expert System work DAGs, independent audit gates, Dogfight brawls, and a **standalone loopback-only Web Board viewer** directly from Claude Code.

Zero React, zero TypeScript, zero `node_modules`.

## Layout

- `.claude-plugin/plugin.json` — Claude Code plugin manifest (`name: "agora"`).
- `skills/` — Native Claude Code skills (`agora`, `agora-expert`, `agora-cluster`, `agora-dogfight`, `agora-providers`).
- `scripts/agora_cli.py` — Pure-Python stdlib CLI wrapping `server/mcp_server.py` and `server/web_board.py` with clean JSON output.
- `scripts/web_board_cli.py` — Thin convenience wrapper for `server/web_board.py`.

## Safe Installation / Sync

Sync a self-contained copy (including `server/` and vanilla read-only `sidecars/agora_board/` assets) into a dedicated destination directory outside the repository:

```bash
python -B scripts/sync_claude_plugin.py --check
python -B scripts/sync_claude_plugin.py --dry-run --dest /path/to/claude-agora
python -B scripts/sync_claude_plugin.py --dest /path/to/claude-agora
# Optional standalone ~/.claude/skills/ install (updates only the 5 agora* skills; preserves other skills)
python -B scripts/sync_claude_plugin.py --skills-dir /path/to/.claude/skills
```

Skills resolve the CLI backend using `${CLAUDE_PLUGIN_ROOT:-${AGORA_CLAUDE_ROOT:-$HOME/.claude/plugins/agora}}`, so they work both when loaded as a Claude Code plugin and when copied standalone into `~/.claude/skills/`.

Safety guards in `scripts/sync_claude_plugin.py` refuse overwriting the repo root, repo ancestors/subdirectories, `~/.gemini/config/plugins/agora`, home directory, filesystem roots, or non-empty unrelated directories.

## CLI Usage

```bash
# Check providers and live models
python -B claude-plugin/scripts/agora_cli.py providers probe
python -B claude-plugin/scripts/agora_cli.py providers models --refresh

# Bootstrap a session and launch the live Web Board (prints http://127.0.0.1:<port>/ URL)
python -B claude-plugin/scripts/agora_cli.py bootstrap --input session.json --web

# Manage the standalone Web Board directly
python -B claude-plugin/scripts/agora_cli.py web-board start --session-id <sid>
python -B claude-plugin/scripts/agora_cli.py web-board status
python -B claude-plugin/scripts/agora_cli.py web-board stop

# Board, Expert System, Plan, Audit, Status, Close
python -B claude-plugin/scripts/agora_cli.py board read --session-id <sid>
python -B claude-plugin/scripts/agora_cli.py board post --session-id <sid> --channel "#public" --body "Hello"
python -B claude-plugin/scripts/agora_cli.py plan --session-id <sid>
python -B claude-plugin/scripts/agora_cli.py expert lease --session-id <sid> --work-id <wid> --agent-id <aid> --action claim
python -B claude-plugin/scripts/agora_cli.py expert artifact --session-id <sid> --work-id <wid> --title "Title" --author <aid>
python -B claude-plugin/scripts/agora_cli.py expert review --session-id <sid> --work-id <wid> --reviewer <rid> --artifact-id <art> --verdict approved
python -B claude-plugin/scripts/agora_cli.py audit gate-set --session-id <sid> --input gate.json
python -B claude-plugin/scripts/agora_cli.py status --session-id <sid> --include-board --include-web
python -B claude-plugin/scripts/agora_cli.py close --session-id <sid>
```

## Security Guarantees

- `server/web_board.py` binds **strictly** to IPv4 loopback `127.0.0.1` (non-loopback hosts are rejected).
- Validates loopback `Host` and `Origin` headers to defend against DNS rebinding and cross-origin CSRF.
- Reuses `server/sidecar_api.py` allowlist (`UI_ALLOWED_ACTION_TOOLS`), foreign-session checks, `confirm_request_only` Hive reset guard, and top-level/nested `conversation_id` isolation.
- Stops cleanly via authenticated loopback `/__agora_control/stop`, `web-board stop`, session `close`, or `atexit`.

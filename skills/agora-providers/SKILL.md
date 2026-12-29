---
name: agora-providers
description: >-
  Diagnose and configure Agora model providers: AGY Native, OpenCodex HTTP proxy,
  Codex OAuth CLI, and Claude Code CLI.
---

# Agora Provider Setup & Diagnostics

Call `agora_probe_providers` to inspect real-time connection status.

- **`agy-native`**: Always available inside Antigravity. Supports Neon, Helium, Carbon, Hydrogen, Pro, Flash, and Flash Lite tiers.
- **`opencodex`**: Queries `GET <url>/v1/models` (default `http://127.0.0.1:10100`; non-local URLs require HTTPS). Only models actually returned by `/v1/models` become selectable. Configure URL/concurrency/token caps via `agora_configure_provider`.
- **`codex-oauth`**: Uses official `codex login status` and `codex exec --json` / `resume` under a single-flight lock to prevent OAuth refresh races. Run `codex login` in your terminal if disconnected.
- **`claude-cli`**: Uses `claude auth status` JSON and `claude -p --output-format json` / `--resume`. Run `claude auth login` in your terminal if disconnected.

Never silently fall back to another model when a selected provider is disconnected.

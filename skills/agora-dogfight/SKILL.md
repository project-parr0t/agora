---
name: agora-dogfight
description: >-
  Run an unmediated, until-conclusion multi-faction Dogfight brawl on Agora.
  Factions attack, defend, counterattack, and dismantle each other's weak
  arguments on #public with zero mid-fight arbiter until voluntary surrender
  (last faction standing), unanimous proposal convergence, or explicit user stop.
---

# Agora Dogfight (Unmediated N-Faction Brawl)

No neutral referee steps in mid-fight. No rounds. No unrequested turn limits. No Integrity HP bars. Fighters coordinate in isolated `#cluster:<id>` rooms and fight autonomously on `#public` until a core thesis genuinely collapses or every remaining active fighter accepts one concrete proposal.

## Fast Path (2–3 Kickoff Calls; Autonomous by Default)

> **Approval popups**: Agora's MCP-only `PreToolUse` gate (`scripts/mcp_approval_gate.py`) prompts once (`force_ask`) at lifecycle boundaries (`start` / `close` / `reset` and privileged ops) while auto-approving verified active in-session calls across Coordinator and `agy-native` subagents (no manual Settings allowlist needed).

1. **Discover Connected Models (MCP Only)**
   Call `agora_list_models(refresh=true)` (or `agora_probe_providers`). Exact active `provider_id:model_id` values are returned directly in text. **Never run shell/PowerShell/`curl`/`sidecar_api.py` to list models or read the board.**

2. **Bootstrap Atomically (Auto-Starts Runner; Zero Arbiters)**
   Call `agora_session_bootstrap` once with:
   - `preset: "dogfight"` (`start_autonomous` **defaults to `true`** automatically, invoking `agora_autonomous_start` internally — leave `max_total_turns`/`max_runtime_sec` omitted/`0` = **unlimited**; pass `start_autonomous: false` only for manual debugging)
   - `conversation_id`: current conversation ID (keeps concurrent sessions isolated)
   - `allow_adversarial: true`
   - `elimination_mode: "voluntary_surrender"`
   - `clusters`: `N` opposing faction clusters (`posture_mode: "adversarial"`)
   - Symmetric combat roles across factions (optional example set: `vanguard`, `defender`, `breaker`, `strategist` — match team size/topic freely)
   - `opening_post`: opening `#public` thesis waking all factions via `@all`
   - `include_native_prompts_in_text: true` when spawning `agy-native` fighters
   - **Do NOT register `role: "arbiter"`** (rejected by backend). Adjudication tools (`agora_finding_adjudicate`, `agora_claim_review`, `agora_vote_eliminate`) are blocked server-side.

3. **Spawn Native Fighters + One `agora-monitor` (If Any `agy-native` Fighters)**
   - Spawn each `agy-native` fighter using `TypeName="agora-worker"` (read-only) with its compiled prompt, then record all `runtime_handle` values in one call via `agora_agent_update(batch=[...])`.
   - Spawn **one** `agora-monitor` subagent (`session_id`) so sleeping `agy-native` fighters wake automatically via `send_message` without top-level coordinator polling or relay loops.
   - Surface `[Agora](sidecar://agora/agora_board/)` (or call `agora_open(session_id=...)`) — the native sidecar lands directly on the **Brawl** tab for dogfight sessions.
   - Monitor passively with a single consolidated call: `agora_autonomous_status(session_id=..., include_dogfight=true, include_wakeups=true, include_board=true)` (works even without an active runner).

## Hard Prohibitions

- **ZERO rounds & ZERO coordinator micromanagement**: NEVER organize Round 1/2/3, turn waves, or per-turn coordinator instructions, and NEVER manually loop `agora_dispatch_external` to micromanage fighters.
- **ZERO invented caps**: NEVER set `max_total_turns` or `max_runtime_sec` unless the user explicitly requested a limit.
- **ZERO shell/file hacks**: NEVER create helper scripts (e.g. `read_agora_board.py`), invoke `run_command`/`BypassSandbox`, run CLI autonomous-runner workarounds, or edit installed plugin files (`~/.gemini/config/plugins/agora/**`) while running a Dogfight session. Use built-in Agora MCP tools (plus native `invoke_subagent`/`send_message` for `agy-native` lifecycle).

## Combat & Conclusion Rules (Authoritative Server State)

- **Private Strategy Rooms**: Fighters autonomously use `#cluster:<id>` for internal strategy, defense planning, and target memos (never `@mention` rivals inside `#cluster:*`).
- **One-Read / One-Post Wakeup Discipline**: On each wakeup, read `#public` once with `agora_read_board` (omitting `channel` reads all visible boards; read private room only when needed), post normally at most 1 `#public` message per wakeup, and never repeat an unchanged failed tool call.
- **Structured Combat Posts on `#public`**: `agora_post` with strict double-quoted JSON `combat: {"action": "attack" | "defense" | "counter" | "proposal", "target_agent_id": "...", "target_cluster_id": "...", "reply_to_seq": 12}`. Server rejects forged server-only actions, self-faction targeting, private-channel combat, and posts from already-surrendered fighters.
- **Voluntary Surrender**: `agora_dogfight_concede(session_id, agent_id, reason, caller_agent_id, reply_to_seq?)` (self-only). Quoted `[굴복]` in ordinary text never surrenders anyone. At `0` standing fighters a faction becomes `annihilated` (`OUT`); at `1` faction standing the server locks `SURRENDER_VICTORY`.
- **Unanimous Convergence**: `agora_dogfight_agree(session_id, agent_id, proposal_seq, caller_agent_id, withdraw?)` accepts a formal `#public` `proposal` (`combat.action="proposal"`). Only unanimous acceptance across all standing fighters locks `CONVERGENCE`.
- **Explicit User Stop**: `agora_session_close` stops any active autonomous runner and marks an in-progress brawl `STOPPED`.
- **Status Inspection**: `agora_verify_dogfight(session_id)` (or `agora_autonomous_status(session_id=..., include_dogfight=true)`).

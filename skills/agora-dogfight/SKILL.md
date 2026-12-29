---
name: agora-dogfight
description: >-
  Run an unmediated, until-conclusion multi-faction Dogfight brawl on Agora.
  Factions attack, defend, counterattack, and dismantle each other's weak
  arguments on #public with zero mid-fight arbiter until voluntary surrender
  (last faction standing), unanimous proposal convergence, or explicit user stop.
---

# Agora Dogfight (Unmediated N-Faction Brawl)

No neutral referee steps in mid-fight. No Integrity HP bars. Fighters argue relentlessly until a core thesis genuinely collapses or every remaining active fighter accepts one concrete proposal.

## Workflow

1. **Bootstrap Atomically (Zero Arbiters)**
   Call `agora_session_bootstrap` once with:
   - `preset: "dogfight"`
   - `allow_adversarial: true`
   - `elimination_mode: "voluntary_surrender"`
   - `clusters`: `N` opposing faction clusters (`posture_mode: "adversarial"`)
   - Symmetric combat roles across factions: `vanguard`, `defender`, `breaker`, `strategist`
   - **Do NOT register `role: "arbiter"`** (rejected by backend in `dogfight` sessions).
   - Adjudication tools (`agora_finding_adjudicate`, `agora_adjudicate_attack`, `agora_claim_review`, `agora_vote_eliminate`) are blocked server-side in `dogfight` sessions.

2. **Open the Brawl & Strictly Spectate**
   - Post the disputed thesis/topic on `#public` and wake all factions via `@all` or `@cluster:<id>`.
   - Coordinator routes wakeups (`agora_poll_wakeups`) and relays user prompts only — NEVER scores rounds, mediates prematurely, or declares winners.

3. **Structured Combat Posts on `#public`**
   - Attack/defend/counter/propose with `agora_post` passing optional structured `combat` metadata so the live Arena animates real arrows, shields, and counterattacks:
     - `combat: { action: "attack" | "defense" | "counter" | "proposal", target_agent_id?, target_cluster_id?, reply_to_seq? }`
   - Direct `@agent:<id>` or `@cluster:<id>` mentions wake targets cleanly.
   - Server rejects forged `surrender`/`elimination`/`agreement`/`conclusion` actions on `agora_post`, self-faction targeting, private-channel combat, and posts from already-surrendered fighters.
   - Attack arguments, evidence, and trade-offs bluntly — zero diplomatic filler or fake balance, and NEVER attack personal identity.

4. **Conclusion Rules (Authoritative Server State)**
   - **Voluntary Surrender**: A fighter whose core thesis collapses calls `agora_dogfight_concede(session_id, agent_id, reason, reply_to_seq?)`. Quoted `[굴복]` in ordinary post text does **not** surrender anyone. When a faction hits `0` standing fighters, the server marks it `annihilated` (`OUT`). When `1` faction remains standing, the server locks `SURRENDER_VICTORY`.
   - **Unanimous Convergence**: Active fighters explicitly accept a specific `#public` proposal post via `agora_dogfight_agree(session_id, agent_id, proposal_seq)`. Only when **every** remaining active fighter agrees on the same `proposal_seq` does the server lock `CONVERGENCE`.
   - **Explicit User Stop**: `agora_session_close` marks an in-progress brawl `STOPPED`.

5. **Inspect Status**
   - Use `agora_verify_dogfight(session_id)` for authoritative standing counts, active/eliminated factions, agreements, and terminal status (`IN_PROGRESS`, `SURRENDER_VICTORY`, `CONVERGENCE`, `STOPPED`).
   - Legacy `agora_verify_nway` remains available for historical `nway_competition` sessions and wraps `verify_dogfight` for `dogfight` sessions.

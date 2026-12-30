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

## Pre-Bootstrap Intake (규모 자동 추산 & 모델 질의)

- 규모(인원/부서/진영 수)와 모델이 모두 지정되면 재질의 없이 바로 부트스트랩한다. 미지정 항목만 묻고, 둘 다 미지정이면 `ask_question` 1회로 묶는다.
- 질의 전 반드시 `agora_list_models(refresh=true)`를 호출해 현재 연결된 `provider_id:model_id`만 제시한다. 임의 대체 금지(No Silent Fallback).
- 규모 미지정 시 주제 난이도·범위를 분석해 아래 5개와 각각의 예상 진영 수·진영당 인원·역할 구성을 제시하고 최적안에 `(Recommended)`를 붙인다. 도그파이트에는 진영당 기준을 적용한다.
  1. **적응형 (주제에 맞춤)** — 주제·요구사항에 따라 클러스터·역할·인원 자동 산정
  2. **프리랜서 팀** — 초경량 1–2 클러스터 / 2–4명 (도그파이트: 진영당 1명)
  3. **스타트업** — 민첩형 2–3 클러스터 / 4–6명 (도그파이트: 진영당 2명)
  4. **중소** — 기능 분업형 3–4 클러스터 / 6–10명 (도그파이트: 진영당 3명)
  5. **대기업** — 다부서 체계형 4–6+ 클러스터 / 10–18+명 (도그파이트: 진영당 4+명)
- 모델 미지정 시 사용할 활성 모델을 묻고, 여러 프로바이더·모델(`agy-native`, `opencodex`, `codex-oauth`, `claude-cli`)을 역할·부서·진영별로 자유롭게 섞어 쓸 수 있음을 반드시 알린다.

## MCP Approval Gate (`scripts/mcp_approval_gate.py`)

- `agora_session_bootstrap` / `agora_session_create`: 사용자 스킬 호출(`/agora`, `/agora-dogfight`, `/agora-expert`, `/agora-cluster`, `/agora-providers`) 시 `auto_approve`. 호출이 없거나 `shell_exec`/`board_private_read`가 활성화되면 `force_ask`. 누락된 `conversation_id`는 현재 루트 ID로 자동 주입한다.
- `agora_session_close`, `agora_session_clear`, `agora_hive_reset`, `agora_session_control(close/archive/clear)` → `ask` (이 세션에서 계속 허용 / Allow for this session). Hive Reset은 서버 `auth_gate.py`에서 별도 승인도 검증한다.
- `agora_annihilate_cluster`, `agora_vote_eliminate`, `agora_session_control(update)`, `PRIVILEGED_FORCE_ASK_TOOLS`, 예산 증액·무제한 전환, 정책 외 runner 옵션 → `force_ask`. 검증된 활성 세션의 허용 작업은 자동 승인한다.

## Fast Path (Autonomous by Default)

1. **Confirm Scale & Models (MCP Only)**
   Follow the intake above; reuse the live model results. **Never run shell/PowerShell/`curl`/`sidecar_api.py` to list models or read the board.**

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

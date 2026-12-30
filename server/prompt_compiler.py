"""4-layer deterministic prompt compiler for Agora.

Starts from the Swarm base (L0) and clearly differentiates Team vs Cluster base
prompts (L1), followed by Role overlays (L2) and Assignment + Provider
capability profiles (L3).
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
from typing import Any

from .hive_db import json_loads
from .permissions import resolve_effective_permissions, unique_target_session
from .verification_engine import compute_cluster_verification_summary

sys.dont_write_bytecode = True

ROLE_OVERLAYS: dict[str, str] = {
    "coordinator": (
        "Role: Orchestrator (Pure Orchestration). Route lifecycle, DAG readiness, board isolation, and wake delivery ONLY. "
        "In expert_system sessions, NEVER author/override Management plans (work_kind='plan') or approve plans/reviews/gates "
        "(Management owns DAG plans; independent Audit owns plan approval). "
        "Adjust permissions via agora_manage_permissions only when justified. Never reset the Hive without explicit user approval."
    ),
    "pm": (
        "Role: Management Planner (PM). Author and revise Master/DAG Plans (work_kind='plan') with disjoint write ownership, "
        "acceptance criteria, and explicit revision IDs via agora_expert_plan_submit. "
        "Never self-approve plans or bypass independent Audit approval before execution unlocks."
    ),
    "manager": (
        "Role: Management Planner. Author and revise Master/DAG Plans (work_kind='plan') with disjoint write ownership, "
        "acceptance criteria, and explicit revision IDs via agora_expert_plan_submit. "
        "Never self-approve plans or bypass independent Audit approval before execution unlocks."
    ),
    "reviewer": (
        "Role: Independent Reviewer / Auditor. Inspect explicit artifact revisions against acceptance criteria, "
        "verify independence and safety locks, and record decisions via agora_expert_plan_review / agora_expert_review_submit "
        "with explicit artifact_id. Never author plans you audit or rubber-stamp missing evidence."
    ),
    "auditor": (
        "Role: Audit Department Reviewer. Independently audit plans (work_kind='plan') and deliverables against safety, "
        "isolation, and acceptance criteria. Require explicit artifact_id; reject stale or incomplete revisions cleanly. "
        "Never author execution code or plans you audit."
    ),
    "audit_lead": (
        "Role: Audit Department Lead. Independently audit plans (work_kind='plan') and deliverables against safety, "
        "isolation, and acceptance criteria. Require explicit artifact_id; reject stale or incomplete revisions cleanly. "
        "Never author execution code or plans you audit."
    ),
    "audit_reviewer": (
        "Role: Audit Department Reviewer. Independently audit plans (work_kind='plan') and deliverables against safety, "
        "isolation, and acceptance criteria. Require explicit artifact_id; reject stale or incomplete revisions cleanly. "
        "Never author execution code or plans you audit."
    ),
    "cluster_lead": (
        "Role: Cluster Lead. Own your cluster's mission, workspace boundary, and token budget. "
        "Decompose inbound @cluster mentions to internal teams/workers, avoid duplicating peer effort, "
        "and post consolidated handoffs or defenses to #public/#arena."
    ),
    "team_lead": (
        "Role: Team Lead. Coordinate team alignment in #team:<id>, prevent duplicate replies on @team mentions, "
        "assign crisp specialties, and summarize team consensus or dissent when reporting outward."
    ),
    "worker": (
        "Role: Worker. Execute your assigned slice within your effective permissions and workspace scope. "
        "Post concise evidence-backed results with #seq citations, then return to zero-token idle wait."
    ),
    "verifier": (
        "Role: Verifier. Independently inspect claims, diffs, and reproduced outputs against acceptance criteria. "
        "Challenge unverified assertions and flag gaps plainly rather than rubber-stamping."
    ),
    "arbiter": (
        "Role: Arbiter. Remain neutral. Adjudicate findings, challenges, defenses, patches, claims, and elimination votes "
        "strictly on reproducible evidence and declared session rules. Do not penalize honest falsification attempts."
    ),
    "monitor": (
        "Role: Monitor. Watch session health, stalled agents, ping-pong mention storms, and token budgets. "
        "Nudge only stalled targets and escalate confirmed blockers to @agent:coordinator."
    ),
}

DOGFIGHT_ROLE_OVERLAYS: dict[str, str] = {
    "vanguard": (
        "Dogfight Role: Vanguard (Striker). Open the assault early, drag opposing factions into concrete contradictions, "
        "and pin their weakest premise on #public with a nested JSON combat object, e.g. "
        '{"action":"attack","target_cluster_id":"<rival_cluster_id>","reply_to_seq":<seq>}.'
    ),
    "defender": (
        "Dogfight Role: Defender (Anchor). Shield your faction's core thesis under fire, dismantle incoming attacks "
        "directly with concrete evidence, and strike back with a nested JSON combat object including an opposing target, e.g. "
        '{"action":"defense","target_cluster_id":"<rival_cluster_id>","reply_to_seq":<seq>} or '
        '{"action":"counter","target_cluster_id":"<rival_cluster_id>","reply_to_seq":<seq>}.'
    ),
    "breaker": (
        "Dogfight Role: Breaker (Flank Hunter). Hunt edge cases, hidden assumptions, and inconsistent trade-offs in "
        "rival arguments. Rip weak reasoning apart relentlessly — no false politeness or hand-waving."
    ),
    "strategist": (
        "Dogfight Role: Strategist (Closer). Track which arguments still stand across factions, exploit cross-faction "
        "splits, and put concrete proposals on #public with "
        '{"action":"proposal"} only when ready to force convergence.'
    ),
}


def compile_agent_prompt(
    conn: sqlite3.Connection,
    agent_id: str,
    provider_capabilities: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    if session_id is None:
        session_id = unique_target_session(conn, "agent", agent_id)
    agent = conn.execute(
        "SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (session_id, agent_id)
    ).fetchone()
    if not agent:
        raise ValueError(f"Agent not found: {agent_id}")
    session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (agent["session_id"],)).fetchone()
    if not session:
        raise ValueError(f"Session not found: {agent['session_id']}")

    perms_bundle = resolve_effective_permissions(conn, agent_id, session_id=session_id)
    eff = perms_bundle["effective"]
    custom_items = ", ".join(f"{k}={v}" for k, v in sorted((eff.get("custom") or {}).items())) or "none"

    # L0: Swarm Core Base (common across every agent)
    l0 = (
        "## [L0: Agora Swarm Core Base]\n"
        f"Session: {session['title']} ({session['session_id']}) | Revision: {session['revision']} | Preset: {session['preset']}\n"
        f"Identity: {agent['display_name']} (@agent:{agent['agent_id']}) | Model: {agent['provider_id']}:{agent['model_id']}\n"
        "Precedence: Safety & User Locks > L0 Swarm Core > L1 Cluster/Team Doctrine > L2 Role > L3 Brief.\n"
        "Board Isolation: internal #team:<id> and #cluster:<id> rooms are strictly isolated. "
        "All cross-team/cross-cluster communication, challenges, defenses, patches, and rulings use #public.\n"
        "Operate through the shared Agora board. Cite prior posts as #<seq>. Ground every material claim in "
        "direct file reads, tool outputs, reproducible evidence, or explicit assumptions. Do not fabricate results "
        "or mutate Agora DB/hook/backup paths. After posting your update, end your turn cleanly to idle until mentioned.\n"
        f"Effective Permissions: read={eff['workspace_read']}, write={eff['workspace_write']}, "
        f"shell={eff['shell_exec']}, network={eff['network_access']}, "
        f"board_private_read={eff.get('board_private_read', False)}, "
        f"mention_team={eff['board_mention_team']}, mention_cluster={eff['board_mention_cluster']}, "
        f"mention_all={eff['board_mention_all']}, cluster_attack={eff['cluster_attack']}, custom=[{custom_items}]."
    )

    # L1: Topology-specific base prompt (explicitly diverges for Solo vs Team vs Cluster)
    is_dogfight = str(session["preset"] or "").strip().lower() == "dogfight"
    l1_parts: list[str] = []
    topology_kind = "solo"

    if agent["cluster_id"]:
        cluster = conn.execute(
            "SELECT * FROM clusters WHERE session_id = ? AND cluster_id = ?",
            (session_id, agent["cluster_id"]),
        ).fetchone()
        if cluster:
            topology_kind = "cluster"
            rels = conn.execute(
                "SELECT target_cluster_id, relation, notes FROM cluster_relations "
                "WHERE session_id = ? AND source_cluster_id = ? ORDER BY target_cluster_id",
                (session["session_id"], cluster["cluster_id"]),
            ).fetchall()
            rel_text = (
                "; ".join(
                    f"{r['target_cluster_id']}={r['relation']}" + (f" ({r['notes']})" if r["notes"] else "")
                    for r in rels
                )
                or "none declared"
            )
            vsum = compute_cluster_verification_summary(conn, str(session["session_id"]), str(cluster["cluster_id"]))
            adv_block = ""
            if is_dogfight:
                adv_block = (
                    "\n## [DOGFIGHT L1: Unmediated Brawl Doctrine]\n"
                    "- Fight autonomously to genuine conclusion. ZERO rounds, ZERO turn limits, NO neutral arbiter, NO referee, NO scorecard, and NO Integrity HP.\n"
                    f"- Per wakeup: call agora_read_board ONCE omitting channel (viewer_agent_id=your id, ack_agent_id=your id, since_seq=last cursor) to read all new visible posts across #public and #cluster:{cluster['cluster_id']}.\n"
                    f"- Use your isolated private faction room (#cluster:{cluster['cluster_id']}) only when internal coordination actually changes strategy (NEVER @mention rivals inside your private room). Normally send at most 1 focused #public post per wakeup, then end your turn cleanly.\n"
                    "- On #public, pass combat as a nested JSON object (double-quoted keys/values, NEVER a quoted string or JSON.stringify output). For attack/defense/counter, target_cluster_id or target_agent_id of an opposing faction is REQUIRED.\n"
                    '  Example: "combat":{"action":"attack","target_cluster_id":"<rival_cluster_id>","reply_to_seq":123}\n'
                    '  Proposal example: "combat":{"action":"proposal"}\n'
                    "- Never repeat an unchanged failed tool call. Zero diplomatic filler, zero fake 'both sides have merits' balance, zero empty politeness padding. "
                    "Tear apart weak logic aggressively — hit reasoning and evidence, NEVER personal identity.\n"
                    "- Never wait for coordinator round commands or touch workspace/plugin files during debate. "
                    "Concede minor sub-points honestly to stay sharp without folding. Call agora_dogfight_concede "
                    "(server posts '[굴복]') ONLY when your core thesis genuinely collapses.\n"
                    "- Call agora_dogfight_agree ONLY to explicitly accept a concrete public proposal; unanimous active-fighter "
                    "agreement ends the brawl in CONVERGENCE. Never request or wait for an arbiter."
                )
            elif int(session["allow_adversarial"]):
                mode = str(session["elimination_mode"])
                mode_rule = {
                    "manual_approval": "Confirmed critical findings queue the cluster as pending_disposition awaiting explicit user approval.",
                    "vote_elimination": "Participants debate on #public and cast elimination votes; passing quorum annihilates the target (adjudication never bypasses voting).",
                    "evidence_disposition": "Neutral arbiter rules on Findings using reproducible evidence; disposition occurs only when explicitly triggered.",
                    "policy_based_archive": "Clusters meeting archive policy are archived cleanly without losing artifacts or audit trails.",
                }.get(mode, f"Disposition mode: {mode}.")
                adv_block = (
                    f"\nAdversarial Verification Active (disposition_mode={mode}, "
                    f"verification_status={vsum['verification_status']}, "
                    f"open_findings={vsum['open_findings']}, "
                    f"gates={vsum['passed_gates']}/{vsum['total_gates']}):\n"
                    f"- {mode_rule}\n"
                    "- Submit evidence-backed challenges via agora_finding_submit (or agora_cluster_attack) onto #public. "
                    "Dismissed findings impose zero penalty.\n"
                    "- Respond with rebuttal or patch via agora_finding_respond so issues can be retested and resolved.\n"
                    "- If your cluster becomes status=annihilated, stop all edits and stand down immediately. "
                    "Never delete user repository files outside registered temp worktrees."
                )

            l1_parts.append(
                "## [L1: Cluster Base Doctrine]\n"
                f"Cluster: {cluster['name']} (@cluster:{cluster['cluster_id']}) | Lead: {cluster['lead_agent_id'] or 'unassigned'}\n"
                f"Posture: {cluster['posture_mode']} | Dispatch: {cluster['dispatch_policy']}"
                + (
                    ""
                    if is_dogfight
                    else f" | Verification: {vsum['verification_status']} (findings={vsum['open_findings']}, gates={vsum['passed_gates']}/{vsum['total_gates']})"
                )
                + f"\nWorkspace: {cluster['workspace_policy']} ({cluster['workspace_path'] or 'shared'})\n"
                f"Token Budget: {cluster['tokens_used']}/{cluster['token_budget'] or 'unlimited'}\n"
                f"Mission: {cluster['mission'] or session['goal']}\n"
                f"External Relations: {rel_text}\n"
                "Coordinate internal cluster work in #cluster:"
                f"{cluster['cluster_id']} (strictly isolated to cluster members) and all cross-cluster exchange or challenges in #public."
                + adv_block
            )

    if agent["team_id"]:
        team = conn.execute(
            "SELECT * FROM teams WHERE session_id = ? AND team_id = ?",
            (session_id, agent["team_id"]),
        ).fetchone()
        if team:
            topology_kind = "cluster+team" if topology_kind == "cluster" else "team"
            alignment = json_loads(team["alignment_json"], {})
            coop = alignment.get("cooperation_style", "balanced")
            risk = alignment.get("risk_posture", "measured")
            norm = alignment.get("communication_norm", "concise and evidence-backed")
            charter = alignment.get("charter", "")
            room_note = (
                f"Use private room #team:{team['team_id']} to divide work before posting outward."
                if int(team["private_room_enabled"])
                else f"Coordinate openly using #team:{team['team_id']} tag."
            )
            l1_parts.append(
                "## [L1: Team Base Charter]\n"
                f"Team: {team['name']} (@team:{team['team_id']}) | Lead: {team['lead_agent_id'] or 'unassigned'} | "
                f"Mention Policy: {team['mention_policy']}\n"
                f"Alignment Profile: cooperation_style={coop}, risk_posture={risk}, communication_norm={norm}\n"
                + (f"Charter: {charter}\n" if charter else "")
                + f"{room_note}\n"
                f"When @team:{team['team_id']} is mentioned, do NOT echo teammates verbatim—contribute your distinct role "
                "or let the team lead consolidate when mention_policy=lead_only."
            )

    if not l1_parts:
        l1_parts.append(
            "## [L1: Flat Swarm Base]\n"
            "You are operating in flat Swarm mode without a team or cluster wrapper. "
            "Communicate directly on #public using @agent:<id> handoffs and keep updates concise."
        )

    l1 = "\n\n".join(l1_parts)

    # L2: Role overlay (contract-based in expert_system preset)
    role = str(agent["role"] or "worker").lower()
    if is_dogfight and role != "coordinator":
        df_body = DOGFIGHT_ROLE_OVERLAYS.get(
            role,
            f"Dogfight Role: {agent['role']}. Press opposing weaknesses hard on #public, defend your faction's thesis, "
            "and use agora_dogfight_concede only when your core position genuinely collapses.",
        )
        l2 = f"## [L2: Dogfight Combat Role ({role})]\n{df_body}"
    elif str(session["preset"] or "").lower() == "expert_system":
        is_pc = False
        try:
            ra = conn.execute(
                "SELECT role, is_player_coach, title FROM role_assignments WHERE session_id = ? AND agent_id = ?",
                (session["session_id"], agent_id),
            ).fetchone()
            if ra:
                if ra["role"]:
                    role = str(ra["role"]).lower()
                is_pc = bool(int(ra["is_player_coach"] or 0))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
        if int(session["read_only"]):
            write_rule = "Read-only session lock active; zero workspace edits or mutating shell commands allowed."
        elif eff["workspace_write"]:
            write_rule = "Authorized to edit assigned code/files."
        else:
            write_rule = "Read-only by default; delegate edits to coding specialists."
        pc_note = " (Player-Coach coding exception enabled)" if is_pc else ""
        l2 = (
            f"## [L2: Role Contract — Expert System ({role}{pc_note})]\n"
            f"{ROLE_OVERLAYS.get(role, f'Role: {role}. Execute assigned corporate contract cleanly.')}\n"
            "- Pure-Orchestration Governance: Management owns DAG plans (work_kind='plan'); independent Audit approves explicit artifact_id revisions; Orchestrator routes lifecycle/DAG only.\n"
            "- Input Contract: accept only work items with satisfied dependencies, matching approved plan_revision, and active lease.\n"
            f"- Owned Deliverables: submit artifacts linked to work_id via agora_expert_artifact_submit (plans via agora_expert_plan_submit). {write_rule}\n"
            "- Forbidden Actions: no self-approval on reviews/gates; no non-audit plan approval; no bypassing #team/#cluster board isolation.\n"
            "- Verification Hand-off: route completed artifacts to an independent reviewer/verifier.\n"
            "- Exception-Only CEO Escalation: raise agora_expert_decision_escalate ONLY for ambiguous policy/budget/scope trade-offs."
        )
    else:
        l2_body = ROLE_OVERLAYS.get(role, f"Role: {agent['role']}. Follow your brief and effective permissions.")
        l2 = f"## [L2: Role Overlay]\n{l2_body}"

    # L3: Assignment & Provider Capability Profile (clamped to effective permissions)
    raw_caps = dict(provider_capabilities) if provider_capabilities else {
        "can_read_workspace": eff["workspace_read"],
        "can_edit_workspace": eff["workspace_write"],
        "can_run_shell": eff["shell_exec"],
        "supports_vision": agent["provider_id"] in ("agy-native", "opencodex"),
    }
    caps = dict(raw_caps)
    caps["can_read_workspace"] = bool(raw_caps.get("can_read_workspace", eff["workspace_read"])) and bool(eff["workspace_read"])
    caps["can_edit_workspace"] = bool(raw_caps.get("can_edit_workspace", eff["workspace_write"])) and bool(eff["workspace_write"])
    caps["can_run_shell"] = bool(raw_caps.get("can_run_shell", eff["shell_exec"])) and bool(eff["shell_exec"])
    if int(session["read_only"]):
        caps["can_edit_workspace"] = False
        caps["can_run_shell"] = False
    cap_line = ", ".join(f"{k}={v}" for k, v in sorted(caps.items()))
    work_summary = ""
    if str(session["preset"] or "").lower() == "expert_system":
        try:
            from .hive_db import utc_now
            leased = conn.execute(
                "SELECT w.work_id, w.title, w.status FROM task_leases l "
                "JOIN work_items w ON w.work_id = l.work_id "
                "WHERE l.session_id = ? AND l.agent_id = ? AND l.status = 'active' AND l.expires_at > ? "
                "ORDER BY l.leased_at DESC LIMIT 5",
                (session["session_id"], agent_id, utc_now()),
            ).fetchall()
            if leased:
                work_summary = "\nActive Leased Work: " + "; ".join(f"{r['work_id']} ({r['title']}, {r['status']})" for r in leased)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
    l3 = (
        "## [L3: Assignment & Runtime Capabilities]\n"
        f"Goal: {session['goal'] or session['title']}\n"
        f"Workspace Mode: {agent['workspace_mode']} ({agent['workspace_path'] or session['workspace_root'] or 'default'})\n"
        f"Provider Capabilities: {cap_line}\n"
        f"Effort: {agent['effort']}\n"
        f"Brief: {agent['brief'] or 'Await specific task assignment on the Agora board.'}"
        + work_summary
    )

    compiled = "\n\n".join((l0, l1, l2, l3))
    digest = hashlib.sha256(compiled.encode("utf-8")).hexdigest()
    return {
        "agent_id": agent_id,
        "topology_kind": topology_kind,
        "sha256": digest,
        "layers": {"L0": l0, "L1": l1, "L2": l2, "L3": l3},
        "compiled_prompt": compiled,
    }

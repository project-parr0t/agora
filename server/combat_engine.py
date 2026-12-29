"""Adversarial cluster combat, defense, voting, and safe annihilation engine.

Supports all confirmed elimination presets (Option B):
- evidence_ko / integrity_hp: Arbiter + reproducible evidence adjudication
- manual_approval: User-approved manual annihilation queued in UI/chat
- vote_elimination: Free-form debate & quorum voting elimination

Safety invariant: purge_worktree strictly verifies the target directory lies inside
<plugin_data_dir>/worktrees/ and never deletes user repository files.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, json_dumps, json_loads, new_id, utc_now
from .permissions import resolve_effective_permissions
from .topology import post_message
from .worktree import is_strictly_inside, remove_cluster_worktree

sys.dont_write_bytecode = True

VALID_ATTACK_TYPES = (
    "fatal_flaw",
    "exploit_poc",
    "counterexample",
    "benchmark_defeat",
    "design_refutation",
)
VALID_VERDICTS = ("hit", "critical", "knockout", "blocked", "invalid")
VALID_DISPOSITIONS = ("archive", "absorb", "purge_worktree")


def _is_strictly_inside(child: Path, parent: Path) -> bool:
    return is_strictly_inside(child, parent)


def submit_cluster_attack(
    conn: sqlite3.Connection,
    session_id: str,
    attacker_cluster_id: str,
    target_cluster_id: str,
    attacker_agent_id: str,
    attack_type: str,
    evidence: str,
    target_ref: str = "",
) -> dict[str, Any]:
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if not int(srow["allow_adversarial"]):
        raise ValueError(f"Session {session_id} does not allow adversarial cluster attacks.")
    if attacker_cluster_id == target_cluster_id:
        raise ValueError("A cluster cannot attack itself.")
    if attack_type not in VALID_ATTACK_TYPES:
        raise ValueError(f"attack_type must be one of {VALID_ATTACK_TYPES}")
    if not (evidence or "").strip():
        raise ValueError("Attack requires non-empty evidence.")

    src = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (attacker_cluster_id, session_id),
    ).fetchone()
    dst = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (target_cluster_id, session_id),
    ).fetchone()
    if not src or src["status"] == "annihilated":
        raise ValueError(f"Attacker cluster unavailable: {attacker_cluster_id}")
    if not dst or dst["status"] == "annihilated":
        raise ValueError(f"Target cluster unavailable: {target_cluster_id}")

    # Enforce cluster_attack dynamic permission (agent effective permissions or cluster override).
    agent_row = None
    if attacker_agent_id:
        agent_row = conn.execute(
            "SELECT agent_id FROM agents WHERE agent_id = ?",
            (attacker_agent_id,),
        ).fetchone()
    if agent_row is not None:
        eff_perms = resolve_effective_permissions(conn, attacker_agent_id)["effective"]
        if not eff_perms.get("cluster_attack", False):
            raise PermissionError(
                f"PERMISSION_DENIED: cluster_attack revoked for agent {attacker_agent_id}"
            )
    else:
        cluster_perms = json_loads(src["permissions_json"], {})
        base_attack = bool(int(srow["allow_adversarial"])) and str(src["posture_mode"] or "") == "adversarial"
        allowed_attack = bool(cluster_perms["cluster_attack"]) if "cluster_attack" in cluster_perms else base_attack
        if not allowed_attack:
            raise PermissionError(
                f"PERMISSION_DENIED: cluster_attack revoked for cluster {attacker_cluster_id}"
            )

    attack_id = new_id("atk")
    now = utc_now()
    body = (
        f"[ATTACK {attack_id}] @cluster:{attacker_cluster_id} -> @cluster:{target_cluster_id} "
        f"({attack_type})\n"
        + (f"Target: {target_ref}\n" if target_ref else "")
        + f"Evidence: {evidence}\n"
        f"Defense requested from @cluster:{target_cluster_id} within {srow['defense_window_turns']} turns. "
        f"Review: @role:arbiter"
    )
    post = post_message(
        conn,
        session_id=session_id,
        channel="#arena",
        author_agent_id=attacker_agent_id,
        author_kind="agent" if attacker_agent_id else "system",
        body=body,
        post_type="attack",
        metadata={
            "attack_id": attack_id,
            "attacker_cluster_id": attacker_cluster_id,
            "target_cluster_id": target_cluster_id,
            "attack_type": attack_type,
            "target_ref": target_ref,
        },
    )
    conn.execute(
        """
        INSERT INTO attacks
            (attack_id, session_id, attacker_cluster_id, target_cluster_id, attacker_agent_id,
             attack_type, target_ref, evidence, post_seq, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
        """,
        (
            attack_id,
            session_id,
            attacker_cluster_id,
            target_cluster_id,
            attacker_agent_id,
            attack_type,
            target_ref,
            evidence,
            post["seq"],
            now,
            now,
        ),
    )
    append_event(
        conn,
        session_id,
        "attack_submitted",
        {
            "attack_id": attack_id,
            "attacker_cluster_id": attacker_cluster_id,
            "target_cluster_id": target_cluster_id,
            "attack_type": attack_type,
            "post_seq": post["seq"],
        },
    )
    return dict(conn.execute("SELECT * FROM attacks WHERE attack_id = ?", (attack_id,)).fetchone())


def submit_cluster_defense(
    conn: sqlite3.Connection,
    attack_id: str,
    defender_agent_id: str,
    defense_text: str,
) -> dict[str, Any]:
    atk = conn.execute("SELECT * FROM attacks WHERE attack_id = ?", (attack_id,)).fetchone()
    if not atk:
        raise ValueError(f"Attack not found: {attack_id}")
    if atk["status"] != "open":
        raise ValueError(f"Attack {attack_id} is already {atk['status']}.")
    if not (defense_text or "").strip():
        raise ValueError("Defense text cannot be empty.")

    body = (
        f"[DEFENSE {attack_id}] @cluster:{atk['target_cluster_id']} responding to #{atk['post_seq']}\n"
        f"{defense_text}\n"
        "Awaiting ruling from @role:arbiter"
    )
    post = post_message(
        conn,
        session_id=str(atk["session_id"]),
        channel="#arena",
        author_agent_id=defender_agent_id,
        author_kind="agent" if defender_agent_id else "system",
        body=body,
        post_type="defense",
        reply_to_seq=atk["post_seq"],
        metadata={"attack_id": attack_id, "target_cluster_id": atk["target_cluster_id"]},
    )
    conn.execute(
        """
        UPDATE attacks
        SET defense_text = ?, defender_agent_id = ?, defense_post_seq = ?, updated_at = ?
        WHERE attack_id = ?
        """,
        (defense_text, defender_agent_id, post["seq"], utc_now(), attack_id),
    )
    append_event(
        conn,
        str(atk["session_id"]),
        "defense_submitted",
        {"attack_id": attack_id, "defender_agent_id": defender_agent_id, "post_seq": post["seq"]},
    )
    return dict(conn.execute("SELECT * FROM attacks WHERE attack_id = ?", (attack_id,)).fetchone())


def annihilate_cluster(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_id: str,
    disposition: str = "archive",
    reason: str = "",
    actor: str = "arbiter",
    victor_cluster_id: str = "",
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if disposition not in VALID_DISPOSITIONS:
        raise ValueError(f"disposition must be one of {VALID_DISPOSITIONS}")
    crow = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchone()
    if not crow:
        raise ValueError(f"Cluster not found: {cluster_id}")
    if crow["status"] == "annihilated":
        return {"status": "ALREADY_ANNIHILATED", "cluster_id": cluster_id}

    now = utc_now()
    agent_rows = conn.execute(
        "SELECT agent_id, provider_id, runtime_handle FROM agents WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchall()
    agy_handles = [str(r["runtime_handle"]) for r in agent_rows if r["provider_id"] == "agy-native" and r["runtime_handle"]]
    external_cancelled = [str(r["agent_id"]) for r in agent_rows if r["provider_id"] != "agy-native"]

    conn.execute(
        "UPDATE clusters SET status = 'annihilated', integrity_hp = 0, updated_at = ? WHERE cluster_id = ?",
        (now, cluster_id),
    )
    conn.execute(
        "UPDATE teams SET status = 'dissolved', updated_at = ? WHERE cluster_id = ? AND session_id = ?",
        (now, cluster_id, session_id),
    )
    conn.execute(
        "UPDATE agents SET status = 'eliminated', updated_at = ? WHERE cluster_id = ? AND session_id = ?",
        (now, cluster_id, session_id),
    )
    conn.execute(
        "UPDATE mentions SET status = 'cancelled' WHERE session_id = ? AND status = 'unread' "
        "AND target_agent_id IN (SELECT agent_id FROM agents WHERE cluster_id = ?)",
        (session_id, cluster_id),
    )

    disposition_detail = "archived_read_only"
    if disposition == "absorb" and victor_cluster_id:
        vrow = conn.execute(
            "SELECT artifacts_json FROM clusters WHERE cluster_id = ? AND session_id = ?",
            (victor_cluster_id, session_id),
        ).fetchone()
        if vrow:
            absorbed = json_loads(vrow["artifacts_json"], [])
            src_artifacts = json_loads(crow["artifacts_json"], [])
            absorbed.append(
                {
                    "absorbed_from": cluster_id,
                    "absorbed_at": now,
                    "items": src_artifacts,
                }
            )
            conn.execute(
                "UPDATE clusters SET artifacts_json = ?, updated_at = ? WHERE cluster_id = ?",
                (json_dumps(absorbed), now, victor_cluster_id),
            )
            disposition_detail = f"absorbed_into:{victor_cluster_id}"
    elif disposition == "purge_worktree":
        ws_path = str(crow["workspace_path"] or "").strip()
        if ws_path and plugin_data_dir:
            allowed_root = Path(plugin_data_dir).resolve() / "worktrees"
            disposition_detail = remove_cluster_worktree(allowed_root, ws_path)
        else:
            disposition_detail = "purge_skipped_no_registered_temp_worktree"

    tombstone_body = (
        f"[TOMBSTONE] Cluster @cluster:{cluster_id} ({crow['name']}) has been ANNIHILATED.\n"
        f"Actor: {actor} | Disposition: {disposition_detail}\n"
        f"Reason: {reason or 'Elimination condition reached.'}\n"
        f"Eliminated agents: {len(agent_rows)} | Surviving work preserved per disposition."
    )
    post_message(
        conn,
        session_id=session_id,
        channel="#public",
        author_agent_id="",
        author_kind="system",
        body=tombstone_body,
        post_type="tombstone",
        metadata={
            "cluster_id": cluster_id,
            "disposition": disposition,
            "disposition_detail": disposition_detail,
            "victor_cluster_id": victor_cluster_id,
        },
    )
    append_event(
        conn,
        session_id,
        "cluster_annihilated",
        {
            "cluster_id": cluster_id,
            "cluster_name": crow["name"],
            "disposition": disposition,
            "disposition_detail": disposition_detail,
            "victor_cluster_id": victor_cluster_id,
            "actor": actor,
            "reason": reason,
            "eliminated_agents": [str(r["agent_id"]) for r in agent_rows],
        },
    )
    return {
        "status": "ANNIHILATED",
        "cluster_id": cluster_id,
        "disposition": disposition,
        "disposition_detail": disposition_detail,
        "eliminated_count": len(agent_rows),
        "agy_handles_to_kill": agy_handles,
        "external_agent_ids_cancelled": external_cancelled,
    }


def adjudicate_attack(
    conn: sqlite3.Connection,
    attack_id: str,
    arbiter_id: str,
    verdict: str,
    damage: int | None = None,
    rationale: str = "",
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict must be one of {VALID_VERDICTS}")
    atk = conn.execute("SELECT * FROM attacks WHERE attack_id = ?", (attack_id,)).fetchone()
    if not atk:
        raise ValueError(f"Attack not found: {attack_id}")
    if atk["status"] != "open":
        raise ValueError(f"Attack {attack_id} is already {atk['status']}.")

    session_id = str(atk["session_id"])
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    target = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ?", (atk["target_cluster_id"],)
    ).fetchone()
    attacker = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ?", (atk["attacker_cluster_id"],)
    ).fetchone()
    if not target or not attacker:
        raise ValueError("Attack references missing cluster.")

    default_dmg = {"hit": 25, "critical": 50, "knockout": int(target["integrity_hp"]), "blocked": 0, "invalid": 15}
    eff_damage = int(default_dmg[verdict] if damage is None else max(0, damage))

    now = utc_now()
    annihilation_result: dict[str, Any] | None = None
    pending_manual = False

    if verdict == "invalid":
        # Ungrounded attack backfires onto attacker cluster.
        new_hp = max(0, int(attacker["integrity_hp"]) - eff_damage)
        conn.execute(
            "UPDATE clusters SET integrity_hp = ?, updated_at = ? WHERE cluster_id = ?",
            (new_hp, now, attacker["cluster_id"]),
        )
    elif verdict in ("hit", "critical", "knockout"):
        new_hp = 0 if verdict == "knockout" else max(0, int(target["integrity_hp"]) - eff_damage)
        new_status = target["status"]
        if new_hp < int(target["max_integrity_hp"]) and new_status == "active":
            new_status = "breached"
        conn.execute(
            "UPDATE clusters SET integrity_hp = ?, status = ?, updated_at = ? WHERE cluster_id = ?",
            (new_hp, new_status, now, target["cluster_id"]),
        )
        if new_hp <= 0:
            elim_mode = str(srow["elimination_mode"])
            if elim_mode == "manual_approval":
                pending_manual = True
                meta = json_loads(target["metadata_json"], {})
                meta["pending_annihilation"] = True
                meta["pending_attack_id"] = attack_id
                conn.execute(
                    "UPDATE clusters SET metadata_json = ?, updated_at = ? WHERE cluster_id = ?",
                    (json_dumps(meta), now, target["cluster_id"]),
                )
            else:
                annihilation_result = annihilate_cluster(
                    conn,
                    session_id=session_id,
                    cluster_id=str(target["cluster_id"]),
                    disposition="archive",
                    reason=f"Verdict={verdict} on {attack_id}: {rationale}",
                    actor=arbiter_id or "arbiter",
                    victor_cluster_id=str(attacker["cluster_id"]),
                    plugin_data_dir=plugin_data_dir,
                )

    conn.execute(
        """
        UPDATE attacks
        SET verdict = ?, damage = ?, arbiter_id = ?, rationale = ?, status = 'adjudicated', updated_at = ?
        WHERE attack_id = ?
        """,
        (verdict, eff_damage, arbiter_id, rationale, now, attack_id),
    )

    body = (
        f"[VERDICT {attack_id}] {verdict.upper()} (damage={eff_damage})\n"
        f"Target @cluster:{target['cluster_id']} | Attacker @cluster:{attacker['cluster_id']}\n"
        f"Rationale: {rationale or 'No additional rationale.'}"
        + ("\nPending manual user approval to annihilate target cluster." if pending_manual else "")
    )
    post_message(
        conn,
        session_id=session_id,
        channel="#arena",
        author_agent_id=arbiter_id,
        author_kind="agent" if arbiter_id else "system",
        body=body,
        post_type="verdict",
        reply_to_seq=atk["post_seq"],
        metadata={"attack_id": attack_id, "verdict": verdict, "damage": eff_damage, "pending_manual": pending_manual},
    )
    append_event(
        conn,
        session_id,
        "attack_adjudicated",
        {
            "attack_id": attack_id,
            "verdict": verdict,
            "damage": eff_damage,
            "target_cluster_id": target["cluster_id"],
            "pending_manual": pending_manual,
            "annihilated": bool(annihilation_result),
        },
    )
    return {
        "attack_id": attack_id,
        "verdict": verdict,
        "damage": eff_damage,
        "pending_manual_approval": pending_manual,
        "annihilation": annihilation_result,
    }


def cast_elimination_vote(
    conn: sqlite3.Connection,
    session_id: str,
    target_cluster_id: str,
    voter_id: str,
    vote: str,
    reason: str = "",
    voter_kind: str = "agent",
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if vote not in ("eliminate", "spare"):
        raise ValueError("vote must be 'eliminate' or 'spare'")
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if not int(srow["allow_adversarial"]):
        raise ValueError("Adversarial elimination is disabled for this session.")
    target = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (target_cluster_id, session_id),
    ).fetchone()
    if not target or target["status"] == "annihilated":
        raise ValueError(f"Target cluster unavailable: {target_cluster_id}")

    now = utc_now()
    conn.execute(
        """
        INSERT INTO elimination_votes (session_id, target_cluster_id, voter_id, voter_kind, vote, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id, target_cluster_id, voter_id)
        DO UPDATE SET vote = excluded.vote, reason = excluded.reason, created_at = excluded.created_at
        """,
        (session_id, target_cluster_id, voter_id, voter_kind, vote, reason, now),
    )

    votes = conn.execute(
        "SELECT voter_id, vote, reason FROM elimination_votes WHERE session_id = ? AND target_cluster_id = ?",
        (session_id, target_cluster_id),
    ).fetchall()
    elim_votes = sum(1 for v in votes if v["vote"] == "eliminate")
    spare_votes = sum(1 for v in votes if v["vote"] == "spare")
    total_eligible = conn.execute(
        "SELECT COUNT(*) AS c FROM agents WHERE session_id = ? AND status NOT IN ('eliminated','retired','killed')",
        (session_id,),
    ).fetchone()["c"]
    quorum_ratio = float(srow["vote_quorum_ratio"] or 0.66)
    required_votes = max(2, int((int(total_eligible) * quorum_ratio) + 0.9999)) if int(total_eligible) >= 2 else 1

    post_message(
        conn,
        session_id=session_id,
        channel="#arena",
        author_agent_id=voter_id if voter_kind == "agent" else "",
        author_kind=voter_kind,
        body=f"[VOTE] {voter_id} voted **{vote.upper()}** on @cluster:{target_cluster_id} ({elim_votes}/{required_votes} to eliminate). {reason}",
        post_type="vote",
        metadata={"target_cluster_id": target_cluster_id, "vote": vote, "elim_votes": elim_votes, "required_votes": required_votes},
    )

    annihilation_result: dict[str, Any] | None = None
    if str(srow["elimination_mode"]) == "vote_elimination" and elim_votes >= required_votes and elim_votes > spare_votes:
        annihilation_result = annihilate_cluster(
            conn,
            session_id=session_id,
            cluster_id=target_cluster_id,
            disposition="archive",
            reason=f"Eliminated by vote ({elim_votes}/{required_votes}, spare={spare_votes})",
            actor="vote_elimination",
            plugin_data_dir=plugin_data_dir,
        )

    return {
        "session_id": session_id,
        "target_cluster_id": target_cluster_id,
        "elim_votes": elim_votes,
        "spare_votes": spare_votes,
        "required_votes": required_votes,
        "annihilation": annihilation_result,
    }

"""Unmediated multi-faction Dogfight domain engine for Agora.

Core invariants:
- Zero mid-fight neutral arbiter or adjudication tool execution in preset='dogfight'.
- Zero Integrity HP: fighters stand ('active') until voluntary self-concession ('surrendered').
- When all fighters in a faction surrender, the faction is automatically eliminated ('annihilated').
- Terminal states ('SURRENDER_VICTORY', 'CONVERGENCE', 'STOPPED') lock atomically inside BEGIN IMMEDIATE.
- Quoted '[굴복]' in ordinary agora_post text NEVER triggers surrender.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, utc_now, write_transaction
from .topology import post_message

sys.dont_write_bytecode = True

DOGFIGHT_PRESET = "dogfight"
DOGFIGHT_PUBLIC_ACTIONS = ("attack", "defense", "counter", "proposal")
DOGFIGHT_SERVER_ACTIONS = ("surrender", "elimination", "agreement", "conclusion")
DOGFIGHT_ROLES = ("vanguard", "defender", "breaker", "strategist")
DOGFIGHT_FORBIDDEN_TOOLS = (
    "agora_finding_adjudicate",
    "agora_adjudicate_attack",
    "agora_claim_review",
    "agora_vote_eliminate",
)


def is_dogfight_session(conn: sqlite3.Connection, session_id: str) -> bool:
    if not session_id:
        return False
    row = conn.execute("SELECT preset FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return bool(row and str(row["preset"] or "").strip().lower() == DOGFIGHT_PRESET)


def assert_not_dogfight_adjudication(conn: sqlite3.Connection, session_id: str, tool_name: str) -> None:
    if is_dogfight_session(conn, session_id):
        raise ValueError(
            f"ARBITER_FORBIDDEN_IN_DOGFIGHT: '{tool_name}' is disabled in unmediated dogfight sessions. "
            "Fighters decide conclusion via agora_dogfight_concede or unanimous agora_dogfight_agree."
        )


def assert_role_allowed_in_dogfight(preset: str, role: str) -> None:
    if str(preset or "").strip().lower() == DOGFIGHT_PRESET and str(role or "").strip().lower() == "arbiter":
        raise ValueError(
            "ARBITER_FORBIDDEN_IN_DOGFIGHT: Cannot register role='arbiter' in an unmediated dogfight session."
        )


def _require_self_action(caller_agent_id: str, agent_id: str, *, operation: str) -> str:
    caller = str(caller_agent_id or "").strip()
    target = str(agent_id or "").strip()
    if not caller or not target or caller != target:
        raise PermissionError(
            f"SELF_ACTION_ONLY: {operation} requires a non-empty matching caller_agent_id."
        )
    return target


def read_dogfight_state(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Read-only dogfight_state lookup (never writes or initializes missing rows)."""
    row = conn.execute("SELECT * FROM dogfight_state WHERE session_id = ?", (session_id,)).fetchone()
    if not row:
        raise ValueError(f"DOGFIGHT_STATE_MISSING: Session '{session_id}' has no initialized dogfight_state.")
    return dict(row)


def ensure_dogfight_state(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    now = utc_now()
    conn.execute(
        """
        INSERT OR IGNORE INTO dogfight_state
            (session_id, roster_sealed, terminal_status, victor_cluster_id,
             proposal_seq, conclusion_seq, concluded_at, updated_at)
        VALUES (?, 0, 'IN_PROGRESS', '', NULL, NULL, '', ?)
        """,
        (session_id, now),
    )
    row = conn.execute("SELECT * FROM dogfight_state WHERE session_id = ?", (session_id,)).fetchone()
    return dict(row) if row else {}


def register_dogfight_fighter(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    cluster_id: str | None,
    role: str,
) -> dict[str, Any] | None:
    srow = conn.execute("SELECT preset FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow or str(srow["preset"] or "").strip().lower() != DOGFIGHT_PRESET:
        return None
    norm_role = str(role or "worker").strip().lower()
    assert_role_allowed_in_dogfight(DOGFIGHT_PRESET, norm_role)
    if norm_role == "coordinator":
        return None
    if not cluster_id:
        return None

    st = ensure_dogfight_state(conn, session_id)
    if str(st.get("terminal_status") or "IN_PROGRESS") != "IN_PROGRESS":
        raise ValueError("DOGFIGHT_CONCLUDED: Cannot add fighters after the dogfight has concluded.")
    if int(st.get("roster_sealed") or 0) == 1:
        raise ValueError("DOGFIGHT_ROSTER_SEALED: Cannot add fighters after combat has started.")

    crow = conn.execute(
        "SELECT cluster_id, status FROM clusters WHERE session_id = ? AND cluster_id = ?",
        (session_id, cluster_id),
    ).fetchone()
    if not crow:
        raise ValueError(f"Cluster '{cluster_id}' does not belong to session '{session_id}'.")

    max_seq = int(
        conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM posts WHERE session_id = ?", (session_id,)).fetchone()["m"]
    )
    now = utc_now()
    conn.execute(
        """
        INSERT INTO dogfight_fighters
            (session_id, agent_id, cluster_id, combat_status, roster_start_seq,
             conceded_seq, conceded_reason, surrendered_at, updated_at)
        VALUES (?, ?, ?, 'active', ?, NULL, '', '', ?)
        ON CONFLICT(session_id, agent_id) DO NOTHING
        """,
        (session_id, agent_id, cluster_id, max_seq, now),
    )
    row = conn.execute(
        "SELECT * FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
        (session_id, agent_id),
    ).fetchone()
    return dict(row) if row else None


def _active_factions_count(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT cluster_id) AS c
        FROM dogfight_fighters
        WHERE session_id = ? AND combat_status = 'active'
        """,
        (session_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


def _total_factions_count(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(DISTINCT cluster_id) AS c FROM dogfight_fighters WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


def seal_dogfight_roster_if_needed(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    require_two_factions: bool = True,
) -> dict[str, Any]:
    st = ensure_dogfight_state(conn, session_id)
    if int(st.get("roster_sealed") or 0) == 1:
        return st
    total_f = _total_factions_count(conn, session_id)
    if require_two_factions and total_f < 2:
        raise ValueError(
            f"DOGFIGHT_INSUFFICIENT_FACTIONS: Need at least 2 seeded faction clusters with fighters (got {total_f})."
        )
    if total_f >= 2:
        now = utc_now()
        conn.execute(
            "UPDATE dogfight_state SET roster_sealed = 1, updated_at = ? WHERE session_id = ?",
            (now, session_id),
        )
        st["roster_sealed"] = 1
        st["updated_at"] = now
    return st


def _resolve_target(
    conn: sqlite3.Connection,
    session_id: str,
    src_cluster_id: str,
    target_agent_id: str,
    target_cluster_id: str,
    *,
    required: bool,
) -> tuple[str, str]:
    t_agent = (target_agent_id or "").strip()
    t_cluster = (target_cluster_id or "").strip()

    if t_agent:
        arow = conn.execute(
            "SELECT agent_id, cluster_id, role, status FROM agents WHERE session_id = ? AND agent_id = ?",
            (session_id, t_agent),
        ).fetchone()
        if not arow:
            raise ValueError(f"Target agent '{t_agent}' not found in session '{session_id}'.")
        frow = conn.execute(
            "SELECT cluster_id, combat_status FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
            (session_id, t_agent),
        ).fetchone()
        if not frow:
            raise ValueError(
                f"TARGET_NOT_A_FIGHTER: Agent '{t_agent}' is not a registered Dogfight fighter in session '{session_id}'."
            )
        resolved_cluster = str(frow["cluster_id"])
        if t_cluster and resolved_cluster and t_cluster != resolved_cluster:
            raise ValueError(
                f"Target mismatch: agent '{t_agent}' belongs to cluster '{resolved_cluster}', not '{t_cluster}'."
            )
        t_cluster = resolved_cluster
        if str(frow["combat_status"]) != "active":
            raise ValueError(f"TARGET_ALREADY_ELIMINATED: Fighter '{t_agent}' has already surrendered.")
        if str(arow["status"] or "").lower() == "eliminated":
            raise ValueError(f"TARGET_ALREADY_ELIMINATED: Fighter '{t_agent}' is already eliminated.")

    if t_cluster:
        crow = conn.execute(
            "SELECT cluster_id, status FROM clusters WHERE session_id = ? AND cluster_id = ?",
            (session_id, t_cluster),
        ).fetchone()
        if not crow:
            raise ValueError(f"Target cluster '{t_cluster}' not found in session '{session_id}'.")
        if str(crow["status"] or "") == "annihilated":
            raise ValueError(f"TARGET_ALREADY_ELIMINATED: Faction '{t_cluster}' is already eliminated.")
        if t_cluster == src_cluster_id:
            raise ValueError("SELF_TARGET_FORBIDDEN: Fighters cannot target their own faction.")
        has_active = conn.execute(
            """
            SELECT 1 FROM dogfight_fighters
            WHERE session_id = ? AND cluster_id = ? AND combat_status = 'active'
            LIMIT 1
            """,
            (session_id, t_cluster),
        ).fetchone()
        if not has_active:
            raise ValueError(f"TARGET_NO_ACTIVE_FIGHTERS: Faction '{t_cluster}' has no active fighters standing.")
    elif required:
        raise ValueError("Combat action requires an opposing target_agent_id or target_cluster_id.")

    return t_agent, t_cluster


def validate_and_prepare_combat_metadata(
    conn: sqlite3.Connection,
    session_id: str,
    author_agent_id: str,
    author_kind: str,
    channel: str,
    combat: Any,
    reply_to_seq: int | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate optional structured combat metadata and enforce dogfight active-fighter rules."""
    dogfight = is_dogfight_session(conn, session_id)
    act_kind = (author_kind or "agent").strip().lower()
    aid = (author_agent_id or "").strip()

    if not dogfight:
        if combat:
            raise ValueError("Structured combat metadata is only supported in preset='dogfight' sessions.")
        return None, None

    st = ensure_dogfight_state(conn, session_id)
    term_status = str(st.get("terminal_status") or "IN_PROGRESS")

    if act_kind == "agent" and aid:
        frow = conn.execute(
            "SELECT cluster_id, combat_status FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
            (session_id, aid),
        ).fetchone()
        if frow:
            if term_status != "IN_PROGRESS":
                raise ValueError(f"DOGFIGHT_CONCLUDED: Brawl ended ({term_status}). No further fighter posts allowed.")
            if str(frow["combat_status"]) != "active":
                raise ValueError("FIGHTER_ALREADY_SURRENDERED: Surrendered fighters cannot re-enter the brawl.")

    if combat is None:
        return None, None

    if isinstance(combat, str):
        parsed_combat: Any = None
        try:
            parsed_combat = json.loads(combat)
        except (ValueError, TypeError):
            parsed_combat = None
        if not isinstance(parsed_combat, dict):
            raise ValueError(
                'combat must be a nested JSON object, not a string. '
                'Example: "combat":{"action":"attack","target_cluster_id":"<rival_cluster_id>","reply_to_seq":1}'
            )
        combat = parsed_combat

    if not isinstance(combat, dict):
        raise ValueError(
            'combat must be a nested JSON object, not a string or list. '
            'Example: "combat":{"action":"attack","target_cluster_id":"<rival_cluster_id>","reply_to_seq":1}'
        )

    action = str(combat.get("action") or "").strip().lower()
    if action in DOGFIGHT_SERVER_ACTIONS:
        raise ValueError(
            f"SERVER_ONLY_COMBAT_ACTION: '{action}' cannot be forged via agora_post. "
            "Use agora_dogfight_concede / agora_dogfight_agree instead."
        )
    if action not in DOGFIGHT_PUBLIC_ACTIONS:
        raise ValueError(f"Invalid combat.action '{action}'. Allowed: {DOGFIGHT_PUBLIC_ACTIONS}.")

    raw_ch = (channel or "#public").strip().lower()
    if not raw_ch.startswith("#"):
        raw_ch = "#" + raw_ch
    if raw_ch not in ("#public", "#main"):
        raise ValueError("Combat actions must be posted on #public.")

    if act_kind != "agent" or not aid:
        raise ValueError("Combat actions require an active agent author_agent_id.")
    if term_status != "IN_PROGRESS":
        raise ValueError(f"DOGFIGHT_CONCLUDED: Brawl ended ({term_status}).")

    frow = conn.execute(
        "SELECT cluster_id, combat_status FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
        (session_id, aid),
    ).fetchone()
    if not frow:
        raise ValueError(f"Author '{aid}' is not a registered fighter in dogfight session '{session_id}'.")
    if str(frow["combat_status"]) != "active":
        raise ValueError("FIGHTER_ALREADY_SURRENDERED: Surrendered fighters cannot perform combat actions.")

    src_cluster_id = str(frow["cluster_id"])
    seal_dogfight_roster_if_needed(conn, session_id, require_two_factions=True)

    eff_reply = combat.get("reply_to_seq")
    if eff_reply is None:
        eff_reply = reply_to_seq
    if eff_reply is not None:
        if isinstance(eff_reply, bool) or not isinstance(eff_reply, int):
            if isinstance(eff_reply, float) and eff_reply.is_integer():
                eff_reply = int(eff_reply)
            else:
                raise ValueError(f"combat.reply_to_seq must be an integer, got {eff_reply!r}.")
        rrow = conn.execute(
            "SELECT seq, channel FROM posts WHERE session_id = ? AND seq = ?",
            (session_id, eff_reply),
        ).fetchone()
        if not rrow or str(rrow["channel"] or "").lower() not in ("#public", "#main", "#arena"):
            raise ValueError(f"reply_to_seq #{eff_reply} does not reference a visible #public post in this session.")

    t_agent, t_cluster = _resolve_target(
        conn,
        session_id,
        src_cluster_id,
        str(combat.get("target_agent_id") or ""),
        str(combat.get("target_cluster_id") or ""),
        required=(action in ("attack", "defense", "counter")),
    )

    normalized: dict[str, Any] = {
        "action": action,
        "source_agent_id": aid,
        "source_cluster_id": src_cluster_id,
        "target_agent_id": t_agent,
        "target_cluster_id": t_cluster,
        "reply_to_seq": eff_reply,
    }
    return normalized, action


def _check_unanimous_convergence(
    conn: sqlite3.Connection,
    session_id: str,
) -> tuple[bool, int | None]:
    active_rows = conn.execute(
        "SELECT agent_id FROM dogfight_fighters WHERE session_id = ? AND combat_status = 'active'",
        (session_id,),
    ).fetchall()
    active_ids = {str(r["agent_id"]) for r in active_rows}
    if len(active_ids) < 2 or _active_factions_count(conn, session_id) < 2:
        return False, None
    ag_rows = conn.execute(
        "SELECT agent_id, proposal_seq FROM dogfight_agreements WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    agreed_map = {str(r["agent_id"]): int(r["proposal_seq"]) for r in ag_rows if str(r["agent_id"]) in active_ids}
    if len(agreed_map) != len(active_ids):
        return False, None
    unique_props = set(agreed_map.values())
    if len(unique_props) != 1:
        return False, None
    return True, next(iter(unique_props))


def _conclude_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    terminal_status: str,
    victor_cluster_id: str = "",
    proposal_seq: int | None = None,
) -> int:
    now = utc_now()
    if terminal_status == "SURRENDER_VICTORY":
        victor_name = victor_cluster_id
        if victor_cluster_id:
            crow = conn.execute(
                "SELECT name FROM clusters WHERE session_id = ? AND cluster_id = ?",
                (session_id, victor_cluster_id),
            ).fetchone()
            if crow:
                victor_name = str(crow["name"])
        body = (
            f"[CONCLUSION · SURRENDER_VICTORY] Last faction standing: {victor_name} ({victor_cluster_id})."
            if victor_cluster_id
            else "[CONCLUSION · SURRENDER_VICTORY] All factions have surrendered."
        )
        combat_meta = {
            "action": "conclusion",
            "terminal_status": terminal_status,
            "victor_cluster_id": victor_cluster_id,
        }
    elif terminal_status == "CONVERGENCE":
        body = f"[CONCLUSION · CONVERGENCE] All remaining active fighters agreed on proposal #{proposal_seq}."
        combat_meta = {
            "action": "conclusion",
            "terminal_status": terminal_status,
            "proposal_seq": proposal_seq,
        }
    else:
        body = f"[CONCLUSION · {terminal_status}] Dogfight stopped."
        combat_meta = {"action": "conclusion", "terminal_status": terminal_status}

    posted = post_message(
        conn,
        session_id=session_id,
        channel="#public",
        author_agent_id="",
        author_kind="system",
        body=body,
        post_type="conclusion",
        metadata={"combat": combat_meta},
    )
    cseq = int(posted["seq"])
    conn.execute(
        """
        UPDATE dogfight_state
        SET terminal_status = ?, victor_cluster_id = ?, proposal_seq = ?,
            conclusion_seq = ?, concluded_at = ?, updated_at = ?
        WHERE session_id = ?
        """,
        (terminal_status, victor_cluster_id or "", proposal_seq, cseq, now, now, session_id),
    )
    conn.execute(
        "UPDATE mentions SET status = 'cancelled' WHERE session_id = ? AND status = 'unread'",
        (session_id,),
    )
    append_event(
        conn,
        session_id,
        "dogfight_concluded",
        {
            "terminal_status": terminal_status,
            "victor_cluster_id": victor_cluster_id or "",
            "proposal_seq": proposal_seq,
            "conclusion_seq": cseq,
        },
    )
    return cseq


def concede_fighter(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    reason: str,
    *,
    caller_agent_id: str,
    reply_to_seq: int | None = None,
) -> dict[str, Any]:
    """Voluntary self-concession for one fighter. Auto-eliminates faction at 0 standing and locks victor atomically."""
    agent_id = _require_self_action(caller_agent_id, agent_id, operation="concession")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("Concession requires a non-empty reason stating which core argument collapsed.")

    with write_transaction(conn):
        if not is_dogfight_session(conn, session_id):
            raise ValueError(f"Session '{session_id}' is not a dogfight session.")
        st = ensure_dogfight_state(conn, session_id)
        if str(st["terminal_status"]) != "IN_PROGRESS":
            raise ValueError(f"DOGFIGHT_CONCLUDED: Session already concluded ({st['terminal_status']}).")

        frow = conn.execute(
            "SELECT * FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        ).fetchone()
        if not frow:
            raise ValueError(f"Fighter '{agent_id}' is not registered in dogfight session '{session_id}'.")
        if str(frow["combat_status"]) != "active":
            raise ValueError(f"FIGHTER_ALREADY_SURRENDERED: Fighter '{agent_id}' already conceded at #{frow['conceded_seq']}.")

        seal_dogfight_roster_if_needed(conn, session_id, require_two_factions=True)

        eff_reply: int | None = int(reply_to_seq) if reply_to_seq is not None else None
        if eff_reply is not None:
            rrow = conn.execute(
                "SELECT seq, channel FROM posts WHERE session_id = ? AND seq = ?",
                (session_id, eff_reply),
            ).fetchone()
            if not rrow or str(rrow["channel"] or "").lower() not in ("#public", "#main", "#arena"):
                raise ValueError(f"reply_to_seq #{eff_reply} does not reference a visible #public post in this session.")

        cid = str(frow["cluster_id"])
        now = utc_now()
        surrender_meta = {
            "action": "surrender",
            "source_agent_id": agent_id,
            "source_cluster_id": cid,
            "target_agent_id": "",
            "target_cluster_id": "",
            "reply_to_seq": eff_reply,
            "reason": clean_reason,
        }
        posted = post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=agent_id,
            author_kind="agent",
            body=f"[굴복] {clean_reason}",
            post_type="surrender",
            reply_to_seq=eff_reply,
            metadata={"combat": surrender_meta},
        )
        pseq = int(posted["seq"])

        conn.execute(
            """
            UPDATE dogfight_fighters
            SET combat_status = 'surrendered', conceded_seq = ?, conceded_reason = ?,
                surrendered_at = ?, updated_at = ?
            WHERE session_id = ? AND agent_id = ?
            """,
            (pseq, clean_reason, now, now, session_id, agent_id),
        )
        conn.execute(
            "UPDATE agents SET status = 'eliminated', updated_at = ? WHERE session_id = ? AND agent_id = ?",
            (now, session_id, agent_id),
        )
        conn.execute(
            "UPDATE mentions SET status = 'cancelled' WHERE session_id = ? AND target_agent_id = ? AND status = 'unread'",
            (session_id, agent_id),
        )
        conn.execute(
            "DELETE FROM dogfight_agreements WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        )
        append_event(
            conn,
            session_id,
            "dogfight_fighter_conceded",
            {
                "agent_id": agent_id,
                "cluster_id": cid,
                "conceded_seq": pseq,
                "reply_to_seq": eff_reply,
                "reason": clean_reason,
            },
        )

        # Check remaining standing fighters in this faction.
        rem_in_cluster = int(
            conn.execute(
                """
                SELECT COUNT(*) AS c FROM dogfight_fighters
                WHERE session_id = ? AND cluster_id = ? AND combat_status = 'active'
                """,
                (session_id, cid),
            ).fetchone()["c"]
        )
        faction_eliminated = False
        elimination_seq: int | None = None
        conclusion_seq: int | None = None

        if rem_in_cluster == 0:
            faction_eliminated = True
            crow = conn.execute(
                "SELECT name FROM clusters WHERE session_id = ? AND cluster_id = ?",
                (session_id, cid),
            ).fetchone()
            cname = str(crow["name"]) if crow else cid
            conn.execute(
                "UPDATE clusters SET status = 'annihilated', updated_at = ? WHERE session_id = ? AND cluster_id = ?",
                (now, session_id, cid),
            )
            elim_post = post_message(
                conn,
                session_id=session_id,
                channel="#public",
                author_agent_id="",
                author_kind="system",
                body=f"[ELIMINATED] Faction {cname} ({cid}) has 0 fighters standing and is OUT.",
                post_type="elimination",
                metadata={"combat": {"action": "elimination", "target_cluster_id": cid, "trigger_seq": pseq}},
            )
            elimination_seq = int(elim_post["seq"])
            all_cls_agents = [
                str(r["agent_id"])
                for r in conn.execute(
                    "SELECT agent_id FROM dogfight_fighters WHERE session_id = ? AND cluster_id = ?",
                    (session_id, cid),
                ).fetchall()
            ]
            append_event(
                conn,
                session_id,
                "dogfight_faction_eliminated",
                {"cluster_id": cid, "name": cname, "trigger_seq": pseq, "elimination_seq": elimination_seq},
            )
            append_event(
                conn,
                session_id,
                "cluster_annihilated",
                {
                    "cluster_id": cid,
                    "eliminated_agents": all_cls_agents,
                    "reason": "voluntary_surrender",
                    "post_seq": elimination_seq,
                },
            )

        active_factions_rows = conn.execute(
            """
            SELECT DISTINCT cluster_id FROM dogfight_fighters
            WHERE session_id = ? AND combat_status = 'active'
            ORDER BY cluster_id ASC
            """,
            (session_id,),
        ).fetchall()
        active_faction_ids = [str(r["cluster_id"]) for r in active_factions_rows]

        if len(active_faction_ids) <= 1:
            victor_cid = active_faction_ids[0] if active_faction_ids else ""
            conclusion_seq = _conclude_session(
                conn,
                session_id,
                terminal_status="SURRENDER_VICTORY",
                victor_cluster_id=victor_cid,
            )
        else:
            conv_ok, conv_prop = _check_unanimous_convergence(conn, session_id)
            if conv_ok and conv_prop is not None:
                conclusion_seq = _conclude_session(
                    conn,
                    session_id,
                    terminal_status="CONVERGENCE",
                    proposal_seq=conv_prop,
                )

    summary = verify_dogfight(conn, session_id)
    return {
        "agent_id": agent_id,
        "cluster_id": cid,
        "conceded_seq": pseq,
        "faction_eliminated": faction_eliminated,
        "elimination_seq": elimination_seq,
        "conclusion_seq": conclusion_seq,
        "verification": summary,
    }


def agree_proposal(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    proposal_seq: int | None,
    *,
    caller_agent_id: str,
    withdraw: bool = False,
) -> dict[str, Any]:
    """Record or withdraw explicit acceptance of a specific public proposal post."""
    agent_id = _require_self_action(caller_agent_id, agent_id, operation="agreement")

    with write_transaction(conn):
        if not is_dogfight_session(conn, session_id):
            raise ValueError(f"Session '{session_id}' is not a dogfight session.")
        st = ensure_dogfight_state(conn, session_id)
        if str(st["terminal_status"]) != "IN_PROGRESS":
            raise ValueError(f"DOGFIGHT_CONCLUDED: Session already concluded ({st['terminal_status']}).")

        frow = conn.execute(
            "SELECT * FROM dogfight_fighters WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        ).fetchone()
        if not frow:
            raise ValueError(f"Fighter '{agent_id}' is not registered in dogfight session '{session_id}'.")
        if str(frow["combat_status"]) != "active":
            raise ValueError("FIGHTER_ALREADY_SURRENDERED: Surrendered fighters cannot agree on proposals.")

        cid = str(frow["cluster_id"])
        now = utc_now()

        if withdraw:
            existing = conn.execute(
                "SELECT proposal_seq FROM dogfight_agreements WHERE session_id = ? AND agent_id = ?",
                (session_id, agent_id),
            ).fetchone()
            if not existing:
                raise ValueError(f"NO_ACTIVE_AGREEMENT: Fighter '{agent_id}' has no active agreement to withdraw.")
            if proposal_seq is not None and int(existing["proposal_seq"]) != int(proposal_seq):
                raise ValueError(f"PROPOSAL_MISMATCH: active agreement is for #{existing['proposal_seq']}, not #{int(proposal_seq)}.")
            conn.execute(
                "DELETE FROM dogfight_agreements WHERE session_id = ? AND agent_id = ? AND proposal_seq = ?",
                (session_id, agent_id, existing["proposal_seq"]),
            )
            append_event(
                conn,
                session_id,
                "dogfight_agreement_updated",
                {"agent_id": agent_id, "cluster_id": cid, "proposal_seq": None, "withdrawn": True},
            )
            return {
                "agent_id": agent_id,
                "withdrawn": True,
                "conclusion_seq": None,
                "verification": verify_dogfight(conn, session_id),
            }

        if proposal_seq is None:
            raise ValueError("proposal_seq is required to agree.")
        pseq = int(proposal_seq)
        prow = conn.execute(
            "SELECT seq, channel, post_type, metadata_json FROM posts WHERE session_id = ? AND seq = ?",
            (session_id, pseq),
        ).fetchone()
        if not prow or str(prow["channel"] or "").lower() not in ("#public", "#main", "#arena"):
            raise ValueError(f"proposal_seq #{pseq} does not reference a visible #public post in this session.")
        post_type = str(prow["post_type"] or "").strip().lower()
        try:
            meta_obj = json.loads(str(prow["metadata_json"] or "{}"))
        except Exception:
            meta_obj = {}
        combat_obj = meta_obj.get("combat") if isinstance(meta_obj, dict) else None
        combat_action = str(combat_obj.get("action") or "").strip().lower() if isinstance(combat_obj, dict) else ""
        if post_type != "proposal" or combat_action != "proposal":
            raise ValueError(
                f"NOT_A_DOGFIGHT_PROPOSAL: Post #{pseq} (type={post_type or 'unknown'}, action={combat_action or 'none'}) "
                "is not an explicit validated proposal (combat.action='proposal')."
            )
        min_start_row = conn.execute(
            "SELECT COALESCE(MIN(roster_start_seq), 0) AS m FROM dogfight_fighters WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if min_start_row and pseq <= int(min_start_row["m"] or 0):
            raise ValueError(
                f"NOT_A_DOGFIGHT_PROPOSAL: Post #{pseq} predates the current fight generation (boundary #{int(min_start_row['m'] or 0)})."
            )

        existing = conn.execute(
            "SELECT proposal_seq FROM dogfight_agreements WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        ).fetchone()
        if existing and int(existing["proposal_seq"]) == pseq:
            return {
                "agent_id": agent_id, "proposal_seq": pseq, "changed": False, "already_agreed": True,
                "conclusion_seq": None, "verification": verify_dogfight(conn, session_id),
            }

        seal_dogfight_roster_if_needed(conn, session_id, require_two_factions=True)

        conn.execute(
            """
            INSERT INTO dogfight_agreements (session_id, agent_id, proposal_seq, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id, agent_id)
            DO UPDATE SET proposal_seq = excluded.proposal_seq, created_at = excluded.created_at
            """,
            (session_id, agent_id, pseq, now),
        )
        post_message(
            conn,
            session_id=session_id,
            channel="#public",
            author_agent_id=agent_id,
            author_kind="agent",
            body=f"[AGREE] Accepts proposal #{pseq}.",
            post_type="agreement",
            reply_to_seq=pseq,
            metadata={
                "combat": {
                    "action": "agreement",
                    "source_agent_id": agent_id,
                    "source_cluster_id": cid,
                    "proposal_seq": pseq,
                }
            },
        )
        append_event(
            conn,
            session_id,
            "dogfight_agreement_updated",
            {"agent_id": agent_id, "cluster_id": cid, "proposal_seq": pseq, "withdrawn": False},
        )

        conclusion_seq: int | None = None
        conv_ok, conv_prop = _check_unanimous_convergence(conn, session_id)
        if conv_ok and conv_prop is not None:
            conclusion_seq = _conclude_session(
                conn,
                session_id,
                terminal_status="CONVERGENCE",
                proposal_seq=conv_prop,
            )

    return {
        "agent_id": agent_id,
        "proposal_seq": pseq,
        "withdrawn": False,
        "conclusion_seq": conclusion_seq,
        "verification": verify_dogfight(conn, session_id),
    }


def mark_dogfight_stopped(conn: sqlite3.Connection, session_id: str) -> None:
    with write_transaction(conn):
        if not is_dogfight_session(conn, session_id):
            return
        st = ensure_dogfight_state(conn, session_id)
        if str(st.get("terminal_status") or "IN_PROGRESS") == "IN_PROGRESS":
            now = utc_now()
            conn.execute(
                "UPDATE dogfight_state SET terminal_status = 'STOPPED', concluded_at = ?, updated_at = ? WHERE session_id = ?",
                (now, now, session_id),
            )
            append_event(conn, session_id, "dogfight_concluded", {"terminal_status": "STOPPED"})


def reset_dogfight_state(conn: sqlite3.Connection, session_id: str) -> None:
    """Atomically restore all Dogfight-owned state and align replay boundary with surviving posts."""
    with write_transaction(conn):
        if not is_dogfight_session(conn, session_id):
            return
        now = utc_now()
        surrendered_rows = conn.execute(
            "SELECT agent_id, cluster_id FROM dogfight_fighters WHERE session_id = ? AND combat_status = 'surrendered'",
            (session_id,),
        ).fetchall()
        fighter_cluster_rows = conn.execute(
            "SELECT DISTINCT cluster_id FROM dogfight_fighters WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        max_seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM posts WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        boundary_seq = int(max_seq_row["m"] or 0) if max_seq_row else 0

        conn.execute("DELETE FROM dogfight_agreements WHERE session_id = ?", (session_id,))

        for sr in surrendered_rows:
            conn.execute(
                """
                UPDATE agents SET status = 'idle', updated_at = ?
                WHERE session_id = ? AND agent_id = ? AND status = 'eliminated'
                """,
                (now, session_id, str(sr["agent_id"])),
            )

        for cr in fighter_cluster_rows:
            conn.execute(
                """
                UPDATE clusters SET status = 'active', updated_at = ?
                WHERE session_id = ? AND cluster_id = ? AND status = 'annihilated'
                """,
                (now, session_id, str(cr["cluster_id"])),
            )

        conn.execute(
            """
            UPDATE dogfight_fighters
            SET combat_status = 'active', roster_start_seq = ?, conceded_seq = NULL,
                conceded_reason = '', surrendered_at = '', updated_at = ?
            WHERE session_id = ?
            """,
            (boundary_seq, now, session_id),
        )
        ensure_dogfight_state(conn, session_id)
        conn.execute(
            """
            UPDATE dogfight_state
            SET roster_sealed = 0, terminal_status = 'IN_PROGRESS', victor_cluster_id = '',
                proposal_seq = NULL, conclusion_seq = NULL, concluded_at = '', updated_at = ?
            WHERE session_id = ?
            """,
            (now, session_id),
        )


def compute_active_proposal_status(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT f.agent_id, f.combat_status, a.provider_id, p.seq
        FROM dogfight_fighters f
        LEFT JOIN agents a USING (session_id, agent_id)
        LEFT JOIN dogfight_agreements d ON d.session_id = f.session_id AND d.agent_id = f.agent_id
          AND f.combat_status = 'active'
        LEFT JOIN posts p ON p.session_id = f.session_id AND p.seq = d.proposal_seq
          AND LOWER(p.post_type) = 'proposal' AND LOWER(p.channel) IN ('#public','#main','#arena')
        WHERE f.session_id = ? ORDER BY f.agent_id
        """, (session_id,),
    )
    active_ids: set[str] = set()
    votes: dict[int, list[str]] = {}
    statuses = []
    providers = {}
    for aid, status, provider, seq in rows:
        statuses.append((aid, status))
        if status == "active":
            active_ids.add(aid)
            providers[aid] = provider
            if seq is not None:
                votes.setdefault(seq, []).append(aid)
    leader = max(votes, key=lambda seq: (len(votes[seq]), seq), default=None)
    return {
        "leading_proposal_seq": leader,
        "pending_voters": sorted(active_ids.difference(votes[leader])) if leader is not None else [],
        "votes_by_seq": votes,
        "active_ids": active_ids,
        "fighter_statuses": tuple(statuses),
        "providers": providers,
    }


def verify_dogfight(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    srow = conn.execute("SELECT session_id, preset, status FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if str(srow["preset"] or "").strip().lower() != DOGFIGHT_PRESET:
        raise ValueError(f"Session '{session_id}' is preset='{srow['preset']}', not 'dogfight'.")

    st = read_dogfight_state(conn, session_id)
    clusters = conn.execute(
        "SELECT cluster_id, name, status FROM clusters WHERE session_id = ? ORDER BY created_at ASC, cluster_id ASC",
        (session_id,),
    ).fetchall()
    f_rows = conn.execute(
        """
        SELECT f.*, a.display_name, a.role
        FROM dogfight_fighters f
        LEFT JOIN agents a ON a.session_id = f.session_id AND a.agent_id = f.agent_id
        WHERE f.session_id = ?
        ORDER BY f.cluster_id ASC, f.agent_id ASC
        """,
        (session_id,),
    ).fetchall()
    ag_rows = conn.execute(
        "SELECT agent_id, proposal_seq, created_at FROM dogfight_agreements WHERE session_id = ? ORDER BY proposal_seq ASC, agent_id ASC",
        (session_id,),
    ).fetchall()

    fighters_by_cluster: dict[str, list[dict[str, Any]]] = {}
    for fr in f_rows:
        fd = dict(fr)
        fighters_by_cluster.setdefault(str(fd["cluster_id"]), []).append(fd)

    agreements_by_prop: dict[str, list[str]] = {}
    for ar in ag_rows:
        key = str(ar["proposal_seq"])
        agreements_by_prop.setdefault(key, []).append(str(ar["agent_id"]))

    victor_cid = str(st.get("victor_cluster_id") or "")
    victor_obj: dict[str, str] | None = None
    factions: list[dict[str, Any]] = []
    active_factions = 0
    active_fighters = 0
    total_fighters = 0

    for cr in clusters:
        cid = str(cr["cluster_id"])
        cname = str(cr["name"])
        flist = fighters_by_cluster.get(cid, [])
        standing = sum(1 for f in flist if str(f["combat_status"]) == "active")
        total = len(flist)
        total_fighters += total
        active_fighters += standing
        if standing > 0:
            active_factions += 1
        c_status = "eliminated" if (str(cr["status"]) == "annihilated" or (total > 0 and standing == 0)) else "active"
        if victor_cid and cid == victor_cid:
            victor_obj = {"cluster_id": cid, "name": cname}
        factions.append(
            {
                "cluster_id": cid,
                "name": cname,
                "status": str(cr["status"]),
                "combat_status": c_status,
                "standing": standing,
                "roster_size": total,
                "fighters": [
                    {
                        "agent_id": str(f["agent_id"]),
                        "display_name": str(f.get("display_name") or f["agent_id"]),
                        "role": str(f.get("role") or "worker"),
                        "combat_status": str(f["combat_status"]),
                        "roster_start_seq": int(f.get("roster_start_seq") or 0),
                        "conceded_seq": int(f["conceded_seq"]) if f.get("conceded_seq") is not None else None,
                        "conceded_reason": str(f.get("conceded_reason") or ""),
                    }
                    for f in flist
                ],
            }
        )

    term_status = str(st.get("terminal_status") or "IN_PROGRESS")
    proposal = compute_active_proposal_status(conn, session_id)
    return {
        "session_id": session_id,
        "leading_proposal_seq": proposal["leading_proposal_seq"],
        "pending_voters": proposal["pending_voters"] if term_status == "IN_PROGRESS" else [],
        "preset": DOGFIGHT_PRESET,
        "status": term_status,
        "terminal": term_status != "IN_PROGRESS",
        "roster_sealed": bool(int(st.get("roster_sealed") or 0)),
        "active_factions": active_factions,
        "total_factions": len(factions),
        "active_fighters": active_fighters,
        "total_fighters": total_fighters,
        "factions": factions,
        "victor": victor_obj,
        "proposal_seq": int(st["proposal_seq"]) if st.get("proposal_seq") is not None else None,
        "conclusion_seq": int(st["conclusion_seq"]) if st.get("conclusion_seq") is not None else None,
        "agreements": agreements_by_prop,
    }


def build_dogfight_snapshot(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    if not session_id or not is_dogfight_session(conn, session_id):
        return None
    summary = verify_dogfight(conn, session_id)
    raw_fighters = [
        {
            "agent_id": str(r["agent_id"]),
            "cluster_id": str(r["cluster_id"]),
            "combat_status": str(r["combat_status"]),
            "roster_start_seq": int(r["roster_start_seq"] or 0),
            "conceded_seq": int(r["conceded_seq"]) if r["conceded_seq"] is not None else None,
            "conceded_reason": str(r["conceded_reason"] or ""),
            "surrendered_at": str(r["surrendered_at"] or ""),
        }
        for r in conn.execute(
            "SELECT * FROM dogfight_fighters WHERE session_id = ? ORDER BY cluster_id, agent_id",
            (session_id,),
        ).fetchall()
    ]
    raw_agreements = [
        dict(r)
        for r in conn.execute(
            "SELECT agent_id, proposal_seq, created_at FROM dogfight_agreements WHERE session_id = ? ORDER BY proposal_seq, agent_id",
            (session_id,),
        ).fetchall()
    ]
    return {
        **summary,
        "fighters": raw_fighters,
        "agreements_list": raw_agreements,
    }

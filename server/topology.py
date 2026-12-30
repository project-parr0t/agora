"""Agora topology & default-deny BoardPolicy engine.

Enforces hierarchical strict board isolation with a single shared #public board:
- #public: shared external exchange for all cross-cluster/cross-team & adversarial posts
- #cluster:<id>: strictly private to active members of that cluster (or explicit board_private_read)
- #team:<id>: strictly private to active members of that team when private_room_enabled=1
  (Cluster Leads do NOT automatically inherit sub-team room read access)
- Unknown/invalid channels: DENIED (default-deny)

User God-view (actor_kind='user') sees all valid boards; Coordinator agents in
adversarial sessions default to board_private_read=False until explicitly granted.
"""
from __future__ import annotations

from collections import Counter
import re
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, json_dumps, json_loads, utc_now

sys.dont_write_bytecode = True

MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_])@(?:(agent|team|cluster|role|faction):([A-Za-z0-9_.:-]+)|(allies|opponents|all))\b",
    re.IGNORECASE,
)
CITATION_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")

ACTIVE_AGENT_STATUSES = ("idle", "working", "waiting")
DEAD_AGENT_STATUSES = ("eliminated", "retired", "killed")


def parse_mentions(body: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m in MENTION_RE.finditer(body or ""):
        if m.group(3):
            kind = m.group(3).lower()
            target = kind
            raw = f"@{kind}"
        else:
            kind = m.group(1).lower()
            target = m.group(2)
            raw = f"@{kind}:{target}"
        key = (kind, target.lower())
        if key not in seen:
            seen.add(key)
            found.append({"kind": kind, "target": target, "raw": raw})
    return found


def parse_citations(body: str) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for m in CITATION_RE.finditer(body or ""):
        seq = int(m.group(1))
        if seq not in seen:
            seen.add(seq)
            out.append(seq)
    return out


# ---------------------------------------------------------------------------
# Centralized default-deny BoardPolicy
# ---------------------------------------------------------------------------

def resolve_channel(conn: sqlite3.Connection, session_id: str, channel: str) -> dict[str, Any]:
    """Normalize and classify a channel strictly within session_id."""
    raw = (channel or "").strip()
    if not raw:
        raw = "#public"
    if not raw.startswith("#"):
        raw = "#" + raw
    low = raw.lower()

    if low in ("#public", "#main"):
        return {
            "kind": "public",
            "canonical": "#public",
            "visibility_scope": "public",
            "public": True,
            "private": False,
        }
    if low == "#arena":
        # Legacy physical #arena rows remain readable as public; new writes target #public.
        return {
            "kind": "public_legacy_arena",
            "canonical": "#arena",
            "visibility_scope": "public",
            "public": True,
            "private": False,
        }
    if low.startswith("#cluster:"):
        target = raw.split(":", 1)[1].strip()
        if not target:
            return {"kind": "invalid", "canonical": raw, "visibility_scope": "invalid", "public": False, "private": True}
        crow = conn.execute(
            """
            SELECT cluster_id, name FROM clusters
            WHERE session_id = ? AND (cluster_id = ? OR LOWER(name) = LOWER(?))
            LIMIT 1
            """,
            (session_id, target, target),
        ).fetchone()
        if not crow:
            return {"kind": "invalid", "canonical": raw, "visibility_scope": "invalid", "public": False, "private": True}
        cid = str(crow["cluster_id"])
        return {
            "kind": "cluster",
            "canonical": f"#cluster:{cid}",
            "cluster_id": cid,
            "cluster_name": str(crow["name"]),
            "visibility_scope": f"cluster:{cid}",
            "public": False,
            "private": True,
        }
    if low.startswith("#team:"):
        target = raw.split(":", 1)[1].strip()
        if not target:
            return {"kind": "invalid", "canonical": raw, "visibility_scope": "invalid", "public": False, "private": True}
        trow = conn.execute(
            """
            SELECT team_id, name, cluster_id, private_room_enabled FROM teams
            WHERE session_id = ? AND (team_id = ? OR LOWER(name) = LOWER(?))
            LIMIT 1
            """,
            (session_id, target, target),
        ).fetchone()
        if not trow:
            return {"kind": "invalid", "canonical": raw, "visibility_scope": "invalid", "public": False, "private": True}
        tid = str(trow["team_id"])
        is_priv = bool(int(trow["private_room_enabled"]))
        return {
            "kind": "team",
            "canonical": f"#team:{tid}",
            "team_id": tid,
            "team_name": str(trow["name"]),
            "cluster_id": str(trow["cluster_id"] or ""),
            "visibility_scope": f"team:{tid}" if is_priv else "public",
            "public": not is_priv,
            "private": is_priv,
        }
    return {"kind": "invalid", "canonical": raw, "visibility_scope": "invalid", "public": False, "private": True}


def authorize_channel_access(
    conn: sqlite3.Connection,
    session_id: str,
    actor_agent_id: str,
    actor_kind: str,
    channel: str,
    action: str = "read",
) -> tuple[bool, str, dict[str, Any]]:
    """Default-deny BoardPolicy check for read and write on any channel."""
    info = resolve_channel(conn, session_id, channel)
    kind = info["kind"]
    act_kind = (actor_kind or "agent").strip().lower()

    if kind == "invalid":
        return False, f"Unknown or invalid channel '{channel}'.", info

    if act_kind in ("user", "system"):
        return True, "ok", info

    aid = (actor_agent_id or "").strip()
    if not aid:
        return False, "Agent channel access requires a valid agent_id.", info

    arow = conn.execute(
        "SELECT agent_id, role, cluster_id, team_id, status FROM agents WHERE agent_id = ? AND session_id = ?",
        (aid, session_id),
    ).fetchone()
    if not arow:
        return False, f"Agent '{aid}' is not registered in session '{session_id}'.", info

    if kind in ("public", "public_legacy_arena"):
        return True, "ok", info

    from .permissions import resolve_effective_permissions

    eff_perms = resolve_effective_permissions(conn, aid)["effective"]
    has_priv_read = bool(eff_perms.get("board_private_read", False))

    if kind == "cluster":
        if str(arow["cluster_id"] or "") == info["cluster_id"]:
            return True, "ok", info
        if action == "read" and has_priv_read:
            return True, "ok_board_private_read", info
        return (
            False,
            f"Agent '{aid}' cannot {action} private cluster board '{info['canonical']}'. Use #public for cross-cluster exchange.",
            info,
        )

    if kind == "team":
        if not info["private"]:
            return True, "ok", info
        if str(arow["team_id"] or "") == info["team_id"]:
            return True, "ok", info
        if action == "read" and has_priv_read:
            return True, "ok_board_private_read", info
        return (
            False,
            f"Agent '{aid}' cannot {action} private team board '{info['canonical']}'. Use #cluster or #public for external exchange.",
            info,
        )

    return False, f"Access denied to channel '{channel}'.", info


def can_agent_view_channel(
    conn: sqlite3.Connection,
    session_id: str,
    viewer_agent_id: str,
    channel: str,
) -> bool:
    """Compatibility helper returning True iff viewer may read channel.

    Empty viewer_agent_id is treated as human User God-view (e.g. UI/app reads).
    Non-empty viewer_agent_id is strictly enforced by BoardPolicy.
    """
    viewer = (viewer_agent_id or "").strip()
    if not viewer:
        ok, _, _ = authorize_channel_access(conn, session_id, "", "user", channel, action="read")
        return ok
    ok, _, _ = authorize_channel_access(conn, session_id, viewer, "agent", channel, action="read")
    return ok


def _active_agents_in_cluster(
    conn: sqlite3.Connection,
    session_id: str,
    cluster_ref: str,
    cache: dict[str, Any] | None = None,
) -> list[sqlite3.Row]:
    ckey = f"cls:{cluster_ref.lower()}"
    if cache is not None and ckey in cache:
        return cache[ckey]
    crow = conn.execute(
        """
        SELECT * FROM clusters
        WHERE session_id = ? AND (cluster_id = ? OR LOWER(name) = LOWER(?))
        LIMIT 1
        """,
        (session_id, cluster_ref, cluster_ref),
    ).fetchone()
    if not crow or crow["status"] == "annihilated":
        result: list[sqlite3.Row] = []
        if cache is not None:
            cache[ckey] = result
        return result
    cid = str(crow["cluster_id"])
    dispatch = str(crow["dispatch_policy"] or "lead_only")
    rows = conn.execute(
        """
        SELECT * FROM agents
        WHERE session_id = ? AND cluster_id = ? AND status IN ('idle','working','waiting')
        ORDER BY CASE WHEN agent_id = ? THEN 0 WHEN role = 'cluster_lead' THEN 1 WHEN role = 'team_lead' THEN 2 ELSE 3 END,
                 last_woken_at ASC, agent_id ASC
        """,
        (session_id, cid, crow["lead_agent_id"] or ""),
    ).fetchall()
    if not rows:
        result = []
    elif dispatch == "lead_only":
        lead = [r for r in rows if r["agent_id"] == crow["lead_agent_id"] or r["role"] == "cluster_lead"]
        result = [lead[0]] if lead else [rows[0]]
    elif dispatch == "all_leads":
        leads = [r for r in rows if r["agent_id"] == crow["lead_agent_id"] or r["role"] in ("cluster_lead", "team_lead")]
        result = leads or [rows[0]]
    else:
        result = list(rows)
    if cache is not None:
        cache[ckey] = result
    return result


def _active_agents_in_team(
    conn: sqlite3.Connection,
    session_id: str,
    team_ref: str,
    cache: dict[str, Any] | None = None,
) -> list[sqlite3.Row]:
    tkey = f"tm:{team_ref.lower()}"
    if cache is not None and tkey in cache:
        return cache[tkey]
    trow = conn.execute(
        """
        SELECT * FROM teams
        WHERE session_id = ? AND (team_id = ? OR LOWER(name) = LOWER(?))
        LIMIT 1
        """,
        (session_id, team_ref, team_ref),
    ).fetchone()
    if not trow or trow["status"] == "dissolved":
        result: list[sqlite3.Row] = []
        if cache is not None:
            cache[tkey] = result
        return result
    tid = str(trow["team_id"])
    policy = str(trow["mention_policy"] or "all")
    quorum_k = max(1, int(trow["quorum_k"] or 2))
    rows = conn.execute(
        """
        SELECT * FROM agents
        WHERE session_id = ? AND team_id = ? AND status IN ('idle','working','waiting')
        ORDER BY CASE WHEN agent_id = ? THEN 0 WHEN role = 'team_lead' THEN 1 ELSE 2 END,
                 CASE WHEN status IN ('idle','waiting') THEN 0 ELSE 1 END,
                 last_woken_at ASC, agent_id ASC
        """,
        (session_id, tid, trow["lead_agent_id"] or ""),
    ).fetchall()
    if not rows:
        result = []
    elif policy == "lead_only":
        leads = [r for r in rows if r["agent_id"] == trow["lead_agent_id"] or r["role"] == "team_lead"]
        result = [leads[0]] if leads else [rows[0]]
    elif policy == "idle_only":
        idle = [r for r in rows if r["status"] in ("idle", "waiting")]
        result = idle or [rows[0]]
    elif policy == "quorum_k":
        result = list(rows[:quorum_k])
    else:
        result = list(rows)
    if cache is not None:
        cache[tkey] = result
    return result


def resolve_mentions_to_agents(
    conn: sqlite3.Connection,
    session_id: str,
    author_agent_id: str,
    parsed_mentions: list[dict[str, str]],
    max_mentions_per_post: int = 6,
    allow_all_mention: bool = False,
    *,
    channel: str = "#public",
    enforce_channel_scope: bool = True,
) -> tuple[list[dict[str, str]], bool]:
    author_cluster_id = ""
    if author_agent_id:
        arow = conn.execute(
            "SELECT cluster_id, role FROM agents WHERE agent_id = ? AND session_id = ?",
            (author_agent_id, session_id),
        ).fetchone()
        if arow:
            author_cluster_id = str(arow["cluster_id"] or "")
            if arow["role"] in ("coordinator", "arbiter"):
                allow_all_mention = True

    chan_info = resolve_channel(conn, session_id, channel)
    is_private_chan = bool(chan_info.get("private")) and chan_info["kind"] in ("cluster", "team")
    lookup_cache: dict[str, Any] = {}

    def _can_recipient_read(target_aid: str) -> bool:
        if not is_private_chan:
            return True
        ok, _, _ = authorize_channel_access(conn, session_id, target_aid, "agent", chan_info["canonical"], action="read")
        return ok

    # Pre-check ALL explicit mentions BEFORE truncation so cross-board mentions
    # inside a private channel are ALWAYS rejected cleanly (never silently dropped).
    candidates: list[tuple[sqlite3.Row, str, str]] = []
    for m in parsed_mentions:
        kind = m["kind"]
        target = m["target"]
        raw = m["raw"]

        if kind == "agent":
            row = conn.execute(
                """
                SELECT * FROM agents
                WHERE session_id = ? AND (agent_id = ? OR LOWER(display_name) = LOWER(?))
                LIMIT 1
                """,
                (session_id, target, target),
            ).fetchone()
            if row:
                if enforce_channel_scope and is_private_chan and not _can_recipient_read(str(row["agent_id"])):
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} cannot access private board {chan_info['canonical']}. Post in #public instead."
                    )
                candidates.append((row, raw, "agent"))

        elif kind == "team":
            trow = conn.execute(
                "SELECT team_id, private_room_enabled FROM teams WHERE session_id = ? AND (team_id = ? OR LOWER(name) = LOWER(?)) LIMIT 1",
                (session_id, target, target),
            ).fetchone()
            if enforce_channel_scope and is_private_chan and trow:
                if chan_info["kind"] == "team" and str(trow["team_id"]) != chan_info["team_id"]:
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} cannot access private board {chan_info['canonical']}. Post in #public instead."
                    )
            rows = _active_agents_in_team(conn, session_id, target, lookup_cache)
            for r in rows:
                if enforce_channel_scope and is_private_chan and not _can_recipient_read(str(r["agent_id"])):
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} includes member outside private board {chan_info['canonical']}. Post in #public instead."
                    )
                candidates.append((r, raw, "team"))

        elif kind in ("cluster", "faction"):
            crow = conn.execute(
                "SELECT cluster_id FROM clusters WHERE session_id = ? AND (cluster_id = ? OR LOWER(name) = LOWER(?)) LIMIT 1",
                (session_id, target, target),
            ).fetchone()
            if enforce_channel_scope and is_private_chan and crow:
                if chan_info["kind"] == "cluster" and str(crow["cluster_id"]) != chan_info["cluster_id"]:
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} cannot access private board {chan_info['canonical']}. Post in #public instead."
                    )
                if chan_info["kind"] == "team":
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} targets cluster outside private team board {chan_info['canonical']}. Post in #public instead."
                    )
            rows = _active_agents_in_cluster(conn, session_id, target, lookup_cache)
            for r in rows:
                if enforce_channel_scope and is_private_chan and not _can_recipient_read(str(r["agent_id"])):
                    raise PermissionError(
                        f"CROSS_BOARD_MENTION_BLOCKED: {raw} includes member outside private board {chan_info['canonical']}. Post in #public instead."
                    )
                candidates.append((r, raw, kind))

        elif kind == "role":
            rows = conn.execute(
                """
                SELECT * FROM agents
                WHERE session_id = ? AND LOWER(role) = LOWER(?) AND status IN ('idle','working','waiting')
                ORDER BY last_woken_at ASC, agent_id ASC
                """,
                (session_id, target),
            ).fetchall()
            for r in rows:
                if is_private_chan and not _can_recipient_read(str(r["agent_id"])):
                    if enforce_channel_scope:
                        raise PermissionError(
                            f"CROSS_BOARD_MENTION_BLOCKED: {raw} includes agent '{r['agent_id']}' outside private board {chan_info['canonical']}. Post in #public instead."
                        )
                    continue
                candidates.append((r, raw, "role"))

        elif kind in ("allies", "opponents") and author_cluster_id:
            if enforce_channel_scope and is_private_chan:
                raise PermissionError(
                    f"CROSS_BOARD_MENTION_BLOCKED: {raw} cannot be used inside private board {chan_info['canonical']}. Post in #public instead."
                )
            rel_filter = ("allied", "collaborative") if kind == "allies" else ("hostile", "rival")
            placeholders = ",".join("?" for _ in rel_filter)
            rel_rows = conn.execute(
                f"""
                SELECT target_cluster_id FROM cluster_relations
                WHERE session_id = ? AND source_cluster_id = ? AND relation IN ({placeholders})
                """,
                (session_id, author_cluster_id, *rel_filter),
            ).fetchall()
            for rr in rel_rows:
                for ag in _active_agents_in_cluster(conn, session_id, str(rr["target_cluster_id"]), lookup_cache):
                    candidates.append((ag, raw, kind))

        elif kind == "all" and allow_all_mention:
            rows = conn.execute(
                """
                SELECT * FROM agents
                WHERE session_id = ? AND status IN ('idle','working','waiting')
                ORDER BY last_woken_at ASC, agent_id ASC
                """,
                (session_id,),
            ).fetchall()
            for r in rows:
                # Inside a private room, @all scopes strictly to authorized members of that room.
                if is_private_chan and not _can_recipient_read(str(r["agent_id"])):
                    continue
                candidates.append((r, raw, "all"))

    resolved: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    truncated = False
    for agent_row, raw_token, kind in candidates:
        aid = str(agent_row["agent_id"])
        if aid == author_agent_id or aid in seen_targets:
            continue
        if agent_row["status"] in DEAD_AGENT_STATUSES:
            continue
        if len(resolved) >= max_mentions_per_post and kind != "all":
            truncated = True
            continue
        if len(resolved) >= max(max_mentions_per_post * 2, 16):
            truncated = True
            continue
        seen_targets.add(aid)
        resolved.append({"target_agent_id": aid, "raw_token": raw_token, "mention_kind": kind})

    return resolved, truncated


def post_message(
    conn: sqlite3.Connection,
    session_id: str,
    channel: str,
    author_agent_id: str,
    author_kind: str,
    body: str,
    post_type: str = "message",
    reply_to_seq: int | None = None,
    metadata: dict[str, Any] | None = None,
    author_display: str = "",
) -> dict[str, Any]:
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    if srow["status"] == "closed" and author_kind != "system":
        raise ValueError(f"Session {session_id} is closed (read-only).")

    # Enforce default-deny BoardPolicy on write BEFORE inserting or routing mentions.
    can_write, deny_reason, chan_info = authorize_channel_access(
        conn, session_id, author_agent_id, author_kind, channel or "#public", action="write"
    )
    if not can_write:
        raise PermissionError(f"PERMISSION_DENIED: {deny_reason}")
    eff_channel = str(chan_info["canonical"])
    if chan_info["kind"] == "public_legacy_arena" and author_kind != "system":
        # New external/adversarial posts consolidate onto #public (Arena is a filtered view).
        eff_channel = "#public"
        chan_info = resolve_channel(conn, session_id, eff_channel)

    # Reject cross-board reply references that would bridge a private board into a wider/different scope.
    if reply_to_seq is not None and author_kind != "system":
        parent = conn.execute(
            "SELECT channel FROM posts WHERE session_id = ? AND seq = ?",
            (session_id, int(reply_to_seq)),
        ).fetchone()
        if parent:
            p_info = resolve_channel(conn, session_id, str(parent["channel"]))
            if p_info.get("private") and p_info["canonical"] != eff_channel:
                raise PermissionError(
                    f"CROSS_BOARD_CITATION_BLOCKED: cannot reply to private board post #{reply_to_seq} "
                    f"({p_info['canonical']}) from {eff_channel}. Publish explicit evidence in #public instead."
                )

    if not author_display:
        if author_kind == "user":
            author_display = "User"
        elif author_kind == "system":
            author_display = "Agora System"
        elif author_agent_id:
            arow = conn.execute("SELECT display_name FROM agents WHERE agent_id = ?", (author_agent_id,)).fetchone()
            author_display = str(arow["display_name"]) if arow else author_agent_id
        else:
            author_display = author_kind.title()

    citations = parse_citations(body)
    parsed_mentions = parse_mentions(body)
    allow_all = author_kind in ("user", "system")
    eff_perms: dict[str, Any] | None = None
    if author_agent_id and author_kind not in ("user", "system"):
        exists_agent = conn.execute(
            "SELECT 1 FROM agents WHERE agent_id = ? AND session_id = ?",
            (author_agent_id, session_id),
        ).fetchone()
        if exists_agent:
            from .permissions import resolve_effective_permissions

            eff_perms = resolve_effective_permissions(conn, author_agent_id)["effective"]
            if not eff_perms.get("board_post", True):
                raise PermissionError(f"PERMISSION_DENIED: board_post revoked for agent {author_agent_id}")
            allow_all = bool(eff_perms.get("board_mention_all"))

    resolved_mentions, mentions_truncated = resolve_mentions_to_agents(
        conn,
        session_id,
        author_agent_id,
        parsed_mentions,
        max_mentions_per_post=int(srow["max_mentions_per_post"] or 6),
        allow_all_mention=allow_all,
        channel=eff_channel,
        enforce_channel_scope=(author_kind != "system"),
    )

    if eff_perms is not None:
        has_team_mention = (
            any(m["mention_kind"] == "team" for m in resolved_mentions)
            or any(m["kind"] == "team" for m in parsed_mentions)
        )
        if has_team_mention and not eff_perms.get("board_mention_team", True):
            raise PermissionError(f"PERMISSION_DENIED: board_mention_team revoked for agent {author_agent_id}")
        has_cluster_mention = (
            any(m["mention_kind"] == "cluster" for m in resolved_mentions)
            or any(m["kind"] == "cluster" for m in parsed_mentions)
        )
        if has_cluster_mention and not eff_perms.get("board_mention_cluster", True):
            raise PermissionError(f"PERMISSION_DENIED: board_mention_cluster revoked for agent {author_agent_id}")

    now = utc_now()
    meta = dict(metadata or {})
    meta["visibility_scope"] = chan_info["visibility_scope"]
    if mentions_truncated:
        meta["mentions_truncated"] = True

    cur = conn.execute(
        """
        INSERT INTO posts
            (session_id, channel, author_agent_id, author_kind, author_display, post_type,
             reply_to_seq, body, citations_json, metadata_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            eff_channel,
            author_agent_id or "",
            author_kind,
            author_display,
            post_type,
            reply_to_seq,
            body,
            json_dumps(citations),
            json_dumps(meta),
            now,
        ),
    )
    seq = int(cur.lastrowid)

    for m in resolved_mentions:
        conn.execute(
            """
            INSERT INTO mentions (session_id, post_seq, target_agent_id, raw_token, mention_kind, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'unread', ?)
            """,
            (session_id, seq, m["target_agent_id"], m["raw_token"], m["mention_kind"], now),
        )

    if author_agent_id:
        conn.execute(
            "UPDATE agents SET last_active_at = ?, updated_at = ? WHERE agent_id = ?",
            (now, now, author_agent_id),
        )
    conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (now, session_id))

    event_seq = append_event(
        conn,
        session_id,
        "post_created",
        {
            "seq": seq,
            "channel": eff_channel,
            "visibility_scope": chan_info["visibility_scope"],
            "author_agent_id": author_agent_id,
            "author_kind": author_kind,
            "author_display": author_display,
            "post_type": post_type,
            "mentions": resolved_mentions,
            "body_preview": body[:160],
            **({"combat": meta["combat"]} if isinstance(meta.get("combat"), dict) else {}),
        },
    )
    return {
        "seq": seq,
        "event_seq": event_seq,
        "channel": eff_channel,
        "visibility_scope": chan_info["visibility_scope"],
        "author_agent_id": author_agent_id,
        "author_display": author_display,
        "post_type": post_type,
        "citations": citations,
        "mentions": resolved_mentions,
        "mentions_truncated": mentions_truncated,
        "created_at": now,
    }


def detect_ping_pong(conn: sqlite3.Connection, session_id: str, window: int = 12) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT author_agent_id FROM posts
        WHERE session_id = ? AND author_agent_id != '' AND post_type = 'message'
        ORDER BY seq DESC LIMIT ?
        """,
        (session_id, window),
    ).fetchall()
    authors = [str(r["author_agent_id"]) for r in rows]
    alerts: list[dict[str, Any]] = []
    if len(authors) >= 8:
        counts = Counter(authors)
        top_two = counts.most_common(2)
        if len(top_two) == 2 and (top_two[0][1] + top_two[1][1]) >= 8:
            alerts.append(
                {
                    "kind": "ping_pong_storm",
                    "agents": [top_two[0][0], top_two[1][0]],
                    "count_in_window": top_two[0][1] + top_two[1][1],
                }
            )
    return alerts


def compute_wakeup_plan(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")
    max_concurrent = max(1, int(srow["max_concurrent_active"] or 6))

    working_count = conn.execute(
        "SELECT COUNT(*) AS c FROM agents WHERE session_id = ? AND status = 'working'",
        (session_id,),
    ).fetchone()["c"]
    available_slots = max(0, max_concurrent - int(working_count))

    raw_mentions = conn.execute(
        """
        SELECT m.target_agent_id, m.post_seq, p.channel,
               a.provider_id, a.model_id, a.runtime_handle, a.cluster_id, a.team_id, a.status, a.last_woken_at,
               a.display_name, a.role
        FROM mentions m
        JOIN posts p ON p.seq = m.post_seq AND p.session_id = m.session_id
        JOIN agents a ON a.agent_id = m.target_agent_id
        WHERE m.session_id = ? AND m.status = 'unread' AND a.status IN ('idle','waiting')
        ORDER BY a.last_woken_at ASC, m.post_seq ASC
        """,
        (session_id,),
    ).fetchall()

    # Filter out any mention whose post resides in a channel the target cannot view.
    grouped: dict[str, dict[str, Any]] = {}
    for r in raw_mentions:
        aid = str(r["target_agent_id"])
        if not can_agent_view_channel(conn, session_id, aid, str(r["channel"])):
            continue
        pseq = int(r["post_seq"])
        entry = grouped.get(aid)
        if entry is None:
            grouped[aid] = {
                "target_agent_id": aid,
                "unread_count": 1,
                "first_seq": pseq,
                "last_seq": pseq,
                "provider_id": r["provider_id"],
                "model_id": r["model_id"],
                "runtime_handle": r["runtime_handle"],
                "cluster_id": r["cluster_id"],
                "team_id": r["team_id"],
                "status": r["status"],
                "last_woken_at": r["last_woken_at"],
                "display_name": r["display_name"],
                "role": r["role"],
            }
        else:
            entry["unread_count"] += 1
            entry["first_seq"] = min(entry["first_seq"], pseq)
            entry["last_seq"] = max(entry["last_seq"], pseq)

    # Fair N-way round-robin interleaving across clusters so one loud cluster cannot starve others.
    by_cluster: dict[str, list[dict[str, Any]]] = {}
    for item in grouped.values():
        key = str(item.get("cluster_id") or "_flat")
        by_cluster.setdefault(key, []).append(item)

    interleaved: list[dict[str, Any]] = []
    cluster_keys = sorted(by_cluster.keys())
    while any(by_cluster.values()):
        for ck in cluster_keys:
            if by_cluster[ck]:
                interleaved.append(by_cluster[ck].pop(0))

    selected = interleaved[:available_slots]
    agy_wakeups = [x for x in selected if x["provider_id"] == "agy-native"]
    external_wakeups = [x for x in selected if x["provider_id"] != "agy-native"]

    # In expert_system mode, also emit native wakeups for ready items owned by idle agy-native agents
    # and in_review items when no external reviewer is available.
    if str(srow["preset"] or "").strip().lower() == "expert_system":
        seen_agy = {str(x["target_agent_id"]) for x in agy_wakeups}
        try:
            wi_rows = conn.execute(
                "SELECT work_id, status, owner_agent_id, current_artifact_id FROM work_items "
                "WHERE session_id = ? AND status IN ('ready', 'in_review') ORDER BY priority ASC, created_at ASC, work_id ASC",
                (session_id,),
            ).fetchall()
            idle_native = {
                str(r["agent_id"]): dict(r)
                for r in conn.execute(
                    "SELECT agent_id, provider_id, model_id, runtime_handle, cluster_id, team_id, status, last_woken_at, display_name, role "
                    "FROM agents WHERE session_id = ? AND provider_id = 'agy-native' AND status IN ('idle','waiting')",
                    (session_id,),
                ).fetchall()
            }
            ext_reviewer_exists = bool(
                conn.execute(
                    "SELECT 1 FROM agents WHERE session_id = ? AND provider_id = 'opencodex' "
                    "AND status NOT IN ('eliminated','retired','killed') "
                    "AND LOWER(role) IN ('reviewer','verifier','team_lead','cluster_lead','coordinator','arbiter') LIMIT 1",
                    (session_id,),
                ).fetchone()
            )
            for w in wi_rows:
                st_w = str(w["status"])
                wid = str(w["work_id"])
                oid = str(w["owner_agent_id"] or "")
                if st_w == "ready" and oid in idle_native and oid not in seen_agy:
                    ag = idle_native[oid]
                    agy_wakeups.append(
                        {
                            "target_agent_id": oid,
                            "unread_count": 0,
                            "first_seq": 0,
                            "last_seq": 0,
                            "provider_id": ag["provider_id"],
                            "model_id": ag["model_id"],
                            "runtime_handle": ag["runtime_handle"],
                            "cluster_id": ag["cluster_id"],
                            "team_id": ag["team_id"],
                            "status": ag["status"],
                            "last_woken_at": ag["last_woken_at"],
                            "display_name": ag["display_name"],
                            "role": ag["role"],
                            "reason": "work_ready",
                            "work_id": wid,
                        }
                    )
                    seen_agy.add(oid)
                elif st_w == "in_review" and not ext_reviewer_exists:
                    cur_art = str(w["current_artifact_id"] or "")
                    art_author = ""
                    if cur_art:
                        ar = conn.execute("SELECT author_agent_id FROM artifacts WHERE artifact_id = ?", (cur_art,)).fetchone()
                        art_author = str(ar["author_agent_id"] or "") if ar else ""
                        rev_cnt = conn.execute(
                            "SELECT COUNT(*) AS c FROM reviews WHERE session_id = ? AND work_id = ? AND artifact_id = ?",
                            (session_id, wid, cur_art),
                        ).fetchone()["c"]
                        if int(rev_cnt) > 0:
                            continue
                    picked = next(
                        (
                            aid_n
                            for aid_n, ag_n in sorted(idle_native.items())
                            if str(ag_n["role"] or "").lower() in ("reviewer", "verifier", "team_lead", "cluster_lead", "coordinator")
                            and aid_n != oid
                            and aid_n != art_author
                            and aid_n not in seen_agy
                        ),
                        "",
                    )
                    if picked:
                        ag = idle_native[picked]
                        agy_wakeups.append(
                            {
                                "target_agent_id": picked,
                                "unread_count": 0,
                                "first_seq": 0,
                                "last_seq": 0,
                                "provider_id": ag["provider_id"],
                                "model_id": ag["model_id"],
                                "runtime_handle": ag["runtime_handle"],
                                "cluster_id": ag["cluster_id"],
                                "team_id": ag["team_id"],
                                "status": ag["status"],
                                "last_woken_at": ag["last_woken_at"],
                                "display_name": ag["display_name"],
                                "role": ag["role"],
                                "reason": "work_in_review",
                                "work_id": wid,
                            }
                        )
                        seen_agy.add(picked)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise

    alerts = detect_ping_pong(conn, session_id)

    return {
        "session_id": session_id,
        "max_concurrent_active": max_concurrent,
        "currently_working": int(working_count),
        "available_slots": available_slots,
        "pending_total": len(interleaved),
        "agy_native_wakeups": agy_wakeups,
        "external_wakeups": external_wakeups,
        "alerts": alerts,
    }


def mark_mentions_acknowledged(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str,
    up_to_seq: int | None = None,
    *,
    post_seqs: list[int] | None = None,
    advance_last_read: bool = True,
) -> int:
    now = utc_now()
    if post_seqs is not None:
        uniq = sorted({int(s) for s in post_seqs if s is not None})
        if not uniq:
            return 0
        placeholders = ",".join("?" for _ in uniq)
        cur = conn.execute(
            f"""
            UPDATE mentions SET status = 'read', acknowledged_at = ?
            WHERE session_id = ? AND target_agent_id = ? AND status = 'unread' AND post_seq IN ({placeholders})
            """,
            (now, session_id, agent_id, *uniq),
        )
        if advance_last_read:
            # Only advance last_read_seq when explicitly requested (e.g., unfiltered delivery).
            conn.execute(
                "UPDATE agents SET last_read_seq = MAX(last_read_seq, ?), updated_at = ? WHERE agent_id = ?",
                (max(uniq), now, agent_id),
            )
        return int(cur.rowcount)
    if up_to_seq is not None:
        cur = conn.execute(
            """
            UPDATE mentions SET status = 'read', acknowledged_at = ?
            WHERE session_id = ? AND target_agent_id = ? AND status = 'unread' AND post_seq <= ?
            """,
            (now, session_id, agent_id, up_to_seq),
        )
        if advance_last_read:
            conn.execute(
                "UPDATE agents SET last_read_seq = MAX(last_read_seq, ?), updated_at = ? WHERE agent_id = ?",
                (up_to_seq, now, agent_id),
            )
    else:
        cur = conn.execute(
            """
            UPDATE mentions SET status = 'read', acknowledged_at = ?
            WHERE session_id = ? AND target_agent_id = ? AND status = 'unread'
            """,
            (now, session_id, agent_id),
        )
    return int(cur.rowcount)


def _reachable(graph: dict[str, set[str]], start: str) -> set[str]:
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(graph.get(node, set()) - seen)
    return seen


def verify_nway_panel(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Generalized N-way panel connectivity, verification status, and disposition verifier."""
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")

    clusters = conn.execute(
        "SELECT cluster_id, name, status, verification_status FROM clusters WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    surviving = [dict(c) for c in clusters if c["status"] != "annihilated"]
    eliminated = [dict(c) for c in clusters if c["status"] == "annihilated"]

    if int(srow["allow_adversarial"]) and clusters and len(surviving) <= 1:
        return {
            "status": "ELIMINATION_END",
            "session_id": session_id,
            "surviving_clusters": surviving,
            "eliminated_clusters": eliminated,
            "victor": surviving[0] if surviving else None,
        }

    if len(clusters) >= 2:
        nodes = [str(c["cluster_id"]) for c in surviving]
        agent_to_node = {
            str(r["agent_id"]): str(r["cluster_id"])
            for r in conn.execute(
                "SELECT agent_id, cluster_id FROM agents WHERE session_id = ? AND cluster_id IS NOT NULL",
                (session_id,),
            ).fetchall()
        }
    else:
        ag_rows = conn.execute(
            "SELECT agent_id FROM agents WHERE session_id = ? AND status NOT IN ('eliminated','retired','killed')",
            (session_id,),
        ).fetchall()
        nodes = [str(r["agent_id"]) for r in ag_rows]
        agent_to_node = {n: n for n in nodes}

    if len(nodes) < 2:
        return {
            "status": "INCOMPLETE",
            "reason": "Need at least 2 active nodes/clusters to verify N-way exchange.",
            "active_nodes": nodes,
            "surviving_clusters": surviving,
            "eliminated_clusters": eliminated,
        }

    outgoing: dict[str, set[str]] = {n: set() for n in nodes}
    incoming: dict[str, set[str]] = {n: set() for n in nodes}

    m_rows = conn.execute(
        """
        SELECT p.author_agent_id, m.target_agent_id
        FROM mentions m
        JOIN posts p ON p.seq = m.post_seq AND p.session_id = m.session_id
        WHERE m.session_id = ?
        """,
        (session_id,),
    ).fetchall()
    for r in m_rows:
        src = agent_to_node.get(str(r["author_agent_id"]), "")
        dst = agent_to_node.get(str(r["target_agent_id"]), "")
        if src and dst and src != dst and src in outgoing and dst in outgoing:
            outgoing[src].add(dst)
            incoming[dst].add(src)

    f_rows = conn.execute(
        "SELECT reporter_cluster_id, target_cluster_id FROM findings WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    for r in f_rows:
        src = str(r["reporter_cluster_id"] or "")
        dst = str(r["target_cluster_id"] or "")
        if src in outgoing and dst in outgoing and src != dst:
            outgoing[src].add(dst)
            incoming[dst].add(src)

    start = nodes[0]
    strongly_connected = len(_reachable(outgoing, start)) == len(nodes) and len(_reachable(incoming, start)) == len(nodes)
    open_findings = conn.execute(
        "SELECT COUNT(*) AS c FROM findings WHERE session_id = ? AND status IN ('open','challenged','patch_submitted','retesting')",
        (session_id,),
    ).fetchone()["c"]

    status = "COMPLETE" if (strongly_connected and int(open_findings) == 0) else "INCOMPLETE"
    return {
        "status": status,
        "session_id": session_id,
        "strongly_connected": strongly_connected,
        "node_count": len(nodes),
        "open_findings": int(open_findings),
        "surviving_clusters": surviving,
        "eliminated_clusters": eliminated,
        "edges": {k: sorted(v) for k, v in outgoing.items()},
    }

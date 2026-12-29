"""Agora topology engine: mention routing, channel scopes, wakeup planning, and N-way panel check."""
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


def _active_agents_in_cluster(conn: sqlite3.Connection, session_id: str, cluster_id: str) -> list[sqlite3.Row]:
    crow = conn.execute(
        "SELECT * FROM clusters WHERE cluster_id = ? AND session_id = ?",
        (cluster_id, session_id),
    ).fetchone()
    if not crow or crow["status"] == "annihilated":
        return []
    dispatch = str(crow["dispatch_policy"] or "lead_only")
    rows = conn.execute(
        """
        SELECT * FROM agents
        WHERE session_id = ? AND cluster_id = ? AND status IN ('idle','working','waiting')
        ORDER BY CASE WHEN agent_id = ? THEN 0 WHEN role = 'cluster_lead' THEN 1 WHEN role = 'team_lead' THEN 2 ELSE 3 END,
                 last_woken_at ASC, agent_id ASC
        """,
        (session_id, cluster_id, crow["lead_agent_id"] or ""),
    ).fetchall()
    if not rows:
        return []
    if dispatch == "lead_only":
        lead = [r for r in rows if r["agent_id"] == crow["lead_agent_id"] or r["role"] == "cluster_lead"]
        return [lead[0]] if lead else [rows[0]]
    if dispatch == "all_leads":
        leads = [r for r in rows if r["agent_id"] == crow["lead_agent_id"] or r["role"] in ("cluster_lead", "team_lead")]
        return leads or [rows[0]]
    return list(rows)


def _active_agents_in_team(conn: sqlite3.Connection, session_id: str, team_id: str) -> list[sqlite3.Row]:
    trow = conn.execute(
        "SELECT * FROM teams WHERE team_id = ? AND session_id = ?",
        (team_id, session_id),
    ).fetchone()
    if not trow or trow["status"] == "dissolved":
        return []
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
        (session_id, team_id, trow["lead_agent_id"] or ""),
    ).fetchall()
    if not rows:
        return []
    if policy == "lead_only":
        leads = [r for r in rows if r["agent_id"] == trow["lead_agent_id"] or r["role"] == "team_lead"]
        return [leads[0]] if leads else [rows[0]]
    if policy == "idle_only":
        idle = [r for r in rows if r["status"] in ("idle", "waiting")]
        return idle or [rows[0]]
    if policy == "quorum_k":
        return list(rows[:quorum_k])
    return list(rows)


def resolve_mentions_to_agents(
    conn: sqlite3.Connection,
    session_id: str,
    author_agent_id: str,
    parsed_mentions: list[dict[str, str]],
    max_mentions_per_post: int = 6,
    allow_all_mention: bool = False,
) -> tuple[list[dict[str, str]], bool]:
    author_cluster_id = ""
    if author_agent_id:
        arow = conn.execute(
            "SELECT cluster_id, role FROM agents WHERE agent_id = ?",
            (author_agent_id,),
        ).fetchone()
        if arow:
            author_cluster_id = str(arow["cluster_id"] or "")
            if arow["role"] in ("coordinator", "arbiter"):
                allow_all_mention = True

    resolved: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    truncated = False

    def _add(agent_row: sqlite3.Row, raw_token: str, kind: str) -> None:
        nonlocal truncated
        aid = str(agent_row["agent_id"])
        if aid == author_agent_id or aid in seen_targets:
            return
        if agent_row["status"] in DEAD_AGENT_STATUSES:
            return
        if len(resolved) >= max_mentions_per_post and kind != "all":
            truncated = True
            return
        if len(resolved) >= max(max_mentions_per_post * 2, 16):
            truncated = True
            return
        seen_targets.add(aid)
        resolved.append({"target_agent_id": aid, "raw_token": raw_token, "mention_kind": kind})

    for m in parsed_mentions:
        kind = m["kind"]
        target = m["target"]
        raw = m["raw"]
        if kind == "agent":
            row = conn.execute(
                "SELECT * FROM agents WHERE session_id = ? AND agent_id = ?",
                (session_id, target),
            ).fetchone()
            if row:
                _add(row, raw, "agent")
        elif kind == "team":
            for r in _active_agents_in_team(conn, session_id, target):
                _add(r, raw, "team")
        elif kind in ("cluster", "faction"):
            for r in _active_agents_in_cluster(conn, session_id, target):
                _add(r, raw, kind)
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
                _add(r, raw, "role")
        elif kind in ("allies", "opponents") and author_cluster_id:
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
                for ag in _active_agents_in_cluster(conn, session_id, str(rr["target_cluster_id"])):
                    _add(ag, raw, kind)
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
                _add(r, raw, "all")

    return resolved, truncated


def can_agent_view_channel(
    conn: sqlite3.Connection,
    session_id: str,
    viewer_agent_id: str,
    channel: str,
) -> bool:
    """Return True iff ``viewer_agent_id`` may view posts in ``channel``."""
    ch = (channel or "").strip()
    if not ch.lower().startswith("#team:"):
        return True
    target = ch.split(":", 1)[1].strip()
    if not target:
        return True
    trow = conn.execute(
        """
        SELECT team_id, name, private_room_enabled FROM teams
        WHERE session_id = ? AND (team_id = ? OR LOWER(name) = LOWER(?))
        LIMIT 1
        """,
        (session_id, target, target),
    ).fetchone()
    if not trow or not int(trow["private_room_enabled"]):
        return True
    viewer = (viewer_agent_id or "").strip()
    if not viewer or viewer.lower() == "coordinator":
        return True
    arow = conn.execute(
        "SELECT role, team_id FROM agents WHERE agent_id = ? AND session_id = ?",
        (viewer, session_id),
    ).fetchone()
    if not arow:
        return False
    if str(arow["role"] or "").lower() == "coordinator":
        return True
    return str(arow["team_id"] or "") == str(trow["team_id"])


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

    eff_channel = (channel or "#public").strip()
    if not eff_channel.startswith("#"):
        eff_channel = "#" + eff_channel

    citations = parse_citations(body)
    parsed_mentions = parse_mentions(body)
    allow_all = author_kind in ("user", "system")
    eff_perms: dict[str, Any] | None = None
    if author_agent_id and author_kind not in ("user", "system"):
        exists_agent = conn.execute(
            "SELECT 1 FROM agents WHERE agent_id = ?",
            (author_agent_id,),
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
            "author_agent_id": author_agent_id,
            "author_kind": author_kind,
            "author_display": author_display,
            "post_type": post_type,
            "mentions": resolved_mentions,
            "body_preview": body[:160],
        },
    )
    return {
        "seq": seq,
        "event_seq": event_seq,
        "channel": eff_channel,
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

    pending = conn.execute(
        """
        SELECT m.target_agent_id, COUNT(*) AS unread_count, MIN(m.post_seq) AS first_seq, MAX(m.post_seq) AS last_seq,
               a.provider_id, a.model_id, a.runtime_handle, a.cluster_id, a.team_id, a.status, a.last_woken_at,
               a.display_name, a.role
        FROM mentions m
        JOIN agents a ON a.agent_id = m.target_agent_id
        WHERE m.session_id = ? AND m.status = 'unread' AND a.status IN ('idle','waiting')
        GROUP BY m.target_agent_id
        ORDER BY a.last_woken_at ASC, MIN(m.post_seq) ASC
        """,
        (session_id,),
    ).fetchall()

    # Fair N-way round-robin interleaving across clusters so one loud cluster cannot starve others.
    by_cluster: dict[str, list[dict[str, Any]]] = {}
    for r in pending:
        item = dict(r)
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
) -> int:
    now = utc_now()
    if up_to_seq is not None:
        cur = conn.execute(
            """
            UPDATE mentions SET status = 'read', acknowledged_at = ?
            WHERE session_id = ? AND target_agent_id = ? AND status = 'unread' AND post_seq <= ?
            """,
            (now, session_id, agent_id, up_to_seq),
        )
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
    """Generalized N-way panel connectivity & survival verifier inspired by TWA panel_record.py."""
    srow = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if not srow:
        raise ValueError(f"Session not found: {session_id}")

    clusters = conn.execute(
        "SELECT cluster_id, name, status, integrity_hp, max_integrity_hp FROM clusters WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    surviving = [dict(c) for c in clusters if c["status"] != "annihilated"]
    eliminated = [dict(c) for c in clusters if c["status"] == "annihilated"]

    if int(srow["allow_adversarial"]) and clusters:
        if len(surviving) <= 1:
            return {
                "status": "ELIMINATION_END",
                "session_id": session_id,
                "surviving_clusters": surviving,
                "eliminated_clusters": eliminated,
                "victor": surviving[0] if surviving else None,
            }

    # Check directed cross-cluster (or cross-agent) interaction connectivity.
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
        JOIN posts p ON p.seq = m.post_seq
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

    atk_rows = conn.execute(
        "SELECT attacker_cluster_id, target_cluster_id FROM attacks WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    for r in atk_rows:
        src = str(r["attacker_cluster_id"])
        dst = str(r["target_cluster_id"])
        if src in outgoing and dst in outgoing and src != dst:
            outgoing[src].add(dst)
            incoming[dst].add(src)

    start = nodes[0]
    strongly_connected = len(_reachable(outgoing, start)) == len(nodes) and len(_reachable(incoming, start)) == len(nodes)
    open_attacks = conn.execute(
        "SELECT COUNT(*) AS c FROM attacks WHERE session_id = ? AND status = 'open'",
        (session_id,),
    ).fetchone()["c"]

    if strongly_connected and open_attacks == 0:
        status = "COMPLETE"
    elif int(srow["allow_adversarial"]) and open_attacks > 0:
        status = "INCOMPLETE"
    else:
        status = "INCOMPLETE" if not strongly_connected else "COMPLETE"

    return {
        "status": status,
        "session_id": session_id,
        "strongly_connected": strongly_connected,
        "node_count": len(nodes),
        "open_attacks": int(open_attacks),
        "surviving_clusters": surviving,
        "eliminated_clusters": eliminated,
        "edges": {k: sorted(v) for k, v in outgoing.items()},
    }

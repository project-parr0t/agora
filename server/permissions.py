"""Dynamic permissions engine for Agora (Option B default + Coordinator overrides).

Both AGY Native and external provider workers default to workspace_write=True.
Coordinator can dynamically grant, revoke, set, create custom permissions, or
delete custom permissions per agent, team, or cluster while keeping an immutable
safety floor protecting the Hive SQLite DB, backups, hooks, and reset grants.
"""
from __future__ import annotations

import copy
import re
import sqlite3
import sys
from typing import Any

from .hive_db import append_event, json_dumps, json_loads, utc_now

sys.dont_write_bytecode = True

DEFAULT_PERMISSIONS: dict[str, Any] = {
    "workspace_read": True,
    "workspace_write": True,
    "shell_exec": False,
    "network_access": False,
    "board_post": True,
    "board_private_read": False,
    "board_mention_team": True,
    "board_mention_cluster": True,
    "board_mention_all": False,
    "cluster_attack": False,
    "spawn_subworker": False,
    "custom": {},
}

BUILTIN_PERMISSION_KEYS = frozenset(k for k in DEFAULT_PERMISSIONS if k != "custom")

EXPERT_NON_CODING_ROLES = frozenset(
    {
        "reviewer",
        "verifier",
        "arbiter",
        "researcher",
        "monitor",
        "coordinator",
        "cluster_lead",
        "team_lead",
    }
)

IMMUTABLE_DENIED_TARGETS: tuple[str, ...] = (
    "agora.sqlite3",
    "agora.sqlite3-wal",
    "agora.sqlite3-shm",
    "backups/",
    "hive_reset_grants",
)

CUSTOM_KEY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.:-]{0,63}$")

TARGET_TABLE_MAP = {
    "cluster": ("clusters", "cluster_id"),
    "team": ("teams", "team_id"),
    "agent": ("agents", "agent_id"),
}


class PermissionErrorAgora(ValueError):
    """Raised when a permission operation is invalid or violates safety invariants."""


def _validate_custom_key(key: str) -> str:
    cleaned = key.strip()
    if not CUSTOM_KEY_RE.fullmatch(cleaned):
        raise PermissionErrorAgora(
            f"Invalid custom permission key {key!r}; use letters/digits/_ . : - (max 64 chars)."
        )
    lower = cleaned.lower()
    # Reserve exact/override safety-floor identifiers without blocking benign metadata names.
    reserved_exact = {
        "hive_reset",
        "allow_hive_reset",
        "override_hive_reset",
        "allow_reset_grant",
        "grant_hive_reset",
        "grant_reset_grant",
        "skip_safety_floor",
        "bypass_hook",
        "bypass_approval_gate",
        "bypass_mcp_gate",
        "disable_approval_gate",
        "disable_mcp_gate",
        "tamper_db",
        "disable_safety_floor",
    }
    def _has_distinct_verb_and_target(name: str, verbs: tuple[str, ...], targets: tuple[str, ...]) -> bool:
        for target in targets:
            pat = rf"(?<![a-z0-9]){re.escape(target)}(?![a-z0-9])"
            if not re.search(pat, name):
                continue
            remainder = re.sub(pat, " ", name)
            rem_tokens = {tok for tok in re.split(r"[^a-z0-9]+", remainder) if tok}
            if any(v in rem_tokens for v in verbs):
                return True
        return False

    override_verbs = ("override", "bypass", "disable", "tamper")
    grant_verbs = ("allow", "grant", "skip")
    all_targets = ("hive_reset", "reset_grant", "hook", "sqlite", "db", "safety_floor", "approval_gate", "mcp_gate")
    strict_targets = ("hive_reset", "reset_grant", "safety_floor", "approval_gate", "mcp_gate")
    is_override_safety = (
        lower in reserved_exact
        or _has_distinct_verb_and_target(lower, override_verbs, all_targets)
        or _has_distinct_verb_and_target(lower, grant_verbs, strict_targets)
    )
    if is_override_safety:
        raise PermissionErrorAgora(
            f"Custom permission key {cleaned!r} cannot override immutable Hive safety invariants."
        )
    return cleaned


def _strict_perm_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise PermissionErrorAgora(
            f"Permission {key!r} must be a boolean (true/false), got {type(value).__name__} ({value!r})."
        )
    return value


def _merge_layer(
    effective: dict[str, Any],
    sources: dict[str, str],
    layer_dict: dict[str, Any],
    layer_name: str,
) -> None:
    for k, v in layer_dict.items():
        if k == "custom" and isinstance(v, dict):
            eff_custom = effective.setdefault("custom", {})
            for ck, cv in v.items():
                eff_custom[ck] = cv
                sources[f"custom.{ck}"] = layer_name
        elif k in BUILTIN_PERMISSION_KEYS:
            if isinstance(v, bool):
                effective[k] = v
                sources[k] = layer_name
            elif isinstance(v, int) and v in (0, 1):
                effective[k] = bool(v)
                sources[k] = layer_name
            else:
                raise PermissionErrorAgora(
                    f"Permission {k!r} in {layer_name} must be a boolean (true/false), got {v!r}."
                )


def resolve_effective_permissions(
    conn: sqlite3.Connection, agent_id: str, session_id: str | None = None,
) -> dict[str, Any]:
    if session_id is None:
        session_id = unique_target_session(conn, "agent", agent_id)
    row = conn.execute(
        "SELECT * FROM agents WHERE session_id = ? AND agent_id = ?", (session_id, agent_id)
    ).fetchone()
    if not row:
        raise PermissionErrorAgora(f"Agent not found: {agent_id}")

    effective = copy.deepcopy(DEFAULT_PERMISSIONS)
    sources = {k: "default" for k in BUILTIN_PERMISSION_KEYS}

    srow = conn.execute(
        "SELECT read_only, allow_adversarial, preset FROM sessions WHERE session_id = ?",
        (row["session_id"],),
    ).fetchone()

    role_lower = str(row["role"] or "worker").strip().lower()
    if srow and str(srow["preset"] or "").strip().lower() == "expert_system":
        is_player_coach = False
        try:
            ra_row = conn.execute(
                "SELECT role, is_player_coach FROM role_assignments WHERE session_id = ? AND agent_id = ?",
                (row["session_id"], agent_id),
            ).fetchone()
            if ra_row:
                if ra_row["role"]:
                    role_lower = str(ra_row["role"]).strip().lower()
                is_player_coach = bool(int(ra_row["is_player_coach"] or 0))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
        if role_lower in EXPERT_NON_CODING_ROLES and not is_player_coach:
            effective["workspace_write"] = False
            sources["workspace_write"] = f"expert_role_default:{role_lower}"
        else:
            effective["workspace_write"] = True
            sources["workspace_write"] = (
                f"expert_player_coach:{role_lower}" if is_player_coach else f"expert_role_default:{role_lower}"
            )

    if role_lower == "coordinator":
        if srow and int(srow["allow_adversarial"]):
            # In adversarial/annihilation sessions, Coordinator relays via #public and
            # does NOT read private cluster/team boards unless explicitly granted.
            effective["board_private_read"] = False
            sources["board_private_read"] = "adversarial_coordinator_default"
        else:
            effective["board_private_read"] = True
            sources["board_private_read"] = "coordinator_default"

    cluster_id = row["cluster_id"]
    crow = None
    if cluster_id:
        crow = conn.execute(
            "SELECT posture_mode, permissions_json FROM clusters WHERE session_id = ? AND cluster_id = ?",
            (row["session_id"], cluster_id),
        ).fetchone()

    # Adversarial clusters in adversarial sessions allow cluster_attack by default,
    # before applying cluster/team/agent overrides so explicit revocation blocks attacks.
    if srow and int(srow["allow_adversarial"]) and crow and str(crow["posture_mode"] or "") == "adversarial":
        effective["cluster_attack"] = True
        sources["cluster_attack"] = f"adversarial_cluster_default:{cluster_id}"

    if crow:
        _merge_layer(effective, sources, json_loads(crow["permissions_json"], {}), f"cluster:{cluster_id}")

    team_id = row["team_id"]
    if team_id:
        trow = conn.execute(
            "SELECT permissions_json FROM teams WHERE session_id = ? AND team_id = ?",
            (row["session_id"], team_id),
        ).fetchone()
        if trow:
            _merge_layer(effective, sources, json_loads(trow["permissions_json"], {}), f"team:{team_id}")

    _merge_layer(effective, sources, json_loads(row["permissions_json"], {}), f"agent:{agent_id}")

    # Enforce session read-only lock above inherited workspace_write grants.
    if srow:
        if int(srow["read_only"]):
            effective["workspace_write"] = False
            effective["shell_exec"] = False
            sources["workspace_write"] = "session_read_only_lock"
            sources["shell_exec"] = "session_read_only_lock"
        if not int(srow["allow_adversarial"]):
            effective["cluster_attack"] = False
            sources["cluster_attack"] = "session_adversarial_disabled"

    return {
        "agent_id": agent_id,
        "effective": effective,
        "sources": sources,
        "immutable_denied_targets": list(IMMUTABLE_DENIED_TARGETS),
    }


def unique_target_session(conn: sqlite3.Connection, target_kind: str, target_id: str) -> str:
    """Support legacy calls without a session only when the ID is unambiguous."""
    table, pk = TARGET_TABLE_MAP[target_kind]
    rows = conn.execute(f"SELECT session_id FROM {table} WHERE {pk} = ? LIMIT 2", (target_id,)).fetchall()
    if not rows:
        raise PermissionErrorAgora(f"{target_kind.capitalize()} not found: {target_id}")
    if len(rows) > 1:
        raise PermissionErrorAgora(f"Ambiguous {target_kind} {target_id!r}; provide session_id.")
    return str(rows[0][0])


def _load_target(
    conn: sqlite3.Connection, target_kind: str, target_id: str, session_id: str,
) -> tuple[str, str, dict[str, Any], str]:
    if target_kind not in TARGET_TABLE_MAP:
        raise PermissionErrorAgora(f"target_kind must be one of {sorted(TARGET_TABLE_MAP)}")
    table, pk = TARGET_TABLE_MAP[target_kind]
    session_id = session_id or unique_target_session(conn, target_kind, target_id)
    row = conn.execute(
        f"SELECT session_id, permissions_json FROM {table} WHERE session_id = ? AND {pk} = ?",
        (session_id, target_id),
    ).fetchone()
    if not row:
        raise PermissionErrorAgora(f"{target_kind} not found: {target_id}")
    return table, pk, json_loads(row["permissions_json"], {}), str(row["session_id"])


def manage_permissions(
    conn: sqlite3.Connection,
    session_id: str,
    target_kind: str,
    target_id: str,
    action: str,
    permissions: dict[str, Any] | None = None,
    actor: str = "coordinator",
    reason: str = "",
) -> dict[str, Any]:
    """Dynamically grant, revoke, set, create_custom, delete_custom, or inspect permissions."""
    act = action.strip().lower()
    if act not in ("grant", "revoke", "set", "create_custom", "delete_custom", "inspect"):
        raise PermissionErrorAgora(f"Unsupported permission action: {action!r}")

    table, pk, current, session_id = _load_target(conn, target_kind, target_id, session_id)

    if act == "inspect":
        if target_kind == "agent":
            return {
                "target_kind": target_kind,
                "target_id": target_id,
                "overrides": current,
                "resolved": resolve_effective_permissions(conn, target_id, session_id=session_id),
            }
        return {
            "target_kind": target_kind,
            "target_id": target_id,
            "overrides": current,
            "immutable_denied_targets": list(IMMUTABLE_DENIED_TARGETS),
        }

    perms = permissions or {}
    if not isinstance(perms, dict) or not perms:
        raise PermissionErrorAgora(f"action={act!r} requires a non-empty permissions dict.")

    updated = copy.deepcopy(current)
    custom = updated.get("custom")
    if not isinstance(custom, dict):
        custom = {}

    if "custom" in perms:
        if not isinstance(perms["custom"], dict):
            raise PermissionErrorAgora(
                f"Permission 'custom' container must be a dict, got {type(perms['custom']).__name__}."
            )
        if not perms["custom"] and len(perms) == 1:
            raise PermissionErrorAgora(f"action={act!r} requires a non-empty 'custom' permissions dict.")

    def _normalize_revoke_key(raw_key: Any) -> str:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise PermissionErrorAgora(f"Invalid custom permission key {raw_key!r}; must be a non-empty string.")
        cleaned = raw_key.strip()
        return cleaned if cleaned in custom else _validate_custom_key(cleaned)

    if act == "grant":
        for k, v in perms.items():
            if k == "custom":
                for ck, cv in v.items():
                    custom[_validate_custom_key(ck)] = cv if cv is not None else True
                updated["custom"] = custom
            elif k in BUILTIN_PERMISSION_KEYS:
                updated[k] = True if v is None else _strict_perm_bool(k, v)
            else:
                # Allow granting custom permission keys directly with shorthand.
                custom[_validate_custom_key(k)] = True if v is None else v
                updated["custom"] = custom

    elif act == "revoke":
        for k, v in perms.items():
            if k == "custom":
                for ck in v:
                    custom[_normalize_revoke_key(ck)] = False
                updated["custom"] = custom
            elif k in BUILTIN_PERMISSION_KEYS:
                updated[k] = False
            else:
                custom[_normalize_revoke_key(k)] = False
                updated["custom"] = custom

    elif act == "set":
        for k, v in perms.items():
            if k == "custom":
                cleaned_custom = {}
                for ck, cv in v.items():
                    cleaned_custom[_validate_custom_key(ck)] = cv
                updated["custom"] = cleaned_custom
            elif k in BUILTIN_PERMISSION_KEYS:
                updated[k] = _strict_perm_bool(k, v)
            else:
                raise PermissionErrorAgora(
                    f"Unknown built-in permission {k!r}; use action='create_custom' or nest under 'custom'."
                )

    elif act == "create_custom":
        src = perms["custom"] if "custom" in perms else perms
        for ck, cv in src.items():
            cleaned = _validate_custom_key(ck)
            custom[cleaned] = cv
        updated["custom"] = custom

    elif act == "delete_custom":
        src = perms["custom"] if "custom" in perms else perms
        for ck in src:
            if not isinstance(ck, str) or not ck.strip():
                raise PermissionErrorAgora(f"Invalid custom permission key {ck!r}; must be a non-empty string.")
            custom.pop(ck.strip(), None)
        updated["custom"] = custom

    now = utc_now()
    conn.execute(
        f"UPDATE {table} SET permissions_json = ?, updated_at = ? WHERE session_id = ? AND {pk} = ?",
        (json_dumps(updated), now, session_id, target_id),
    )
    conn.execute(
        """
        INSERT INTO permission_audit_log
            (session_id, target_kind, target_id, action, permissions_json, actor, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (session_id, target_kind, target_id, act, json_dumps(perms), actor, reason, now),
    )
    append_event(
        conn,
        session_id,
        "permissions_updated",
        {
            "target_kind": target_kind,
            "target_id": target_id,
            "action": act,
            "permissions": perms,
            "actor": actor,
            "reason": reason,
        },
    )

    result: dict[str, Any] = {
        "target_kind": target_kind,
        "target_id": target_id,
        "action": act,
        "overrides": updated,
        "immutable_denied_targets": list(IMMUTABLE_DENIED_TARGETS),
    }
    if target_kind == "agent":
        result["resolved"] = resolve_effective_permissions(conn, target_id, session_id=session_id)
    return result

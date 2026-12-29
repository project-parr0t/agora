"""ACID SQLite WAL storage layer for the Agora Hive plugin."""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from typing import Any

sys.dont_write_bytecode = True

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS hive_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    preset TEXT NOT NULL DEFAULT 'freeform',
    status TEXT NOT NULL DEFAULT 'active',
    revision TEXT NOT NULL DEFAULT 'r1',
    workspace_root TEXT NOT NULL DEFAULT '',
    max_concurrent_active INTEGER NOT NULL DEFAULT 6,
    max_mentions_per_post INTEGER NOT NULL DEFAULT 6,
    allow_adversarial INTEGER NOT NULL DEFAULT 0,
    elimination_mode TEXT NOT NULL DEFAULT 'evidence_ko',
    defense_window_turns INTEGER NOT NULL DEFAULT 2,
    vote_quorum_ratio REAL NOT NULL DEFAULT 0.66,
    read_only INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS clusters (
    cluster_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    name TEXT NOT NULL,
    mission TEXT NOT NULL DEFAULT '',
    lead_agent_id TEXT NOT NULL DEFAULT '',
    workspace_policy TEXT NOT NULL DEFAULT 'inherit',
    workspace_path TEXT NOT NULL DEFAULT '',
    posture_mode TEXT NOT NULL DEFAULT 'isolated',
    dispatch_policy TEXT NOT NULL DEFAULT 'lead_only',
    integrity_hp INTEGER NOT NULL DEFAULT 100,
    max_integrity_hp INTEGER NOT NULL DEFAULT 100,
    token_budget INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    permissions_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS cluster_relations (
    session_id TEXT NOT NULL,
    source_cluster_id TEXT NOT NULL,
    target_cluster_id TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'isolated',
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, source_cluster_id, target_cluster_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cluster_id TEXT,
    name TEXT NOT NULL,
    lead_agent_id TEXT NOT NULL DEFAULT '',
    alignment_json TEXT NOT NULL DEFAULT '{}',
    mention_policy TEXT NOT NULL DEFAULT 'all',
    quorum_k INTEGER NOT NULL DEFAULT 2,
    private_room_enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    permissions_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cluster_id TEXT,
    team_id TEXT,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker',
    provider_id TEXT NOT NULL DEFAULT 'agy-native',
    model_id TEXT NOT NULL DEFAULT 'gemini-helium-high',
    effort TEXT NOT NULL DEFAULT 'medium',
    brief TEXT NOT NULL DEFAULT '',
    runtime_handle TEXT NOT NULL DEFAULT '',
    workspace_mode TEXT NOT NULL DEFAULT 'inherit',
    workspace_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    permissions_json TEXT NOT NULL DEFAULT '{}',
    tokens_used INTEGER NOT NULL DEFAULT 0,
    last_read_seq INTEGER NOT NULL DEFAULT 0,
    last_woken_at TEXT NOT NULL DEFAULT '',
    last_active_at TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS posts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '#public',
    author_agent_id TEXT NOT NULL DEFAULT '',
    author_kind TEXT NOT NULL DEFAULT 'agent',
    author_display TEXT NOT NULL DEFAULT '',
    post_type TEXT NOT NULL DEFAULT 'message',
    reply_to_seq INTEGER,
    body TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mentions (
    mention_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    post_seq INTEGER NOT NULL,
    target_agent_id TEXT NOT NULL,
    raw_token TEXT NOT NULL,
    mention_kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unread',
    created_at TEXT NOT NULL,
    acknowledged_at TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (post_seq) REFERENCES posts(seq) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS attacks (
    attack_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    attacker_cluster_id TEXT NOT NULL,
    target_cluster_id TEXT NOT NULL,
    attacker_agent_id TEXT NOT NULL,
    attack_type TEXT NOT NULL,
    target_ref TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL,
    defense_text TEXT NOT NULL DEFAULT '',
    defender_agent_id TEXT NOT NULL DEFAULT '',
    post_seq INTEGER,
    defense_post_seq INTEGER,
    verdict TEXT NOT NULL DEFAULT 'pending',
    damage INTEGER NOT NULL DEFAULT 0,
    arbiter_id TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS elimination_votes (
    vote_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    target_cluster_id TEXT NOT NULL,
    voter_id TEXT NOT NULL,
    voter_kind TEXT NOT NULL DEFAULT 'agent',
    vote TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (session_id, target_cluster_id, voter_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS provider_configs (
    provider_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    last_probe_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL,
    receipt_sha256 TEXT NOT NULL DEFAULT '',
    receipt_path TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hive_reset_requests (
    request_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'snapshot_reset',
    reason TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL DEFAULT 'coordinator',
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_scope TEXT NOT NULL DEFAULT '',
    resolved_via TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS hive_reset_grants (
    grant_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL,
    granted_via TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    expires_at TEXT,
    consumed_at TEXT,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS permission_audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    action TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_session_seq ON posts(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_mentions_target_status ON mentions(target_agent_id, status);
CREATE INDEX IF NOT EXISTS idx_agents_session ON agents(session_id, status);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, event_seq);
"""

DEFAULT_PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {
    "agy-native": {
        "enabled": True,
        "config": {
            "max_concurrent": 8,
            "max_total_tokens": 0,
            "custom_models": [],
        },
    },
    "opencodex": {
        "enabled": True,
        "config": {
            "url": "",
            "api_mode": "auto",
            "max_concurrent": 4,
            "max_total_tokens": 800000,
            "timeout_sec": 180,
        },
    },
    "codex-oauth": {
        "enabled": True,
        "config": {
            "max_concurrent": 3,
            "max_total_tokens": 600000,
            "timeout_sec": 240,
            "custom_models": [],
        },
    },
    "claude-cli": {
        "enabled": True,
        "config": {
            "max_concurrent": 3,
            "max_total_tokens": 600000,
            "timeout_sec": 240,
            "custom_models": [],
        },
    },
}


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def get_default_data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        base = Path(env_dir)
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "agora-plugin"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "agora-plugin"
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve()


def db_path_for_dir(data_dir: str | Path) -> Path:
    p = Path(data_dir).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p / "agora.sqlite3"


def connect_db(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(db_path: str | Path) -> Path:
    p = Path(db_path).resolve()
    conn = connect_db(p)
    try:
        conn.executescript(SCHEMA_SQL)
        now = utc_now()
        conn.execute(
            "INSERT OR IGNORE INTO hive_meta (key, value, updated_at) VALUES (?, ?, ?)",
            ("schema_version", str(SCHEMA_VERSION), now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO hive_meta (key, value, updated_at) VALUES (?, ?, ?)",
            ("reset_epoch", "1", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO hive_meta (key, value, updated_at) VALUES (?, ?, ?)",
            ("created_at", now, now),
        )
        for pid, cfg in DEFAULT_PROVIDER_CONFIGS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO provider_configs (provider_id, enabled, config_json, last_probe_json, updated_at)
                VALUES (?, ?, ?, '{}', ?)
                """,
                (pid, 1 if cfg["enabled"] else 0, json_dumps(cfg["config"]), now),
            )
    finally:
        conn.close()
    return p


def get_hive_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM hive_meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_hive_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO hive_meta (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), utc_now()),
    )


def append_event(
    conn: sqlite3.Connection,
    session_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO events (session_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (session_id or "", event_type, json_dumps(payload or {}), utc_now()),
    )
    return int(cur.lastrowid)


def create_hive_backup(db_path: str | Path, backup_dir: str | Path, reset_epoch: int) -> str:
    src_path = Path(db_path).resolve()
    bdir = Path(backup_dir).resolve()
    bdir.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = bdir / f"hive-epoch-{reset_epoch}-{ts}-{secrets.token_hex(2)}.sqlite3"
    src = sqlite3.connect(str(src_path), timeout=10.0)
    dst = sqlite3.connect(str(dest), timeout=10.0)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return str(dest)


def list_hive_backups(backup_dir: str | Path) -> list[dict[str, Any]]:
    bdir = Path(backup_dir).resolve()
    if not bdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for item in sorted(bdir.glob("hive-epoch-*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = item.stat()
        out.append(
            {
                "filename": item.name,
                "path": str(item),
                "size_bytes": st.st_size,
                "created_at": _dt.datetime.fromtimestamp(st.st_mtime, tz=_dt.timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
            }
        )
    return out

"""ACID SQLite WAL storage layer for the Agora Hive plugin."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from typing import Any, Iterator

sys.dont_write_bytecode = True

SCHEMA_VERSION = 6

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
    conversation_id TEXT NOT NULL DEFAULT '',
    max_concurrent_active INTEGER NOT NULL DEFAULT 6,
    max_mentions_per_post INTEGER NOT NULL DEFAULT 6,
    allow_adversarial INTEGER NOT NULL DEFAULT 0,
    verification_mode TEXT NOT NULL DEFAULT 'findings_gates',
    elimination_mode TEXT NOT NULL DEFAULT 'manual_approval',
    defense_window_turns INTEGER NOT NULL DEFAULT 2,
    vote_quorum_ratio REAL NOT NULL DEFAULT 0.66,
    read_only INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    execution_generation INTEGER NOT NULL DEFAULT 1,
    summary TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS clusters (
    cluster_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    name TEXT NOT NULL,
    mission TEXT NOT NULL DEFAULT '',
    lead_agent_id TEXT NOT NULL DEFAULT '',
    workspace_policy TEXT NOT NULL DEFAULT 'inherit',
    workspace_path TEXT NOT NULL DEFAULT '',
    posture_mode TEXT NOT NULL DEFAULT 'isolated',
    dispatch_policy TEXT NOT NULL DEFAULT 'lead_only',
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    token_budget INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    permissions_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, cluster_id),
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
    team_id TEXT NOT NULL,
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
    PRIMARY KEY (session_id, team_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT NOT NULL,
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
    lease_id TEXT NOT NULL DEFAULT '',
    last_woken_at TEXT NOT NULL DEFAULT '',
    last_active_at TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, agent_id),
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

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    target_cluster_id TEXT NOT NULL,
    reporter_cluster_id TEXT NOT NULL DEFAULT '',
    reporter_agent_id TEXT NOT NULL DEFAULT '',
    target_artifact_id TEXT NOT NULL DEFAULT '',
    target_revision TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'major',
    title TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL,
    reproduction_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    defense_text TEXT NOT NULL DEFAULT '',
    defender_agent_id TEXT NOT NULL DEFAULT '',
    patch_ref TEXT NOT NULL DEFAULT '',
    arbiter_id TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    verification_ref TEXT NOT NULL DEFAULT '',
    post_seq INTEGER,
    defense_post_seq INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS quality_gates (
    gate_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    gate_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    required INTEGER NOT NULL DEFAULT 1,
    evidence_ref TEXT NOT NULL DEFAULT '',
    producer_agent_id TEXT NOT NULL DEFAULT '',
    verifier_agent_id TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, cluster_id, gate_name),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    author_agent_id TEXT NOT NULL DEFAULT '',
    statement TEXT NOT NULL,
    evidence_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed',
    reviewer_id TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    post_seq INTEGER,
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
    model_verified INTEGER NOT NULL DEFAULT 1,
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

CREATE TABLE IF NOT EXISTS role_assignments (
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    role TEXT NOT NULL,
    department_cluster_id TEXT,
    team_id TEXT,
    is_player_coach INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, agent_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, agent_id) REFERENCES agents(session_id, agent_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS work_items (
    work_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cluster_id TEXT,
    team_id TEXT,
    owner_agent_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'ready',
    requires_ceo INTEGER NOT NULL DEFAULT 0,
    estimated_tokens INTEGER NOT NULL DEFAULT 0,
    actual_tokens INTEGER NOT NULL DEFAULT 0,
    current_artifact_id TEXT NOT NULL DEFAULT '',
    work_kind TEXT NOT NULL DEFAULT 'task',
    requires_audit_approval INTEGER NOT NULL DEFAULT 0,
    plan_revision TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS work_dependencies (
    session_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    depends_on_work_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, work_id, depends_on_work_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (work_id) REFERENCES work_items(work_id) ON DELETE CASCADE,
    FOREIGN KEY (depends_on_work_id) REFERENCES work_items(work_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_leases (
    lease_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    leased_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (work_id) REFERENCES work_items(work_id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, agent_id) REFERENCES agents(session_id, agent_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    cluster_id TEXT,
    author_agent_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    artifact_kind TEXT NOT NULL DEFAULT 'deliverable',
    ref_path TEXT NOT NULL DEFAULT '',
    revision TEXT NOT NULL DEFAULT 'r1',
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (work_id) REFERENCES work_items(work_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    artifact_id TEXT,
    reviewer_agent_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (work_id) REFERENCES work_items(work_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    work_id TEXT,
    cluster_id TEXT,
    raised_by_agent_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending_ceo',
    resolution TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS budget_allocations (
    allocation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    token_limit INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(session_id, scope_kind, scope_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dogfight_state (
    session_id TEXT PRIMARY KEY,
    roster_sealed INTEGER NOT NULL DEFAULT 0,
    terminal_status TEXT NOT NULL DEFAULT 'IN_PROGRESS'
        CHECK (terminal_status IN ('IN_PROGRESS','SURRENDER_VICTORY','CONVERGENCE','STOPPED')),
    victor_cluster_id TEXT NOT NULL DEFAULT '',
    proposal_seq INTEGER,
    conclusion_seq INTEGER,
    concluded_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dogfight_fighters (
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    combat_status TEXT NOT NULL DEFAULT 'active'
        CHECK (combat_status IN ('active','surrendered')),
    roster_start_seq INTEGER NOT NULL DEFAULT 0,
    conceded_seq INTEGER,
    conceded_reason TEXT NOT NULL DEFAULT '',
    surrendered_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, agent_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, agent_id) REFERENCES agents(session_id, agent_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dogfight_agreements (
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    proposal_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, agent_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, agent_id) REFERENCES agents(session_id, agent_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_posts_session_seq ON posts(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_mentions_target_status ON mentions(target_agent_id, status);
CREATE INDEX IF NOT EXISTS idx_agents_session ON agents(session_id, status);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, event_seq);
CREATE INDEX IF NOT EXISTS idx_findings_session_target ON findings(session_id, target_cluster_id, status);
CREATE INDEX IF NOT EXISTS idx_quality_gates_session_cluster ON quality_gates(session_id, cluster_id);
CREATE INDEX IF NOT EXISTS idx_claims_session_cluster ON claims(session_id, cluster_id, status);
CREATE INDEX IF NOT EXISTS idx_work_items_session_status ON work_items(session_id, status, cluster_id);
CREATE INDEX IF NOT EXISTS idx_task_leases_work_status ON task_leases(work_id, status);
CREATE INDEX IF NOT EXISTS idx_decisions_session_status ON decisions(session_id, status);
CREATE INDEX IF NOT EXISTS idx_artifacts_session_work ON artifacts(session_id, work_id);
CREATE INDEX IF NOT EXISTS idx_reviews_session_work ON reviews(session_id, work_id);
CREATE INDEX IF NOT EXISTS idx_dogfight_fighters_cluster ON dogfight_fighters(session_id, cluster_id, combat_status);
CREATE INDEX IF NOT EXISTS idx_dogfight_agreements_prop ON dogfight_agreements(session_id, proposal_seq);

CREATE TABLE IF NOT EXISTS session_conversations (
    session_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'coordinator',
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, conversation_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_session_convs_conv ON session_conversations(conversation_id, session_id);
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
            "max_total_tokens": 0,
            "timeout_sec": 180,
        },
    },
    "codex-oauth": {
        "enabled": True,
        "config": {
            "max_concurrent": 3,
            "max_total_tokens": 0,
            "timeout_sec": 240,
            "custom_models": [],
        },
    },
    "claude-cli": {
        "enabled": True,
        "config": {
            "max_concurrent": 3,
            "max_total_tokens": 0,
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


def _os_appdata_data_dir() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "agora-plugin"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "agora-plugin"


def resolve_default_data_dir_info() -> dict[str, Any]:
    """Resolve the portable Agora data dir using one shared rule across MCP, sidecar, and hooks.

    Order:
      1. AGORA_DATA_DIR
      2. PLUGIN_DATA
      3. ~/.gemini/antigravity/plugin_data/agora (when ~/.gemini/antigravity exists)
      4. OS app-data fallback (LOCALAPPDATA/agora-plugin or XDG_DATA_HOME/agora-plugin)
    """
    env_agora = os.environ.get("AGORA_DATA_DIR", "").strip()
    env_plugin = os.environ.get("PLUGIN_DATA", "").strip()
    agy_root = Path.home() / ".gemini" / "antigravity"
    legacy_base = _os_appdata_data_dir()

    if env_agora:
        base = Path(env_agora)
        source = "env:AGORA_DATA_DIR"
    elif env_plugin:
        base = Path(env_plugin)
        source = "env:PLUGIN_DATA"
    elif agy_root.is_dir():
        base = agy_root / "plugin_data" / "agora"
        source = "agy_plugin_data"
    else:
        base = legacy_base
        source = "os_appdata"

    resolved_base = base.resolve()
    resolved_db = resolved_base / "agora.sqlite3"
    legacy_db_present = False
    if source == "agy_plugin_data":
        try:
            legacy_db = legacy_base.resolve() / "agora.sqlite3"
            legacy_db_present = legacy_db != resolved_db and legacy_db.is_file() and legacy_db.stat().st_size > 0
        except OSError:
            legacy_db_present = False

    return {
        "source": source,
        "data_dir": str(resolved_base),
        "db_path": str(resolved_db),
        "legacy_db_present": legacy_db_present,
    }


def get_default_data_dir() -> Path:
    info = resolve_default_data_dir_info()
    base = Path(info["data_dir"])
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve()


def resolve_safe_workspace_root(raw_root: str, *, data_dir: Path | None = None) -> str:
    if not raw_root.strip():
        return ""
    try:
        root = Path(raw_root).expanduser().resolve()
        blocked = [Path(__file__).resolve().parent.parent, Path.home() / ".gemini" / "config" / "plugins", get_default_data_dir()]
        if data_dir is not None:
            blocked.append(data_dir)
        if any(root.is_relative_to(path.resolve()) for path in blocked):
            return ""
        return str(root)
    except (OSError, RuntimeError, ValueError):
        return ""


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


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a multi-statement DB mutation atomically (supports safe nesting via SAVEPOINT)."""
    nested = bool(conn.in_transaction)
    sp_name = f"agora_sp_{secrets.token_hex(4)}" if nested else ""
    if nested:
        conn.execute(f"SAVEPOINT {sp_name}")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if nested:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.execute("COMMIT")
    except Exception:
        if nested:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except sqlite3.Error:
                pass
        elif conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def compute_plugin_build_id(plugin_root: str | Path) -> str:
    """Fast deterministic build fingerprint for server Python and sidecar UI sources."""
    root = Path(plugin_root).resolve()
    h = hashlib.sha256()
    candidates: list[Path] = []
    srv = root / "server"
    if srv.is_dir():
        for p in sorted(srv.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            candidates.append(p)
    sc = root / "sidecars" / "agora_board"
    if sc.is_dir():
        for p in sorted(sc.iterdir()):
            if p.is_file() and p.suffix.lower() in (".html", ".js", ".css", ".mjs"):
                candidates.append(p)
    for p in candidates:
        try:
            st = p.stat()
            rel = p.relative_to(root).as_posix()
            h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()[:12]


def _migrate_session_keys(conn: sqlite3.Connection) -> None:
    """Rebuild only legacy entity tables and their unscoped agent references."""
    children = ("role_assignments", "task_leases", "dogfight_fighters", "dogfight_agreements")
    keys = {"clusters": "cluster_id", "teams": "team_id", "agents": "agent_id"}
    keys.update({table: "agent_id" for table in children if table != "task_leases"})
    rebuild = set()
    for table, key in keys.items():
        info = conn.execute(f"PRAGMA table_info({table})")
        pk = sorted((r[5], r[1]) for r in info if r[5] > 0)
        if pk != [(1, "session_id"), (2, key)]:
            rebuild.add(table)

    for table in children:
        refs = [r for r in conn.execute(f"PRAGMA foreign_key_list({table})") if r[2] == "agents"]
        # Both columns must belong to one constraint, with no legacy FK left over.
        mappings = sorted((r[1], r[3], r[4], r[6]) for r in refs)
        if len({r[0] for r in refs}) != 1 or mappings != [
            (0, "session_id", "session_id", "CASCADE"),
            (1, "agent_id", "agent_id", "CASCADE"),
        ]:
            rebuild.add(table)
    if not rebuild:
        return

    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in sorted(rebuild):
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
            cols = [r[1] for r in info]
            prefix = f"CREATE TABLE IF NOT EXISTS {table} ("
            body = SCHEMA_SQL.split(prefix, 1)[1].split(";", 1)[0]
            conn.execute(f"CREATE TABLE {table}__new ({body}")
            # Older releases can have extra columns (e.g. cluster integrity counters).
            canonical = _table_columns(conn, f"{table}__new")
            for row in info:
                if row[1] not in canonical:
                    name = row[1].replace('"', '""')
                    dtype = row[2].replace('"', '""')
                    conn.execute(f'ALTER TABLE {table}__new ADD COLUMN "{name}" "{dtype}"')
            names = ", ".join('"' + col.replace('"', '""') + '"' for col in cols)
            conn.execute(f"INSERT INTO {table}__new ({names}) SELECT {names} FROM {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}__new RENAME TO {table}")

        for line in SCHEMA_SQL.splitlines():
            if line.startswith("CREATE INDEX") and any(f" ON {table}(" in line for table in rebuild):
                conn.execute(line)
        # Check before committing as well so invalid legacy references roll back.
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Session key migration: {len(violations)} foreign key violations")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"Session key migration: {len(violations)} foreign key violations")


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Idempotent schema migrations for pre-existing Agora SQLite databases."""
    s_cols = _table_columns(conn, "sessions")
    if "verification_mode" not in s_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN verification_mode TEXT NOT NULL DEFAULT 'findings_gates'")
    if "execution_generation" not in s_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN execution_generation INTEGER NOT NULL DEFAULT 1")
    if "conversation_id" not in s_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_conv_status_updated ON sessions(conversation_id, status, updated_at DESC)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_conversations (
            session_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'coordinator',
            created_at TEXT NOT NULL,
            PRIMARY KEY (session_id, conversation_id),
            FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_convs_conv ON session_conversations(conversation_id, session_id)"
    )

    a_cols = _table_columns(conn, "agents")
    if "lease_id" not in a_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN lease_id TEXT NOT NULL DEFAULT ''")

    c_cols = _table_columns(conn, "clusters")
    if "verification_status" not in c_cols:
        conn.execute("ALTER TABLE clusters ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'unverified'")

    _migrate_session_keys(conn)

    pr_cols = _table_columns(conn, "provider_runs")
    if "model_verified" not in pr_cols:
        # Legacy rows lack verification proof; default conservatively to 0 (unverified).
        conn.execute("ALTER TABLE provider_runs ADD COLUMN model_verified INTEGER NOT NULL DEFAULT 0")

    wi_cols = _table_columns(conn, "work_items")
    if "current_artifact_id" not in wi_cols:
        conn.execute("ALTER TABLE work_items ADD COLUMN current_artifact_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            UPDATE work_items
            SET current_artifact_id = COALESCE((
                SELECT a.artifact_id FROM artifacts a
                WHERE a.session_id = work_items.session_id AND a.work_id = work_items.work_id
                ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1
            ), '')
            WHERE current_artifact_id = ''
            """
        )
    if "work_kind" not in wi_cols:
        conn.execute("ALTER TABLE work_items ADD COLUMN work_kind TEXT NOT NULL DEFAULT 'task'")
    if "requires_audit_approval" not in wi_cols:
        conn.execute("ALTER TABLE work_items ADD COLUMN requires_audit_approval INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE work_items SET requires_audit_approval = 1 WHERE work_kind IN ('plan', 'audit')"
        )
    if "plan_revision" not in wi_cols:
        conn.execute("ALTER TABLE work_items ADD COLUMN plan_revision TEXT NOT NULL DEFAULT ''")

    conn.execute(
        """
        INSERT INTO hive_meta (key, value, updated_at) VALUES ('schema_version', ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (str(SCHEMA_VERSION), utc_now()),
    )


def init_db(db_path: str | Path) -> Path:
    p = Path(db_path).resolve()
    conn = connect_db(p)
    try:
        conn.executescript(SCHEMA_SQL)
        _migrate_schema(conn)
        now = utc_now()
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
        # One-time opt-in migration: clear untouched legacy factory default caps (800k/600k) -> 0 (unlimited).
        if get_hive_meta(conn, "default_provider_caps_v1", "") != "1":
            legacy_defaults = {"opencodex": 800000, "codex-oauth": 600000, "claude-cli": 600000}
            for pid, legacy_cap in legacy_defaults.items():
                prow = conn.execute(
                    "SELECT config_json FROM provider_configs WHERE provider_id = ?", (pid,)
                ).fetchone()
                if not prow:
                    continue
                cur = json_loads(prow["config_json"], {})
                if isinstance(cur, dict) and cur.get("max_total_tokens") == legacy_cap:
                    cur["max_total_tokens"] = 0
                    conn.execute(
                        "UPDATE provider_configs SET config_json = ?, updated_at = ? WHERE provider_id = ?",
                        (json_dumps(cur), now, pid),
                    )
            set_hive_meta(conn, "default_provider_caps_v1", "1")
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
    dst: sqlite3.Connection | None = None
    try:
        dst = sqlite3.connect(str(dest), timeout=10.0)
        src.backup(dst)
    finally:
        if dst is not None:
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

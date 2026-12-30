import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.mcp_server import AgoraService

SIDECAR_DIR = ROOT / "sidecars" / "agora_board"
REQUIRED_SIDECAR_FILES = (
    "sidecar.json",
    "package.json",
    "main.mjs",
    "index.html",
    "styles.css",
    "hive.css",
    "hive.js",
    "mcp_bridge.js",
    "app.js",
)


class TestUiAndSidecar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_zero_react_vite_npm_artifacts_in_repo(self):
        forbidden_files = []
        forbidden_dirs = []
        for dirpath, dirnames, filenames in os.walk(ROOT):
            # Exclude .git directory.
            if ".git" in dirnames:
                dirnames.remove(".git")
            for d in list(dirnames):
                if d == "node_modules":
                    forbidden_dirs.append(str(Path(dirpath) / d))
            for fn in filenames:
                low = fn.lower()
                if (
                    low.endswith(".tsx")
                    or low.endswith(".ts")
                    or low.startswith("vite.config.")
                    or low == "package-lock.json"
                ):
                    forbidden_files.append(str(Path(dirpath) / fn))
        self.assertEqual(forbidden_dirs, [], f"Forbidden node_modules dirs found: {forbidden_dirs}")
        self.assertEqual(forbidden_files, [], f"Forbidden TS/Vite/lock files found: {forbidden_files}")

    def test_sidecar_required_files_and_manifests(self):
        for name in REQUIRED_SIDECAR_FILES:
            self.assertTrue((SIDECAR_DIR / name).is_file(), f"Missing sidecar file: {name}")

        sidecar_cfg = json.loads((SIDECAR_DIR / "sidecar.json").read_text(encoding="utf-8"))
        self.assertNotIn("arguments", sidecar_cfg, "sidecar.json must not declare blocking arguments")
        self.assertNotIn("agent_permissions", sidecar_cfg, "sidecar.json must not declare blocking agent_permissions")
        self.assertTrue(sidecar_cfg.get("has_web_ui"))
        self.assertEqual(sidecar_cfg.get("command"), "node")
        views = (sidecar_cfg.get("ui_config") or {}).get("views") or []
        entrypoints = [v.get("entrypoint") for v in views if isinstance(v, dict)]
        self.assertIn("SIDECAR_UI_ENTRYPOINT_AUX_PANE", entrypoints)

        pkg = json.loads((SIDECAR_DIR / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg.get("type"), "module")
        self.assertFalse(pkg.get("dependencies"), "sidecar package.json must have zero dependencies")
        self.assertFalse(pkg.get("devDependencies"), "sidecar package.json must have zero devDependencies")

    def test_read_app_html_is_lightweight_sidecar_launcher(self):
        svc = AgoraService(self.tmp.name)
        html = svc.read_app_html()
        self.assertIn("<!doctype html>", html.lower())
        self.assertIn("sidecar://agora/agora_board/", html)
        self.assertNotIn("/preload.js", html)
        self.assertIsNone(re.search(r"""<script\b[^>]*\bsrc\s*=""", html, flags=re.IGNORECASE))
        self.assertIsNone(re.search(r"""<link\b[^>]*\brel=["']stylesheet["'][^>]*\bhref\s*=""", html, flags=re.IGNORECASE))
        self.assertNotIn("fonts.googleapis.com", html.lower())
        self.assertNotIn("fonts.gstatic.com", html.lower())
        self.assertNotIn("<script>", html.lower())
        html_bytes = len(html.encode("utf-8"))
        self.assertLess(html_bytes, 4 * 1024, f"Launcher card must stay tiny (<4 KB), got {html_bytes}")
        self.assertGreater(html_bytes, 128)

    def test_agora_open_has_no_duplicate_ui_entrypoints(self):
        svc = AgoraService(self.tmp.name)
        tools = {t["name"]: t for t in svc.tool_definitions()}
        meta = tools["agora_open"].get("_meta") or {}
        self.assertEqual(meta.get("ui", {}).get("resourceUri"), "ui://agora/app.html")
        self.assertNotIn("com.google.antigravity/ui", meta, "agora_open must not duplicate sidecar aux_pane/global entrypoints")

    def test_main_mjs_uses_sidecar_sdk_and_app_run(self):
        main_src = (SIDECAR_DIR / "main.mjs").read_text(encoding="utf-8")
        self.assertIn("from 'sidecar_sdk'", main_src)
        self.assertNotIn("@antigravity/sidecar", main_src)
        self.assertIn("app.run();", main_src)
        self.assertNotIn("app.start();", main_src)

    def test_dogfight_skill_replaced_nway_and_zero_personal_leaks(self):
        self.assertTrue((ROOT / "skills" / "agora-dogfight" / "SKILL.md").is_file())
        self.assertFalse((ROOT / "skills" / "agora-nway").exists())
        forbidden = ("skywolf46", "miniconda3", "OPENCODEX_ASTRA_", "TWA_")
        hits = []
        for sub in ("plugin.json", "mcp_config.json", "README.md", "rules", "skills", "agents", "server", "sidecars"):
            target = ROOT / sub
            if not target.exists():
                continue
            files = [target] if target.is_file() else [p for p in target.rglob("*") if p.is_file() and p.suffix.lower() not in (".pyc", ".png")]
            for fp in files:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                for tok in forbidden:
                    if tok in txt:
                        hits.append(f"{fp.relative_to(ROOT)}:{tok}")
        self.assertEqual(hits, [], f"Personal env leaks found: {hits}")

    def test_node_check_all_sidecar_js_and_mjs(self):
        js_files = sorted(
            p for p in SIDECAR_DIR.rglob("*") if p.is_file() and p.suffix.lower() in (".js", ".mjs")
        )
        self.assertGreaterEqual(len(js_files), 4)
        for path in js_files:
            proc = subprocess.run(
                ["node", "--check", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {path.name}: {proc.stderr}")

    def test_sidecar_api_snapshot_and_action_subprocess_roundtrip(self):
        script = str(ROOT / "server" / "sidecar_api.py")

        # 1. Create session via AgoraService; sidecar action endpoint MUST deny non-allowlisted model tools.
        svc = AgoraService(self.tmp.name)
        created = svc.call_tool(
            "agora_session_create",
            {"title": "SidecarRoundtrip", "goal": "Verify CLI bridge", "conversation_id": "conv-sidecar-1"},
        )
        self.assertFalse(created["isError"])
        sid = created["structuredContent"]["session_id"]

        denied_act = subprocess.run(
            [sys.executable, "-B", script, "action", "--data-dir", self.tmp.name],
            input=json.dumps({
                "tool": "agora_session_create",
                "args": {"title": "ShouldBlock"},
                "conversation_id": "conv-sidecar-1",
            }),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(denied_act.returncode, 0, denied_act.stderr)
        denied_out = json.loads(denied_act.stdout)
        self.assertFalse(denied_out["ok"])
        self.assertTrue(denied_out["isError"])

        # 2. Fetch snapshot twice -> identical etag.
        p_snap1 = subprocess.run(
            [
                sys.executable, "-B", script, "snapshot",
                "--data-dir", self.tmp.name,
                "--session-id", sid,
                "--conversation-id", "conv-sidecar-1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_snap1.returncode, 0, p_snap1.stderr)
        snap1 = json.loads(p_snap1.stdout)
        self.assertEqual(len(snap1["etag"]), 16)
        self.assertEqual(snap1["active_session_id"], sid)
        self.assertEqual(snap1["session"]["title"], "SidecarRoundtrip")
        self.assertEqual(snap1["conversation_id"], "conv-sidecar-1")

        # 3. Post a user message via action -> etag changes and new event appears under --since-event-seq.
        prev_ev_seq = snap1["hive"]["last_event_seq"]
        post_payload = json.dumps(
            {
                "tool": "agora_app_post_user",
                "args": {"session_id": sid, "channel": "#public", "body": "Hello from sidecar"},
                "conversation_id": "conv-sidecar-1",
            }
        )
        p_post = subprocess.run(
            [sys.executable, "-B", script, "action", "--data-dir", self.tmp.name],
            input=post_payload,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_post.returncode, 0, p_post.stderr)
        self.assertTrue(json.loads(p_post.stdout)["ok"])

        p_snap2 = subprocess.run(
            [
                sys.executable, "-B", script, "snapshot",
                "--data-dir", self.tmp.name,
                "--session-id", sid,
                "--conversation-id", "conv-sidecar-1",
                "--since-event-seq", str(prev_ev_seq),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_snap2.returncode, 0, p_snap2.stderr)
        snap2 = json.loads(p_snap2.stdout)
        self.assertNotEqual(snap1["etag"], snap2["etag"])
        self.assertTrue(any(p["body"] == "Hello from sidecar" for p in snap2["posts"]))
        self.assertTrue(all(ev["event_seq"] > prev_ev_seq for ev in snap2["events"]))

        # 4. Unknown tool returns ok=False, isError=True cleanly.
        p_bad = subprocess.run(
            [sys.executable, "-B", script, "action", "--data-dir", self.tmp.name],
            input=json.dumps({"tool": "agora_nonexistent_tool", "args": {}}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_bad.returncode, 0, p_bad.stderr)
        bad_out = json.loads(p_bad.stdout)
        self.assertFalse(bad_out["ok"])
        self.assertTrue(bad_out["isError"])

    def test_legacy_db_without_conversation_id_migrates_and_snapshots(self):
        import sqlite3
        from server.sidecar_api import get_snapshot

        legacy_db = Path(self.tmp.name) / "agora.sqlite3"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.execute(
                """
                CREATE TABLE sessions (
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
                    verification_mode TEXT NOT NULL DEFAULT 'findings_gates',
                    elimination_mode TEXT NOT NULL DEFAULT 'manual_approval',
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
                )
                """
            )
            conn.execute(
                "INSERT INTO sessions (session_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("sess-legacy", "LegacySession", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        from unittest import mock

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}, clear=False):
            snap = get_snapshot(self.tmp.name, session_id="sess-legacy")
        self.assertIn("hive", snap)
        self.assertIn("etag", snap)
        self.assertEqual(snap["active_session_id"], "sess-legacy")
        self.assertEqual(snap["session"]["title"], "LegacySession")

        # Verify index exists after migration and reopening DB is idempotent.
        conn2 = sqlite3.connect(str(legacy_db))
        try:
            idxs = {r[1] for r in conn2.execute("PRAGMA index_list(sessions)").fetchall()}
            self.assertIn("idx_sessions_conv_status_updated", idxs)
        finally:
            conn2.close()

        # When another conversation opens an empty scope while unbound legacy session exists,
        # backend MUST surface LEGACY_UNBOUND_SESSIONS diagnostic instead of silent empty state.
        snap_other = get_snapshot(self.tmp.name, conversation_id="conv-new-1")
        self.assertEqual(snap_other["active_session_id"], "")
        self.assertEqual(snap_other["diagnostics"]["code"], "LEGACY_UNBOUND_SESSIONS")
        self.assertEqual(snap_other["diagnostics"]["unbound_session_count"], 1)

        # Clean empty DB MUST NOT emit legacy warning.
        empty_dir = Path(self.tmp.name) / "empty_db_dir"
        empty_dir.mkdir(exist_ok=True)
        snap_empty = get_snapshot(empty_dir, conversation_id="conv-new-1")
        self.assertNotIn("diagnostics", snap_empty)

    def test_board_always_expanded_cleanup_and_bridge_redaction(self):
        app_js = (ROOT / "sidecars" / "agora_board" / "app.js").read_text(encoding="utf-8")
        main_mjs = (ROOT / "sidecars" / "agora_board" / "main.mjs").read_text(encoding="utf-8")
        hive_js = (ROOT / "sidecars" / "agora_board" / "hive.js").read_text(encoding="utf-8")
        self.assertNotIn("msg-more", app_js)
        self.assertNotIn("measureClamps", app_js)
        self.assertNotIn("expanded: new Set()", app_js)
        self.assertIn("LEGACY_UNBOUND_SESSIONS", app_js)
        self.assertIn("LEGACY_UNBOUND_SESSIONS", hive_js)
        self.assertIn("redactSecrets", main_mjs)
        self.assertIn("AGORA_BRIDGE_FAILED", main_mjs)

        # Verify agents frontmatter separates read-only agora-worker, write-capable agora-coder, and agora-monitor.
        for name, must_have, must_not in (
            ("agora-worker.md", ["tools:", "read_file", "send_message"], ["write_file", "edit_file", "run_command"]),
            ("agora-coder.md", ["tools:", "write_file", "edit_file", "run_command"], []),
            ("agora-monitor.md", ["tools:", "send_message", "schedule"], ["write_file", "run_command"]),
        ):
            src = (ROOT / "agents" / name).read_text(encoding="utf-8")
            fm = src.split("---", 2)[1]
            for tok in must_have:
                self.assertIn(tok, fm, f"{name} missing {tok}")
            for tok in must_not:
                self.assertNotIn(tok, fm, f"{name} should not grant {tok}")


if __name__ == "__main__":
    unittest.main()

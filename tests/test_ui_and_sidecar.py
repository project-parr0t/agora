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

    def test_sidecar_action_host_conversation_isolation_and_strict_reset_bool(self):
        from server.sidecar_api import _compute_db_fingerprint, run_action
        from server.hive_db import connect_db, utc_now

        svc = AgoraService(self.tmp.name)
        s_a = svc.call_tool(
            "agora_session_create",
            {"title": "ConvA", "goal": "A", "conversation_id": "conv-a"},
        )["structuredContent"]["session_id"]
        s_b = svc.call_tool(
            "agora_session_create",
            {"title": "ConvB", "goal": "B", "conversation_id": "conv-b"},
        )["structuredContent"]["session_id"]
        svc.call_tool(
            "agora_agent_register",
            {"session_id": s_b, "agent_id": "w-b", "display_name": "WB", "role": "worker", "provider_id": "agy-native", "model_id": "gemini"},
        )
        # Create a pending decision in conv-b.
        dec_res = svc.call_tool(
            "agora_expert_decision_escalate",
            {"session_id": s_b, "title": "Secret B Decision", "summary": "Only conv-b CEO"},
        )
        self.assertFalse(dec_res["isError"], dec_res)
        dec_b = dec_res["structuredContent"]["decision_id"]

        # Create a pending reset request in conv-b.
        for bad_val in (None, False, "false", "true", 1):
            args = {"conversation_id": "conv-b", "reason": "bad bool"}
            if bad_val is not None:
                args["confirm_request_only"] = bad_val
            out_bad = run_action(self.tmp.name, tool="agora_hive_reset", args=args, conversation_id="conv-b")
            self.assertFalse(out_bad["ok"], f"Expected rejection for confirm_request_only={bad_val!r}")
            self.assertTrue(out_bad["isError"])
            self.assertIn("PERMISSION_DENIED", out_bad["summary"])

        ok_ticket = run_action(
            self.tmp.name,
            tool="agora_hive_reset",
            args={"conversation_id": "conv-b", "reason": "valid ticket", "confirm_request_only": True},
            conversation_id="conv-b",
        )
        self.assertTrue(ok_ticket["ok"], ok_ticket)
        req_b = ok_ticket["data"]["request_id"]

        # 1. Nested payload.session_id in agora_app_manage_entity MUST be blocked cross-conversation.
        deny_manage = run_action(
            self.tmp.name,
            tool="agora_app_manage_entity",
            args={
                "action": "manage_permissions",
                "payload": {
                    "session_id": s_b,
                    "target_kind": "agent",
                    "target_id": "w-b",
                    "action": "grant",
                    "permissions": {"workspace_write": True},
                },
            },
            conversation_id="conv-a",
        )
        self.assertFalse(deny_manage["ok"])
        self.assertEqual(deny_manage["data"].get("error"), "CONVERSATION_MISMATCH")

        # 2. Nested payload.session_id in agora_app_control_session MUST be blocked cross-conversation.
        deny_ctrl = run_action(
            self.tmp.name,
            tool="agora_app_control_session",
            args={"action": "pause", "payload": {"session_id": s_b}},
            conversation_id="conv-a",
        )
        self.assertFalse(deny_ctrl["ok"])
        self.assertEqual(deny_ctrl["data"].get("error"), "CONVERSATION_MISMATCH")

        # 3. Conflicting top-level vs payload session_id MUST be rejected.
        deny_conflict = run_action(
            self.tmp.name,
            tool="agora_app_control_session",
            args={"action": "pause", "session_id": s_a, "payload": {"session_id": s_b}},
            conversation_id="conv-a",
        )
        self.assertFalse(deny_conflict["ok"])
        self.assertEqual(deny_conflict["data"].get("error"), "CONVERSATION_MISMATCH")

        # 4. create with mismatched payload.conversation_id MUST be rejected; omitted binds to host_conv.
        deny_create = run_action(
            self.tmp.name,
            tool="agora_app_control_session",
            args={"action": "create", "payload": {"title": "Spoof", "goal": "x", "conversation_id": "conv-b"}},
            conversation_id="conv-a",
        )
        self.assertFalse(deny_create["ok"])
        self.assertEqual(deny_create["data"].get("error"), "CONVERSATION_MISMATCH")

        ok_create = run_action(
            self.tmp.name,
            tool="agora_app_control_session",
            args={"action": "create", "payload": {"title": "BoundToA", "goal": "ok"}},
            conversation_id="conv-a",
        )
        self.assertTrue(ok_create["ok"], ok_create)
        self.assertEqual(ok_create["data"].get("conversation_id"), "conv-a")

        # 5. ID-only resolve_reset MUST block cross-conversation request_id and allow own.
        deny_reset_res = run_action(
            self.tmp.name,
            tool="agora_app_resolve_reset",
            args={"request_id": req_b, "scope": "deny"},
            conversation_id="conv-a",
        )
        self.assertFalse(deny_reset_res["ok"])
        self.assertEqual(deny_reset_res["data"].get("error"), "CONVERSATION_MISMATCH")

        ok_reset_res = run_action(
            self.tmp.name,
            tool="agora_app_resolve_reset",
            args={"request_id": req_b, "scope": "deny"},
            conversation_id="conv-b",
        )
        self.assertTrue(ok_reset_res["ok"], ok_reset_res)

        # 6. ID-only resolve_decision MUST block cross-conversation decision_id and allow own.
        deny_dec = run_action(
            self.tmp.name,
            tool="agora_app_manage_entity",
            args={
                "action": "resolve_decision",
                "payload": {"decision_id": dec_b, "resolution": "approved", "resolved_by": "ceo_user"},
            },
            conversation_id="conv-a",
        )
        self.assertFalse(deny_dec["ok"])
        self.assertEqual(deny_dec["data"].get("error"), "CONVERSATION_MISMATCH")

        ok_dec = run_action(
            self.tmp.name,
            tool="agora_app_manage_entity",
            args={
                "action": "resolve_decision",
                "payload": {"decision_id": dec_b, "resolution": "approved", "resolved_by": "ceo_user"},
            },
            conversation_id="conv-b",
        )
        self.assertTrue(ok_dec["ok"], ok_dec)

        # 6b. Unknown request_id and unknown decision_id MUST be denied (non-disclosing) BEFORE svc.call_tool dispatch.
        from unittest import mock
        from server.sidecar_api import _run_action_with_service

        with mock.patch.object(svc, "call_tool", side_effect=AssertionError("call_tool must not be called")) as spy:
            deny_unk_req = _run_action_with_service(
                svc,
                tool="agora_app_resolve_reset",
                args={"request_id": "req-does-not-exist", "scope": "deny"},
                conversation_id="conv-a",
            )
            deny_unk_dec = _run_action_with_service(
                svc,
                tool="agora_app_manage_entity",
                args={
                    "action": "resolve_decision",
                    "payload": {"decision_id": "dec-does-not-exist", "resolution": "approved", "resolved_by": "ceo_user"},
                },
                conversation_id="conv-a",
            )
            self.assertEqual(spy.call_count, 0)
        self.assertFalse(deny_unk_req["ok"])
        self.assertEqual(deny_unk_req["data"].get("error"), "CONVERSATION_MISMATCH")
        self.assertEqual(
            deny_unk_req["summary"].replace("req-does-not-exist", "<ID>"),
            deny_reset_res["summary"].replace(req_b, "<ID>"),
        )
        self.assertFalse(deny_unk_dec["ok"])
        self.assertEqual(deny_unk_dec["data"].get("error"), "CONVERSATION_MISMATCH")
        self.assertEqual(
            deny_unk_dec["summary"].replace("dec-does-not-exist", "<ID>"),
            deny_dec["summary"].replace(dec_b, "<ID>"),
        )

        # 7. Same-conversation control_session pause succeeds.
        ok_ctrl = run_action(
            self.tmp.name,
            tool="agora_app_control_session",
            args={"action": "pause", "payload": {"session_id": s_a}},
            conversation_id="conv-a",
        )
        self.assertTrue(ok_ctrl["ok"], ok_ctrl)

        # 8. provider_runs insert changes _compute_db_fingerprint (append-only receipt table).
        conn = connect_db(svc.db_path)
        try:
            fp_before = _compute_db_fingerprint(conn, s_b, "conv-b", 0, "")
            conn.execute(
                """
                INSERT INTO provider_runs (run_id, session_id, agent_id, provider_id, model_id, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("run-fp-1", s_b, "w-b", "agy-native", "gemini", "ok", utc_now()),
            )
            conn.commit()
            fp_after = _compute_db_fingerprint(conn, s_b, "conv-b", 0, "")
            self.assertNotEqual(fp_before, fp_after)
        finally:
            conn.close()

    def test_ui_security_and_state_sync_regressions(self):
        app_js = (SIDECAR_DIR / "app.js").read_text(encoding="utf-8")
        hive_js = (SIDECAR_DIR / "hive.js").read_text(encoding="utf-8")
        main_mjs = (SIDECAR_DIR / "main.mjs").read_text(encoding="utf-8")
        bridge_js = (SIDECAR_DIR / "mcp_bridge.js").read_text(encoding="utf-8")

        # main.mjs host conversation precedence + stdin error/write callback handling
        self.assertIn("function resolveConversationId(data)", main_mjs)
        self.assertIn("CONVERSATION_MISMATCH", main_mjs)
        self.assertIn("child.stdin.on('error'", main_mjs)
        self.assertIn("let exited = false;", main_mjs)

        # app.js postMessage source check, canonical channel helper, archived guard, viewAs submit guard, reload gate
        self.assertIn("ev.source !== window.parent", app_js)
        self.assertIn("const entry = ensure(p.channel || '#public');", app_js)
        self.assertIn("function openChannel(ch)", app_js)
        self.assertIn("isSessionClosed(s.session)", app_js)
        self.assertIn("state.transport === 'sidecar' && state.buildId", app_js)
        self.assertIn("state.hiddenAgents.clear();", app_js)
        self.assertIn("state.publicCat = 'all';", app_js)
        self.assertIn("df-cat-pills", app_js)

        # hive.js shared closed predicate, copyTextSafe, mixed-roster helpers
        self.assertIn("const isSessionClosed =", hive_js)
        self.assertIn("copyTextSafe(", hive_js)
        self.assertIn("function _clusterTeamList(", hive_js)
        self.assertIn("function _membersForClusterTeam(", hive_js)

        # mcp_bridge.js idempotent teardown cleanup
        self.assertIn("function teardown()", bridge_js)
        self.assertIn("removeEventListener('message', onMessage)", bridge_js)
        self.assertIn("ro.disconnect()", bridge_js)

        # Behavioral Node smoke checks on mixed-roster helpers and canonical channel normalization.
        node_script = """
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const hiveSrc = fs.readFileSync('sidecars/agora_board/hive.js', 'utf8');
        const fnTeamList = hiveSrc.match(/function _clusterTeamList[\\s\\S]*?\\n  \\}/)[0];
        const fnMembers = hiveSrc.match(/function _membersForClusterTeam[\\s\\S]*?\\n  \\}/)[0];
        const { _clusterTeamList, _membersForClusterTeam } = new Function(`${fnTeamList}; ${fnMembers}; return { _clusterTeamList, _membersForClusterTeam };`)();
        const isl = { teams: [{ team_id: 't1', name: 'T1' }], bees: ['lead1', 'a1', 'a2', 'ghost'] };
        const am = new Map([
          ['lead1', { team_id: '' }],
          ['a1', { team_id: 't1' }],
          ['a2', { team_id: 't1' }],
          ['ghost', { team_id: 'deleted-team' }],
        ]);
        const list = _clusterTeamList(isl, am, 'Members', 'Unassigned');
        assert.equal(list.length, 2);
        assert.equal(list[1].team_id, '_unassigned');
        const seen = list.flatMap((t) => _membersForClusterTeam(isl, t.team_id, am));
        assert.deepEqual(seen.sort(), ['a1', 'a2', 'ghost', 'lead1']);

        // Verify collectChannels canonical ensure() handles 'public' and '#public' together.
        const appSrc = fs.readFileSync('sidecars/agora_board/app.js', 'utf8');
        const fnCollect = appSrc.match(/function collectChannels\\(\\)[\\s\\S]*?\\n  \\}/)[0];
        const collect = new Function('state', `${fnCollect}; return collectChannels();`);
        const chans = collect({ snap: { posts: [{ channel: 'public' }, { channel: '#public' }, { channel: 'custom' }], clusters: [], teams: [] } });
        assert.equal(chans.find((c) => c.name === '#public').count, 2);
        assert.equal(chans.find((c) => c.name === '#custom').count, 1);

        // Verify mcp_bridge.js teardown acknowledges before disposing and clears pending requests.
        const brSrc = fs.readFileSync('sidecars/agora_board/mcp_bridge.js', 'utf8');
        const sent = [];
        const listenersMap = new Map();
        const disconnected = { count: 0 };
        const win = {
          parent: null,
          addEventListener: (ev, fn) => listenersMap.set(ev, fn),
          removeEventListener: (ev, fn) => { if (listenersMap.get(ev) === fn) listenersMap.delete(ev); },
        };
        win.parent = { postMessage: (m) => sent.push(m) };
        const sandbox = {
          window: win,
          document: { documentElement: { dataset: {}, style: { setProperty() {} }, scrollHeight: 100 }, body: {}, getElementById: () => null },
          ResizeObserver: class { observe() {} disconnect() { disconnected.count++; } },
          requestAnimationFrame: (cb) => cb(),
          setTimeout, clearTimeout,
        };
        new Function('window', 'document', 'ResizeObserver', 'requestAnimationFrame', 'setTimeout', 'clearTimeout', brSrc)(
          sandbox.window, sandbox.document, sandbox.ResizeObserver, sandbox.requestAnimationFrame, sandbox.setTimeout, sandbox.clearTimeout
        );
        const onMsg = listenersMap.get('message');
        assert.equal(typeof onMsg, 'function');
        const pendingCall = win.AgoraMcpBridge.callTool('agora_app_sync', {});
        onMsg({ source: win.parent, data: { jsonrpc: '2.0', id: 99, method: 'ui/resource-teardown', params: {} } });
        assert.equal(sent.some((m) => m.id === 99 && m.result), true);
        assert.equal(listenersMap.has('message'), false);
        pendingCall.then(() => { throw new Error('should reject'); }, (err) => { assert.match(err.message, /torn down/i); });
        """
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node regression check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")

    def test_mcp_launcher_buffered_tools_list_and_sidecar_build_id_cache(self):
        from unittest import mock
        from server import mcp_launcher, sidecar_api

        # 1. Buffered mcp_launcher handles full tools/list JSON payload cleanly.
        wh = mcp_launcher._WorkerHandle(["--data-dir", self.tmp.name])
        init_msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        }
        try:
            wh._spawn(None)
            init_resp = wh._roundtrip(init_msg)
            self.assertIn("result", init_resp)
            tools_resp = wh.forward({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, init_msg)
            self.assertIn("result", tools_resp)
            self.assertGreaterEqual(len(tools_resp["result"]["tools"]), 50)
        finally:
            wh.close()

        # 2. sidecar_api._get_plugin_build_id caches within TTL window.
        with mock.patch.object(sidecar_api, "compute_plugin_build_id", return_value="abc123def456") as m_bid:
            sidecar_api._BUILD_ID_CACHE = (0.0, "")
            self.assertEqual(sidecar_api._get_plugin_build_id(force=True), "abc123def456")
            self.assertEqual(sidecar_api._get_plugin_build_id(), "abc123def456")
            self.assertEqual(m_bid.call_count, 1)
            sidecar_api._BUILD_ID_CACHE = (0.0, "")

        # 3. main.mjs resolvePythonBin resolves real Python without blocking execFileSync when present on PATH.
        src = (SIDECAR_DIR / "main.mjs").read_text(encoding="utf-8")
        fn_code = src[src.index("let cachedPythonBin"):src.index("function resolveDataDir")]
        node_script = (
            "const assert = require('node:assert/strict');\n"
            "const { accessSync, constants, statSync } = require('node:fs');\n"
            "const { delimiter, isAbsolute, join } = require('node:path');\n"
            "let execCalls = 0;\n"
            "const execFileSync = () => { execCalls++; throw new Error('must not spawn on fast PATH hit'); };\n"
            + fn_code
            + "\nconst resolved = resolvePythonBin();\n"
            "assert.ok(resolved && resolved.length > 0);\n"
            "assert.equal(execCalls, 0, 'expected fast non-spawning PATH resolution');\n"
            "if (process.platform === 'win32') assert.equal(/\\\\microsoft\\\\windowsapps\\\\/i.test(resolved), false);\n"
            "console.log('FAST_PY_OK:' + resolved);\n"
        )
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"resolvePythonBin check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")


if __name__ == "__main__":
    unittest.main()

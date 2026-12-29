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


if __name__ == "__main__":
    unittest.main()

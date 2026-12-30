"""End-to-end 6-team company orchestration, live loopback Web Board parity/isolation, and Claude CLI smoke tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import SCHEMA_VERSION  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402
from server.web_board import get_web_board_status, stop_all_web_boards, stop_web_board  # noqa: E402

CLI_SCRIPT = ROOT / "claude-plugin" / "scripts" / "agora_cli.py"
STATIC_DIR = ROOT / "sidecars" / "agora_board"
PARITY_FILES = ("index.html", "styles.css", "hive.css", "app.js", "hive.js", "mcp_bridge.js")


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as exc:
        body = exc.read()
        hdr = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        exc.close()
        return int(exc.code), hdr, body


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _run_cli(data_dir: Path, *args: str, timeout: float = 20.0) -> tuple[int, dict, str]:
    env = dict(os.environ)
    env["AGORA_DATA_DIR"] = str(data_dir)
    proc = subprocess.run(
        [sys.executable, "-B", "-W", "always::ResourceWarning", str(CLI_SCRIPT), "--data-dir", str(data_dir), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    payload: dict = {}
    if proc.stdout.strip():
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return proc.returncode, payload, proc.stderr


class TestCompanyOrchestrationE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        try:
            stop_web_board(str(self.data_dir))
        except Exception:
            pass
        stop_all_web_boards()
        self._tmp.cleanup()

    def _bootstrap_company(self, svc: AgoraService, *, conversation_id: str = "conv_company") -> str:
        res = svc.call_tool(
            "agora_session_bootstrap",
            {
                "conversation_id": conversation_id,
                "preset": "expert_system",
                "title": "6-Team Company Orchestration E2E",
                "compile_prompts": True,
                "start_autonomous": False,
                "clusters": [
                    {"cluster_id": "management-cluster", "name": "Management"},
                    {"cluster_id": "audit-cluster", "name": "Audit"},
                    {"cluster_id": "claude-impl-cluster", "name": "Claude Impl"},
                    {"cluster_id": "orchestration-cluster", "name": "Orchestration"},
                    {"cluster_id": "optimization-cluster", "name": "Optimization"},
                    {"cluster_id": "qa-cluster", "name": "QA"},
                ],
                "agents": [
                    {"agent_id": "mgmt-lead", "display_name": "Mgmt Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "management-cluster", "role": "coordinator"},
                    {"agent_id": "mgmt-pm", "display_name": "Mgmt PM", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "management-cluster", "role": "pm"},
                    {"agent_id": "audit-lead", "display_name": "Audit Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "audit-cluster", "role": "auditor"},
                    {"agent_id": "audit-reviewer", "display_name": "Audit Reviewer", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "audit-cluster", "role": "reviewer"},
                    {"agent_id": "claude-lead", "display_name": "Claude Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "claude-impl-cluster", "role": "reviewer"},
                    {"agent_id": "claude-coder", "display_name": "Claude Coder", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "claude-impl-cluster", "role": "worker"},
                    {"agent_id": "orch-lead", "display_name": "Orch Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "orchestration-cluster", "role": "reviewer"},
                    {"agent_id": "orch-coder", "display_name": "Orch Coder", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "orchestration-cluster", "role": "worker"},
                    {"agent_id": "opt-lead", "display_name": "Opt Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "optimization-cluster", "role": "reviewer"},
                    {"agent_id": "opt-coder", "display_name": "Opt Coder", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "optimization-cluster", "role": "worker"},
                    {"agent_id": "qa-lead", "display_name": "QA Lead", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "qa-cluster", "role": "verifier"},
                    {"agent_id": "qa-engineer", "display_name": "QA Engineer", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "qa-cluster", "role": "worker"},
                ],
                "role_assignments": [
                    {"agent_id": "mgmt-pm", "role": "pm", "cluster_id": "management-cluster"},
                    {"agent_id": "claude-coder", "role": "worker", "cluster_id": "claude-impl-cluster", "is_player_coach": False},
                    {"agent_id": "opt-lead", "role": "reviewer", "cluster_id": "optimization-cluster", "is_player_coach": True},
                ],
                "work_items": [
                    {"work_id": "work_plan_master", "title": "Master Plan", "cluster_id": "management-cluster", "owner_agent_id": "mgmt-pm", "work_kind": "plan"},
                    {"work_id": "work_claude_plugin", "title": "Claude Plugin", "cluster_id": "claude-impl-cluster", "owner_agent_id": "claude-coder", "depends_on": ["work_plan_master"]},
                    {"work_id": "work_orchestration_refactor", "title": "Orch Refactor", "cluster_id": "orchestration-cluster", "owner_agent_id": "orch-coder", "depends_on": ["work_plan_master"]},
                    {"work_id": "work_startup_optimization", "title": "Startup Opt", "cluster_id": "optimization-cluster", "owner_agent_id": "opt-coder", "depends_on": ["work_plan_master"]},
                    {"work_id": "work_qa_integration", "title": "QA Integration", "cluster_id": "qa-cluster", "owner_agent_id": "qa-engineer", "depends_on": ["work_claude_plugin", "work_orchestration_refactor", "work_startup_optimization"]},
                ],
                "quality_gates": [
                    {"cluster_id": "qa-cluster", "gate_name": "full_regression_and_benchmarks_passed", "status": "pending", "required": True, "producer_agent_id": "qa-engineer"},
                ],
            },
        )
        self.assertFalse(res.get("isError"), res)
        return str(res["structuredContent"]["session"]["session_id"])

    def test_company_orchestration_full_lifecycle(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 6)
        svc = AgoraService(self.data_dir)
        sid = self._bootstrap_company(svc)

        # 1. Execution items MUST be blocked before Audit approves work_plan_master.
        plan = svc.call_tool("agora_expert_dispatch_plan", {"session_id": sid})["structuredContent"]
        self.assertEqual(plan["summary"]["ready"], 1)
        self.assertEqual(plan["summary"]["blocked"], 4)

        blocked_claim = svc.call_tool(
            "agora_expert_work_lease",
            {"session_id": sid, "work_id": "work_claude_plugin", "agent_id": "claude-coder", "action": "claim"},
        )
        self.assertTrue(blocked_claim.get("isError"))

        # 2. Management claims & submits plan r1.
        self.assertFalse(
            svc.call_tool(
                "agora_expert_work_lease",
                {"session_id": sid, "work_id": "work_plan_master", "agent_id": "mgmt-pm", "action": "claim"},
            ).get("isError")
        )
        p1 = svc.call_tool(
            "agora_expert_plan_submit",
            {"session_id": sid, "work_id": "work_plan_master", "title": "Plan r1", "author_agent_id": "mgmt-pm", "revision": "r1"},
        )
        self.assertFalse(p1.get("isError"), p1)
        art_r1 = p1["structuredContent"]["artifact_id"]

        # 3. Governance denials: self-approval, non-audit role, omitted artifact_id.
        self.assertTrue(
            svc.call_tool(
                "agora_expert_plan_review",
                {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "mgmt-pm", "verdict": "approved", "artifact_id": art_r1},
            ).get("isError")
        )
        self.assertTrue(
            svc.call_tool(
                "agora_expert_plan_review",
                {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "claude-coder", "verdict": "approved", "artifact_id": art_r1},
            ).get("isError")
        )
        self.assertTrue(
            svc.call_tool(
                "agora_expert_plan_review",
                {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "claude-lead", "verdict": "approved", "artifact_id": art_r1},
            ).get("isError")
        )
        omitted_art = svc.call_tool(
            "agora_expert_plan_review",
            {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "audit-reviewer", "verdict": "approved", "artifact_id": ""},
        )
        self.assertTrue(omitted_art.get("isError"))
        self.assertIn("ARTIFACT_ID_REQUIRED", omitted_art["content"][0]["text"])

        # 4. Rejected transitions plan to blocked & clears current_artifact_id/plan_revision;
        #    forbids both re-lease and re-submit while keeping downstream blocked.
        rej = svc.call_tool(
            "agora_expert_plan_review",
            {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "audit-reviewer", "verdict": "rejected", "artifact_id": art_r1, "notes": "Missing security criteria"},
        )
        self.assertFalse(rej.get("isError"), rej)
        conn = svc._conn()
        try:
            row = conn.execute("SELECT status, current_artifact_id, plan_revision FROM work_items WHERE session_id=? AND work_id='work_plan_master'", (sid,)).fetchone()
            self.assertEqual(row["status"], "blocked")
            self.assertEqual(row["current_artifact_id"], "")
            self.assertEqual(row["plan_revision"], "")
        finally:
            conn.close()

        # Downstream stays blocked, and rejected item refuses re-lease & re-submit.
        self.assertTrue(
            svc.call_tool(
                "agora_expert_work_lease",
                {"session_id": sid, "work_id": "work_claude_plugin", "agent_id": "claude-coder", "action": "claim"},
            ).get("isError")
        )
        self.assertTrue(
            svc.call_tool(
                "agora_expert_work_lease",
                {"session_id": sid, "work_id": "work_plan_master", "agent_id": "mgmt-pm", "action": "claim"},
            ).get("isError")
        )
        self.assertTrue(
            svc.call_tool(
                "agora_expert_plan_submit",
                {"session_id": sid, "work_id": "work_plan_master", "title": "Plan r2", "author_agent_id": "mgmt-pm", "revision": "r2"},
            ).get("isError")
        )

        # 5. Revision loop on a fresh DB/session: changes_requested -> ready -> re-claim -> approved unlocks execution.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        svc = AgoraService(Path(tmp2.name))
        sid = self._bootstrap_company(svc, conversation_id="conv_company_pass")
        self.assertFalse(
            svc.call_tool(
                "agora_expert_work_lease",
                {"session_id": sid, "work_id": "work_plan_master", "agent_id": "mgmt-pm", "action": "claim"},
            ).get("isError")
        )
        p2 = svc.call_tool(
            "agora_expert_plan_submit",
            {"session_id": sid, "work_id": "work_plan_master", "title": "Plan r1", "author_agent_id": "mgmt-pm", "revision": "r1"},
        )
        self.assertFalse(p2.get("isError"), p2)
        art_r2 = p2["structuredContent"]["artifact_id"]
        cr = svc.call_tool(
            "agora_expert_plan_review",
            {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "audit-lead", "verdict": "changes_requested", "artifact_id": art_r2, "notes": "Add latency bounds"},
        )
        self.assertFalse(cr.get("isError"), cr)
        conn = svc._conn()
        try:
            self.assertEqual(
                conn.execute("SELECT status FROM work_items WHERE session_id=? AND work_id='work_plan_master'", (sid,)).fetchone()["status"],
                "ready",
            )
        finally:
            conn.close()

        self.assertFalse(
            svc.call_tool(
                "agora_expert_work_lease",
                {"session_id": sid, "work_id": "work_plan_master", "agent_id": "mgmt-pm", "action": "claim"},
            ).get("isError")
        )
        p3 = svc.call_tool(
            "agora_expert_plan_submit",
            {"session_id": sid, "work_id": "work_plan_master", "title": "Plan r2", "author_agent_id": "mgmt-pm", "revision": "r2"},
        )
        self.assertFalse(p3.get("isError"), p3)
        art_r3 = p3["structuredContent"]["artifact_id"]
        app_r3 = svc.call_tool(
            "agora_expert_plan_review",
            {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "audit-reviewer", "verdict": "approved", "artifact_id": art_r3, "notes": "Approved r2"},
        )
        self.assertFalse(app_r3.get("isError"), app_r3)

        plan_after = svc.call_tool("agora_expert_dispatch_plan", {"session_id": sid})["structuredContent"]
        self.assertEqual(plan_after["summary"]["ready"], 3)
        self.assertEqual(plan_after["summary"]["blocked"], 1)  # QA still waits on 3 impl tasks

        # 6. Execute 3 impl items, verify self-review denied, independent review unlocks QA.
        for wid, coder, rev in (
            ("work_claude_plugin", "claude-coder", "audit-reviewer"),
            ("work_orchestration_refactor", "orch-coder", "orch-lead"),
            ("work_startup_optimization", "opt-coder", "audit-lead"),
        ):
            self.assertFalse(
                svc.call_tool("agora_expert_work_lease", {"session_id": sid, "work_id": wid, "agent_id": coder, "action": "claim"}).get("isError")
            )
            art = svc.call_tool(
                "agora_expert_artifact_submit",
                {"session_id": sid, "work_id": wid, "title": f"{wid} deliverable", "author_agent_id": coder, "revision": "r1"},
            )
            self.assertFalse(art.get("isError"), art)
            # Self-review must be denied.
            self.assertTrue(
                svc.call_tool(
                    "agora_expert_review_submit",
                    {"session_id": sid, "work_id": wid, "reviewer_agent_id": coder, "verdict": "approved", "artifact_id": art["structuredContent"]["artifact_id"]},
                ).get("isError")
            )
            self.assertFalse(
                svc.call_tool(
                    "agora_expert_review_submit",
                    {"session_id": sid, "work_id": wid, "reviewer_agent_id": rev, "verdict": "approved", "artifact_id": art["structuredContent"]["artifact_id"], "notes": "Verified"},
                ).get("isError")
            )

        # QA unlocks now.
        plan_qa = svc.call_tool("agora_expert_dispatch_plan", {"session_id": sid})["structuredContent"]
        self.assertEqual(plan_qa["summary"]["ready"], 1)
        self.assertEqual(plan_qa["summary"]["blocked"], 0)

        # 7. Superseding an approved plan re-gates ready downstream work items.
        sup = svc.call_tool(
            "agora_expert_plan_submit",
            {"session_id": sid, "work_id": "work_plan_master", "title": "Plan r4 supersede", "author_agent_id": "mgmt-pm", "revision": "r4", "supersede": True},
        )
        self.assertFalse(sup.get("isError"), sup)
        self.assertIn("work_qa_integration", sup["structuredContent"]["regated_work_ids"])
        self.assertTrue(
            svc.call_tool("agora_expert_work_lease", {"session_id": sid, "work_id": "work_qa_integration", "agent_id": "qa-engineer", "action": "claim"}).get("isError")
        )
        self.assertFalse(
            svc.call_tool(
                "agora_expert_plan_review",
                {"session_id": sid, "work_id": "work_plan_master", "reviewer_agent_id": "audit-reviewer", "verdict": "approved", "artifact_id": sup["structuredContent"]["artifact_id"]},
            ).get("isError")
        )

        # 8. QA claims, submits, gets independent review, then verifies strict quality gate rules.
        self.assertFalse(
            svc.call_tool("agora_expert_work_lease", {"session_id": sid, "work_id": "work_qa_integration", "agent_id": "qa-engineer", "action": "claim"}).get("isError")
        )
        qa_art = svc.call_tool(
            "agora_expert_artifact_submit",
            {"session_id": sid, "work_id": "work_qa_integration", "title": "QA Suite", "author_agent_id": "qa-engineer", "revision": "r1"},
        )
        self.assertFalse(qa_art.get("isError"), qa_art)
        self.assertFalse(
            svc.call_tool(
                "agora_expert_review_submit",
                {"session_id": sid, "work_id": "work_qa_integration", "reviewer_agent_id": "qa-lead", "verdict": "approved", "artifact_id": qa_art["structuredContent"]["artifact_id"]},
            ).get("isError")
        )

        for bad_verifier in ("", "ghost-agent", "qa-engineer", "claude-coder", "opt-lead"):
            res_bad = svc.call_tool(
                "agora_quality_gate_set",
                {
                    "session_id": sid,
                    "cluster_id": "qa-cluster",
                    "gate_name": "full_regression_and_benchmarks_passed",
                    "status": "passed",
                    "verifier_agent_id": bad_verifier,
                },
            )
            self.assertTrue(res_bad.get("isError"), f"Expected denial for verifier={bad_verifier!r}")

        res_ok = svc.call_tool(
            "agora_quality_gate_set",
            {
                "session_id": sid,
                "cluster_id": "qa-cluster",
                "gate_name": "full_regression_and_benchmarks_passed",
                "status": "passed",
                "verifier_agent_id": "qa-lead",
                "evidence_ref": "e2e://passed",
            },
        )
        self.assertFalse(res_ok.get("isError"), res_ok)

    def test_mcp_web_board_default_off_opt_in_parity_isolation_and_shutdown(self) -> None:
        svc = AgoraService(self.data_dir)
        # Default off on agora_session_bootstrap.
        boot = svc.call_tool(
            "agora_session_bootstrap",
            {
                "conversation_id": "conv_host",
                "preset": "collaborative",
                "title": "Web Board Host",
                "compile_prompts": False,
                "start_autonomous": False,
                "clusters": [{"cluster_id": "c1", "name": "C1"}],
                "agents": [{"agent_id": "w1", "display_name": "W1", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "c1"}],
            },
        )
        self.assertFalse(boot.get("isError"), boot)
        self.assertNotIn("web_board", boot["structuredContent"])
        sid = boot["structuredContent"]["session"]["session_id"]
        self.assertFalse(get_web_board_status(str(self.data_dir))["running"])

        # Foreign session in same DB for cross-session denial tests.
        boot_foreign = svc.call_tool(
            "agora_session_bootstrap",
            {
                "conversation_id": "conv_foreign",
                "preset": "collaborative",
                "title": "Foreign",
                "compile_prompts": False,
                "start_autonomous": False,
                "clusters": [{"cluster_id": "cf", "name": "CF"}],
                "agents": [{"agent_id": "wf", "display_name": "WF", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "cf"}],
            },
        )
        sid_foreign = boot_foreign["structuredContent"]["session"]["session_id"]

        # Default off on agora_open.
        opened_off = svc.call_tool("agora_open", {"session_id": sid, "conversation_id": "conv_host"})
        self.assertFalse(opened_off.get("isError"), opened_off)
        self.assertNotIn("web_board", opened_off["structuredContent"])

        # Opt-in on agora_open starts strict 127.0.0.1 loopback server.
        opened = svc.call_tool("agora_open", {"session_id": sid, "conversation_id": "conv_host", "open_web_board": True})
        self.assertFalse(opened.get("isError"), opened)
        wb = opened["structuredContent"]["web_board"]
        self.assertTrue(wb["running"])
        self.assertEqual(wb["host"], "127.0.0.1")
        port = int(wb["port"])
        base = f"http://127.0.0.1:{port}"
        self.assertTrue(_is_port_open("127.0.0.1", port))

        # Exact byte-for-byte parity for all 6 sidecars/agora_board assets.
        for fname in PARITY_FILES:
            url_path = "/" if fname == "index.html" else f"/{fname}"
            code, _hdrs, body = _http_raw(base + url_path)
            self.assertEqual(code, 200, f"GET {url_path} failed")
            expected = (STATIC_DIR / fname).read_bytes()
            self.assertEqual(body, expected, f"Byte parity mismatch for {fname}")

        # Clean HTTP 200 /preload.js shim with javascript content-type.
        code_pl, hdrs_pl, body_pl = _http_raw(f"{base}/preload.js")
        self.assertEqual(code_pl, 200)
        self.assertIn("javascript", hdrs_pl.get("content-type", "").lower())
        self.assertIn(b"prefers-color-scheme", body_pl)

        # Live /api/agora snapshot scoped to host session.
        code_api, _h, raw_api = _http_raw(f"{base}/api/agora?session_id={sid}&conversation_id=conv_host")
        self.assertEqual(code_api, 200)
        snap = json.loads(raw_api.decode("utf-8"))
        self.assertEqual(snap["active_session_id"], sid)
        self.assertTrue(snap.get("etag"))

        # Allowed POST /api/agora/action (agora_post with matching conversation_id).
        code_ok, _h, raw_ok = _http_raw(
            f"{base}/api/agora/action",
            method="POST",
            headers={"Origin": base},
            json_body={
                "tool": "agora_post",
                "conversation_id": "conv_host",
                "args": {"session_id": sid, "channel": "#public", "author_agent_id": "w1", "body": "Web board smoke post"},
            },
        )
        self.assertEqual(code_ok, 200, raw_ok)
        self.assertTrue(json.loads(raw_ok.decode("utf-8"))["ok"])

        # Security denials: disallowed tool, foreign session, top-level & nested conv mismatch, bad Host/Origin.
        for label, headers, payload in (
            ("disallowed_tool", {"Origin": base}, {"tool": "agora_expert_work_create", "conversation_id": "conv_host", "args": {"session_id": sid, "title": "bad"}}),
            ("foreign_session", {"Origin": base}, {"tool": "agora_post", "conversation_id": "conv_host", "args": {"session_id": sid_foreign, "channel": "#public", "author_agent_id": "wf", "body": "x"}}),
            ("top_level_conv_mismatch", {"Origin": base}, {"tool": "agora_post", "conversation_id": "conv_evil", "args": {"session_id": sid, "channel": "#public", "author_agent_id": "w1", "body": "x"}}),
            ("nested_conv_mismatch", {"Origin": base}, {"tool": "agora_app_sync", "conversation_id": "conv_host", "args": {"session_id": sid, "conversation_id": "conv_evil"}}),
            ("bad_host", {"Host": "evil.example:9999", "Origin": base}, {"tool": "agora_post", "conversation_id": "conv_host", "args": {"session_id": sid, "channel": "#public", "author_agent_id": "w1", "body": "x"}}),
            ("bad_origin", {"Origin": "http://evil.example"}, {"tool": "agora_post", "conversation_id": "conv_host", "args": {"session_id": sid, "channel": "#public", "author_agent_id": "w1", "body": "x"}}),
        ):
            code_deny, _h, body_deny = _http_raw(f"{base}/api/agora/action", method="POST", headers=headers, json_body=payload)
            self.assertEqual(code_deny, 403, f"Expected 403 for {label}, got {code_deny}: {body_deny!r}")

        # Closing session stops the listener cleanly.
        close_res = svc.call_tool("agora_session_close", {"session_id": sid})
        self.assertFalse(close_res.get("isError"), close_res)
        self.assertFalse(_is_port_open("127.0.0.1", port))
        self.assertFalse(get_web_board_status(str(self.data_dir))["running"])

    def test_claude_cli_smoke_against_temp_db(self) -> None:
        boot_payload = {
            "conversation_id": "conv_cli_e2e",
            "preset": "expert_system",
            "title": "CLI E2E",
            "compile_prompts": False,
            "start_autonomous": False,
            "clusters": [
                {"cluster_id": "mgmt", "name": "Mgmt"},
                {"cluster_id": "audit", "name": "Audit"},
            ],
            "agents": [
                {"agent_id": "pm1", "display_name": "PM", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "mgmt", "role": "pm"},
                {"agent_id": "aud1", "display_name": "Auditor", "provider_id": "agy-native", "model_id": "gemini-4-neon-high", "cluster_id": "audit", "role": "auditor"},
            ],
        }
        rc, boot, err = _run_cli(self.data_dir, "bootstrap", "--web", "--no-autonomous", "--json", json.dumps(boot_payload))
        self.assertEqual(rc, 0, f"bootstrap failed: {boot} stderr={err}")
        self.assertEqual(err.strip(), "", f"ResourceWarning/stderr: {err}")
        self.assertTrue(boot["ok"])
        sid = boot["data"]["session"]["session_id"]
        wb = boot["data"]["web_board"]
        self.assertTrue(wb["running"])
        self.assertEqual(wb["host"], "127.0.0.1")
        port = int(wb["port"])
        base = f"http://127.0.0.1:{port}"
        try:
            rc_st, st, err_st = _run_cli(self.data_dir, "web-board", "status")
            self.assertEqual(rc_st, 0, err_st)
            self.assertTrue(st["data"]["running"])
            self.assertEqual(int(st["data"]["port"]), port)

            code_idx, _h, body_idx = _http_raw(f"{base}/")
            self.assertEqual(code_idx, 200)
            self.assertEqual(body_idx, (STATIC_DIR / "index.html").read_bytes())

            code_pl, hdrs_pl, _b = _http_raw(f"{base}/preload.js")
            self.assertEqual(code_pl, 200)
            self.assertIn("javascript", hdrs_pl.get("content-type", "").lower())

            code_api, _h, raw_api = _http_raw(f"{base}/api/agora?session_id={sid}&conversation_id=conv_cli_e2e")
            self.assertEqual(code_api, 200)
            self.assertEqual(json.loads(raw_api.decode("utf-8"))["active_session_id"], sid)

            rc_plan, plan_out, err_plan = _run_cli(self.data_dir, "plan", "--session-id", sid)
            self.assertEqual(rc_plan, 0, err_plan)
            self.assertTrue(plan_out["ok"])

            # Generic call must block agora_app_* internal tools.
            rc_blk, blk, _err_blk = _run_cli(self.data_dir, "call", "agora_app_sync", "--json", "{}")
            self.assertNotEqual(rc_blk, 0)
            self.assertFalse(blk["ok"])

            rc_stop, stopped, err_stop = _run_cli(self.data_dir, "web-board", "stop")
            self.assertEqual(rc_stop, 0, err_stop)
            self.assertFalse(stopped["data"]["running"])
            self.assertFalse(_is_port_open("127.0.0.1", port))

            rc_cls, cls_out, err_cls = _run_cli(self.data_dir, "close", "--session-id", sid)
            self.assertEqual(rc_cls, 0, err_cls)
            self.assertTrue(cls_out["ok"])
        finally:
            _run_cli(self.data_dir, "web-board", "stop")

    def test_mcp_stdio_process_exit_stops_web_board(self) -> None:
        env = dict(os.environ)
        env["AGORA_DATA_DIR"] = str(self.data_dir)
        proc = subprocess.Popen(
            [sys.executable, "-B", "-W", "always::ResourceWarning", str(ROOT / "server" / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=-1,
        )
        port = 0
        try:
            def rpc(msg: dict) -> dict:
                assert proc.stdin and proc.stdout
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()
                line = proc.stdout.readline()
                self.assertTrue(line, "mcp_server exited unexpectedly")
                return json.loads(line.decode("utf-8"))

            init_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "qa-e2e", "version": "1.0"}},
                }
            )
            self.assertEqual(init_res["id"], 1)

            open_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "agora_open", "arguments": {"conversation_id": "conv_exit", "open_web_board": True}},
                }
            )
            wb = open_res["result"]["structuredContent"]["web_board"]
            self.assertTrue(wb["running"])
            port = int(wb["port"])
            self.assertTrue(_is_port_open("127.0.0.1", port))

            # Closing stdin triggers graceful process exit and listener shutdown.
            assert proc.stdin
            proc.stdin.close()
            rc = proc.wait(timeout=8.0)
            self.assertEqual(rc, 0)
            self.assertFalse(_is_port_open("127.0.0.1", port), f"Web Board listener still alive on port {port} after MCP exit")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            self.assertEqual(stderr_out.strip(), "", f"Unexpected mcp_server stderr: {stderr_out}")


if __name__ == "__main__":
    unittest.main()

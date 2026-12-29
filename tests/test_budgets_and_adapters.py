import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import connect_db
from server.mcp_server import AgoraService
from server.providers import codex_oauth_adapter
from server.providers.base import ProviderTurnResult
from server.providers.claude_cli_adapter import ClaudeCliAdapter, _reserve_isolated_dir
from server.providers.codex_oauth_adapter import CodexOAuthAdapter
from server.providers.opencodex_adapter import MAX_SHELL_OUTPUT_CHARS, OpenCodexAdapter, _execute_local_tool


class TestBudgetsAndAdapters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = AgoraService(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # --- B5: Token budget breaker + guarded OpenCodex run_shell ---

    def _register_ext_agent(self, sid: str, cid: str | None = None, name: str = "Worker"):
        return self.svc.call_tool(
            "agora_agent_register",
            {
                "session_id": sid,
                "cluster_id": cid,
                "display_name": name,
                "provider_id": "opencodex",
                "model_id": "mock-m",
                "skip_model_check": True,
            },
        )["structuredContent"]["agent"]["agent_id"]

    def test_b5_session_cluster_and_provider_token_budgets(self):
        def _fake_turn(tokens_each=60):
            return ProviderTurnResult(
                ok=True, provider_id="opencodex", requested_model="mock-m", reported_model="mock-m",
                text="ok", input_tokens=tokens_each, output_tokens=tokens_each,
            )

        with mock.patch.object(
            self.svc.registry,
            "assert_model_available",
            return_value={"status": "connected", "capabilities": {}},
        ):
            # 1. Session token budget exceeded (post-dispatch then pre-dispatch)
            sid1 = self.svc.call_tool(
                "agora_session_create", {"title": "SessBudget", "token_budget": 100}
            )["structuredContent"]["session_id"]
            a1 = self._register_ext_agent(sid1, name="S1")
            with mock.patch.object(OpenCodexAdapter, "run_turn", return_value=_fake_turn(60)):
                r1 = self.svc.call_tool(
                    "agora_dispatch_external", {"session_id": sid1, "agent_ids": [a1], "task_prompt": "hi", "auto_post": False}
                )
            self.assertTrue(r1["isError"])
            self.assertIn("BUDGET_EXCEEDED", r1["content"][0]["text"])
            self.assertTrue(r1["structuredContent"]["results"][0]["budget_exceeded"])

            # Subsequent call is blocked pre-dispatch without calling run_turn again.
            with mock.patch.object(OpenCodexAdapter, "run_turn", side_effect=AssertionError("must not execute")) as mocked:
                r1b = self.svc.call_tool(
                    "agora_dispatch_external", {"session_id": sid1, "agent_ids": [a1], "task_prompt": "hi again", "auto_post": False}
                )
                self.assertTrue(r1b["isError"])
                self.assertIn("BUDGET_EXCEEDED", r1b["content"][0]["text"])
                mocked.assert_not_called()

            # 2. Cluster token budget exceeded
            sid2 = self.svc.call_tool(
                "agora_session_create", {"title": "ClusterBudget", "token_budget": 0}
            )["structuredContent"]["session_id"]
            c2 = self.svc.call_tool(
                "agora_cluster_create", {"session_id": sid2, "name": "Capped", "token_budget": 50}
            )["structuredContent"]["cluster_id"]
            a2 = self._register_ext_agent(sid2, cid=c2, name="C1")
            with mock.patch.object(OpenCodexAdapter, "run_turn", return_value=_fake_turn(30)):
                r2 = self.svc.call_tool(
                    "agora_dispatch_external", {"session_id": sid2, "agent_ids": [a2], "task_prompt": "go", "auto_post": False}
                )
            self.assertTrue(r2["isError"])
            self.assertIn("BUDGET_EXCEEDED", r2["content"][0]["text"])
            self.assertIn(f"cluster:{c2}", r2["content"][0]["text"])

            # 3. Provider max_total_tokens exceeded
            conn = connect_db(self.svc.db_path)
            try:
                conn.execute(
                    "INSERT INTO provider_configs (provider_id, enabled, config_json, last_probe_json, updated_at) "
                    "VALUES ('opencodex', 1, ?, '{}', '2026-01-01T00:00:00Z') "
                    "ON CONFLICT(provider_id) DO UPDATE SET config_json = excluded.config_json",
                    (json.dumps({"max_total_tokens": 100}),),
                )
            finally:
                conn.close()
            sid3 = self.svc.call_tool(
                "agora_session_create", {"title": "ProvBudget", "token_budget": 0}
            )["structuredContent"]["session_id"]
            a3 = self._register_ext_agent(sid3, name="P1")
            with mock.patch.object(OpenCodexAdapter, "run_turn", side_effect=AssertionError("provider cap hit")):
                r3 = self.svc.call_tool(
                    "agora_dispatch_external", {"session_id": sid3, "agent_ids": [a3], "task_prompt": "go", "auto_post": False}
                )
            self.assertTrue(r3["isError"])
            self.assertIn("BUDGET_EXCEEDED", r3["content"][0]["text"])
            self.assertIn("provider:opencodex", r3["content"][0]["text"])

            # Confirm budget_exceeded events were persisted.
            conn = connect_db(self.svc.db_path)
            try:
                ev_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM events WHERE event_type = 'budget_exceeded'"
                ).fetchone()["c"]
                self.assertGreaterEqual(ev_cnt, 3)
            finally:
                conn.close()

    def test_b5_opencodex_guarded_run_shell(self):
        root = Path(self.tmp.name)

        # Denied when shell_exec is False (or omitted).
        denied = _execute_local_tool("run_shell", {"command": "echo hello"}, root, {"shell_exec": False})
        self.assertIn("ERROR:", denied)
        self.assertIn("shell_exec", denied)

        denied_default = _execute_local_tool("run_shell", {"command": "echo hello"}, root, {})
        self.assertIn("ERROR:", denied_default)

        # Allowed on safe command when shell_exec is True.
        safe_cmd = f'"{sys.executable}" -c "print(\'SAFE_SHELL_OK\')"'
        ok = _execute_local_tool("run_shell", {"command": safe_cmd}, root, {"shell_exec": True})
        self.assertIn("exit_code=0", ok)
        self.assertIn("SAFE_SHELL_OK", ok)

        # Blocked on protected Agora safety targets even when shell_exec is True.
        for bad_cmd in (
            "type agora.sqlite3",
            "del hooks\\enforce_agora.py",
            "dir backups/snapshot.db",
            "echo hive_reset_grants",
        ):
            blocked = _execute_local_tool("run_shell", {"command": bad_cmd}, root, {"shell_exec": True})
            self.assertIn("ERROR: blocked immutable Agora safety target.", blocked)

        # Truncates oversized stdout cleanly.
        big_cmd = f'"{sys.executable}" -c "print(\'X\' * {MAX_SHELL_OUTPUT_CHARS + 500})"'
        trunc = _execute_local_tool("run_shell", {"command": big_cmd}, root, {"shell_exec": True})
        self.assertIn("[stdout truncated]", trunc)

    # --- B6: Codex OAuth lock released during subprocess & --sandbox on resume ---

    def test_b6_codex_oauth_releases_lock_during_turn_and_passes_sandbox_on_resume(self):
        adapter = CodexOAuthAdapter()
        captured_argvs: list[list[str]] = []
        lock_acquired_from_other_thread: list[bool] = []

        def _fake_run(argv, **kwargs):
            captured_argvs.append(list(argv))
            # Check from a separate thread because _CODEX_AUTH_LOCK is an RLock (reentrant on same thread).
            def _probe_lock():
                got = codex_oauth_adapter._CODEX_AUTH_LOCK.acquire(blocking=False)
                if got:
                    codex_oauth_adapter._CODEX_AUTH_LOCK.release()
                lock_acquired_from_other_thread.append(got)

            t = threading.Thread(target=_probe_lock)
            t.start()
            t.join(timeout=2.0)

            out_lines = [
                json.dumps({"type": "thread.started", "thread_id": "thr_resumed_1"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex OK"}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}),
            ]
            return mock.Mock(returncode=0, stdout=("\n".join(out_lines) + "\n").encode("utf-8"), stderr=b"")

        receipts = Path(self.tmp.name) / "receipts"
        with mock.patch("server.providers.codex_oauth_adapter._find_codex_bin", return_value="/usr/bin/codex"), \
             mock.patch("subprocess.run", side_effect=_fake_run):
            res_rw = adapter.run_turn(
                model_id="gpt-5.4",
                system_prompt="sys",
                user_prompt="usr",
                effort="medium",
                permissions={"workspace_write": True},
                workspace_root=self.tmp.name,
                session_handle="thr_prev_99",
                config={},
                receipts_dir=receipts,
            )
            res_ro = adapter.run_turn(
                model_id="gpt-5.4",
                system_prompt="sys",
                user_prompt="usr",
                effort="low",
                permissions={"workspace_write": False},
                workspace_root=self.tmp.name,
                session_handle="thr_prev_99",
                config={},
                receipts_dir=receipts,
            )

        self.assertTrue(res_rw.ok)
        self.assertTrue(res_ro.ok)
        self.assertEqual(lock_acquired_from_other_thread, [True, True])
        # Verify resume invocation includes --sandbox with the right mode.
        self.assertIn("resume", captured_argvs[0])
        self.assertIn("--sandbox", captured_argvs[0])
        self.assertEqual(captured_argvs[0][captured_argvs[0].index("--sandbox") + 1], "workspace-write")
        self.assertIn("resume", captured_argvs[1])
        self.assertIn("--sandbox", captured_argvs[1])
        self.assertEqual(captured_argvs[1][captured_argvs[1].index("--sandbox") + 1], "read-only")

    # --- B7: Claude CLI model mismatch rejection & exclusive 0o700 workdir ---

    def test_b7_claude_cli_rejects_model_mismatch_and_uses_exclusive_0o700_dir(self):
        adapter = ClaudeCliAdapter()
        receipts = Path(self.tmp.name) / "receipts"

        # 1. Explicit model field mismatch MUST fail with MODEL_MISMATCH.
        mismatch_proc = mock.Mock(
            returncode=0,
            stdout=json.dumps({"result": "spoofed", "model": "claude-haiku-4-5", "usage": {"input_tokens": 1, "output_tokens": 1}}).encode("utf-8"),
            stderr=b"",
        )
        with mock.patch("server.providers.claude_cli_adapter._find_claude_bin", return_value="/usr/bin/claude"), \
             mock.patch("subprocess.run", return_value=mismatch_proc):
            res_bad = adapter.run_turn(
                model_id="claude-opus-4-6",
                system_prompt="sys",
                user_prompt="usr",
                effort="high",
                permissions={"workspace_read": True, "workspace_write": False, "shell_exec": False},
                workspace_root=self.tmp.name,
                session_handle="",
                config={},
                receipts_dir=receipts,
            )
        self.assertFalse(res_bad.ok)
        self.assertIn("MODEL_MISMATCH", res_bad.error)
        self.assertEqual(res_bad.reported_model, "claude-haiku-4-5")

        # 2. modelUsage-only mismatch MUST also fail.
        usage_mismatch_proc = mock.Mock(
            returncode=0,
            stdout=json.dumps({"result": "spoofed", "modelUsage": {"claude-sonnet-4-6": {"inputTokens": 2}}}).encode("utf-8"),
            stderr=b"",
        )
        with mock.patch("server.providers.claude_cli_adapter._find_claude_bin", return_value="/usr/bin/claude"), \
             mock.patch("subprocess.run", return_value=usage_mismatch_proc):
            res_bad2 = adapter.run_turn(
                model_id="claude-opus-4-6",
                system_prompt="sys",
                user_prompt="usr",
                effort="high",
                permissions={},
                workspace_root=self.tmp.name,
                session_handle="",
                config={},
                receipts_dir=receipts,
            )
        self.assertFalse(res_bad2.ok)
        self.assertIn("MODEL_MISMATCH", res_bad2.error)

        # 3. Exclusive 0o700 dir reservation retries on FileExistsError and cleans up after run_turn.
        observed_calls: list[tuple[str, int, bool]] = []
        observed_cwds: list[str] = []
        real_makedirs = os.makedirs

        def _spy_makedirs(path, mode=0o777, exist_ok=False):
            observed_calls.append((str(path), mode, exist_ok))
            if len(observed_calls) == 1:
                raise FileExistsError("simulated collision")
            return real_makedirs(path, mode=mode, exist_ok=exist_ok)

        def _fake_ok_run(argv, **kwargs):
            observed_cwds.append(str(kwargs.get("cwd") or ""))
            self.assertTrue(Path(kwargs["cwd"]).is_dir())
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"result": "ok", "model": "claude-opus-4-6", "usage": {"input_tokens": 2, "output_tokens": 3}}).encode("utf-8"),
                stderr=b"",
            )

        with mock.patch("server.providers.claude_cli_adapter._find_claude_bin", return_value="/usr/bin/claude"), \
             mock.patch("server.providers.claude_cli_adapter.os.makedirs", side_effect=_spy_makedirs), \
             mock.patch("subprocess.run", side_effect=_fake_ok_run):
            res_ok = adapter.run_turn(
                model_id="opus",
                system_prompt="sys",
                user_prompt="usr",
                effort="medium",
                permissions={},
                workspace_root="",  # force isolated dir path
                session_handle="",
                config={},
                receipts_dir=receipts,
            )

        self.assertTrue(res_ok.ok)
        self.assertEqual(len(observed_calls), 2)
        for _p, mode, exist_ok in observed_calls:
            self.assertEqual(mode, 0o700)
            self.assertFalse(exist_ok)
        self.assertEqual(len(observed_cwds), 1)
        self.assertFalse(Path(observed_cwds[0]).exists(), "isolated temp workdir must be cleaned up after turn")

        # Direct helper smoke test with custom parent.
        custom_parent = Path(self.tmp.name) / "claude_parent"
        custom_parent.mkdir()
        d = _reserve_isolated_dir(custom_parent)
        self.assertTrue(d.is_dir())
        self.assertEqual(d.parent, custom_parent)


if __name__ == "__main__":
    unittest.main()

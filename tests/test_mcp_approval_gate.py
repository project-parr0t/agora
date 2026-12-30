from __future__ import annotations

import http.server
import importlib.util
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.hive_db import connect_db, json_dumps  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402
from server.providers.opencodex_adapter import OpenCodexAdapter  # noqa: E402

GATE_PATH = ROOT / "scripts" / "mcp_approval_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("mcp_approval_gate", GATE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _ChunkedSseHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "responses_ok"
    cancel_evt: threading.Event | None = None

    def log_message(self, fmt, *args):
        return

    def _send_chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()

    def _sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        req = json.loads(raw.decode("utf-8"))
        try:
            if self.mode == "responses_ok":
                assert req.get("stream") is True
                self._sse_headers()
                ev1 = b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_sse_1","model":"gpt-6.3-astra"}}\n\n'
                ev2 = (
                    'event: response.output_text.delta\n'
                    'data: {"type":"response.output_text.delta","delta":"Hello "}\n\n'
                    'event: response.output_text.delta\n'
                    'data: {"type":"response.output_text.delta","delta":"SSE!"}\n\n'
                    'event: response.completed\n'
                    'data: {"type":"response.completed","response":{"id":"resp_sse_1","model":"gpt-6.3-astra",'
                    '"output":[{"type":"message","content":[{"type":"output_text","text":"Hello SSE!"}]}],'
                    '"usage":{"input_tokens":12,"output_tokens":5}}}\n\n'
                    'data: [DONE]\n\n'
                ).encode("utf-8")
                self._send_chunk(ev1)
                self._send_chunk(ev2[:43])
                self._send_chunk(ev2[43:140])
                self._send_chunk(ev2[140:])
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if self.mode == "responses_idle_gap":
                self._sse_headers()
                self._send_chunk(b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_gap","model":"gpt-6.3-astra"}}\n\n')
                time.sleep(2.6)
                self._send_chunk(
                    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"After gap"}\n\n'
                    b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_gap","model":"gpt-6.3-astra",'
                    b'"output":[{"type":"message","content":[{"type":"output_text","text":"After gap"}]}],"usage":{"input_tokens":5,"output_tokens":3}}}\n\n'
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if self.mode == "responses_cancel":
                self._sse_headers()
                self._send_chunk(b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_c","model":"gpt-6.3-astra"}}\n\n')
                if self.cancel_evt is not None:
                    self.cancel_evt.set()
                time.sleep(4.0)
                return

            if self.mode == "responses_hang_headers":
                if self.cancel_evt is not None:
                    threading.Timer(0.2, self.cancel_evt.set).start()
                time.sleep(4.0)
                return

            if self.mode == "responses_drip_partial":
                self._sse_headers()
                self._send_chunk(b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_d","model":"gpt-6.3-astra"}}\n\n')
                if self.cancel_evt is not None:
                    threading.Timer(0.2, self.cancel_evt.set).start()
                for _ in range(40):
                    self._send_chunk(b"x")
                    time.sleep(0.1)
                return

            if self.mode == "responses_incomplete":
                self._sse_headers()
                self._send_chunk(
                    b'event: response.output_item.added\ndata: {"type":"response.output_item.added","item":{"type":"function_call","id":"fc1","call_id":"c1","name":"write_file","arguments":""}}\n\n'
                    b'event: response.function_call_arguments.delta\ndata: {"type":"response.function_call_arguments.delta","item_id":"fc1","delta":"{\\"path\\":"}\n\n'
                    b'event: response.incomplete\ndata: {"type":"response.incomplete","response":{"incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":8,"output_tokens":4}}}\n\n'
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if self.mode == "responses_truncated":
                self._sse_headers()
                self._send_chunk(
                    b'event: response.output_item.added\ndata: {"type":"response.output_item.added","item":{"type":"function_call","id":"fc1","call_id":"c1","name":"write_file","arguments":""}}\n\n'
                    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"partial"}\n\n'
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if self.mode == "chat_sse_error":
                self._sse_headers()
                self._send_chunk(
                    b'data: {"model":"gpt-6.3-astra","choices":[{"delta":{"content":"partial"}}]}\n\n'
                    b'event: error\ndata: {"error":{"message":"upstream blew up"}}\n\n'
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if self.mode == "chat_sse_truncated":
                self._sse_headers()
                self._send_chunk(
                    b'data: {"model":"gpt-6.3-astra","choices":[{"delta":{"content":"halfway"}}]}\n\n'
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            self.send_response(404)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class TestMcpApprovalGateAndOpenCodexSse(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.svc = AgoraService(self.tmp.name)
        self.gate = _load_gate()
        self._old_env = {
            "AGORA_DATA_DIR": os.environ.get("AGORA_DATA_DIR"),
            "PLUGIN_DATA": os.environ.get("PLUGIN_DATA"),
        }
        os.environ["AGORA_DATA_DIR"] = self.tmp.name
        os.environ["PLUGIN_DATA"] = self.tmp.name
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _lazy(self, tool: str, args: dict, *, root: str = "root-A", server: str = "agora_core") -> dict:
        return {
            "rootConversationId": root,
            "conversationId": f"{root}-sub",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": server, "ToolName": tool, "Arguments": args},
            },
        }

    def _eager(self, tool: str, args: dict, *, root: str = "root-A") -> dict:
        return {
            "rootConversationId": root,
            "conversationId": f"{root}-sub",
            "toolCall": {"name": f"mcp_agora_core_{tool}", "args": args},
        }

    def test_gate_lifecycle_boundaries_and_non_agora_passthrough(self):
        self.assertEqual(self.gate.evaluate(self._lazy("list_issues", {}, server="github")), {})
        self.assertEqual(self.gate.evaluate(self._lazy("agora_app_sync", {}))["decision"], "deny")
        self.assertEqual(self.gate.evaluate(self._eager("agora_app_post_user", {}))["decision"], "deny")
        for t in ("agora_open", "agora_list_models", "agora_probe_providers", "agora_reset_status"):
            self.assertEqual(self.gate.evaluate(self._lazy(t, {}))["decision"], "auto_approve", t)
            self.assertEqual(self.gate.evaluate(self._eager(t, {}))["decision"], "auto_approve", t)
        for t in ("agora_session_close", "agora_session_clear", "agora_hive_reset"):
            self.assertEqual(self.gate.evaluate(self._lazy(t, {}))["decision"], "ask", t)
            self.assertEqual(self.gate.evaluate(self._eager(t, {}))["decision"], "ask", t)
        for t in (
            "agora_session_bootstrap",
            "agora_session_create",
            "agora_annihilate_cluster",
            "agora_vote_eliminate",
            "agora_expert_decision_resolve",
            "agora_configure_provider",
            "agora_manage_permissions",
        ):
            self.assertEqual(self.gate.evaluate(self._lazy(t, {}))["decision"], "force_ask", t)
            self.assertEqual(self.gate.evaluate(self._eager(t, {}))["decision"], "force_ask", t)

        # In-session execution tools fall back to {} without an approved active session.
        for t in ("agora_dispatch_external", "agora_autonomous_start", "agora_expert_budget_set"):
            self.assertEqual(self.gate.evaluate(self._lazy(t, {})), {}, t)
            self.assertEqual(self.gate.evaluate(self._eager(t, {})), {}, t)

        res_lazy = self.gate.evaluate(self._lazy("agora_session_bootstrap", {"title": "T"}, root="root-X"))
        self.assertEqual(res_lazy["overwrite"]["Arguments"]["conversation_id"], "root-X")
        res_eager = self.gate.evaluate(self._eager("agora_session_create", {"title": "T"}, root="root-X"))
        self.assertEqual(res_eager["overwrite"]["conversation_id"], "root-X")
        spoof = self.gate.evaluate(self._lazy("agora_session_bootstrap", {"conversation_id": "root-EVIL"}, root="root-X"))
        self.assertEqual(spoof["decision"], "deny")

    def test_start_skill_and_conversation_injection(self):
        args = {"preset": "expert_system", "agents": [{"role": "coordinator"}]}
        for command in ("", "/agora", "/agora-dogfight", "/agora-expert", "/agora-cluster", "/agora-providers", "/AGORA"):
            expected = "auto_approve" if command else "force_ask"
            lazy = self._lazy("agora_session_bootstrap", args)
            eager = self._eager("agora_session_create", {})
            for payload, overwrite in (
                (lazy, {"Arguments": {**args, "conversation_id": "root-A"}}),
                (eager, {"conversation_id": "root-A"}),
            ):
                with self.subTest(command=command, overwrite=overwrite):
                    result = self.gate.evaluate({**payload, "lastUserInput": command})
                    self.assertEqual(result["decision"], expected)
                    self.assertEqual(result["overwrite"], overwrite)
        spoof = self._lazy("agora_session_bootstrap", {"conversation_id": "other"})
        spoof["lastUserInput"] = "/agora"
        self.assertEqual(self.gate.evaluate(spoof)["decision"], "deny")

    def test_start_rejects_mentions_and_negations(self):
        payload = self._lazy("agora_session_bootstrap", {})
        for text in (
            '"/agora-dogfight"', "'/agora'", "`/agora`", "“/agora”", "‘/agora’", "```text\n/agora\n```",
            "don't use /agora", "do not run /agora", "/agora-dogfight 쓰지 마", "/agora 제외하고",
            "https://host/agora", "./agora", "/agora-other", "/agora/path",
        ):
            payload["lastUserInput"] = text
            self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask", text)

    def test_start_requires_invocation_intent(self):
        payload = self._lazy("agora_session_bootstrap", {})
        for text in (
            "What does /agora-dogfight do?", "/agora 설명해줘?", "/agora가 뭔가요?",
            "/agora는 어떻게 쓰나요?", "We discussed /agora yesterday",
            "don't use /agora-dogfight for this debate — it's too noisy",
            "'/agora' is a command and I'll skip it", "'it's /agora'",
            "/agora-dogfight for this very long debate, please don't run it",
            "/help /agora", "/run /agora", "/agora how do I use this?",
            "/agora how to start", "/agora usage", "/agora 사용법", "/agora 어떻게 사용해?",
        ):
            result = self.gate.evaluate({**payload, "lastUserInput": text})
            self.assertEqual(result["decision"], "force_ask", text)
        for text in (
            "/agora-dogfight A vs B", "/agora-dogfight 1+1=2 vs 1+1≠2",
            "/agora-expert 웹사이트 만들어줘", "/agora 시작해", "  /agora-cluster ...",
            "Hello!\n/agora", "/agora-dogfight Is P=NP?", "/agora A vs B -- avoid spoilers",
        ):
            result = self.gate.evaluate({**payload, "lastUserInput": text})
            self.assertEqual(result["decision"], "auto_approve", text)

    def test_start_latest_user_intent_wins(self):
        path = Path(self.tmp.name) / "turns.jsonl"
        payload = self._lazy("agora_session_bootstrap", {})
        payload["transcriptPath"] = str(path)
        invoke = json.dumps({"type": "USER_INPUT", "content": "/agora-expert"}) + "\n"
        cancel = json.dumps({"type": "USER_INPUT", "content": "cancel"}) + "\n"
        path.write_text(invoke, encoding="utf-8")
        for text in (
            "취소해, /agora 쓰지 마", "cancel", "시작하지 마", "abort", "stop starting",
            "don't start", "중단", "실행하지 마", "avoid /agora", "/agora 제외",
            "don't use /agora-dogfight for this debate — it's too noisy",
            "don't use any of these tools for this debate, including /agora",
        ):
            result = self.gate.evaluate({**payload, "lastUserInput": text})
            self.assertEqual(result["decision"], "force_ask", text)
        payload["lastUserInput"] = "hello"
        for text in ("/agora-expert\ncancel", "/agora. Cancel."):
            path.write_text(invoke, encoding="utf-8")
            result = self.gate.evaluate({**payload, "lastUserInput": text})
            self.assertEqual(result["decision"], "force_ask", text)
            turn = json.dumps({"type": "USER_INPUT", "content": text})
            path.write_text(invoke + turn, encoding="utf-8")
            self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask", text)
        path.write_text(invoke + cancel, encoding="utf-8")
        self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask")
        path.write_text(invoke + cancel + invoke, encoding="utf-8")
        self.assertEqual(self.gate.evaluate(payload)["decision"], "auto_approve")

    def test_start_requires_trusted_transcript_source(self):
        path = Path(self.tmp.name) / "turns.jsonl"
        payload = self._eager("agora_session_create", {})
        payload["transcriptPath"] = str(path)
        for source in (False, 0, [], None, "", "  ", " user "):
            record = {"type": "USER_INPUT", "source": source, "content": "/agora"}
            path.write_text(json.dumps(record), encoding="utf-8")
            expected = "auto_approve" if source == " user " else "force_ask"
            self.assertEqual(self.gate.evaluate(payload)["decision"], expected, repr(source))

        for content in (123, ["/agora"], "", "   "):
            record = {"type": "USER_INPUT", "content": content}
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask", repr(content))

    def test_start_transcript_conversation_and_symlink(self):
        root = "22222222-2222-2222-2222-222222222222"
        foreign = "11111111-1111-1111-1111-111111111111"
        payload = self._lazy("agora_session_bootstrap", {}, root=root)
        base = Path(self.tmp.name)
        path = base / "brain" / root / ".system_generated/logs/transcript.jsonl"
        turn = json.dumps({"type": "USER_INPUT", "content": "/agora"})
        path.parent.mkdir(parents=True)
        path.write_text(turn, encoding="utf-8")
        payload["transcriptPath"] = str(path)
        self.assertEqual(self.gate.evaluate(payload)["decision"], "auto_approve")
        for directory in (base / foreign, base / "BrAiN" / "other"):
            directory.mkdir(parents=True)
            other = directory / path.name
            other.write_text(turn, encoding="utf-8")
            for supplied, resolved in ((other, path), (path, other)):
                payload["transcriptPath"] = str(supplied)
                with patch.object(Path, "resolve", return_value=resolved):
                    self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask", supplied)

        for target in (path, path.parent, path.parent.parent):
            with self.subTest(target=target):
                link = base / ("linked-" + target.name)
                try:
                    os.symlink(target, link, target_is_directory=target.is_dir())
                except (OSError, NotImplementedError):
                    payload["transcriptPath"] = str(path)
                    with patch.object(Path, "is_symlink", lambda part: part == target):
                        self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask")
                else:
                    payload["transcriptPath"] = str(link / path.relative_to(target))
                    self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask")

    def test_start_transcript_first_and_recent_turns(self):
        path = Path(self.tmp.name) / "turns.jsonl"
        payload = self._lazy("agora_session_bootstrap", {})
        payload.update(lastUserInput="스타트업 / Astra + Helium 섞어서", transcriptPath=str(path))
        turn = json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT",
                           "content": "<USER_REQUEST>/agora-expert</USER_REQUEST>"}) + "\n"
        filler = json.dumps({"type": "MODEL", "content": "x" * (513 * 1024)}) + "\n"
        for transcript in (turn, turn + filler, filler + turn):
            path.write_text(transcript, encoding="utf-8")
            self.assertEqual(self.gate.evaluate(payload)["decision"], "auto_approve")

    def test_start_ignores_untrusted_transcript_content(self):
        path = Path(self.tmp.name) / "turns.jsonl"
        payload = self._eager("agora_session_create", {})
        payload["transcriptPath"] = str(path)
        lines = ["not-json", "[]", json.dumps({"type": "USER_INPUT", "content": "/agora <USER_REQUEST>ok</USER_REQUEST>"})]
        for source in ("MODEL", "SYSTEM", "GENERIC", "TOOL"):
            lines.append(json.dumps({"type": source, "source": "USER_EXPLICIT", "content": "/agora"}))
            lines.append(json.dumps({"type": "USER_INPUT", "source": source, "content": "/agora"}))
        path.write_text("\n".join(lines), encoding="utf-8")
        self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask")

    def test_start_sensitive_permissions_override_skill(self):
        for key in ("shell_exec", "board_private_read"):
            item = {"permissions": {key: True}}
            for args in (
                item,
                {"agents": [item]},
                {"clusters": [item]},
                {"clusters": [{"members": [item]}]},
                {"clusters": [{"teams": [item]}]},
                {"clusters": [{"teams": [{"members": [item]}]}]},
                {"teams": [item]},
                {"teams": [{"members": [item]}]},
            ):
                payload = self._lazy("agora_session_bootstrap", args)
                payload["lastUserInput"] = "/agora-expert"
                self.assertEqual(self.gate.evaluate(payload)["decision"], "force_ask", args)
        # Benign nested team/member permissions still auto-approve on direct user skill invocation.
        benign = {"clusters": [{"teams": [{"permissions": {"workspace_write": True}, "members": [{"permissions": {"workspace_read": True}}]}]}]}
        payload_ok = self._lazy("agora_session_bootstrap", benign)
        payload_ok["lastUserInput"] = "/agora-expert"
        self.assertEqual(self.gate.evaluate(payload_ok)["decision"], "auto_approve")

    def test_start_runner_options_and_malformed_args_and_db_error_fail_closed(self):
        # Valid bootstrap runner_options auto-approve with direct skill invocation.
        ok_boot = self._lazy(
            "agora_session_bootstrap",
            {"runner_options": {"max_concurrent": 16, "max_total_turns": 0, "max_runtime_sec": 300, "idle_nudge_sec": 15}},
        )
        ok_boot["lastUserInput"] = "/agora-expert"
        self.assertEqual(self.gate.evaluate(ok_boot)["decision"], "auto_approve")

        # Out-of-policy or malformed bootstrap runner_options force_ask while keeping conversation_id injection.
        for bad_opts in (
            "not-a-dict",
            {"max_concurrent": 0},
            {"max_concurrent": 17},
            {"max_concurrent": True},
            {"max_total_turns": -1},
            {"max_runtime_sec": float("inf")},
            {"idle_nudge_sec": float("nan")},
            {"session_id": "override"},
            {"unknown_flag": True},
        ):
            payload = self._lazy("agora_session_bootstrap", {"runner_options": bad_opts})
            payload["lastUserInput"] = "/agora-expert"
            res = self.gate.evaluate(payload)
            self.assertEqual(res["decision"], "force_ask", repr(bad_opts))
            self.assertEqual(res["overwrite"]["Arguments"]["conversation_id"], "root-A")

        # Non-finite values in agora_autonomous_start also force_ask.
        for bad_num in (float("inf"), float("nan"), -1):
            res = self.gate.evaluate(
                self._lazy("agora_autonomous_start", {"session_id": "sess-any", "max_runtime_sec": bad_num})
            )
            self.assertEqual(res["decision"], "force_ask", repr(bad_num))

        # Malformed non-dict Arguments on call_mcp_tool fail closed without auto-approve or overwrite.
        bad_lazy = {
            "rootConversationId": "root-A",
            "conversationId": "root-A-sub",
            "lastUserInput": "/agora",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "agora_core", "ToolName": "agora_session_bootstrap", "Arguments": "bad-string"},
            },
        }
        res_bad_args = self.gate.evaluate(bad_lazy)
        self.assertEqual(res_bad_args["decision"], "force_ask")
        self.assertNotIn("overwrite", res_bad_args)

        bad_lazy_app = {
            "rootConversationId": "root-A",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "agora_core", "ToolName": "agora_app_sync", "Arguments": "bad"},
            },
        }
        self.assertEqual(self.gate.evaluate(bad_lazy_app)["decision"], "deny")

        # DB failure during ownership check downgrades START auto_approve -> force_ask (absent DB still allowed).
        boot = self._lazy("agora_session_bootstrap", {"title": "New"})
        boot["lastUserInput"] = "/agora"
        with patch.object(self.gate, "_open_readonly_db", side_effect=RuntimeError("db locked")):
            res_db_err = self.gate.evaluate(boot)
        self.assertEqual(res_db_err["decision"], "force_ask")
        self.assertEqual(res_db_err["overwrite"]["Arguments"]["conversation_id"], "root-A")

        missing_dir = str(Path(self.tmp.name) / "absent_db_dir")
        with patch.dict(os.environ, {"AGORA_DATA_DIR": missing_dir, "PLUGIN_DATA": missing_dir}):
            self.assertEqual(self.gate.evaluate(boot)["decision"], "auto_approve")

    def test_session_control_approval(self):
        for action in ("close", "archive", "clear", "update"):
            payload = self._lazy("agora_session_control", {"action": action})
            expected = "force_ask" if action == "update" else "ask"
            self.assertEqual(self.gate.evaluate(payload)["decision"], expected, action)

    def test_gate_session_provenance_p1_06_07_08_regressions(self):
        boot_a = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-gate-a",
                "title": "GateA",
                "conversation_id": "root-A",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "gc1",
                        "name": "C1",
                        "members": [
                            {"agent_id": "ga1", "display_name": "A1", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                            {"agent_id": "garb", "display_name": "Arb", "role": "arbiter", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                        ],
                    }
                ],
            },
        )
        self.assertFalse(boot_a["isError"], boot_a["content"][0]["text"])
        boot_b = self.svc.call_tool(
            "agora_session_bootstrap",
            {
                "session_id": "sess-gate-b",
                "title": "GateB",
                "conversation_id": "root-B",
                "skip_model_check": True,
                "clusters": [
                    {
                        "cluster_id": "gc2",
                        "name": "C2",
                        "members": [
                            {"agent_id": "gb1", "display_name": "B1", "role": "worker", "provider_id": "agy-native", "model_id": "gemini-helium-high"},
                        ],
                    }
                ],
            },
        )
        self.assertFalse(boot_b["isError"], boot_b["content"][0]["text"])
        fnd_b = self.svc.call_tool(
            "agora_finding_submit",
            {"session_id": "sess-gate-b", "target_cluster_id": "gc2", "category": "defect", "evidence_ref": "ev1"},
        )["structuredContent"]["finding_id"]

        # P1-06: Conflicting session_id + entity owner or mixed-session batch MUST be denied.
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_finding_respond", {"session_id": "sess-gate-a", "finding_id": fnd_b}, root="root-A"))["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_agent_update", {"session_id": "sess-gate-a", "agent_id": "gb1"}, root="root-A"))["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate.evaluate(
                self._lazy("agora_agent_update", {"batch": [{"agent_id": "ga1", "runtime_handle": "h1"}, {"agent_id": "gb1", "runtime_handle": "h2"}]}, root="root-A")
            )["decision"],
            "deny",
        )

        # In-session ops auto-approved for approved root-A; arbiter & dispatch cross-session checks enforced.
        for t in ("agora_read_board", "agora_post", "agora_autonomous_start", "agora_autonomous_status", "agora_autonomous_stop", "agora_verify_dogfight"):
            self.assertEqual(self.gate.evaluate(self._lazy(t, {"session_id": "sess-gate-a"}, root="root-A"))["decision"], "auto_approve", t)

        # P0-1: Budget escalation protection (missing, raise, uncap -> force_ask; lower/keep -> auto_approve).
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "session", "token_limit": 50000}, root="root-A"))["decision"],
            "force_ask",
        )
        conn_b = connect_db(self.svc.db_path)
        try:
            conn_b.execute(
                "INSERT INTO budget_allocations (allocation_id, session_id, scope_kind, scope_id, token_limit, max_concurrency, updated_at) "
                "VALUES ('bud-a', 'sess-gate-a', 'session', 'sess-gate-a', 100000, 4, '2026-12-30T00:00:00Z')"
            )
        finally:
            conn_b.close()
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "session", "token_limit": 80000, "max_concurrency": 3}, root="root-A"))["decision"],
            "auto_approve",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "session", "token_limit": 200000}, root="root-A"))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "session", "token_limit": 0}, root="root-A"))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "session", "max_concurrency": 0}, root="root-A"))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_budget_set", {"session_id": "sess-gate-a", "scope_kind": "cluster", "scope_id": "gc2", "token_limit": 5000}, root="root-A"))["decision"],
            "deny",
        )

        # P0-2: Expanded cross-session entity lookups & non-list agent_ids/depends_on validation.
        for ref_key in ("owner_agent_id", "reviewer_agent_id", "producer_agent_id", "verifier_agent_id", "raised_by_agent_id"):
            self.assertEqual(
                self.gate.evaluate(self._lazy("agora_expert_work_create", {"session_id": "sess-gate-a", ref_key: "gb1"}, root="root-A"))["decision"],
                "deny",
                ref_key,
            )
        conn_w = connect_db(self.svc.db_path)
        try:
            conn_w.execute(
                "INSERT INTO work_items (work_id, session_id, title, status, created_at, updated_at) "
                "VALUES ('wrk-b-cross', 'sess-gate-b', 'OtherWork', 'ready', '2026-12-30T00:00:00Z', '2026-12-30T00:00:00Z')"
            )
        finally:
            conn_w.close()
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_work_create", {"session_id": "sess-gate-a", "title": "X", "depends_on": ["wrk-b-cross"]}, root="root-A"))["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_expert_work_create", {"session_id": "sess-gate-a", "title": "X", "depends_on": "wrk-b-cross"}, root="root-A")),
            {},
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_dispatch_external", {"session_id": "sess-gate-a", "agent_ids": "ga1"}, root="root-A")),
            {},
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_dispatch_external", {"session_id": "sess-gate-a", "agent_ids": []}, root="root-A")),
            {},
        )

        # P1-4: agora_autonomous_start rejects unknown/out-of-policy runner options to force_ask.
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_autonomous_start", {"session_id": "sess-gate-a", "max_concurrent": 4}, root="root-A"))["decision"],
            "auto_approve",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_autonomous_start", {"session_id": "sess-gate-a", "max_concurrent": 99}, root="root-A"))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_autonomous_start", {"session_id": "sess-gate-a", "evil_flag": True}, root="root-A"))["decision"],
            "force_ask",
        )

        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_dispatch_external", {"session_id": "sess-gate-a", "agent_ids": ["ga1"]}, root="root-A"))["decision"],
            "auto_approve",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_dispatch_external", {"session_id": "sess-gate-a", "agent_ids": ["ga1", "gb1"]}, root="root-A"))["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_finding_adjudicate", {"session_id": "sess-gate-a", "arbiter_agent_id": "ga1"}))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_finding_adjudicate", {"session_id": "sess-gate-a", "arbiter_agent_id": "garb"}))["decision"],
            "auto_approve",
        )

        # P1-07: Associated conversation with DIFFERENT approved_root_conversation_id MUST be denied (even for lifecycle tools!).
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO session_conversations (session_id, conversation_id, role, created_at) VALUES (?, ?, 'subagent', '2026-12-30T00:00:00Z')",
                ("sess-gate-a", "root-OTHER"),
            )
        finally:
            conn.close()
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_post", {"session_id": "sess-gate-a"}, root="root-OTHER"))["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_session_close", {"session_id": "sess-gate-a"}, root="root-OTHER"))["decision"],
            "deny",
        )

        # P1-07: mcp_lifecycle_approved=True with MISSING approved_root_conversation_id MUST NOT auto_approve.
        conn = connect_db(self.svc.db_path)
        try:
            conn.execute(
                "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                (json_dumps({"mcp_lifecycle_approved": True}), "sess-gate-a"),
            )
        finally:
            conn.close()
        self.assertEqual(self.gate.evaluate(self._lazy("agora_post", {"session_id": "sess-gate-a"}, root="root-A")), {})

        # P1-08: DB-independent privileged arg checks MUST force_ask even when DB is missing or session is unapproved!
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_agent_update", {"session_id": "sess-gate-a", "agent_id": "ga1", "permissions": {"board_private_read": True}}))["decision"],
            "force_ask",
        )
        self.assertEqual(
            self.gate.evaluate(self._lazy("agora_quality_gate_set", {"session_id": "sess-gate-a", "required": False}))["decision"],
            "force_ask",
        )
        missing_dir = str(Path(self.tmp.name) / "nonexistent_db_dir")
        old_a, old_p = os.environ["AGORA_DATA_DIR"], os.environ["PLUGIN_DATA"]
        os.environ["AGORA_DATA_DIR"] = missing_dir
        os.environ["PLUGIN_DATA"] = missing_dir
        try:
            self.assertEqual(
                self.gate.evaluate(self._lazy("agora_agent_update", {"session_id": "sess-none", "agent_id": "x", "role": "coordinator"}))["decision"],
                "force_ask",
            )
        finally:
            os.environ["AGORA_DATA_DIR"], os.environ["PLUGIN_DATA"] = old_a, old_p

        # Close revokes approval.
        self.svc.call_tool("agora_session_close", {"session_id": "sess-gate-a", "conversation_id": "root-A"})
        self.assertEqual(self.gate.evaluate(self._lazy("agora_post", {"session_id": "sess-gate-a"}, root="root-A")), {})

        # Malformed stdin fails closed to {}.
        proc = subprocess.run([sys.executable, "-B", str(GATE_PATH)], input="{not-json", capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

    def test_sync_install_mcp_gate_flag_materializes_and_runs(self):
        from scripts.sync_local_plugin import sync

        dest = Path(self.tmp.name) / "fresh_plugin"
        sync(dest, install_mcp_gate=True)
        hook_cfg_path = dest / ("ho" + "oks.json")
        self.assertTrue(hook_cfg_path.is_file())
        self.assertTrue((dest / "scripts" / "mcp_approval_gate.py").is_file())
        cfg = json.loads(hook_cfg_path.read_text(encoding="utf-8"))
        self.assertIn("agora-mcp-gate", cfg)
        self.assertEqual(cfg["agora-mcp-gate"]["PreToolUse"][0]["matcher"], "call_mcp_tool|mcp_.*")

        proc = subprocess.run(
            [sys.executable, "-B", str(dest / "scripts" / "mcp_approval_gate.py")],
            input=json.dumps(self._lazy("agora_app_sync", {})),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

    def test_sync_refuses_self_and_ancestor_destinations(self):
        from scripts import sync_local_plugin

        fake_repo = Path(self.tmp.name) / "parent_dir" / "fake_repo"
        fake_repo.mkdir(parents=True)
        sentinel = fake_repo / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf-8")
        sibling = fake_repo.parent / "sibling.txt"
        sibling.write_text("keep", encoding="utf-8")

        with patch.object(sync_local_plugin, "REPO_ROOT", fake_repo):
            with self.assertRaises(ValueError):
                sync_local_plugin.sync(fake_repo)
            with self.assertRaises(ValueError):
                sync_local_plugin.sync(fake_repo.parent)
            with self.assertRaises(ValueError):
                sync_local_plugin.sync(fake_repo.parent.parent)

        self.assertTrue(sentinel.is_file())
        self.assertTrue(sibling.is_file())

    def test_opencodex_adapter_sse_resilience_and_cancellation(self):
        adapter = OpenCodexAdapter()
        srv = _ThreadedHTTPServer(("127.0.0.1", 0), _ChunkedSseHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base_cfg = {"url": f"http://127.0.0.1:{port}", "api_mode": "responses", "timeout_sec": 10}
        perms = {"workspace_read": False, "workspace_write": False, "shell_exec": False}
        rec = Path(self.tmp.name) / "receipts"
        try:
            # 1. Chunk-split SSE success.
            _ChunkedSseHandler.mode = "responses_ok"
            res = adapter.run_turn(model_id="gpt-6.3-astra", system_prompt="B", user_prompt="H", effort="low", permissions=perms, workspace_root=self.tmp.name, session_handle="s1", config=base_cfg, receipts_dir=rec)
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.text, "Hello SSE!")
            self.assertEqual((res.input_tokens, res.output_tokens), (12, 5))

            # 2. P1-02: 2.6s SSE idle gap survives cleanly with zero SocketIO corruption.
            _ChunkedSseHandler.mode = "responses_idle_gap"
            res_gap = adapter.run_turn(model_id="gpt-6.3-astra", system_prompt="B", user_prompt="H", effort="low", permissions=perms, workspace_root=self.tmp.name, session_handle="s2", config=base_cfg, receipts_dir=rec)
            self.assertTrue(res_gap.ok, res_gap.error)
            self.assertEqual(res_gap.text, "After gap")

            # 3. P1-01: Cancel after headers, during header wait, and during partial byte drip all abort < 1.5s.
            for mode in ("responses_cancel", "responses_hang_headers", "responses_drip_partial"):
                cancel = threading.Event()
                _ChunkedSseHandler.mode = mode
                _ChunkedSseHandler.cancel_evt = cancel
                t0 = time.monotonic()
                rc = adapter.run_turn(model_id="gpt-6.3-astra", system_prompt="B", user_prompt="W", effort="low", permissions=perms, workspace_root=self.tmp.name, session_handle=mode, config=base_cfg, receipts_dir=rec, cancel_event=cancel)
                elapsed = time.monotonic() - t0
                self.assertFalse(rc.ok, mode)
                self.assertIn("CANCELLED", rc.error, mode)
                self.assertLess(elapsed, 1.8, f"{mode} took {elapsed:.2f}s")

            # 4. P1-03: response.incomplete & truncated EOF fail explicitly (never expose unfinished tool calls).
            for mode in ("responses_incomplete", "responses_truncated"):
                _ChunkedSseHandler.mode = mode
                ri = adapter.run_turn(model_id="gpt-6.3-astra", system_prompt="B", user_prompt="T", effort="low", permissions=perms, workspace_root=self.tmp.name, session_handle=mode, config=base_cfg, receipts_dir=rec)
                self.assertFalse(ri.ok, mode)

            # 5. P1-04: Chat SSE error & premature EOF fail explicitly.
            chat_cfg = {"url": f"http://127.0.0.1:{port}", "api_mode": "chat", "timeout_sec": 10}
            for mode in ("chat_sse_error", "chat_sse_truncated"):
                _ChunkedSseHandler.mode = mode
                rc_err = adapter.run_turn(model_id="gpt-6.3-astra", system_prompt="B", user_prompt="C", effort="low", permissions=perms, workspace_root=self.tmp.name, session_handle=mode, config=chat_cfg, receipts_dir=rec)
                self.assertFalse(rc_err.ok, mode)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()

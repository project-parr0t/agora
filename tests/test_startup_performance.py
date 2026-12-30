"""Deterministic regression tests for Agora pre-start & hot-path performance optimizations."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import mcp_launcher  # noqa: E402
from server import mcp_server as mcp_server_mod  # noqa: E402
from server import sidecar_api  # noqa: E402
from server.providers.base import cached_which, clear_which_cache  # noqa: E402
from server.providers.claude_cli_adapter import ClaudeCliAdapter  # noqa: E402
from server.providers.codex_oauth_adapter import CodexOAuthAdapter  # noqa: E402
from server.providers.opencodex_adapter import OpenCodexAdapter  # noqa: E402


def _nearest_rank_p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    if not ordered:
        return 0.0
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def _stats(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        median = ordered[mid]
    else:
        median = (ordered[mid - 1] + ordered[mid]) / 2.0
    return {
        "n": float(len(ordered)),
        "min": round(ordered[0], 3),
        "median": round(median, 3),
        "p95": round(_nearest_rank_p95(ordered), 3),
        "max": round(ordered[-1], 3),
    }


def _make_mock_opencodex_server(models: list[str]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/v1/models":
                body = json.dumps(
                    {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th


class TestStartupPerformance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        clear_which_cache()
        sidecar_api._BUILD_ID_CACHE = (0.0, "")

    def tearDown(self) -> None:
        clear_which_cache()
        sidecar_api._BUILD_ID_CACHE = (0.0, "")
        self._tmp.cleanup()

    def _service(self) -> mcp_server_mod.AgoraService:
        return mcp_server_mod.AgoraService(self.data_dir)

    def test_missing_cli_cached_which_fast_path(self) -> None:
        calls = 0

        def fake_which(name: str):
            nonlocal calls
            calls += 1
            return None

        with mock.patch("server.providers.base.shutil.which", side_effect=fake_which):
            self.assertIsNone(cached_which("agora-missing-cli-test", ttl_sec=30.0))
            for _ in range(10):
                self.assertIsNone(cached_which("agora-missing-cli-test", ttl_sec=30.0))
            self.assertEqual(calls, 1)

            # Changing PATH invalidates cache key.
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "") + os.pathsep + str(self.data_dir)}):
                self.assertIsNone(cached_which("agora-missing-cli-test", ttl_sec=30.0))
                self.assertEqual(calls, 2)

        # Positive cache entry validates os.path.isfile() on hit.
        fake_bin = self.data_dir / "fake_cli.exe"
        fake_bin.write_bytes(b"bin")
        pos_calls = 0

        def fake_which_pos(name: str):
            nonlocal pos_calls
            pos_calls += 1
            return str(fake_bin) if fake_bin.is_file() else None

        clear_which_cache()
        with mock.patch("server.providers.base.shutil.which", side_effect=fake_which_pos):
            self.assertEqual(cached_which("fake-cli-pos", ttl_sec=30.0), str(fake_bin))
            self.assertEqual(cached_which("fake-cli-pos", ttl_sec=30.0), str(fake_bin))
            self.assertEqual(pos_calls, 1)
            fake_bin.unlink()
            self.assertIsNone(cached_which("fake-cli-pos", ttl_sec=30.0))
            self.assertEqual(pos_calls, 2)

        # Missing claude/codex probes share cached_which and avoid repeated PATH scans.
        clear_which_cache()
        svc = self._service()
        conn = svc._conn()
        try:
            probe_which_calls = 0

            def fake_which_pair(name: str):
                nonlocal probe_which_calls
                probe_which_calls += 1
                return None

            claude = ClaudeCliAdapter()
            codex = CodexOAuthAdapter()
            with mock.patch("server.providers.base.shutil.which", side_effect=fake_which_pair):
                st_c1 = claude.probe(conn)
                st_x1 = codex.probe(conn)
                first_calls = probe_which_calls
                self.assertGreaterEqual(first_calls, 2)
                for _ in range(5):
                    st_c2 = claude.probe(conn)
                    st_x2 = codex.probe(conn)
                    self.assertEqual(st_c2.status, st_c1.status)
                    self.assertEqual(st_x2.status, st_x1.status)
                self.assertEqual(probe_which_calls, first_calls)
        finally:
            conn.close()

    def test_dead_loopback_probe_short_circuits_bounded(self) -> None:
        svc = self._service()
        conn = svc._conn()
        try:
            adapter = OpenCodexAdapter()
            conn.execute(
                """
                INSERT INTO provider_configs (provider_id, enabled, config_json, updated_at)
                VALUES ('opencodex', 1, ?, '2026-01-01T00:00:00Z')
                ON CONFLICT(provider_id) DO UPDATE SET enabled=1, config_json=excluded.config_json
                """,
                (json.dumps({"url": "http://127.0.0.1:1"}),),
            )
            conn.commit()
            with mock.patch.dict(os.environ, {"AGORA_OPENCODEX_PROBE_CONNECT_TIMEOUT_SEC": "0.25"}):
                t0 = time.perf_counter()
                st = adapter.probe({"url": "http://127.0.0.1:1"}, enabled=True)
                elapsed = time.perf_counter() - t0
            self.assertEqual(st.status, "unreachable")
            self.assertTrue(st.enabled)
            # Must short-circuit well below the 2.5s read timeout.
            self.assertLess(elapsed, 1.0, f"dead loopback probe took too long: {elapsed:.3f}s")
        finally:
            conn.close()

        # Verify live mock endpoint succeeds and passes separate connect/read timeouts.
        srv, th = _make_mock_opencodex_server(["mock-model-a", "mock-model-b"])
        try:
            port = srv.server_address[1]
            with mock.patch(
                "server.providers.opencodex_adapter._http_json",
                wraps=sys.modules["server.providers.opencodex_adapter"]._http_json,
            ) as spy:
                st_live = OpenCodexAdapter().probe({"url": f"http://127.0.0.1:{port}"}, enabled=True)
            self.assertEqual(st_live.status, "connected")
            self.assertEqual({m.model_id for m in st_live.models}, {"mock-model-a", "mock-model-b"})
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(spy.call_args.kwargs.get("timeout"), 2.5)
            self.assertLess(spy.call_args.kwargs.get("connect_timeout"), 2.5)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)

    def test_cached_list_models_avoids_reprobe(self) -> None:
        srv, th = _make_mock_opencodex_server(["ocx-1", "ocx-2"])
        try:
            port = srv.server_address[1]
            svc = self._service()
            conn = svc._conn()
            try:
                conn.execute(
                    """
                    INSERT INTO provider_configs (provider_id, enabled, config_json, updated_at)
                    VALUES ('opencodex', 1, ?, '2026-01-01T00:00:00Z')
                    ON CONFLICT(provider_id) DO UPDATE SET enabled=1, config_json=excluded.config_json
                    """,
                    (json.dumps({"url": f"http://127.0.0.1:{port}"}),),
                )
                conn.commit()
                orig_probe = OpenCodexAdapter.probe
                probe_calls = 0

                def counted_probe(self_adapter, config, *, enabled=True):
                    nonlocal probe_calls
                    probe_calls += 1
                    return orig_probe(self_adapter, config, enabled=enabled)

                with mock.patch.object(OpenCodexAdapter, "probe", counted_probe):
                    fresh = svc.registry.list_models(conn, refresh=True)
                    self.assertEqual(probe_calls, 1)
                    self.assertTrue(any(m["model_id"] == "ocx-1" for m in fresh["active_models"]))

                    for _ in range(5):
                        cached = svc.registry.list_models(conn, refresh=False)
                        self.assertTrue(any(m["model_id"] == "ocx-1" for m in cached["active_models"]))
                    self.assertEqual(probe_calls, 1)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)

    def test_buffered_launcher_stdio_io(self) -> None:
        # Static regression guard: bufsize=-1 avoids 1-byte ReadFile syscall storm on Windows.
        src = (ROOT / "server" / "mcp_launcher.py").read_text(encoding="utf-8")
        self.assertIn("bufsize=-1", src)
        self.assertNotIn("bufsize=0", src)

        env_patch = {"AGORA_DATA_DIR": str(self.data_dir), "AGORA_LAUNCHER_CHECK_SEC": "60.0"}
        handle = mcp_launcher._WorkerHandle([])
        with mock.patch.dict(os.environ, env_patch):
            try:
                init_msg = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "qa-perf-test", "version": "1.0"},
                    },
                }
                handle._spawn(init_msg)
                self.assertIsNotNone(handle.proc)
                # Warm tools/list roundtrip must return full tool schema quickly.
                t0 = time.perf_counter()
                resp = handle._roundtrip({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tools_ms = (time.perf_counter() - t0) * 1000.0
                self.assertIsInstance(resp, dict)
                tools = resp.get("result", {}).get("tools", [])
                self.assertGreaterEqual(len(tools), 40)
                self.assertLess(tools_ms, 500.0, f"buffered tools/list unexpectedly slow: {tools_ms:.2f}ms")

                ping = handle._roundtrip({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}})
                self.assertEqual(ping.get("id"), 3)
            finally:
                handle._stop()
                self.assertIsNone(handle.proc)

    def test_single_pass_compile_agent_prompt_in_bootstrap(self) -> None:
        svc = self._service()
        orig_compile = mcp_server_mod.compile_agent_prompt
        calls: list[str] = []

        def counting_compile(conn, agent_id, **kwargs):
            calls.append(str(agent_id))
            return orig_compile(conn, agent_id, **kwargs)

        clusters = [
            {"cluster_id": f"c{i}", "name": f"Cluster {i}"}
            for i in range(6)
        ]
        agents = []
        role_assignments = []
        for i in range(6):
            lead_id = f"c{i}-lead"
            worker_id = f"c{i}-worker"
            agents.extend(
                [
                    {
                        "agent_id": lead_id,
                        "display_name": f"Lead {i}",
                        "provider_id": "agy-native",
                        "model_id": "gemini-4-neon-high",
                        "cluster_id": f"c{i}",
                        "role": "reviewer" if i == 1 else "team_lead",
                    },
                    {
                        "agent_id": worker_id,
                        "display_name": f"Worker {i}",
                        "provider_id": "agy-native",
                        "model_id": "gemini-4-neon-high",
                        "cluster_id": f"c{i}",
                        "role": "worker",
                    },
                ]
            )
            role_assignments.append(
                {
                    "agent_id": worker_id,
                    "role": "worker",
                    "cluster_id": f"c{i}",
                    "is_player_coach": (i == 0),
                    "title": f"Specialist {i}",
                }
            )

        with mock.patch.object(mcp_server_mod, "compile_agent_prompt", side_effect=counting_compile):
            res = svc.call_tool(
                "agora_session_bootstrap",
                {
                    "conversation_id": "conv_b1",
                    "preset": "expert_system",
                    "title": "B1 Single Pass Test",
                    "compile_prompts": True,
                    "start_autonomous": False,
                    "clusters": clusters,
                    "agents": agents,
                    "role_assignments": role_assignments,
                },
            )
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(len(calls), 12, f"Expected 12 single-pass compiles, got {len(calls)}: {calls}")
        data = res["structuredContent"]
        self.assertEqual(len(data["agents"]), 12)
        for entry in data["agents"]:
            self.assertTrue(entry.get("compiled_prompt"))

        # Non-expert collaborative session must also compile once per agent.
        calls.clear()
        with mock.patch.object(mcp_server_mod, "compile_agent_prompt", side_effect=counting_compile):
            res_collab = svc.call_tool(
                "agora_session_bootstrap",
                {
                    "conversation_id": "conv_b1_collab",
                    "preset": "collaborative",
                    "title": "Collab Single Pass",
                    "compile_prompts": True,
                    "start_autonomous": False,
                    "clusters": [{"cluster_id": "ca", "name": "Alpha"}],
                    "agents": [
                        {
                            "agent_id": "a1",
                            "display_name": "A1",
                            "provider_id": "agy-native",
                            "model_id": "gemini-4-neon-high",
                            "cluster_id": "ca",
                            "role": "worker",
                        },
                        {
                            "agent_id": "a2",
                            "display_name": "A2",
                            "provider_id": "agy-native",
                            "model_id": "gemini-4-neon-high",
                            "cluster_id": "ca",
                            "role": "worker",
                        },
                    ],
                },
            )
        self.assertFalse(res_collab.get("isError"), res_collab)
        self.assertEqual(len(calls), 2)

    def test_sidecar_build_id_cache_and_etag_pid_invariance(self) -> None:
        walk_calls = 0
        orig_fn = sidecar_api.compute_plugin_build_id

        def counted_build_id(plugin_root: Path) -> str:
            nonlocal walk_calls
            walk_calls += 1
            return orig_fn(plugin_root)

        sidecar_api._BUILD_ID_CACHE = (0.0, "")
        with mock.patch.dict(os.environ, {"AGORA_SIDECAR_BUILD_CHECK_SEC": "10.0"}):
            with mock.patch.object(sidecar_api, "compute_plugin_build_id", side_effect=counted_build_id):
                first = sidecar_api._get_plugin_build_id()
                for _ in range(10):
                    self.assertEqual(sidecar_api._get_plugin_build_id(), first)
                self.assertEqual(walk_calls, 1)
                self.assertEqual(sidecar_api._get_plugin_build_id(force=True), first)
                self.assertEqual(walk_calls, 2)

        # Persistent sidecar bridge keeps exact same PID across ping + snapshot + ETag hit.
        svc = self._service()
        boot = svc.call_tool(
            "agora_session_bootstrap",
            {
                "conversation_id": "conv_etag",
                "preset": "collaborative",
                "title": "ETag Test",
                "compile_prompts": False,
                "start_autonomous": False,
                "clusters": [{"cluster_id": "c1", "name": "C1"}],
                "agents": [
                    {
                        "agent_id": "w1",
                        "display_name": "W1",
                        "provider_id": "agy-native",
                        "model_id": "gemini-4-neon-high",
                        "cluster_id": "c1",
                    }
                ],
            },
        )
        sid = boot["structuredContent"]["session"]["session_id"]

        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "server" / "sidecar_api.py"), "serve", "--data-dir", str(self.data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=-1,
        )
        try:
            def rpc(payload: dict) -> dict:
                assert proc.stdin and proc.stdout
                proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                proc.stdin.flush()
                line = proc.stdout.readline()
                self.assertTrue(line, "sidecar serve exited unexpectedly")
                return json.loads(line.decode("utf-8"))

            ping_res = rpc({"id": 1, "cmd": "ping"})
            self.assertTrue(ping_res.get("ok"), ping_res)
            pid1 = ping_res["result"]["pid"]

            snap1 = rpc(
                {
                    "id": 2,
                    "cmd": "snapshot",
                    "params": {
                        "session_id": sid,
                        "conversation_id": "conv_etag",
                        "refresh_providers": False,
                    },
                }
            )
            self.assertTrue(snap1.get("ok"), snap1)
            etag = snap1["result"]["etag"]
            self.assertTrue(etag)
            self.assertFalse(snap1["result"].get("unchanged"))
            self.assertEqual(snap1["result"]["pid"], pid1)

            t0 = time.perf_counter()
            snap2 = rpc(
                {
                    "id": 3,
                    "cmd": "snapshot",
                    "params": {
                        "session_id": sid,
                        "conversation_id": "conv_etag",
                        "etag": etag,
                        "refresh_providers": False,
                    },
                }
            )
            etag_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(snap2.get("ok"), snap2)
            self.assertTrue(snap2["result"].get("unchanged"))
            self.assertEqual(snap2["result"].get("etag"), etag)
            self.assertEqual(snap2["result"]["pid"], pid1)
            self.assertLess(etag_ms, 500.0, f"ETag hit unexpectedly slow: {etag_ms:.2f}ms")
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=2.0)
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            self.assertEqual(stderr_out.strip(), "", f"Unexpected sidecar stderr: {stderr_out}")

    def test_main_mjs_resolve_python_fast_path(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        main_mjs = (ROOT / "sidecars" / "agora_board" / "main.mjs").read_text(encoding="utf-8")
        # Extract non-spawning PATH scan helpers check & verify WindowsApps exclusion.
        self.assertIn("microsoft\\\\windowsapps", main_mjs.lower())
        self.assertIn("_findPythonOnPath", main_mjs)

        # Verify via Node script that _findPythonOnPath skips WindowsApps stubs and finds a real dummy python.
        winapps_dir = self.data_dir / "Microsoft" / "WindowsApps"
        good_dir = self.data_dir / "real_py"
        winapps_dir.mkdir(parents=True, exist_ok=True)
        good_dir.mkdir(parents=True, exist_ok=True)
        stub_name = "python.exe" if os.name == "nt" else "python3"
        stub = winapps_dir / stub_name
        stub.write_bytes(b"stub")
        good = good_dir / stub_name
        good.write_bytes(b"#!/bin/sh\necho ok\n")
        if os.name != "nt":
            os.chmod(good, 0o755)

        js = f"""
import {{ readFileSync }} from 'node:fs';
import {{ accessSync, constants, statSync }} from 'node:fs';
import {{ delimiter, isAbsolute, join }} from 'node:path';
const src = readFileSync({json.dumps(str(ROOT / 'sidecars' / 'agora_board' / 'main.mjs'))}, 'utf8');
const start = src.indexOf('let cachedPythonBin =');
const end = src.indexOf('function resolveDataDir()');
if (start < 0 || end < 0) throw new Error('helpers not found');
const fn = new Function('accessSync','constants','statSync','delimiter','isAbsolute','join','execFileSync',
  'let execCalls = 0;\\n' + src.slice(start, end) + '\\nreturn {{ resolved: resolvePythonBin(), execCalls }};');
const out = fn(accessSync, constants, statSync, delimiter, isAbsolute, join, () => {{ throw new Error('should not spawn'); }});
console.log(JSON.stringify(out));
"""
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([str(winapps_dir), str(good_dir)])
        env.pop("AGORA_PYTHON", None)
        env.pop("PYTHON", None)
        proc = subprocess.run(
            [node, "--input-type=module", "-e", js],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["execCalls"], 0)
        self.assertEqual(Path(parsed["resolved"]).resolve(), good.resolve())

    def test_fixed_fixture_startup_benchmarks_n5_n15(self) -> None:
        # Compact deterministic benchmark suite (N=5 cold, N=15 warm, nearest-rank p95).
        svc = self._service()
        conn = svc._conn()
        try:
            cold_which: list[float] = []
            for _ in range(5):
                clear_which_cache()
                t0 = time.perf_counter()
                cached_which("nonexistent-agora-a")
                cached_which("nonexistent-agora-b")
                cold_which.append((time.perf_counter() - t0) * 1000.0)

            warm_which: list[float] = []
            for _ in range(15):
                t0 = time.perf_counter()
                cached_which("nonexistent-agora-a")
                cached_which("nonexistent-agora-b")
                warm_which.append((time.perf_counter() - t0) * 1000.0)

            boot = svc.call_tool(
                "agora_session_bootstrap",
                {
                    "conversation_id": "conv_bench",
                    "preset": "expert_system",
                    "title": "Bench 12-agent",
                    "compile_prompts": True,
                    "start_autonomous": False,
                    "clusters": [{"cluster_id": f"bc{i}", "name": f"B{i}"} for i in range(6)],
                    "agents": [
                        {
                            "agent_id": f"ba{i}_{j}",
                            "display_name": f"BA {i}-{j}",
                            "provider_id": "agy-native",
                            "model_id": "gemini-4-neon-high",
                            "cluster_id": f"bc{i}",
                        }
                        for i in range(6)
                        for j in range(2)
                    ],
                },
            )
            sid = boot["structuredContent"]["session"]["session_id"]

            cold_fp: list[float] = []
            for _ in range(5):
                sidecar_api._BUILD_ID_CACHE = (0.0, "")
                t0 = time.perf_counter()
                sidecar_api._compute_db_fingerprint(conn, sid, "conv_bench", 0, "")
                cold_fp.append((time.perf_counter() - t0) * 1000.0)

            warm_fp: list[float] = []
            for _ in range(15):
                t0 = time.perf_counter()
                sidecar_api._compute_db_fingerprint(conn, sid, "conv_bench", 0, "")
                warm_fp.append((time.perf_counter() - t0) * 1000.0)

            summary = {
                "cached_which_missing_pair_cold_n5": _stats(cold_which),
                "cached_which_missing_pair_warm_n15": _stats(warm_which),
                "sidecar_fingerprint_12agent_cold_n5": _stats(cold_fp),
                "sidecar_fingerprint_12agent_warm_n15": _stats(warm_fp),
                "p95_method": "nearest_rank",
            }
            # Generous CI-safe bounds verifying cache fast-paths remain active.
            self.assertLess(summary["cached_which_missing_pair_warm_n15"]["median"], 5.0)
            self.assertLess(summary["sidecar_fingerprint_12agent_warm_n15"]["median"], 25.0)
            # Emit structured evidence only when verbose or explicitly enabled.
            if os.environ.get("AGORA_QA_PRINT_BENCH") == "1":
                print("QA_BENCH=" + json.dumps(summary, separators=(",", ":")))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Stable stdio MCP launcher for Agora that transparently recycles the Python worker on updates.

Owns the host JSON-RPC stdio pipe, caches the initial `initialize` handshake, and checks
`compute_plugin_build_id()` between requests. When server Python files change and the active
worker has no running/draining autonomous runner (`agora/can_recycle` returns True), the worker
is cleanly replaced without requiring an Antigravity MCP reconnect.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
_WORKER_SCRIPT = _SERVER_DIR / "mcp_server.py"


def _compute_server_build_id(plugin_root: Path) -> str:
    h = hashlib.sha256()
    srv = plugin_root / "server"
    if srv.is_dir():
        for p in sorted(srv.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                st = p.stat()
                rel = p.relative_to(plugin_root).as_posix()
                h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
            except OSError:
                continue
    return h.hexdigest()[:12]


class _WorkerHandle:
    def __init__(self, argv_tail: list[str]) -> None:
        self.argv_tail = list(argv_tail)
        self.proc: subprocess.Popen[bytes] | None = None
        self.build_id = ""
        self._last_check = 0.0
        self._cached_build_id = ""
        self._ctrl_seq = 0

    def current_build_id(self, *, force: bool = False) -> str:
        try:
            check_sec = max(0.0, float(os.environ.get("AGORA_LAUNCHER_CHECK_SEC", "1.0")))
        except ValueError:
            check_sec = 1.0
        now = time.monotonic()
        if force or not self._cached_build_id or (now - self._last_check) >= check_sec:
            self._cached_build_id = _compute_server_build_id(_PLUGIN_ROOT)
            self._last_check = now
        return self._cached_build_id

    def _spawn(self, init_msg: dict[str, Any] | None) -> None:
        cmd = [sys.executable, "-B", str(_WORKER_SCRIPT), *self.argv_tail]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            bufsize=-1,
        )
        self.build_id = self.current_build_id(force=True)
        if init_msg is not None:
            replay = {
                "jsonrpc": "2.0",
                "id": f"__agora_init_{self._ctrl_seq}",
                "method": "initialize",
                "params": init_msg.get("params") if isinstance(init_msg.get("params"), dict) else {},
            }
            self._ctrl_seq += 1
            self._roundtrip(replay)
            notif = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            self._write(notif)

    def _write(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("Worker stdin unavailable.")
        raw = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def _roundtrip(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not self.proc or not self.proc.stdout:
            raise RuntimeError("Worker stdout unavailable.")
        self._write(msg)
        if "id" not in msg or str(msg.get("method") or "").startswith("notifications/"):
            return None
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("Agora MCP worker exited unexpectedly.")
        return json.loads(line.decode("utf-8", errors="replace"))

    def _stop(self) -> None:
        p = self.proc
        self.proc = None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=3.0)
        except Exception:
            try:
                p.terminate()
                p.wait(timeout=2.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
                try:
                    p.wait(timeout=2.0)
                except Exception:
                    pass
        finally:
            try:
                if p.stdout:
                    p.stdout.close()
            except OSError:
                pass

    def ensure_ready(self, init_msg: dict[str, Any] | None, *, allow_recycle: bool = True) -> None:
        if self.proc is None or self.proc.poll() is not None:
            self._stop()
            self._spawn(init_msg)
            return
        if not allow_recycle:
            return
        cur = self.current_build_id()
        if cur != self.build_id:
            try:
                self._ctrl_seq += 1
                chk = self._roundtrip(
                    {
                        "jsonrpc": "2.0",
                        "id": f"__agora_chk_{self._ctrl_seq}",
                        "method": "agora/can_recycle",
                        "params": {},
                    }
                )
                can_recycle = (
                    isinstance(chk, dict)
                    and isinstance(chk.get("result"), dict)
                    and chk["result"].get("can_recycle") is True
                )
            except Exception:
                can_recycle = False
            if can_recycle:
                self._stop()
                self._spawn(init_msg)

    def forward(self, msg: dict[str, Any], init_msg: dict[str, Any] | None) -> dict[str, Any] | None:
        method = str(msg.get("method") or "")
        is_init = method == "initialize"
        self.ensure_ready(None if is_init else init_msg, allow_recycle=not is_init)
        return self._roundtrip(msg)

    def close(self) -> None:
        self._stop()


def main(argv: list[str] | None = None) -> int:
    tail = list(sys.argv[1:] if argv is None else argv)
    worker = _WorkerHandle(tail)
    init_msg: dict[str, Any] | None = None
    try:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except ValueError:
                sys.stderr.write("agora-mcp-launcher: ignored malformed JSON line\n")
                sys.stderr.flush()
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") == "initialize":
                init_msg = msg
            try:
                resp = worker.forward(msg, init_msg)
                if resp is not None:
                    out = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                    sys.stdout.buffer.write(out)
                    sys.stdout.buffer.flush()
            except Exception as exc:
                sys.stderr.write(f"agora-mcp-launcher: {exc}\n")
                sys.stderr.flush()
                if "id" in msg:
                    err = {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32603, "message": f"Worker error: {exc}"},
                    }
                    out = (json.dumps(err, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                    sys.stdout.buffer.write(out)
                    sys.stdout.buffer.flush()
        return 0
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())

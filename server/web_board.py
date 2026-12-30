#!/usr/bin/env python3
"""Standalone loopback-only Web Board HTTP server for Agora.

Pure Python 3 stdlib (ThreadingHTTPServer bound strictly to 127.0.0.1).
Serves the existing vanilla `sidecars/agora_board/` static assets and exposes
`/api/agora` + `/api/agora/action` through `server/sidecar_api.py` so allowlist,
foreign-session, and top-level/nested conversation isolation remain identical
to the Antigravity sidecar.

CLI usage:
  python -B server/web_board.py serve [--data-dir D] [--port N] [--session-id S] [--conversation-id C] [--state-file F]
  python -B server/web_board.py start [--data-dir D] [--port N] [--session-id S] [--conversation-id C] [--wait-sec 5.0]
  python -B server/web_board.py status [--data-dir D]
  python -B server/web_board.py stop [--data-dir D]
"""
from __future__ import annotations

import argparse
import atexit
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

sys.dont_write_bytecode = True

_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from server.hive_db import compute_plugin_build_id, connect_db, utc_now  # noqa: E402
from server.mcp_server import AgoraService  # noqa: E402
from server.sidecar_api import (  # noqa: E402
    _compute_db_fingerprint,
    _run_action_with_service,
    compute_etag,
    resolve_data_dir,
)

LOOPBACK_HOST = "127.0.0.1"
ALLOWED_HOST_HEADER_NAMES = frozenset({"127.0.0.1", "localhost"})
MAX_POST_BODY_BYTES = 1024 * 1024  # 1 MiB
STATE_FILENAME = "web_board.json"
DEFAULT_STATIC_DIR = _PLUGIN_ROOT / "sidecars" / "agora_board"

STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/hive.css": ("hive.css", "text/css; charset=utf-8"),
    "/hive.js": ("hive.js", "text/javascript; charset=utf-8"),
    "/mcp_bridge.js": ("mcp_bridge.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}

PRELOAD_STUB_JS = """/* Agora standalone Web Board preload & theme shim */
(() => {
  window.__AGORA_STANDALONE_WEB__ = true;
  try {
    const root = document.documentElement;
    const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
    const apply = (dark) => {
      if (!root) return;
      const params = new URLSearchParams(window.location.search || '');
      if (params.get('theme') === 'dark' || params.get('theme') === 'light') return;
      const theme = dark ? 'dark' : 'light';
      root.dataset.theme = theme;
      root.style.colorScheme = theme;
    };
    if (mq) {
      apply(Boolean(mq.matches));
      if (typeof mq.addEventListener === 'function') {
        mq.addEventListener('change', (ev) => apply(Boolean(ev.matches)));
      }
    }
  } catch {}
})();
"""

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store, max-age=0"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "SAMEORIGIN"),
    ("Referrer-Policy", "no-referrer"),
)

_BUILD_ID_TTL_SEC = 1.5
_REGISTRY_LOCK = threading.RLock()
_ACTIVE_SERVERS: dict[str, "WebBoardServer"] = {}


def validate_loopback_host(host: str) -> str:
    """Strictly allow binding to IPv4 loopback 127.0.0.1 only."""
    cleaned = str(host or "").strip()
    if not cleaned:
        return LOOPBACK_HOST
    if cleaned != LOOPBACK_HOST:
        raise ValueError(
            f"SECURITY_ERROR: Web Board must bind strictly to loopback '{LOOPBACK_HOST}', got {cleaned!r}."
        )
    return LOOPBACK_HOST


def _parse_header_hostname(raw_value: str) -> str:
    """Extract lowercase hostname from a Host or Origin header value, rejecting malformed values."""
    text = str(raw_value or "").strip()
    if not text:
        return ""
    if "://" in text:
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https"):
            return ""
        return (parsed.hostname or "").lower()
    # Host header (e.g., "127.0.0.1:8765" or "localhost:8080")
    if text.startswith("["):
        return ""  # IPv6 literal rejected; server is strictly 127.0.0.1
    if "/" in text or "@" in text or " " in text:
        return ""
    host_part = text.split(":", 1)[0].strip().lower()
    return host_part


def _is_loopback_host_header(host_header: str) -> bool:
    if not host_header:
        return True
    return _parse_header_hostname(host_header) in ALLOWED_HOST_HEADER_NAMES


def _is_loopback_origin_header(origin_header: str) -> bool:
    if not origin_header:
        return True
    return _parse_header_hostname(origin_header) in ALLOWED_HOST_HEADER_NAMES


def build_board_url(port: int, *, session_id: str = "", conversation_id: str = "") -> str:
    base = f"http://{LOOPBACK_HOST}:{int(port)}/"
    query: dict[str, str] = {}
    sid = str(session_id or "").strip()
    conv = str(conversation_id or "").strip()
    if sid:
        query["sessionId"] = sid
    if conv:
        query["conversationId"] = conv
    if query:
        return f"{base}?{urlencode(query)}"
    return base


def default_state_path(data_dir: str | Path) -> Path:
    return resolve_data_dir(str(data_dir or "")) / STATE_FILENAME


def _read_state_file(state_path: Path) -> dict[str, Any] | None:
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_state_file(state_path: Path, payload: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def _remove_state_file(state_path: Path) -> None:
    try:
        if state_path.exists():
            state_path.unlink()
    except OSError:
        pass


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _http_get_json(url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    req = Request(url, headers={"Host": urlparse(url).netloc}, method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None


def _http_post_control_stop(port: int, control_token: str, timeout: float = 2.0) -> bool:
    if not control_token or port <= 0:
        return False
    url = f"http://{LOOPBACK_HOST}:{int(port)}/__agora_control/stop"
    body = _json_bytes({"token": control_token})
    req = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Host": f"{LOOPBACK_HOST}:{int(port)}",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return False


def _is_port_listening(port: int, timeout: float = 0.25) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((LOOPBACK_HOST, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


class _AgoraThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], board: "WebBoardServer"):
        self.board = board
        super().__init__(server_address, handler_cls)


class _WebBoardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _AgoraThreadingHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout/stderr clean for CLI JSON callers and tests.
        return

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        for key, value in SECURITY_HEADERS:
            self.send_header(key, value)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", _json_bytes(payload))

    def _drain_request_body(self) -> None:
        """Consume small request bodies before early 4xx/5xx close to avoid TCP RST on Windows."""
        raw_len = self.headers.get("Content-Length", "").strip()
        if not raw_len:
            return
        try:
            length = int(raw_len)
        except ValueError:
            return
        if 0 < length <= MAX_POST_BODY_BYTES:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _check_host(self) -> bool:
        if not _is_loopback_host_header(self.headers.get("Host", "")):
            self._drain_request_body()
            self._send_json(
                403,
                {
                    "ok": False,
                    "isError": True,
                    "code": "HOST_DENIED",
                    "summary": "PERMISSION_DENIED: Non-loopback Host header rejected.",
                    "data": {"error": "HOST_DENIED"},
                },
            )
            return False
        return True

    def _check_origin(self) -> bool:
        if not _is_loopback_origin_header(self.headers.get("Origin", "")):
            self._drain_request_body()
            self._send_json(
                403,
                {
                    "ok": False,
                    "isError": True,
                    "code": "ORIGIN_DENIED",
                    "summary": "PERMISSION_DENIED: Non-loopback Origin header rejected.",
                    "data": {"error": "ORIGIN_DENIED"},
                },
            )
            return False
        return True

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
        raw_len = self.headers.get("Content-Length", "").strip()
        if not raw_len:
            return {}, None
        try:
            length = int(raw_len)
        except ValueError:
            return None, (
                400,
                {"ok": False, "isError": True, "summary": "Invalid Content-Length header.", "data": {"error": "BAD_REQUEST"}},
            )
        if length < 0:
            return None, (
                400,
                {"ok": False, "isError": True, "summary": "Invalid negative Content-Length.", "data": {"error": "BAD_REQUEST"}},
            )
        if length > MAX_POST_BODY_BYTES:
            return None, (
                413,
                {
                    "ok": False,
                    "isError": True,
                    "summary": f"Request body exceeds {MAX_POST_BODY_BYTES} bytes.",
                    "data": {"error": "PAYLOAD_TOO_LARGE"},
                },
            )
        raw_body = self.rfile.read(length) if length > 0 else b""
        if not raw_body:
            return {}, None
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, (
                400,
                {"ok": False, "isError": True, "summary": f"Invalid JSON body: {exc}", "data": {"error": "BAD_JSON"}},
            )
        if not isinstance(parsed, dict):
            return None, (
                400,
                {"ok": False, "isError": True, "summary": "JSON body must be an object.", "data": {"error": "BAD_JSON"}},
            )
        return parsed, None

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/favicon.ico":
            self._send_bytes(204, "", b"")
            return

        if path == "/healthz":
            self._send_json(200, self.server.board.health_payload())
            return

        if path == "/preload.js":
            self._send_bytes(200, "application/javascript; charset=utf-8", PRELOAD_STUB_JS.encode("utf-8"))
            return

        if path in ("/", "/index.html"):
            self._serve_static("index.html", "text/html; charset=utf-8")
            return

        if path in STATIC_ASSETS:
            filename, content_type = STATIC_ASSETS[path]
            self._serve_static(filename, content_type)
            return

        if path == "/api/agora":
            self._handle_snapshot(parse_qs(parsed.query, keep_blank_values=False))
            return

        self._send_json(
            404,
            {"ok": False, "isError": True, "summary": f"Not found: {path}", "data": {"error": "NOT_FOUND"}},
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_host() or not self._check_origin():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/__agora_control/stop":
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], err[1])
                return
            token = str((body or {}).get("token") or "")
            if not self.server.board.verify_control_token(token):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "isError": True,
                        "code": "PERMISSION_DENIED",
                        "summary": "PERMISSION_DENIED: Invalid control token.",
                        "data": {"error": "PERMISSION_DENIED"},
                    },
                )
                return
            self.server.board.request_stop()
            self._send_json(200, {"ok": True, "stopping": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if path == "/api/agora/action":
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], err[1])
                return
            self._handle_action(body or {})
            return

        self._send_json(
            404,
            {"ok": False, "isError": True, "summary": f"Not found: {path}", "data": {"error": "NOT_FOUND"}},
        )

    def _serve_static(self, filename: str, content_type: str) -> None:
        static_dir = self.server.board.static_dir.resolve()
        target = (static_dir / filename).resolve()
        try:
            target.relative_to(static_dir)
        except ValueError:
            self._send_json(404, {"ok": False, "isError": True, "summary": "Not found.", "data": {"error": "NOT_FOUND"}})
            return
        if not target.is_file():
            self._send_json(
                404,
                {"ok": False, "isError": True, "summary": f"Static asset missing: {filename}", "data": {"error": "NOT_FOUND"}},
            )
            return
        try:
            data = target.read_bytes()
        except OSError as exc:
            self._send_json(
                500,
                {"ok": False, "isError": True, "summary": f"Failed reading asset: {exc}", "data": {"error": "READ_ERROR"}},
            )
            return
        self._send_bytes(200, content_type, data)

    def _first(self, query: dict[str, list[str]], *keys: str) -> str:
        for key in keys:
            vals = query.get(key)
            if vals:
                return str(vals[0]).strip()
        return ""

    def _handle_snapshot(self, query: dict[str, list[str]]) -> None:
        board = self.server.board
        req_conv = self._first(query, "conversationId", "conversation_id")
        conv_check = board.resolve_conversation_id(req_conv)
        if not conv_check["ok"]:
            self._send_json(
                403,
                {
                    "ok": False,
                    "isError": True,
                    "code": "CONVERSATION_MISMATCH",
                    "summary": (
                        f"PERMISSION_DENIED: conversation_id mismatch "
                        f"({conv_check['req_conv']} != host {conv_check['host_conv']})."
                    ),
                    "data": {"error": "CONVERSATION_MISMATCH"},
                },
            )
            return
        session_id = self._first(query, "sessionId", "session_id")
        raw_since = self._first(query, "sinceEventSeq", "since_event_seq")
        try:
            since_event_seq = int(raw_since) if raw_since else 0
        except ValueError:
            since_event_seq = 0
        raw_refresh = self._first(query, "refreshProviders", "refresh_providers").lower()
        refresh_providers = raw_refresh in ("1", "true", "yes")
        req_etag = self._first(query, "etag")
        view_as = self._first(query, "viewAs", "view_as_agent_id")
        try:
            out = board.get_snapshot(
                session_id=session_id,
                conversation_id=conv_check["conv"],
                since_event_seq=since_event_seq,
                refresh_providers=refresh_providers,
                req_etag=req_etag,
                view_as_agent_id=view_as,
            )
            self._send_json(200, out)
        except Exception as exc:
            self._send_json(
                500,
                {
                    "ok": False,
                    "isError": True,
                    "code": "AGORA_WEB_BOARD_ERROR",
                    "error": f"{type(exc).__name__}: {exc}",
                    "summary": f"{type(exc).__name__}: {exc}",
                },
            )

    def _handle_action(self, body: dict[str, Any]) -> None:
        board = self.server.board
        tool = str(body.get("tool") or "").strip()
        if not tool:
            self._send_json(
                400,
                {"ok": False, "isError": True, "summary": "Missing required tool name.", "data": {"error": "BAD_REQUEST"}},
            )
            return
        req_conv = str(body.get("conversation_id") or body.get("conversationId") or "").strip()
        conv_check = board.resolve_conversation_id(req_conv)
        if not conv_check["ok"]:
            self._send_json(
                403,
                {
                    "ok": False,
                    "isError": True,
                    "code": "CONVERSATION_MISMATCH",
                    "summary": (
                        f"PERMISSION_DENIED: conversation_id mismatch "
                        f"({conv_check['req_conv']} != host {conv_check['host_conv']})."
                    ),
                    "data": {"error": "CONVERSATION_MISMATCH"},
                },
            )
            return
        raw_args = body.get("args")
        tool_args = dict(raw_args) if isinstance(raw_args, dict) else {}
        try:
            out = board.run_action(tool=tool, args=tool_args, conversation_id=conv_check["conv"])
            status = 200
            if out.get("isError"):
                err_code = str((out.get("data") or {}).get("error") or "")
                if err_code in ("PERMISSION_DENIED", "CONVERSATION_MISMATCH"):
                    status = 403
            self._send_json(status, out)
        except Exception as exc:
            self._send_json(
                500,
                {
                    "ok": False,
                    "isError": True,
                    "code": "AGORA_WEB_BOARD_ERROR",
                    "error": f"{type(exc).__name__}: {exc}",
                    "summary": f"{type(exc).__name__}: {exc}",
                    "data": {},
                },
            )


class WebBoardServer:
    """In-process loopback-only standalone Web Board HTTP server with clean lifecycle."""

    def __init__(
        self,
        data_dir: str | Path = "",
        *,
        host: str = LOOPBACK_HOST,
        port: int = 0,
        session_id: str = "",
        conversation_id: str = "",
        static_dir: str | Path | None = None,
        service: AgoraService | None = None,
        control_token: str = "",
    ) -> None:
        self.host = validate_loopback_host(host)
        self.requested_port = int(port or 0)
        self.data_dir = resolve_data_dir(str(data_dir or ""))
        self.static_dir = Path(static_dir).resolve() if static_dir else DEFAULT_STATIC_DIR.resolve()
        self.session_id = str(session_id or "").strip()
        self.host_conversation_id = str(conversation_id or "").strip()
        self._service = service if service is not None else AgoraService(self.data_dir)
        self._control_token = str(control_token or "")
        self._httpd: _AgoraThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._stop_requested = threading.Event()
        self._bound_sessions: set[str] = set()
        if self.session_id:
            self._bound_sessions.add(self.session_id)
        self._cache: dict[tuple[str, str, int, str], tuple[str, str, dict[str, Any]]] = {}
        self._build_id_cache: tuple[float, str] = (0.0, "")
        self._started_at: str = ""

    @property
    def port(self) -> int:
        with self._lock:
            if self._httpd is None:
                return 0
            return int(self._httpd.server_address[1])

    @property
    def running(self) -> bool:
        with self._lock:
            return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    @property
    def url(self) -> str:
        p = self.port
        if p <= 0:
            return ""
        return build_board_url(p)

    def session_url(self, session_id: str = "", conversation_id: str = "") -> str:
        p = self.port
        if p <= 0:
            return ""
        sid = str(session_id or self.session_id or "").strip()
        conv = str(conversation_id or self.host_conversation_id or "").strip()
        return build_board_url(p, session_id=sid, conversation_id=conv)

    def bind_session(self, session_id: str, conversation_id: str = "") -> None:
        sid = str(session_id or "").strip()
        conv = str(conversation_id or "").strip()
        with self._lock:
            if sid:
                self._bound_sessions.add(sid)
                if not self.session_id:
                    self.session_id = sid
            if conv and not self.host_conversation_id:
                self.host_conversation_id = conv

    def owns_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            return sid in self._bound_sessions

    def _cached_build_id(self) -> str:
        now = time.monotonic()
        with self._lock:
            ts, val = self._build_id_cache
            if val and (now - ts) < _BUILD_ID_TTL_SEC:
                return val
        val = compute_plugin_build_id(_PLUGIN_ROOT)
        with self._lock:
            self._build_id_cache = (now, val)
        return val

    def resolve_conversation_id(self, requested_conv: str = "") -> dict[str, Any]:
        req = str(requested_conv or "").strip()
        host = self.host_conversation_id
        if host and req and host != req:
            return {"ok": False, "host_conv": host, "req_conv": req, "conv": host}
        return {"ok": True, "host_conv": host, "req_conv": req, "conv": host or req}

    def verify_control_token(self, token: str) -> bool:
        if not self._control_token or not token:
            return False
        return hmac.compare_digest(self._control_token, token)

    def request_stop(self) -> None:
        self._stop_requested.set()

    def is_stop_requested(self) -> bool:
        return self._stop_requested.is_set()

    def get_snapshot(
        self,
        *,
        session_id: str = "",
        conversation_id: str = "",
        since_event_seq: int = 0,
        refresh_providers: bool = False,
        req_etag: str = "",
        view_as_agent_id: str = "",
    ) -> dict[str, Any]:
        ckey = (session_id, conversation_id, int(since_event_seq or 0), view_as_agent_id)
        fp_conn = connect_db(self._service.db_path)
        try:
            fp = _compute_db_fingerprint(fp_conn, session_id, conversation_id, int(since_event_seq or 0), view_as_agent_id)
        finally:
            fp_conn.close()

        with self._lock:
            cached = self._cache.get(ckey)
        if not refresh_providers and cached and cached[0] == fp:
            cached_etag, cached_snap = cached[1], cached[2]
            b_id = (cached_snap.get("hive") or {}).get("build_id") or self._cached_build_id()
            if req_etag and req_etag == cached_etag:
                return {
                    "unchanged": True,
                    "etag": cached_etag,
                    "build_id": b_id,
                    "conversation_id": cached_snap.get("conversation_id") or conversation_id,
                    "pid": os.getpid(),
                }
            return {"pid": os.getpid(), "build_id": b_id, **cached_snap}

        snap = self._service.build_hive_snapshot(
            session_id=session_id,
            conversation_id=conversation_id,
            since_event_seq=int(since_event_seq or 0),
            refresh_providers=refresh_providers,
            view_as_agent_id=view_as_agent_id,
        )
        etag = compute_etag(snap)
        b_id = (snap.get("hive") or {}).get("build_id") or self._cached_build_id()
        full_snap = {"etag": etag, "build_id": b_id, **snap}
        with self._lock:
            if len(self._cache) > 32:
                self._cache.clear()
            self._cache[ckey] = (fp, etag, full_snap)
        if not refresh_providers and req_etag and req_etag == etag:
            return {
                "unchanged": True,
                "etag": etag,
                "build_id": b_id,
                "conversation_id": snap.get("conversation_id") or conversation_id,
                "pid": os.getpid(),
            }
        return {"pid": os.getpid(), **full_snap}

    def run_action(
        self,
        *,
        tool: str,
        args: dict[str, Any] | None = None,
        conversation_id: str = "",
    ) -> dict[str, Any]:
        out = _run_action_with_service(
            self._service,
            tool=tool,
            args=args,
            conversation_id=conversation_id,
        )
        with self._lock:
            self._cache.clear()
        return {"pid": os.getpid(), **out}

    def health_payload(self) -> dict[str, Any]:
        """Public health payload (NEVER includes control_token)."""
        p = self.port
        return {
            "ok": True,
            "service": "agora-web-board",
            "running": self.running,
            "host": self.host,
            "port": p,
            "url": self.session_url() if p > 0 else "",
            "base_url": self.url,
            "pid": os.getpid(),
            "data_dir": str(self.data_dir),
            "session_id": self.session_id,
            "conversation_id": self.host_conversation_id,
            "build_id": self._cached_build_id(),
            "started_at": self._started_at,
        }

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return self.health_payload()
            self._stop_requested.clear()
            httpd = _AgoraThreadingHTTPServer((self.host, self.requested_port), _WebBoardHandler, self)
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name=f"agora-web-board-{httpd.server_address[1]}",
                daemon=True,
            )
            self._httpd = httpd
            self._thread = thread
            self._started_at = utc_now()
            thread.start()
            return self.health_payload()

    def serve_forever(self) -> dict[str, Any]:
        with self._lock:
            self._stop_requested.clear()
            httpd = _AgoraThreadingHTTPServer((self.host, self.requested_port), _WebBoardHandler, self)
            self._httpd = httpd
            self._started_at = utc_now()
            info = {
                "ok": True,
                "service": "agora-web-board",
                "running": True,
                "host": self.host,
                "port": int(httpd.server_address[1]),
                "url": self.session_url(),
                "base_url": self.url,
                "pid": os.getpid(),
                "data_dir": str(self.data_dir),
                "session_id": self.session_id,
                "conversation_id": self.host_conversation_id,
                "started_at": self._started_at,
            }
        try:
            httpd.serve_forever(poll_interval=0.1)
        finally:
            self.stop()
        return info

    def stop(self) -> dict[str, Any]:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            port = int(httpd.server_address[1]) if httpd is not None else 0
            self._httpd = None
            self._thread = None
            self._cache.clear()
        if httpd is not None:
            try:
                if thread is not None and thread.is_alive():
                    httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        return {
            "ok": True,
            "stopped": httpd is not None,
            "running": False,
            "host": self.host,
            "port": port,
            "data_dir": str(self.data_dir),
        }

    def __enter__(self) -> "WebBoardServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# In-process registry helpers (used by server/mcp_server.py integration)
# ---------------------------------------------------------------------------

def _registry_key(data_dir: str | Path) -> str:
    return str(resolve_data_dir(str(data_dir or "")))


def ensure_web_board_running(
    data_dir: str | Path = "",
    *,
    session_id: str = "",
    conversation_id: str = "",
    port: int = 0,
    service: AgoraService | None = None,
) -> dict[str, Any]:
    """Start or reuse an in-process loopback Web Board server for `data_dir`."""
    key = _registry_key(data_dir)
    with _REGISTRY_LOCK:
        existing = _ACTIVE_SERVERS.get(key)
        if existing is not None and existing.running:
            if session_id or conversation_id:
                existing.bind_session(session_id, conversation_id)
            info = existing.health_payload()
            info["url"] = existing.session_url(session_id=session_id, conversation_id=conversation_id)
            info["reused"] = True
            return info
        server = WebBoardServer(
            key,
            host=LOOPBACK_HOST,
            port=port,
            session_id=session_id,
            conversation_id=conversation_id,
            service=service,
        )
        info = server.start()
        _ACTIVE_SERVERS[key] = server
        info["reused"] = False
        return info


def get_web_board_status(data_dir: str | Path = "") -> dict[str, Any]:
    """Return status of an in-process server first, then any detached CLI server."""
    key = _registry_key(data_dir)
    with _REGISTRY_LOCK:
        existing = _ACTIVE_SERVERS.get(key)
        if existing is not None and existing.running:
            info = existing.health_payload()
            info["mode"] = "in_process"
            return info
    return detached_status(key)


def stop_web_board(data_dir: str | Path = "") -> dict[str, Any]:
    """Stop an in-process server (if present) and any detached CLI server."""
    key = _registry_key(data_dir)
    with _REGISTRY_LOCK:
        existing = _ACTIVE_SERVERS.pop(key, None)
    if existing is not None:
        return existing.stop()
    return detached_stop(key)


def stop_web_board_for_session(session_id: str, data_dir: str | Path = "") -> dict[str, Any]:
    """Stop in-process Web Board if it was bound to `session_id`."""
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": True, "stopped": False, "reason": "empty_session_id"}
    targets: list[tuple[str, WebBoardServer]] = []
    target_key = _registry_key(data_dir) if data_dir else ""
    with _REGISTRY_LOCK:
        for key, srv in list(_ACTIVE_SERVERS.items()):
            if target_key and key != target_key:
                continue
            if srv.owns_session(sid):
                targets.append((key, _ACTIVE_SERVERS.pop(key)))
    stopped = False
    for _, srv in targets:
        res = srv.stop()
        stopped = stopped or bool(res.get("stopped"))
    if target_key and not stopped:
        st = detached_status(target_key)
        if st.get("running") and str(st.get("session_id") or "").strip() == sid:
            return detached_stop(target_key)
    return {"ok": True, "stopped": stopped, "session_id": sid}


def stop_all_web_boards() -> None:
    """Cleanly stop every in-process Web Board server registered in this process."""
    with _REGISTRY_LOCK:
        servers = list(_ACTIVE_SERVERS.values())
        _ACTIVE_SERVERS.clear()
    for srv in servers:
        try:
            srv.stop()
        except Exception:
            pass


atexit.register(stop_all_web_boards)


# ---------------------------------------------------------------------------
# Detached background CLI lifecycle (used by claude-plugin CLI)
# ---------------------------------------------------------------------------

def detached_status(data_dir: str | Path = "") -> dict[str, Any]:
    resolved_dir = resolve_data_dir(str(data_dir or ""))
    state_path = default_state_path(resolved_dir)
    state = _read_state_file(state_path)
    if not state:
        return {
            "ok": True,
            "running": False,
            "host": LOOPBACK_HOST,
            "port": 0,
            "url": "",
            "data_dir": str(resolved_dir),
            "state_file": str(state_path),
        }
    port = int(state.get("port") or 0)
    host = str(state.get("host") or LOOPBACK_HOST)
    health = _http_get_json(f"http://{LOOPBACK_HOST}:{port}/healthz", timeout=1.0) if port > 0 else None
    if health and health.get("service") == "agora-web-board" and health.get("running"):
        health["mode"] = "detached"
        health["state_file"] = str(state_path)
        return health
    # Clean up stale state file when process is no longer reachable.
    _remove_state_file(state_path)
    return {
        "ok": True,
        "running": False,
        "stale_cleaned": True,
        "host": host,
        "port": 0,
        "url": "",
        "data_dir": str(resolved_dir),
        "state_file": str(state_path),
    }


def _build_detached_popen_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(_PLUGIN_ROOT),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": {
            **os.environ,
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _spawn_detached_trampoline(
    data_dir: str,
    *,
    port: int,
    session_id: str,
    conversation_id: str,
    state_path: str,
    wait_sec: float,
) -> int:
    """Spawn the detached `serve` daemon, wait for readiness, then exit cleanly.

    Exiting via `os._exit(0)` once the daemon is verified healthy avoids firing
    `subprocess.Popen.__del__` ResourceWarning while letting the OS reclaim the
    trampoline's child handle cleanly on both Windows and POSIX.
    """
    resolved_dir = resolve_data_dir(data_dir)
    resolved_state = Path(state_path).resolve()
    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "serve",
        "--data-dir",
        str(resolved_dir),
        "--port",
        str(int(port or 0)),
        "--state-file",
        str(resolved_state),
    ]
    if session_id:
        cmd.extend(["--session-id", session_id])
    if conversation_id:
        cmd.extend(["--conversation-id", conversation_id])

    proc = subprocess.Popen(cmd, **_build_detached_popen_kwargs())
    deadline = time.monotonic() + max(1.0, float(wait_sec or 5.0))
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            return int(rc) if rc != 0 else 1
        state = _read_state_file(resolved_state)
        if state and int(state.get("port") or 0) > 0:
            live = detached_status(resolved_dir)
            if live.get("running"):
                # Daemon is healthy and registered in state_path; exit without running
                # Popen.__del__ so zero ResourceWarnings are emitted.
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(0)
        time.sleep(0.05)

    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        pass
    _remove_state_file(resolved_state)
    return 1


def detached_start(
    data_dir: str | Path = "",
    *,
    port: int = 0,
    session_id: str = "",
    conversation_id: str = "",
    wait_sec: float = 5.0,
) -> dict[str, Any]:
    resolved_dir = resolve_data_dir(str(data_dir or ""))
    state_path = default_state_path(resolved_dir)
    current = detached_status(resolved_dir)
    if current.get("running"):
        cur_port = int(current.get("port") or 0)
        current["reused"] = True
        if session_id or conversation_id:
            current["url"] = build_board_url(cur_port, session_id=session_id, conversation_id=conversation_id)
        return current

    effective_wait = max(1.0, float(wait_sec or 5.0))
    trampoline_cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "_spawn-detached",
        "--data-dir",
        str(resolved_dir),
        "--port",
        str(int(port or 0)),
        "--state-file",
        str(state_path),
        "--wait-sec",
        str(effective_wait),
    ]
    if session_id:
        trampoline_cmd.extend(["--session-id", session_id])
    if conversation_id:
        trampoline_cmd.extend(["--conversation-id", conversation_id])

    try:
        # Wait for the short-lived trampoline to finish so the caller never holds
        # an uncollected subprocess.Popen handle (0 ResourceWarnings).
        res = subprocess.run(
            trampoline_cmd,
            timeout=effective_wait + 3.0,
            check=False,
            **_build_detached_popen_kwargs(),
        )
    except subprocess.TimeoutExpired:
        _remove_state_file(state_path)
        return {
            "ok": False,
            "running": False,
            "error": f"Web Board did not become ready within {wait_sec}s.",
            "data_dir": str(resolved_dir),
        }

    if res.returncode != 0:
        _remove_state_file(state_path)
        return {
            "ok": False,
            "running": False,
            "error": f"Web Board failed to start (exit code {res.returncode}).",
            "exit_code": res.returncode,
            "data_dir": str(resolved_dir),
        }

    live = detached_status(resolved_dir)
    if live.get("running"):
        live["reused"] = False
        if session_id or conversation_id:
            live["url"] = build_board_url(
                int(live["port"]),
                session_id=session_id,
                conversation_id=conversation_id,
            )
        return live

    return {
        "ok": False,
        "running": False,
        "error": f"Web Board did not remain running after start.",
        "data_dir": str(resolved_dir),
    }


def detached_stop(data_dir: str | Path = "", *, wait_sec: float = 4.0) -> dict[str, Any]:
    resolved_dir = resolve_data_dir(str(data_dir or ""))
    state_path = default_state_path(resolved_dir)
    state = _read_state_file(state_path)
    if not state:
        return {
            "ok": True,
            "stopped": False,
            "running": False,
            "data_dir": str(resolved_dir),
        }

    port = int(state.get("port") or 0)
    pid = int(state.get("pid") or 0)
    token = str(state.get("control_token") or "")
    sent = _http_post_control_stop(port, token, timeout=2.0)

    deadline = time.monotonic() + max(0.5, float(wait_sec or 4.0))
    while time.monotonic() < deadline:
        if not _is_port_listening(port, timeout=0.2):
            break
        time.sleep(0.05)

    still_listening = _is_port_listening(port, timeout=0.2)
    if still_listening and pid > 0 and not sent:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        end_wait = time.monotonic() + 2.0
        while time.monotonic() < end_wait and _is_port_listening(port, timeout=0.2):
            time.sleep(0.05)
        still_listening = _is_port_listening(port, timeout=0.2)

    if not still_listening:
        _remove_state_file(state_path)

    return {
        "ok": not still_listening,
        "stopped": not still_listening,
        "running": still_listening,
        "port": port,
        "pid": pid,
        "data_dir": str(resolved_dir),
    }


def _run_serve_cli(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(str(args.data_dir or ""))
    state_path = Path(args.state_file).resolve() if args.state_file else default_state_path(data_dir)
    control_token = secrets.token_hex(16)
    host = validate_loopback_host(args.host)
    server = WebBoardServer(
        data_dir,
        host=host,
        port=int(args.port or 0),
        session_id=str(args.session_id or ""),
        conversation_id=str(args.conversation_id or ""),
        control_token=control_token,
    )
    info = server.start()
    _write_state_file(
        state_path,
        {
            "pid": os.getpid(),
            "host": info["host"],
            "port": info["port"],
            "url": info["url"],
            "base_url": info["base_url"],
            "data_dir": str(data_dir),
            "session_id": info["session_id"],
            "conversation_id": info["conversation_id"],
            "started_at": info["started_at"],
            "control_token": control_token,
        },
    )

    def _on_signal(signum: int, frame: Any) -> None:
        server.request_stop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    try:
        while server.running and not server.is_stop_requested():
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        _remove_state_file(state_path)
    return 0


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agora standalone loopback-only Web Board server.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run foreground Web Board HTTP server bound strictly to 127.0.0.1.")
    p_serve.add_argument("--data-dir", default="")
    p_serve.add_argument("--host", default=LOOPBACK_HOST)
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--session-id", default="")
    p_serve.add_argument("--conversation-id", default="")
    p_serve.add_argument("--state-file", default="")

    p_start = sub.add_parser("start", help="Start detached background Web Board HTTP server and print JSON URL.")
    p_start.add_argument("--data-dir", default="")
    p_start.add_argument("--host", default=LOOPBACK_HOST)
    p_start.add_argument("--port", type=int, default=0)
    p_start.add_argument("--session-id", default="")
    p_start.add_argument("--conversation-id", default="")
    p_start.add_argument("--wait-sec", type=float, default=5.0)

    p_status = sub.add_parser("status", help="Report live Web Board server status.")
    p_status.add_argument("--data-dir", default="")

    p_stop = sub.add_parser("stop", help="Stop detached Web Board server cleanly.")
    p_stop.add_argument("--data-dir", default="")
    p_stop.add_argument("--wait-sec", type=float, default=4.0)

    p_tramp = sub.add_parser("_spawn-detached", help=argparse.SUPPRESS)
    p_tramp.add_argument("--data-dir", required=True)
    p_tramp.add_argument("--port", type=int, default=0)
    p_tramp.add_argument("--session-id", default="")
    p_tramp.add_argument("--conversation-id", default="")
    p_tramp.add_argument("--state-file", required=True)
    p_tramp.add_argument("--wait-sec", type=float, default=5.0)

    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            return _run_serve_cli(args)
        if args.command == "_spawn-detached":
            return _spawn_detached_trampoline(
                args.data_dir,
                port=int(args.port or 0),
                session_id=str(args.session_id or ""),
                conversation_id=str(args.conversation_id or ""),
                state_path=str(args.state_file),
                wait_sec=float(args.wait_sec or 5.0),
            )
        if args.command == "start":
            validate_loopback_host(args.host)
            out = detached_start(
                args.data_dir,
                port=int(args.port or 0),
                session_id=str(args.session_id or ""),
                conversation_id=str(args.conversation_id or ""),
                wait_sec=float(args.wait_sec or 5.0),
            )
            _emit(out)
            return 0 if out.get("ok") else 1
        if args.command == "status":
            out = detached_status(args.data_dir)
            _emit(out)
            return 0
        if args.command == "stop":
            out = detached_stop(args.data_dir, wait_sec=float(args.wait_sec or 4.0))
            _emit(out)
            return 0 if out.get("ok") else 1
    except Exception as exc:
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())

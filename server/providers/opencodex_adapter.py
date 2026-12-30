"""OpenCodex HTTP proxy adapter with dynamic /v1/models discovery and /v1/responses execution."""
from __future__ import annotations

from collections import deque
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from ..hive_db import resolve_safe_workspace_root
from ..worktree import is_strictly_inside
from .base import (
    ModelInfo,
    ProviderAdapter,
    ProviderStatus,
    ProviderTurnResult,
    models_match,
    redact_diagnostic_text,
    write_receipt,
)

sys.dont_write_bytecode = True

def _opencodex_models_match(
    requested: str, reported: str, catalog_ids: set[str] | None = None,
) -> bool:
    if models_match(requested, reported):
        return True
    req = (requested or "").strip().lower()
    if not req.endswith("--fast"):
        return False
    base_id = req[:-6]
    return bool(base_id) and models_match(base_id, reported) and (catalog_ids is None or req in catalog_ids)


DEFAULT_OPENCODEX_BASE = "http://127.0.0.1:10100"
LOOPBACK_PROBE_CONNECT_TIMEOUT_SEC = 0.35
REMOTE_PROBE_CONNECT_TIMEOUT_SEC = 1.5
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TOOL_TURNS = 6
MAX_TOOL_TURNS_UPPER = 20
_TOOL_SYNTHESIS_PROMPT = (
    "Tool turn limit reached. Do NOT request any more tools. "
    "Provide a concise final synthesis of what you found so far and explicitly note any unfinished work."
)


def _resolve_max_tool_turns(config: dict[str, Any]) -> int:
    raw = config.get("max_tool_turns")
    if raw is None or isinstance(raw, bool):
        return MAX_TOOL_TURNS
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return MAX_TOOL_TURNS
    if val < 1:
        return MAX_TOOL_TURNS
    return min(MAX_TOOL_TURNS_UPPER, val)
MAX_FILE_BYTES = 32_000
MAX_TOOL_OUTPUT_BYTES = 4096
MAX_BOARD_OUTPUT_BYTES = 3072
MAX_HISTORY_BYTES = 12288
MAX_HISTORY_ROUNDS = 2
MAX_REQUEST_INPUT_CHARS = 96_000
MAX_SHELL_OUTPUT_CHARS = 8_000
DEFAULT_SHELL_TIMEOUT_SEC = 30.0
MAX_SHELL_TIMEOUT_SEC = 120.0
BLOCKED_TARGET_MARKERS = (
    "agora.sqlite3",
    ".sqlite3",
    "enforcer_state.sqlite3",
    "enforce_agora.py",
    "hooks.json",
    "backups/",
    "hive_reset_grants",
)


def _resolve_base_url(config: dict[str, Any]) -> str:
    raw = (
        str(config.get("url") or "").strip()
        or os.environ.get("AGORA_OPENCODEX_URL", "").strip()
        or os.environ.get("OPENCODEX_URL", "").strip()
        or DEFAULT_OPENCODEX_BASE
    )
    parsed = urlsplit(raw)
    if not parsed.hostname or parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid OpenCodex URL; expected http(s)://host[:port].")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("OpenCodex URL must not embed credentials, query, or fragment.")
    if parsed.scheme == "http":
        try:
            is_local = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            is_local = False
        if not is_local:
            raise ValueError("Non-local OpenCodex endpoints require HTTPS.")
    path = parsed.path.rstrip("/")
    for suffix in ("/v1/responses", "/v1/chat/completions", "/v1/models", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    netloc = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    return f"{parsed.scheme}://{netloc}{path}".rstrip("/")


def _api_key() -> str:
    return (
        os.environ.get("AGORA_OPENCODEX_API_KEY", "").strip()
        or os.environ.get("OPENCODEX_API_KEY", "").strip()
    )


_STREAM_CTX = threading.local()


class _AbortWatchdog:
    """Interrupts an active HTTP socket cleanly on cancel_event or deadline without SocketIO timeout corruption."""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        *,
        cancel_event: threading.Event | None = None,
        deadline_monotonic: float | None = None,
    ) -> None:
        self._conn = conn
        self._cancel_event = cancel_event
        self._deadline = deadline_monotonic
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self.abort_reason = ""
        self._thread: threading.Thread | None = None

    def capture_sock(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._lock:
            self._sock = sock

    def start(self) -> None:
        if self._cancel_event is None and self._deadline is None:
            return
        self._thread = threading.Thread(target=self._run, name="agora-ocx-watchdog", daemon=True)
        self._thread.start()

    def _trip(self, reason: str) -> None:
        self.abort_reason = reason
        with self._lock:
            s = self._sock or self._conn.sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        try:
            self._conn.close()
        except Exception:
            pass

    def _run(self) -> None:
        while not self._done.is_set():
            if self._cancel_event is not None and self._cancel_event.is_set():
                self._trip("CANCELLED: autonomous runner stopped.")
                return
            if self._deadline is not None:
                rem = self._deadline - time.monotonic()
                if rem <= 0:
                    self._trip("DEADLINE_EXCEEDED: max_runtime_sec reached.")
                    return
                wait_s = min(0.15, rem)
            else:
                wait_s = 0.15
            if self._cancel_event is not None:
                if self._cancel_event.wait(wait_s):
                    self._trip("CANCELLED: autonomous runner stopped.")
                    return
            else:
                if self._done.wait(wait_s):
                    return

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)


def _http_json(
    method: str,
    full_url: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: float = 5.0,
    connect_timeout: float | None = None,
) -> tuple[int, dict[str, Any]]:
    want_stream = bool(body.get("stream")) if isinstance(body, dict) else False
    cancel_event = getattr(_STREAM_CTX, "cancel_event", None)
    deadline_monotonic = getattr(_STREAM_CTX, "deadline_monotonic", None)
    parsed = urlsplit(full_url)
    client_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    headers = {
        "Accept": "text/event-stream, application/json" if want_stream else "application/json",
        "Connection": "close",
    }
    encoded: bytes | None = None
    if body is not None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    key = _api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    def _exec_http() -> tuple[int, dict[str, Any]]:
        eff_connect_timeout = (
            min(float(timeout), max(0.05, float(connect_timeout)))
            if connect_timeout is not None
            else timeout
        )
        conn = client_cls(parsed.hostname, parsed.port, timeout=eff_connect_timeout)
        resp: http.client.HTTPResponse | None = None
        captured_sock: list[socket.socket | None] = [None]
        active_conn[0] = conn
        active_sock_ref[0] = captured_sock
        try:
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"
            conn.connect()
            captured_sock[0] = conn.sock
            if connect_timeout is not None and conn.sock is not None:
                conn.sock.settimeout(timeout)
            if aborted_reason[0]:
                return 0, {"_abort": aborted_reason[0]}
            conn.request(method, target, body=encoded, headers=headers)
            resp = conn.getresponse()
            rsock = getattr(getattr(resp, "fp", None), "raw", None)
            if rsock is not None and getattr(rsock, "_sock", None) is not None:
                captured_sock[0] = rsock._sock
            if aborted_reason[0]:
                return 0, {"_abort": aborted_reason[0]}
            ctype = (resp.getheader("Content-Type") or "").lower()
            if want_stream and resp.status < 400 and "text/event-stream" in ctype:
                if api_kind == "chat":
                    rebuilt = _reconstruct_chat_sse(resp, fallback_model, watchdog=wd_proxy)
                else:
                    rebuilt = _reconstruct_responses_sse(resp, fallback_model, watchdog=wd_proxy)
                if aborted_reason[0]:
                    return 0, {"_abort": aborted_reason[0]}
                if isinstance(rebuilt.get("_abort"), str):
                    return 0, rebuilt
                if rebuilt.get("status") == "failed" and isinstance(rebuilt.get("error"), dict):
                    return 502, rebuilt
                return resp.status, rebuilt
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if aborted_reason[0]:
                return 0, {"_abort": aborted_reason[0]}
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("OpenCodex response exceeded size cap.")
            text = raw.decode("utf-8", errors="replace")
            try:
                data = json.loads(text) if text.strip() else {}
            except ValueError:
                data = {"raw_text": text[:500]}
            return resp.status, data if isinstance(data, dict) else {"data": data}
        except (OSError, ValueError, http.client.HTTPException):
            if aborted_reason[0]:
                return 0, {"_abort": aborted_reason[0]}
            raise
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    api_kind = getattr(_STREAM_CTX, "api_kind", "chat" if parsed.path.rstrip("/").endswith("/chat/completions") else "responses")
    fallback_model = getattr(_STREAM_CTX, "fallback_model", str((body or {}).get("model") or ""))
    aborted_reason: list[str] = [""]
    active_conn: list[http.client.HTTPConnection | None] = [None]
    active_sock_ref: list[list[socket.socket | None]] = [[None]]

    class _ReasonProxy:
        @property
        def abort_reason(self) -> str:
            return aborted_reason[0]

    wd_proxy = _ReasonProxy()

    def _force_close() -> None:
        s = active_sock_ref[0][0]
        c = active_conn[0]
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    if cancel_event is None and deadline_monotonic is None:
        return _exec_http()

    done = threading.Event()
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = _exec_http()
        except BaseException as exc:
            box["exc"] = exc
        finally:
            done.set()

    th = threading.Thread(target=_runner, name="agora-ocx-http", daemon=True)
    th.start()
    while not done.is_set():
        if cancel_event is not None and cancel_event.is_set():
            aborted_reason[0] = "CANCELLED: autonomous runner stopped."
            _force_close()
            return 0, {"_abort": aborted_reason[0]}
        if deadline_monotonic is not None:
            rem = deadline_monotonic - time.monotonic()
            if rem <= 0:
                aborted_reason[0] = "DEADLINE_EXCEEDED: max_runtime_sec reached."
                _force_close()
                return 0, {"_abort": aborted_reason[0]}
            wait_s = min(0.1, rem)
        else:
            wait_s = 0.1
        if cancel_event is not None:
            if cancel_event.wait(wait_s):
                aborted_reason[0] = "CANCELLED: autonomous runner stopped."
                _force_close()
                return 0, {"_abort": aborted_reason[0]}
        else:
            done.wait(wait_s)
    if "exc" in box:
        if aborted_reason[0]:
            return 0, {"_abort": aborted_reason[0]}
        raise box["exc"]
    return box["result"]


def _iter_sse_events_checked(
    resp: http.client.HTTPResponse,
    *,
    watchdog: _AbortWatchdog | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
):
    """Yield (event_name, data_str) using chunk-decoded resp.readline() without mutating socket timeouts."""
    cur_event = ""
    data_lines: list[str] = []
    bytes_seen = 0
    while True:
        if watchdog is not None and watchdog.abort_reason:
            yield "_abort", watchdog.abort_reason
            return
        rem_bytes = max_bytes - bytes_seen
        if rem_bytes < 0:
            raise ValueError("OpenCodex SSE stream exceeded size cap.")
        raw_line = resp.readline(rem_bytes + 1)
        if watchdog is not None and watchdog.abort_reason:
            yield "_abort", watchdog.abort_reason
            return
        if not raw_line:
            if data_lines:
                yield cur_event, "\n".join(data_lines)
            return
        bytes_seen += len(raw_line)
        if bytes_seen > max_bytes:
            raise ValueError("OpenCodex SSE stream exceeded size cap.")
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                yield cur_event, "\n".join(data_lines)
                cur_event = ""
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
            continue


def _reconstruct_responses_sse(
    resp: http.client.HTTPResponse,
    fallback_model: str,
    *,
    watchdog: _AbortWatchdog | None = None,
) -> dict[str, Any]:
    content_parts: list[str] = []
    done_items: dict[str, dict[str, Any]] = {}
    item_order: list[str] = []
    completed_resp: dict[str, Any] | None = None
    incomplete_resp: dict[str, Any] | None = None
    model_name = fallback_model
    usage: dict[str, Any] = {}
    for sse_event, data_str in _iter_sse_events_checked(resp, watchdog=watchdog):
        if sse_event == "_abort":
            return {"_abort": data_str}
        if data_str.strip() == "[DONE]":
            break
        if sse_event in ("response.failed", "error"):
            try:
                err_parsed = json.loads(data_str)
            except ValueError:
                err_parsed = {"message": data_str[:500]}
            err_obj = (
                err_parsed.get("error")
                if isinstance(err_parsed, dict) and isinstance(err_parsed.get("error"), dict)
                else (err_parsed if isinstance(err_parsed, dict) else {"message": str(err_parsed)[:500]})
            )
            return {"error": err_obj, "status": "failed"}
        try:
            evt = json.loads(data_str)
        except ValueError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = str(evt.get("type") or sse_event or "")
        if etype in ("response.failed", "error"):
            err_obj = evt.get("error") or (evt.get("response") or {}).get("error") or evt
            return {"error": err_obj if isinstance(err_obj, dict) else {"message": str(err_obj)}, "status": "failed"}
        if etype == "response.incomplete":
            robj = evt.get("response")
            incomplete_resp = robj if isinstance(robj, dict) else evt
            if isinstance(robj, dict) and isinstance(robj.get("usage"), dict):
                usage = robj["usage"]
            break
        if etype == "response.output_text.delta":
            piece = str(evt.get("delta") or "")
            if piece:
                content_parts.append(piece)
        elif etype == "response.output_item.done":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                iid = str(item.get("id") or item.get("call_id") or f"idx_{evt.get('output_index', len(item_order))}")
                if iid not in done_items:
                    item_order.append(iid)
                done_items[iid] = dict(item)
        elif etype == "response.created":
            robj = evt.get("response")
            if isinstance(robj, dict) and robj.get("model"):
                model_name = str(robj["model"])
        elif etype == "response.completed":
            robj = evt.get("response")
            if isinstance(robj, dict):
                completed_resp = robj
                if robj.get("model"):
                    model_name = str(robj["model"])
                if isinstance(robj.get("usage"), dict):
                    usage = robj["usage"]
                break

    if incomplete_resp is not None:
        details = incomplete_resp.get("incomplete_details") or {}
        return {
            "status": "failed",
            "error": {"type": "response_incomplete", "reason": details.get("reason", "unknown")},
            "usage": usage,
        }

    if completed_resp is None:
        return {
            "status": "failed",
            "error": {"type": "stream_truncated", "message": "Responses SSE ended before response.completed."},
            "usage": usage,
        }

    out_obj = dict(completed_resp)
    if model_name and not out_obj.get("model"):
        out_obj["model"] = model_name
    if content_parts and not _extract_responses_text(out_obj):
        out_obj["output_text"] = "".join(content_parts)
    if not out_obj.get("output") and item_order:
        out_obj["output"] = [done_items[iid] for iid in item_order if iid in done_items]
    return out_obj


def _reconstruct_chat_sse(
    resp: http.client.HTTPResponse,
    fallback_model: str,
    *,
    watchdog: _AbortWatchdog | None = None,
) -> dict[str, Any]:
    content_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, Any]] = {}
    model_name = fallback_model
    usage: dict[str, Any] = {}
    finish_reason = None
    saw_done = False
    for sse_event, data_str in _iter_sse_events_checked(resp, watchdog=watchdog):
        if sse_event == "_abort":
            return {"_abort": data_str}
        if data_str.strip() == "[DONE]":
            saw_done = True
            break
        if sse_event in ("error", "response.failed"):
            try:
                err_parsed = json.loads(data_str)
            except ValueError:
                err_parsed = {"message": data_str[:500]}
            err_obj = (
                err_parsed.get("error")
                if isinstance(err_parsed, dict) and isinstance(err_parsed.get("error"), dict)
                else (err_parsed if isinstance(err_parsed, dict) else {"message": str(err_parsed)[:500]})
            )
            return {"status": "failed", "error": err_obj, "usage": usage}
        try:
            evt = json.loads(data_str)
        except ValueError:
            continue
        if not isinstance(evt, dict):
            continue
        if sse_event in ("error", "response.failed") or evt.get("type") in ("error", "response.failed") or isinstance(evt.get("error"), dict):
            err_obj = evt.get("error") if isinstance(evt.get("error"), dict) else {"message": str(evt)}
            return {"status": "failed", "error": err_obj, "usage": usage}
        if evt.get("model"):
            model_name = str(evt["model"])
        if isinstance(evt.get("usage"), dict):
            usage = evt["usage"]
        choices = evt.get("choices") or []
        if choices and isinstance(choices[0], dict):
            ch0 = choices[0]
            if ch0.get("finish_reason") is not None:
                finish_reason = ch0.get("finish_reason")
            delta = ch0.get("delta") or {}
            if delta.get("content"):
                content_parts.append(str(delta["content"]))
            for tcd in delta.get("tool_calls") or []:
                if not isinstance(tcd, dict):
                    continue
                idx = int(tcd.get("index", 0))
                entry = tool_calls_by_idx.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tcd.get("id"):
                    entry["id"] = str(tcd["id"])
                if tcd.get("type"):
                    entry["type"] = str(tcd["type"])
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    entry["function"]["arguments"] += str(fn["arguments"])
    if finish_reason is None and not saw_done:
        return {
            "status": "failed",
            "error": {"type": "stream_truncated", "message": "Chat SSE ended prematurely without finish_reason or [DONE]."},
            "usage": usage,
        }
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls_by_idx:
        msg["tool_calls"] = [tool_calls_by_idx[k] for k in sorted(tool_calls_by_idx)]
    return {
        "model": model_name,
        "choices": [{"message": msg, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _extract_responses_text(data: dict[str, Any]) -> str:
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"]
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text") and c.get("text"):
                    parts.append(str(c["text"]))
        elif item.get("type") == "output_text" and item.get("text"):
            parts.append(str(item["text"]))
    return "\n".join(parts).strip()


def _is_blocked_path(path: Path) -> bool:
    norm = str(path.resolve()).replace("\\", "/").lower()
    return any(marker in norm for marker in BLOCKED_TARGET_MARKERS)


def _is_blocked_command(command: str) -> bool:
    norm = command.replace("\\", "/").lower()
    return any(marker in norm for marker in BLOCKED_TARGET_MARKERS)


def _resolve_contained_path(rel: str, root: Path) -> Path | None:
    root_resolved = root.resolve()
    raw_path = Path(rel)
    target = (root_resolved / raw_path).resolve() if not raw_path.is_absolute() else raw_path.resolve()
    if target == root_resolved or is_strictly_inside(target, root_resolved):
        return target
    return None


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, int, int]:
    raw = text.encode("utf-8", errors="replace")
    total = len(raw)
    if total <= max_bytes:
        return text, total, total
    clipped = raw[:max(0, max_bytes)].decode("utf-8", errors="ignore")
    return clipped, len(clipped.encode("utf-8", errors="replace")), total


def _compact_tool_output(fname: str, raw_output: str, limit_bytes: int) -> str:
    """Bound tool outputs safely so cumulative stateless replay cannot explode input tokens."""
    eff_limit = max(256, int(limit_bytes))
    encoded_len = len(raw_output.encode("utf-8", errors="replace"))
    if encoded_len <= eff_limit:
        return raw_output
    if fname == "agora_read_board":
        try:
            obj = json.loads(raw_output)
        except (TypeError, ValueError):
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("posts"), list):
            posts = obj["posts"]
            compact_posts: list[dict[str, Any]] = []
            for p in posts:
                if not isinstance(p, dict):
                    continue
                item = {k: v for k, v in p.items() if k != "body"}
                body_str = str(p.get("body") or "")
                item["body"] = body_str
                compact_posts.append(item)
            out_obj = dict(obj)
            out_obj["posts"] = compact_posts
            # Progressively tighten post body budgets, keeping newest posts intact when needed.
            for per_body in (320, 180, 96, 40, 0):
                for idx, cp in enumerate(compact_posts):
                    orig = str(posts[idx].get("body") or "") if idx < len(posts) and isinstance(posts[idx], dict) else str(cp.get("body") or "")
                    if len(orig.encode("utf-8", errors="replace")) > per_body:
                        clip, _, _ = _truncate_utf8(orig, per_body)
                        cp["body"] = clip + ("..." if per_body > 0 else "")
                        cp["body_truncated"] = True
                    else:
                        cp["body"] = orig
                        cp.pop("body_truncated", None)
                ser = json.dumps(out_obj, ensure_ascii=False)
                if len(ser.encode("utf-8", errors="replace")) <= eff_limit:
                    return ser
            while len(compact_posts) > 1:
                compact_posts.pop(0)
                out_obj["posts_dropped"] = int(out_obj.get("posts_dropped") or 0) + 1
                ser = json.dumps(out_obj, ensure_ascii=False)
                if len(ser.encode("utf-8", errors="replace")) <= eff_limit:
                    return ser
            return json.dumps(
                {
                    "ok": bool(out_obj.get("ok", True)),
                    "returned_count": len(compact_posts),
                    "has_more": True,
                    "next_cursor": out_obj.get("next_cursor"),
                    "acked_mentions": out_obj.get("acked_mentions"),
                    "truncated": True,
                },
                ensure_ascii=False,
            )
    marker = f"\n...[truncated; {encoded_len} bytes total]..."
    head_budget = max(64, eff_limit - len(marker.encode("utf-8")))
    clip, _, _ = _truncate_utf8(raw_output, head_budget)
    return clip + marker


def _execute_local_tool(
    name: str,
    args: dict[str, Any],
    root: Path | None,
    permissions: dict[str, Any],
    *,
    max_output_bytes: int = MAX_TOOL_OUTPUT_BYTES,
) -> str:
    denied = "ERROR: workspace_root is not authorized (disabled or inside plugin/data directory)."
    safe_root = resolve_safe_workspace_root(str(root or ""))
    if not safe_root:
        return denied
    root_resolved = Path(safe_root)
    if name == "read_file":
        if not permissions.get("workspace_read", True):
            return "ERROR: workspace_read permission revoked."
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "ERROR: empty file path."
        target = _resolve_contained_path(rel, root_resolved)
        if target is None:
            return "ERROR: path escapes authorized workspace root."
        if _is_blocked_path(target):
            return "ERROR: blocked immutable Agora safety target."
        if not target.is_file():
            return f"ERROR: file not found: {rel}"
        eff_max = max(256, min(MAX_TOOL_OUTPUT_BYTES, int(max_output_bytes)))
        raw_offset = args.get("offset")
        raw_limit = args.get("limit")
        try:
            offset = max(0, int(raw_offset)) if raw_offset is not None and not isinstance(raw_offset, bool) else 0
        except (TypeError, ValueError):
            offset = 0
        try:
            req_limit = int(raw_limit) if raw_limit is not None and not isinstance(raw_limit, bool) else eff_max
        except (TypeError, ValueError):
            req_limit = eff_max
        total_size = target.stat().st_size
        if offset >= total_size:
            return f"[offset={offset} shown=0/{total_size} EOF]"
        header_reserve = len(
            f"[offset={total_size} shown={total_size}/{total_size} next={total_size}]\n".encode("utf-8")
        )
        rem_budget = eff_max - header_reserve
        if rem_budget < 8:
            return "ERROR: output budget too small for paginated read_file."
        body_budget = min(req_limit, rem_budget)
        if body_budget < 4:
            return "ERROR: invalid read_file limit (minimum 4 bytes for UTF-8)."
        with target.open("rb") as fh:
            fh.seek(offset)
            raw = fh.read(body_budget)
        # Keep multi-byte UTF-8 sequences (up to 4 bytes) intact across pagination boundaries.
        def _decode_bounded(buf: bytes, is_eof: bool) -> tuple[bytes, str]:
            if not is_eof and len(buf) > 0:
                for trim in range(min(4, len(buf))):
                    cand = buf if trim == 0 else buf[:-trim]
                    if not cand:
                        continue
                    try:
                        return cand, cand.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
            return buf, buf.decode("utf-8", errors="replace")

        raw, text = _decode_bounded(raw, offset + len(raw) >= total_size)
        while raw:
            next_off = offset + len(raw)
            if next_off < total_size:
                header = f"[offset={offset} shown={len(raw)}/{total_size} next={next_off}]\n"
                out = header + text
            else:
                out = text
            if len(out.encode("utf-8")) <= eff_max:
                return out
            # Guard against U+FFFD expansion on malformed input bytes.
            raw = raw[: max(1, len(raw) // 2)]
            raw, text = _decode_bounded(raw, offset + len(raw) >= total_size)
        return "ERROR: unable to fit read_file slice inside output budget."
    if name == "write_file":
        if not permissions.get("workspace_write", True):
            return "ERROR: workspace_write permission revoked."
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "ERROR: empty file path."
        target = _resolve_contained_path(rel, root_resolved)
        if target is None:
            return "ERROR: path escapes authorized workspace root."
        if _is_blocked_path(target):
            return "ERROR: blocked immutable Agora safety target."
        content = str(args.get("content") or "")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"OK: wrote {len(content)} chars to {target}"
    if name == "run_shell":
        # Security contract: shell_exec is an explicit opt-in host-command capability (default False).
        # It is NOT an OS filesystem sandbox, so it is blocked when workspace_isolated=True,
        # when workspace_write is revoked, or when workspace_root is missing/invalid.
        if not permissions.get("shell_exec", False):
            return "ERROR: shell_exec permission revoked."
        if permissions.get("workspace_isolated", False):
            return "ERROR: run_shell disabled in isolated workspace mode."
        if not permissions.get("workspace_write", True):
            return "ERROR: run_shell requires workspace_write permission."
        if not root_resolved.is_dir():
            return "ERROR: invalid or missing workspace root."
        command = str(args.get("command") or "").strip()
        if not command:
            return "ERROR: empty shell command."
        if _is_blocked_command(command):
            return "ERROR: blocked immutable Agora safety target."
        raw_timeout = args.get("timeout_sec")
        try:
            cmd_timeout = float(raw_timeout) if raw_timeout is not None else DEFAULT_SHELL_TIMEOUT_SEC
        except (TypeError, ValueError):
            cmd_timeout = DEFAULT_SHELL_TIMEOUT_SEC
        cmd_timeout = max(1.0, min(MAX_SHELL_TIMEOUT_SEC, cmd_timeout))
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(root_resolved),
                capture_output=True,
                timeout=cmd_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return f"ERROR: shell command timed out after {cmd_timeout}s."
        except OSError as exc:
            return f"ERROR: shell command failed: {type(exc).__name__}: {exc}"
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        if len(stdout) > MAX_SHELL_OUTPUT_CHARS:
            stdout = stdout[:MAX_SHELL_OUTPUT_CHARS] + "\n...[stdout truncated]..."
        if len(stderr) > MAX_SHELL_OUTPUT_CHARS:
            stderr = stderr[:MAX_SHELL_OUTPUT_CHARS] + "\n...[stderr truncated]..."
        parts = [f"exit_code={proc.returncode}"]
        if stdout:
            parts.append(f"stdout:\n{stdout}")
        if stderr:
            parts.append(f"stderr:\n{stderr}")
        return "\n".join(parts)
    return f"ERROR: unsupported tool {name}"


class OpenCodexAdapter(ProviderAdapter):
    provider_id = "opencodex"
    display_name = "OpenCodex"

    def probe(self, config: dict[str, Any], enabled: bool = True) -> ProviderStatus:
        caps = {
            "can_read_workspace": True,
            "can_edit_workspace": True,
            "can_run_shell": True,
            "supports_vision": True,
            "native_subagent": False,
        }
        try:
            base = _resolve_base_url(config)
        except ValueError as exc:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="unreachable",
                enabled=enabled,
                detail=str(exc),
                capabilities=caps,
            )

        if not enabled:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="disabled",
                enabled=False,
                detail="Disabled by user configuration.",
                endpoint=base,
                capabilities=caps,
            )

        parsed_base = urlsplit(base)
        host = parsed_base.hostname or ""
        try:
            is_loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
        default_ct = LOOPBACK_PROBE_CONNECT_TIMEOUT_SEC if is_loopback else REMOTE_PROBE_CONNECT_TIMEOUT_SEC
        try:
            connect_timeout = float(os.environ.get("AGORA_OPENCODEX_PROBE_CONNECT_TIMEOUT_SEC") or default_ct)
        except ValueError:
            connect_timeout = default_ct
        connect_timeout = max(0.1, min(2.5, connect_timeout))

        try:
            status_code, data = _http_json(
                "GET",
                f"{base}/v1/models",
                timeout=2.5,
                connect_timeout=connect_timeout,
            )
        except Exception as exc:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="unreachable",
                enabled=True,
                detail=f"OpenCodex endpoint unreachable ({type(exc).__name__}). Start proxy or check URL.",
                endpoint=base,
                capabilities=caps,
            )

        if status_code != 200:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="auth_expired" if status_code in (401, 403) else "unreachable",
                enabled=True,
                detail=f"GET /v1/models returned HTTP {status_code}.",
                endpoint=base,
                capabilities=caps,
            )

        raw_models = data.get("data") if isinstance(data.get("data"), list) else []
        models: list[ModelInfo] = []
        seen: set[str] = set()
        for entry in raw_models:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            efforts: list[str] = []
            if isinstance(entry.get("reasoning_efforts"), list):
                efforts = [
                    str(e.get("value"))
                    for e in entry["reasoning_efforts"]
                    if isinstance(e, dict) and e.get("value")
                ]
            elif entry.get("supports_reasoning_effort"):
                efforts = ["low", "medium", "high", "xhigh"]
            models.append(
                ModelInfo(
                    provider_id=self.provider_id,
                    model_id=mid,
                    display_name=str(entry.get("display_name") or mid),
                    efforts=efforts or ["medium"],
                    supports_vision=bool(entry.get("supports_vision", True)),
                    supports_tools=True,
                )
            )

        return ProviderStatus(
            provider_id=self.provider_id,
            display_name=self.display_name,
            status="connected" if models else "disconnected",
            enabled=True,
            detail=f"Connected to {base}; {len(models)} model(s) discovered from /v1/models.",
            endpoint=base,
            models=models,
            capabilities=caps,
        )

    def run_turn(
        self,
        *,
        model_id: str,
        system_prompt: str,
        user_prompt: str,
        effort: str,
        permissions: dict[str, Any],
        workspace_root: str,
        session_handle: str,
        config: dict[str, Any],
        receipts_dir: Path,
        extra_tools: list[dict[str, Any]] | None = None,
        extra_tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline_monotonic: float | None = None,
    ) -> ProviderTurnResult:
        t0 = time.monotonic()

        def _turn_result(**fields: Any) -> ProviderTurnResult:
            fields.setdefault("model_verified", False)
            result = ProviderTurnResult(**fields)
            if receipts_dir and not result.receipt_path:
                try:
                    result.receipt_sha256, result.receipt_path = write_receipt(
                        receipts_dir, self.provider_id, model_id, result.reported_model,
                        f"{system_prompt}\n\n{user_prompt}", result.error,
                        {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens},
                        model_verified=result.model_verified,
                    )
                except Exception:
                    pass  # Preserve the original turn failure if receipt storage fails.
            return result

        try:
            base = _resolve_base_url(config)
        except ValueError as exc:
            return _turn_result(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", error=redact_diagnostic_text(exc),
            )

        timeout = float(config.get("timeout_sec") or 180)
        max_tool_turns = _resolve_max_tool_turns(config)
        api_mode = str(config.get("api_mode") or "auto").lower()
        use_stream = bool(config.get("stream", True))
        root = None if not (workspace_root or "").strip() else Path(workspace_root).resolve() if workspace_root else Path.cwd()
        use_responses = api_mode in ("auto", "responses")
        cache_key = session_handle or f"agora-{model_id}"
        irreversible_tools = {"agora_dogfight_concede", "agora_dogfight_agree"}

        def _check_abort() -> str:
            if cancel_event is not None and cancel_event.is_set():
                return "CANCELLED: autonomous runner stopped."
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return "DEADLINE_EXCEEDED: max_runtime_sec reached."
            return ""

        def _http_checked(
            method: str,
            full_url: str,
            body: dict[str, Any] | None = None,
            api_kind: str = "responses",
        ) -> tuple[int, dict[str, Any]]:
            if cancel_event is not None and cancel_event.is_set():
                return 0, {"_abort": "CANCELLED: autonomous runner stopped."}
            eff_t = timeout
            if deadline_monotonic is not None:
                rem = deadline_monotonic - time.monotonic()
                if rem <= 0:
                    return 0, {"_abort": "DEADLINE_EXCEEDED: max_runtime_sec reached."}
                eff_t = min(timeout, rem)
            prev_ctx = (
                getattr(_STREAM_CTX, "api_kind", None),
                getattr(_STREAM_CTX, "fallback_model", None),
                getattr(_STREAM_CTX, "cancel_event", None),
                getattr(_STREAM_CTX, "deadline_monotonic", None),
            )
            _STREAM_CTX.api_kind = api_kind
            _STREAM_CTX.fallback_model = model_id
            _STREAM_CTX.cancel_event = cancel_event
            _STREAM_CTX.deadline_monotonic = deadline_monotonic
            try:
                return _http_json(method, full_url, body=body, timeout=eff_t)
            finally:
                _STREAM_CTX.api_kind, _STREAM_CTX.fallback_model, _STREAM_CTX.cancel_event, _STREAM_CTX.deadline_monotonic = prev_ctx

        tools_spec: list[dict[str, Any]] = []
        if permissions.get("workspace_read", True):
            tools_spec.append(
                {
                    "type": "function",
                    "name": "read_file",
                    "description": f"Read a bounded UTF-8 excerpt (up to {MAX_TOOL_OUTPUT_BYTES} bytes) from a workspace text file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "offset": {"type": "integer", "description": "Byte offset to start reading from (default 0)."},
                            "limit": {"type": "integer", "description": f"Max bytes to read (256..{MAX_TOOL_OUTPUT_BYTES})."},
                        },
                        "required": ["path"],
                    },
                }
            )
        if permissions.get("workspace_write", True):
            tools_spec.append(
                {
                    "type": "function",
                    "name": "write_file",
                    "description": "Write content to a workspace file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                        "required": ["path", "content"],
                    },
                }
            )
        if permissions.get("shell_exec", False):
            tools_spec.append(
                {
                    "type": "function",
                    "name": "run_shell",
                    "description": "Execute a guarded shell command in the workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "timeout_sec": {"type": "number"},
                        },
                        "required": ["command"],
                    },
                }
            )

        extra_tool_names: set[str] = set()
        if extra_tools:
            for t in extra_tools:
                if isinstance(t, dict) and t.get("name"):
                    tools_spec.append(t)
                    extra_tool_names.add(str(t["name"]))

        chat_tools_spec: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                },
            }
            for t in tools_spec
            if t.get("name")
        ]

        def _dispatch_tool_call(fname: str, fargs: dict[str, Any], *, max_output_bytes: int = MAX_TOOL_OUTPUT_BYTES) -> str:
            if fname in extra_tool_names and extra_tool_executor is not None:
                return extra_tool_executor(fname, fargs)
            return _execute_local_tool(fname, fargs, root, permissions, max_output_bytes=max_output_bytes)

        def _call_responses() -> tuple[int, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": model_id,
                "instructions": system_prompt,
                "input": [{"role": "user", "content": user_prompt}],
                "prompt_cache_key": cache_key,
                "stream": use_stream,
            }
            if effort:
                payload["reasoning"] = {"effort": effort}
            if tools_spec:
                payload["tools"] = tools_spec
            return _http_checked("POST", f"{base}/v1/responses", body=payload, api_kind="responses")

        def _call_chat(messages: list[dict[str, Any]], *, allow_tools: bool = True) -> tuple[int, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": model_id,
                "stream": use_stream,
                "messages": messages,
            }
            if use_stream:
                payload["stream_options"] = {"include_usage": True}
            if effort:
                payload["reasoning_effort"] = effort
            if allow_tools and chat_tools_spec:
                payload["tools"] = chat_tools_spec
            return _http_checked("POST", f"{base}/v1/chat/completions", body=payload, api_kind="chat")

        try:
            text = ""
            reported = ""
            reported_raw = ""
            model_verified = False
            in_tok = 0
            out_tok = 0
            tool_calls_executed = 0
            new_handle = cache_key
            loop_err = ""

            def _accumulate_usage(payload_obj: dict[str, Any]) -> None:
                nonlocal in_tok, out_tok
                u = payload_obj.get("usage") if isinstance(payload_obj.get("usage"), dict) else {}
                in_tok += int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
                out_tok += int(u.get("output_tokens") or u.get("completion_tokens") or 0)

            def _verify_response_model(payload_obj: dict[str, Any]) -> str:
                """Verify reported model on every response before executing any tool call."""
                nonlocal reported_raw, model_verified
                rep = str(payload_obj.get("model") or "").strip()
                if rep:
                    if not _opencodex_models_match(model_id, rep, None):
                        reported_raw = rep
                        model_verified = False
                        return f"MODEL_MISMATCH: requested '{model_id}' but OpenCodex reported '{rep}'."
                    reported_raw = rep
                    model_verified = True
                    return ""
                # Missing model identity on a response: keep unverified (do not mask prior mismatch).
                model_verified = False
                return ""

            def _parse_tool_args(raw_args: Any) -> tuple[dict[str, Any] | None, str]:
                if isinstance(raw_args, dict):
                    return raw_args, ""
                if isinstance(raw_args, str):
                    s = raw_args.strip()
                    if not s:
                        return None, "ERROR: INVALID_TOOL_ARGUMENTS: empty argument string."
                    try:
                        parsed = json.loads(s)
                    except ValueError as exc:
                        return None, f"ERROR: INVALID_TOOL_ARGUMENTS: invalid JSON ({exc})."
                    if not isinstance(parsed, dict):
                        return None, "ERROR: INVALID_TOOL_ARGUMENTS: expected JSON object."
                    return parsed, ""
                return None, "ERROR: INVALID_TOOL_ARGUMENTS: expected JSON object."

            def _strip_tool_artifacts(raw_text: str) -> str:
                if not raw_text:
                    return ""
                out = raw_text
                # Iteratively remove balanced <tool_call>...</tool_call> blocks cleanly.
                prev = None
                while prev != out:
                    prev = out
                    out = re.sub(r"<tool_call[^>]*>(?:(?!<tool_call).)*?</tool_call>", "", out, flags=re.IGNORECASE | re.DOTALL)
                out = re.sub(r"<\|tool_call\|>.*?<\|/tool_call\|>", "", out, flags=re.IGNORECASE | re.DOTALL)
                return out.strip()

            def _payload_size_bytes(items: list[dict[str, Any]]) -> int:
                return len(json.dumps(items, ensure_ascii=False).encode("utf-8", errors="replace"))

            def _run_chat_tool_loop(
                messages: list[dict[str, Any]],
                cur_fb: dict[str, Any],
                start_turns: int,
                *,
                synthesis_mode: bool = False,
                prior_rounds: deque[list[dict[str, Any]]] | None = None,
                base_msgs: list[dict[str, Any]] | None = None,
            ) -> tuple[str, int, str]:
                nonlocal tool_calls_executed
                turns = start_turns
                base_messages = list(base_msgs if base_msgs is not None else messages)
                chat_rounds: deque[list[dict[str, Any]]] = (
                    deque(prior_rounds, maxlen=MAX_HISTORY_ROUNDS)
                    if prior_rounds is not None
                    else deque(maxlen=MAX_HISTORY_ROUNDS)
                )
                in_synthesis = synthesis_mode
                out_text = ""
                while True:
                    abort_err = _check_abort()
                    if abort_err:
                        return "", turns, abort_err
                    mv_err = _verify_response_model(cur_fb)
                    if mv_err:
                        return "", turns, mv_err
                    choices = cur_fb.get("choices") or []
                    msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
                    tcalls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else []
                    if in_synthesis:
                        if tcalls:
                            return "", turns, f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={max_tool_turns} (synthesis still requested tools)."
                        out_text = str(msg.get("content") or "").strip()
                        if not out_text:
                            return "", turns, f"TOOL_DEPTH_EXHAUSTED: synthesis returned empty response after MAX_TOOL_TURNS={max_tool_turns}."
                        return out_text, turns, ""
                    if not tcalls:
                        out_text = str(msg.get("content") or "").strip()
                        return out_text, turns, ""
                    if turns >= max_tool_turns:
                        return "", turns, f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={max_tool_turns}."
                    turns += 1
                    round_msgs: list[dict[str, Any]] = [msg]
                    per_call_cap = max(512, MAX_HISTORY_BYTES // max(1, len(tcalls)))
                    for tc in tcalls:
                        abort_err = _check_abort()
                        if abort_err:
                            return "", turns, abort_err
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fname = str(fn.get("name") or "")
                        fargs, arg_err = _parse_tool_args(fn.get("arguments"))
                        base_lim = MAX_BOARD_OUTPUT_BYTES if fname == "agora_read_board" else MAX_TOOL_OUTPUT_BYTES
                        call_cap = min(base_lim, per_call_cap)
                        if arg_err or fargs is None:
                            res_text = arg_err or "ERROR: INVALID_TOOL_ARGUMENTS"
                        elif fname in irreversible_tools and not model_verified:
                            res_text = "ERROR: MODEL_UNVERIFIED: refusing irreversible action without verified reported model."
                        else:
                            res_text = _dispatch_tool_call(fname, fargs, max_output_bytes=call_cap)
                            tool_calls_executed += 1
                        res_text = _compact_tool_output(fname, res_text, call_cap)
                        round_msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or ""),
                                "content": res_text,
                            }
                        )
                    chat_rounds.append(round_msgs)
                    next_is_synthesis = turns >= max_tool_turns
                    synth_tail: list[dict[str, Any]] = (
                        [{"role": "user", "content": _TOOL_SYNTHESIS_PROMPT}] if next_is_synthesis else []
                    )
                    while len(chat_rounds) > 1 and sum(_payload_size_bytes(r) for r in chat_rounds) > MAX_HISTORY_BYTES:
                        chat_rounds.popleft()
                    req_messages = base_messages + [m for r in chat_rounds for m in r] + synth_tail
                    while len(chat_rounds) > 1 and len(json.dumps(req_messages, ensure_ascii=False)) > MAX_REQUEST_INPUT_CHARS:
                        chat_rounds.popleft()
                        req_messages = base_messages + [m for r in chat_rounds for m in r] + synth_tail
                    if len(json.dumps(req_messages, ensure_ascii=False)) > MAX_REQUEST_INPUT_CHARS:
                        return "", turns, "CONTEXT_BUDGET_EXCEEDED: tool request exceeded MAX_REQUEST_INPUT_CHARS."
                    messages.clear()
                    messages.extend(req_messages)
                    abort_err = _check_abort()
                    if abort_err:
                        return "", turns, abort_err
                    in_synthesis = next_is_synthesis
                    sc_next, cur_fb = _call_chat(messages, allow_tools=not in_synthesis)
                    if sc_next == 0 and isinstance(cur_fb.get("_abort"), str):
                        return "", turns, str(cur_fb["_abort"])
                    if sc_next != 200:
                        return "", turns, f"OpenCodex /v1/chat/completions follow-up HTTP {sc_next}: {redact_diagnostic_text(cur_fb, 300)}"
                    _accumulate_usage(cur_fb)

            abort_err = _check_abort()
            if abort_err:
                return _turn_result(
                    ok=False, provider_id=self.provider_id, requested_model=model_id,
                    reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=abort_err,
                )

            if use_responses:
                status_code, data = _call_responses()
                if status_code == 0 and isinstance(data.get("_abort"), str):
                    return _turn_result(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=str(data["_abort"]),
                    )
                if status_code in (404, 405, 501) and api_mode == "auto":
                    use_responses = False
                elif status_code != 200:
                    return _turn_result(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/responses HTTP {status_code}: {redact_diagnostic_text(data, 300)}",
                    )
                else:
                    # Bounded sliding-window tool-history loop (prevents quadratic input-token replay).
                    base_input: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
                    resp_rounds: deque[list[dict[str, Any]]] = deque(maxlen=MAX_HISTORY_ROUNDS)
                    resp_input: list[dict[str, Any]] = list(base_input)
                    chat_base_msgs: list[dict[str, Any]] = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ]
                    chat_rounds_fb: deque[list[dict[str, Any]]] = deque(maxlen=MAX_HISTORY_ROUNDS)
                    cur_data = data
                    _accumulate_usage(cur_data)
                    new_handle = str(data.get("id") or cache_key)
                    turns = 0
                    resp_synthesis = False
                    while True:
                        abort_err = _check_abort()
                        if abort_err:
                            loop_err = abort_err
                            cur_data = {}
                            break
                        mv_err = _verify_response_model(cur_data)
                        if mv_err:
                            loop_err = mv_err
                            cur_data = {}
                            break
                        out_items = [it for it in (cur_data.get("output") or []) if isinstance(it, dict)]
                        calls = [it for it in out_items if it.get("type") == "function_call"]
                        if resp_synthesis:
                            if calls:
                                loop_err = f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={max_tool_turns} (synthesis still requested tools)."
                                cur_data = {}
                                break
                            synth_txt = _extract_responses_text(cur_data).strip()
                            if not synth_txt:
                                loop_err = f"TOOL_DEPTH_EXHAUSTED: synthesis returned empty response after MAX_TOOL_TURNS={max_tool_turns}."
                                cur_data = {}
                                break
                            break
                        if not calls:
                            break
                        if turns >= max_tool_turns:
                            loop_err = f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={max_tool_turns}."
                            cur_data = {}
                            break
                        turns += 1
                        round_items: list[dict[str, Any]] = []
                        # Keep complete model turn items paired with their outputs so no call_id is orphaned.
                        for it in out_items:
                            if it.get("type") in ("reasoning", "message", "function_call"):
                                round_items.append(it)
                        prior_asst_text = _extract_responses_text(cur_data).strip()
                        chat_tcalls: list[dict[str, Any]] = []
                        chat_tool_results: list[dict[str, Any]] = []
                        per_call_cap = max(512, MAX_HISTORY_BYTES // max(1, len(calls)))
                        for idx, fc in enumerate(calls):
                            abort_err = _check_abort()
                            if abort_err:
                                loop_err = abort_err
                                break
                            cid = str(fc.get("call_id") or f"call_{turns}_{idx}")
                            fname = str(fc.get("name") or "")
                            farg_str = fc.get("arguments") if isinstance(fc.get("arguments"), str) else json.dumps(fc.get("arguments") if fc.get("arguments") is not None else {})
                            fargs, arg_err = _parse_tool_args(fc.get("arguments"))
                            base_lim = MAX_BOARD_OUTPUT_BYTES if fname == "agora_read_board" else MAX_TOOL_OUTPUT_BYTES
                            call_cap = min(base_lim, per_call_cap)
                            if arg_err or fargs is None:
                                res_text = arg_err or "ERROR: INVALID_TOOL_ARGUMENTS"
                            elif fname in irreversible_tools and not model_verified:
                                res_text = "ERROR: MODEL_UNVERIFIED: refusing irreversible action without verified reported model."
                            else:
                                res_text = _dispatch_tool_call(fname, fargs, max_output_bytes=call_cap)
                                tool_calls_executed += 1
                            res_text = _compact_tool_output(fname, res_text, call_cap)
                            round_items.append({"type": "function_call_output", "call_id": cid, "output": res_text})
                            chat_tcalls.append({"id": cid, "type": "function", "function": {"name": fname, "arguments": farg_str}})
                            chat_tool_results.append({"role": "tool", "tool_call_id": cid, "content": res_text})
                        if loop_err:
                            cur_data = {}
                            break
                        next_is_synthesis = turns >= max_tool_turns
                        synth_tail_resp: list[dict[str, Any]] = (
                            [{"role": "user", "content": _TOOL_SYNTHESIS_PROMPT}] if next_is_synthesis else []
                        )
                        resp_rounds.append(round_items)
                        while len(resp_rounds) > 1 and sum(_payload_size_bytes(r) for r in resp_rounds) > MAX_HISTORY_BYTES:
                            resp_rounds.popleft()
                        resp_input = base_input + [item for r in resp_rounds for item in r] + synth_tail_resp
                        while len(resp_rounds) > 1 and (len(system_prompt) + len(json.dumps(resp_input, ensure_ascii=False))) > MAX_REQUEST_INPUT_CHARS:
                            resp_rounds.popleft()
                            resp_input = base_input + [item for r in resp_rounds for item in r] + synth_tail_resp
                        if (len(system_prompt) + len(json.dumps(resp_input, ensure_ascii=False))) > MAX_REQUEST_INPUT_CHARS:
                            loop_err = "CONTEXT_BUDGET_EXCEEDED: tool request exceeded MAX_REQUEST_INPUT_CHARS."
                            cur_data = {}
                            break
                        chat_rounds_fb.append(
                            [
                                {
                                    "role": "assistant",
                                    "content": prior_asst_text if prior_asst_text else None,
                                    "tool_calls": chat_tcalls,
                                },
                                *chat_tool_results,
                            ]
                        )
                        while len(chat_rounds_fb) > 1 and sum(_payload_size_bytes(r) for r in chat_rounds_fb) > MAX_HISTORY_BYTES:
                            chat_rounds_fb.popleft()
                        chat_fallback_msgs = chat_base_msgs + [m for r in chat_rounds_fb for m in r] + synth_tail_resp
                        while len(chat_rounds_fb) > 1 and len(json.dumps(chat_fallback_msgs, ensure_ascii=False)) > MAX_REQUEST_INPUT_CHARS:
                            chat_rounds_fb.popleft()
                            chat_fallback_msgs = chat_base_msgs + [m for r in chat_rounds_fb for m in r] + synth_tail_resp
                        resp_synthesis = next_is_synthesis
                        follow_payload: dict[str, Any] = {
                            "model": model_id,
                            "instructions": system_prompt,
                            "input": resp_input,
                            "prompt_cache_key": cache_key,
                            "stream": use_stream,
                        }
                        if effort:
                            follow_payload["reasoning"] = {"effort": effort}
                        if not resp_synthesis and tools_spec:
                            follow_payload["tools"] = tools_spec
                        abort_err = _check_abort()
                        if abort_err:
                            loop_err = abort_err
                            cur_data = {}
                            break
                        sc2, cur_data = _http_checked("POST", f"{base}/v1/responses", body=follow_payload, api_kind="responses")
                        if sc2 == 0 and isinstance(cur_data.get("_abort"), str):
                            loop_err = str(cur_data["_abort"])
                            cur_data = {}
                            break
                        if sc2 != 200:
                            loop_err = f"OpenCodex /v1/responses follow-up HTTP {sc2}: {redact_diagnostic_text(cur_data, 300)}"
                            if api_mode == "auto":
                                if len(json.dumps(chat_fallback_msgs, ensure_ascii=False)) > MAX_REQUEST_INPUT_CHARS:
                                    loop_err = f"{loop_err}; fallback CONTEXT_BUDGET_EXCEEDED"
                                    cur_data = {}
                                    break
                                sc_fb, fb_data = _call_chat(chat_fallback_msgs, allow_tools=not resp_synthesis)
                                if sc_fb == 0 and isinstance(fb_data.get("_abort"), str):
                                    loop_err = str(fb_data["_abort"])
                                    cur_data = {}
                                    break
                                if sc_fb == 200:
                                    _accumulate_usage(fb_data)
                                    text, turns, loop_err = _run_chat_tool_loop(
                                        chat_fallback_msgs,
                                        fb_data,
                                        turns,
                                        synthesis_mode=resp_synthesis,
                                        prior_rounds=chat_rounds_fb,
                                        base_msgs=chat_base_msgs,
                                    )
                                    cur_data = {}
                                else:
                                    loop_err = (
                                        f"{loop_err}; fallback /v1/chat/completions HTTP {sc_fb}: "
                                        f"{redact_diagnostic_text(fb_data, 300)}"
                                    )
                                    cur_data = {}
                            else:
                                cur_data = {}
                            break
                        _accumulate_usage(cur_data)
                        new_handle = str(cur_data.get("id") or new_handle)
                    if cur_data and not loop_err:
                        text = _extract_responses_text(cur_data)
                        new_handle = str(cur_data.get("id") or new_handle)

            if not use_responses:
                abort_err = _check_abort()
                if abort_err:
                    return _turn_result(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=abort_err,
                    )
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]
                status_code, data = _call_chat(messages)
                if status_code == 0 and isinstance(data.get("_abort"), str):
                    return _turn_result(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=str(data["_abort"]),
                    )
                if status_code != 200:
                    return _turn_result(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/chat/completions HTTP {status_code}: {redact_diagnostic_text(data, 300)}",
                    )
                _accumulate_usage(data)
                text, _, loop_err = _run_chat_tool_loop(messages, data, 0)

            if loop_err:
                return _turn_result(
                    ok=False,
                    provider_id=self.provider_id,
                    requested_model=model_id,
                    reported_model=reported_raw or "unverified",
                    text="",
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=loop_err,
                    model_verified=model_verified,
                )

            if reported_raw:
                if not _opencodex_models_match(model_id, reported_raw, None):
                    return _turn_result(
                        ok=False,
                        provider_id=self.provider_id,
                        requested_model=model_id,
                        reported_model=reported_raw,
                        text="",
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"MODEL_MISMATCH: requested '{model_id}' but OpenCodex reported '{reported_raw}'.",
                        model_verified=False,
                    )
                reported = reported_raw
                model_verified = True
            else:
                reported = "unverified"
                model_verified = False

            text = _strip_tool_artifacts(text)

            if not text and tool_calls_executed == 0:
                return _turn_result(
                    ok=False, provider_id=self.provider_id, requested_model=model_id,
                    reported_model=reported, text="",
                    input_tokens=in_tok, output_tokens=out_tok,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error="OpenCodex returned an empty response.",
                    model_verified=model_verified,
                )

            r_sha, r_path = write_receipt(
                receipts_dir, self.provider_id, model_id, reported,
                f"{system_prompt}\n\n{user_prompt}", text,
                {"input_tokens": in_tok, "output_tokens": out_tok},
                model_verified=model_verified,
            )
            return ProviderTurnResult(
                ok=True,
                provider_id=self.provider_id,
                requested_model=model_id,
                reported_model=reported,
                text=text,
                session_handle=new_handle,
                input_tokens=in_tok,
                output_tokens=out_tok,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                receipt_sha256=r_sha,
                receipt_path=r_path,
                model_verified=model_verified,
            )
        except Exception as exc:
            return _turn_result(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"OpenCodex call failed: {type(exc).__name__}: {redact_diagnostic_text(exc)}",
            )

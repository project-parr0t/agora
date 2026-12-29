"""OpenCodex HTTP proxy adapter with dynamic /v1/models discovery and /v1/responses execution."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from ..worktree import is_strictly_inside
from .base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult, models_match, write_receipt

sys.dont_write_bytecode = True

DEFAULT_OPENCODEX_BASE = "http://127.0.0.1:10100"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TOOL_TURNS = 8
MAX_FILE_BYTES = 32_000
MAX_SHELL_OUTPUT_CHARS = 16_000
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
        or os.environ.get("OPENCODEX_ASTRA_URL", "").strip()
        or os.environ.get("TWA_OPENCODEX_URL", "").strip()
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
        or os.environ.get("OPENCODEX_ASTRA_API_KEY", "").strip()
        or os.environ.get("TWA_OPENCODEX_API_KEY", "").strip()
    )


def _http_json(
    method: str,
    full_url: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    parsed = urlsplit(full_url)
    client_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    headers = {"Accept": "application/json"}
    encoded: bytes | None = None
    if body is not None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    key = _api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    conn = client_cls(parsed.hostname, parsed.port, timeout=timeout)
    try:
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        conn.request(method, target, body=encoded, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("OpenCodex response exceeded size cap.")
        text = raw.decode("utf-8", errors="replace")
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError:
            data = {"raw_text": text[:500]}
        return resp.status, data if isinstance(data, dict) else {"data": data}
    finally:
        conn.close()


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


def _execute_local_tool(name: str, args: dict[str, Any], root: Path, permissions: dict[str, Any]) -> str:
    root_resolved = root.resolve()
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
        with target.open("rb") as fh:
            raw = fh.read(MAX_FILE_BYTES)
        return raw.decode("utf-8", errors="replace")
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

        try:
            status_code, data = _http_json("GET", f"{base}/v1/models", timeout=2.5)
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
    ) -> ProviderTurnResult:
        t0 = time.monotonic()
        try:
            base = _resolve_base_url(config)
        except ValueError as exc:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", error=str(exc),
            )

        timeout = float(config.get("timeout_sec") or 180)
        api_mode = str(config.get("api_mode") or "auto").lower()
        root = Path(workspace_root).resolve() if workspace_root else Path.cwd()
        use_responses = api_mode in ("auto", "responses")
        cache_key = session_handle or f"agora-{model_id}"

        tools_spec: list[dict[str, Any]] = []
        if permissions.get("workspace_read", True):
            tools_spec.append(
                {
                    "type": "function",
                    "name": "read_file",
                    "description": "Read a workspace text file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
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

        def _call_responses() -> tuple[int, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": model_id,
                "instructions": system_prompt,
                "input": [{"role": "user", "content": user_prompt}],
                "prompt_cache_key": cache_key,
                "stream": False,
            }
            if effort:
                payload["reasoning"] = {"effort": effort}
            if tools_spec:
                payload["tools"] = tools_spec
            return _http_json("POST", f"{base}/v1/responses", body=payload, timeout=timeout)

        def _call_chat() -> tuple[int, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": model_id,
                "stream": False,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if effort:
                payload["reasoning_effort"] = effort
            return _http_json("POST", f"{base}/v1/chat/completions", body=payload, timeout=timeout)

        try:
            text = ""
            reported = ""
            reported_raw = ""
            model_verified = False
            in_tok = 0
            out_tok = 0
            new_handle = cache_key

            def _accumulate_usage(payload_obj: dict[str, Any]) -> None:
                nonlocal in_tok, out_tok
                u = payload_obj.get("usage") if isinstance(payload_obj.get("usage"), dict) else {}
                in_tok += int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
                out_tok += int(u.get("output_tokens") or u.get("completion_tokens") or 0)

            if use_responses:
                status_code, data = _call_responses()
                if status_code in (404, 405, 501) and api_mode == "auto":
                    use_responses = False
                elif status_code != 200:
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/responses HTTP {status_code}",
                    )
                else:
                    # Handle optional function_call tool loop for authorized workspace access.
                    cur_data = data
                    _accumulate_usage(cur_data)
                    turns = 0
                    while turns < MAX_TOOL_TURNS:
                        calls = [
                            it for it in (cur_data.get("output") or [])
                            if isinstance(it, dict) and it.get("type") == "function_call"
                        ]
                        if not calls:
                            break
                        turns += 1
                        outputs: list[dict[str, Any]] = []
                        for fc in calls:
                            try:
                                fargs = json.loads(fc.get("arguments") or "{}")
                            except ValueError:
                                fargs = {}
                            res_text = _execute_local_tool(str(fc.get("name") or ""), fargs, root, permissions)
                            outputs.append(
                                {
                                    "type": "function_call_output",
                                    "call_id": fc.get("call_id") or "",
                                    "output": res_text,
                                }
                            )
                        follow_payload: dict[str, Any] = {
                            "model": model_id,
                            "previous_response_id": cur_data.get("id"),
                            "input": outputs,
                            "prompt_cache_key": cache_key,
                            "stream": False,
                        }
                        if tools_spec:
                            follow_payload["tools"] = tools_spec
                        sc2, cur_data = _http_json("POST", f"{base}/v1/responses", body=follow_payload, timeout=timeout)
                        if sc2 != 200:
                            break
                        _accumulate_usage(cur_data)
                    text = _extract_responses_text(cur_data)
                    reported_raw = str(cur_data.get("model") or data.get("model") or "").strip()
                    new_handle = str(cur_data.get("id") or cache_key)

            if not use_responses:
                status_code, data = _call_chat()
                if status_code != 200:
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/chat/completions HTTP {status_code}",
                    )
                choices = data.get("choices") or []
                msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
                text = str(msg.get("content") or "").strip()
                reported_raw = str(data.get("model") or "").strip()
                _accumulate_usage(data)

            if reported_raw:
                if not models_match(model_id, reported_raw):
                    return ProviderTurnResult(
                        ok=False,
                        provider_id=self.provider_id,
                        requested_model=model_id,
                        reported_model=reported_raw,
                        text="",
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"MODEL_MISMATCH: requested '{model_id}' but OpenCodex reported '{reported_raw}'.",
                        model_verified=False,
                    )
                reported = reported_raw
                model_verified = True
            else:
                reported = "unverified"
                model_verified = False

            if not text:
                return ProviderTurnResult(
                    ok=False, provider_id=self.provider_id, requested_model=model_id,
                    reported_model=reported, text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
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
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"OpenCodex call failed: {type(exc).__name__}: {exc}",
            )

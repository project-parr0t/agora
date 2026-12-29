"""OpenCodex HTTP proxy adapter with dynamic /v1/models discovery and /v1/responses execution."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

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

DEFAULT_OPENCODEX_BASE = "http://127.0.0.1:10100"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TOOL_TURNS = 10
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
        extra_tools: list[dict[str, Any]] | None = None,
        extra_tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline_monotonic: float | None = None,
    ) -> ProviderTurnResult:
        t0 = time.monotonic()
        try:
            base = _resolve_base_url(config)
        except ValueError as exc:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", error=redact_diagnostic_text(exc),
            )

        timeout = float(config.get("timeout_sec") or 180)
        api_mode = str(config.get("api_mode") or "auto").lower()
        root = Path(workspace_root).resolve() if workspace_root else Path.cwd()
        use_responses = api_mode in ("auto", "responses")
        cache_key = session_handle or f"agora-{model_id}"
        irreversible_tools = {"agora_dogfight_concede", "agora_dogfight_agree"}

        def _check_abort() -> str:
            if cancel_event is not None and cancel_event.is_set():
                return "CANCELLED: autonomous runner stopped."
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return "DEADLINE_EXCEEDED: max_runtime_sec reached."
            return ""

        def _http_checked(method: str, full_url: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
            if cancel_event is not None and cancel_event.is_set():
                return 0, {"_abort": "CANCELLED: autonomous runner stopped."}
            eff_t = timeout
            if deadline_monotonic is not None:
                rem = deadline_monotonic - time.monotonic()
                if rem <= 0:
                    return 0, {"_abort": "DEADLINE_EXCEEDED: max_runtime_sec reached."}
                eff_t = min(timeout, rem)
            return _http_json(method, full_url, body=body, timeout=eff_t)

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

        def _dispatch_tool_call(fname: str, fargs: dict[str, Any]) -> str:
            if fname in extra_tool_names and extra_tool_executor is not None:
                return extra_tool_executor(fname, fargs)
            return _execute_local_tool(fname, fargs, root, permissions)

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
            return _http_checked("POST", f"{base}/v1/responses", body=payload)

        def _call_chat(messages: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
            payload: dict[str, Any] = {
                "model": model_id,
                "stream": False,
                "messages": messages,
            }
            if effort:
                payload["reasoning_effort"] = effort
            if chat_tools_spec:
                payload["tools"] = chat_tools_spec
            return _http_checked("POST", f"{base}/v1/chat/completions", body=payload)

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
                    if not models_match(model_id, rep):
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

            def _run_chat_tool_loop(messages: list[dict[str, Any]], cur_fb: dict[str, Any], start_turns: int) -> tuple[str, int, str]:
                nonlocal tool_calls_executed
                turns = start_turns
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
                    if not tcalls:
                        out_text = str(msg.get("content") or "").strip()
                        return out_text, turns, ""
                    if turns >= MAX_TOOL_TURNS:
                        return "", turns, f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={MAX_TOOL_TURNS}."
                    turns += 1
                    messages.append(msg)
                    for tc in tcalls:
                        abort_err = _check_abort()
                        if abort_err:
                            return "", turns, abort_err
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fname = str(fn.get("name") or "")
                        fargs, arg_err = _parse_tool_args(fn.get("arguments"))
                        if arg_err or fargs is None:
                            res_text = arg_err or "ERROR: INVALID_TOOL_ARGUMENTS"
                        elif fname in irreversible_tools and not model_verified:
                            res_text = "ERROR: MODEL_UNVERIFIED: refusing irreversible action without verified reported model."
                        else:
                            res_text = _dispatch_tool_call(fname, fargs)
                            tool_calls_executed += 1
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or ""),
                                "content": res_text,
                            }
                        )
                    abort_err = _check_abort()
                    if abort_err:
                        return "", turns, abort_err
                    sc_next, cur_fb = _call_chat(messages)
                    if sc_next == 0 and isinstance(cur_fb.get("_abort"), str):
                        return "", turns, str(cur_fb["_abort"])
                    if sc_next != 200:
                        return "", turns, f"OpenCodex /v1/chat/completions follow-up HTTP {sc_next}: {redact_diagnostic_text(cur_fb, 300)}"
                    _accumulate_usage(cur_fb)

            abort_err = _check_abort()
            if abort_err:
                return ProviderTurnResult(
                    ok=False, provider_id=self.provider_id, requested_model=model_id,
                    reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=abort_err,
                )

            if use_responses:
                status_code, data = _call_responses()
                if status_code == 0 and isinstance(data.get("_abort"), str):
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=str(data["_abort"]),
                    )
                if status_code in (404, 405, 501) and api_mode == "auto":
                    use_responses = False
                elif status_code != 200:
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/responses HTTP {status_code}: {redact_diagnostic_text(data, 300)}",
                    )
                else:
                    # Stateless full-history function_call loop (no previous_response_id dependency).
                    resp_input: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
                    chat_fallback_msgs: list[dict[str, Any]] = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ]
                    cur_data = data
                    _accumulate_usage(cur_data)
                    new_handle = str(data.get("id") or cache_key)
                    turns = 0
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
                        if not calls:
                            break
                        if turns >= MAX_TOOL_TURNS:
                            loop_err = f"TOOL_DEPTH_EXHAUSTED: exceeded MAX_TOOL_TURNS={MAX_TOOL_TURNS}."
                            cur_data = {}
                            break
                        turns += 1
                        # Preserve all continuation-relevant output items in exact protocol order.
                        for it in out_items:
                            if it.get("type") in ("reasoning", "message", "function_call"):
                                resp_input.append(it)
                        prior_asst_text = _extract_responses_text(cur_data).strip()
                        chat_tcalls: list[dict[str, Any]] = []
                        chat_tool_results: list[dict[str, Any]] = []
                        for idx, fc in enumerate(calls):
                            abort_err = _check_abort()
                            if abort_err:
                                loop_err = abort_err
                                break
                            cid = str(fc.get("call_id") or f"call_{turns}_{idx}")
                            fname = str(fc.get("name") or "")
                            farg_str = fc.get("arguments") if isinstance(fc.get("arguments"), str) else json.dumps(fc.get("arguments") if fc.get("arguments") is not None else {})
                            fargs, arg_err = _parse_tool_args(fc.get("arguments"))
                            if arg_err or fargs is None:
                                res_text = arg_err or "ERROR: INVALID_TOOL_ARGUMENTS"
                            elif fname in irreversible_tools and not model_verified:
                                res_text = "ERROR: MODEL_UNVERIFIED: refusing irreversible action without verified reported model."
                            else:
                                res_text = _dispatch_tool_call(fname, fargs)
                                tool_calls_executed += 1
                            resp_input.append({"type": "function_call_output", "call_id": cid, "output": res_text})
                            chat_tcalls.append({"id": cid, "type": "function", "function": {"name": fname, "arguments": farg_str}})
                            chat_tool_results.append({"role": "tool", "tool_call_id": cid, "content": res_text})
                        if loop_err:
                            cur_data = {}
                            break
                        chat_fallback_msgs.append(
                            {
                                "role": "assistant",
                                "content": prior_asst_text if prior_asst_text else None,
                                "tool_calls": chat_tcalls,
                            }
                        )
                        chat_fallback_msgs.extend(chat_tool_results)
                        follow_payload: dict[str, Any] = {
                            "model": model_id,
                            "instructions": system_prompt,
                            "input": resp_input,
                            "prompt_cache_key": cache_key,
                            "stream": False,
                        }
                        if effort:
                            follow_payload["reasoning"] = {"effort": effort}
                        if tools_spec:
                            follow_payload["tools"] = tools_spec
                        abort_err = _check_abort()
                        if abort_err:
                            loop_err = abort_err
                            cur_data = {}
                            break
                        sc2, cur_data = _http_checked("POST", f"{base}/v1/responses", body=follow_payload)
                        if sc2 == 0 and isinstance(cur_data.get("_abort"), str):
                            loop_err = str(cur_data["_abort"])
                            cur_data = {}
                            break
                        if sc2 != 200:
                            loop_err = f"OpenCodex /v1/responses follow-up HTTP {sc2}: {redact_diagnostic_text(cur_data, 300)}"
                            if api_mode == "auto":
                                sc_fb, fb_data = _call_chat(chat_fallback_msgs)
                                if sc_fb == 0 and isinstance(fb_data.get("_abort"), str):
                                    loop_err = str(fb_data["_abort"])
                                    cur_data = {}
                                    break
                                if sc_fb == 200:
                                    _accumulate_usage(fb_data)
                                    text, turns, loop_err = _run_chat_tool_loop(chat_fallback_msgs, fb_data, turns)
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
                    return ProviderTurnResult(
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
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=str(data["_abort"]),
                    )
                if status_code != 200:
                    return ProviderTurnResult(
                        ok=False, provider_id=self.provider_id, requested_model=model_id,
                        reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                        error=f"OpenCodex /v1/chat/completions HTTP {status_code}: {redact_diagnostic_text(data, 300)}",
                    )
                _accumulate_usage(data)
                text, _, loop_err = _run_chat_tool_loop(messages, data, 0)

            if loop_err:
                return ProviderTurnResult(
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
                if not models_match(model_id, reported_raw):
                    return ProviderTurnResult(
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
                return ProviderTurnResult(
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
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"OpenCodex call failed: {type(exc).__name__}: {redact_diagnostic_text(exc)}",
            )

"""Codex OAuth adapter (Option A): official codex exec --json / resume CLI + single-flight lock."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from .base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult, cached_which, models_match, write_receipt

sys.dont_write_bytecode = True

_CODEX_AUTH_LOCK = threading.RLock()

DEFAULT_CODEX_OAUTH_MODELS: list[tuple[str, str]] = [
    ("gpt-6.2-sol", "GPT-6.2 Sol (Codex OAuth)"),
    ("gpt-6.1-terra", "GPT-6.1 Terra (Codex OAuth)"),
    ("gpt-5.4", "GPT-5.4 (Codex OAuth)"),
    ("gpt-5.3-codex", "GPT-5.3 Codex"),
]


def _codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME", "").strip()
    return Path(env_home).expanduser() if env_home else Path.home() / ".codex"


def _find_codex_bin() -> str | None:
    override = os.environ.get("AGORA_CODEX_BIN", "").strip()
    if override:
        return cached_which(override)
    return cached_which("codex")


def _read_config_models(codex_home: Path) -> list[str]:
    cfg_path = codex_home / "config.toml"
    if not cfg_path.is_file():
        return []
    found: list[str] = []
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r'^\s*model\s*=\s*["\']([^"\']+)["\']', raw, re.MULTILINE):
            val = m.group(1).strip()
            if val and val not in found:
                found.append(val)
    except OSError:
        return []
    return found


def _inspect_auth_json(codex_home: Path) -> dict[str, Any]:
    """Read-only metadata inspection — NEVER logs or returns token values."""
    auth_path = codex_home / "auth.json"
    if not auth_path.is_file():
        return {"exists": False, "has_tokens": False, "auth_mode": ""}
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {"exists": True, "has_tokens": False, "auth_mode": "invalid_json"}
    if not isinstance(data, dict):
        return {"exists": True, "has_tokens": False, "auth_mode": "invalid"}
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    has_oauth = bool(tokens.get("access_token") or tokens.get("refresh_token") or data.get("access_token"))
    has_api_key = bool(data.get("OPENAI_API_KEY"))
    return {
        "exists": True,
        "has_tokens": has_oauth or has_api_key,
        "auth_mode": str(data.get("auth_mode") or ("chatgpt" if has_oauth else "api_key" if has_api_key else "")),
    }


def _collect_models(codex_home: Path, config: dict[str, Any]) -> list[ModelInfo]:
    names: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(mid: str, label: str = "") -> None:
        m = mid.strip()
        if m and m not in seen:
            seen.add(m)
            names.append((m, label or m))

    env_models = os.environ.get("AGORA_CODEX_MODELS", "").strip()
    if env_models:
        for item in env_models.split(","):
            _add(item)
    for cfg_m in _read_config_models(codex_home):
        _add(cfg_m, f"{cfg_m} (Codex config)")
    for cm in config.get("custom_models") or []:
        _add(str(cm))
    for mid, label in DEFAULT_CODEX_OAUTH_MODELS:
        _add(mid, label)

    return [
        ModelInfo(
            provider_id="codex-oauth",
            model_id=mid,
            display_name=label,
            efforts=["low", "medium", "high", "xhigh"],
            supports_vision=False,
            supports_tools=True,
        )
        for mid, label in names
    ]


class CodexOAuthAdapter(ProviderAdapter):
    provider_id = "codex-oauth"
    display_name = "Codex OAuth"

    def probe(self, config: dict[str, Any], enabled: bool = True) -> ProviderStatus:
        caps = {
            "can_read_workspace": True,
            "can_edit_workspace": True,
            "can_run_shell": False,
            "supports_vision": False,
            "native_subagent": False,
        }
        if not enabled:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="disabled",
                enabled=False,
                detail="Disabled by user configuration.",
                capabilities=caps,
            )

        binary = _find_codex_bin()
        if not binary:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="not_installed",
                enabled=True,
                detail="codex CLI not found on PATH (or set AGORA_CODEX_BIN). Install Codex CLI and run `codex login`.",
                capabilities=caps,
            )

        codex_home = _codex_home()
        try:
            probe_timeout = float(os.environ.get("AGORA_CODEX_PROBE_TIMEOUT_SEC", "5.0"))
        except ValueError:
            probe_timeout = 5.0
        probe_timeout = max(0.5, min(10.0, probe_timeout))
        with _CODEX_AUTH_LOCK:
            try:
                proc = subprocess.run(
                    [binary, "login", "status"],
                    capture_output=True,
                    text=True,
                    timeout=probe_timeout,
                    shell=False,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return ProviderStatus(
                    provider_id=self.provider_id,
                    display_name=self.display_name,
                    status="disconnected",
                    enabled=True,
                    detail=f"Failed to query `codex login status`: {type(exc).__name__}",
                    capabilities=caps,
                )

            auth_meta = _inspect_auth_json(codex_home)
            combined_out = f"{proc.stdout or ''} {proc.stderr or ''}".strip().lower()
            logged_in = proc.returncode == 0 and "not logged in" not in combined_out

            if not logged_in:
                if auth_meta["exists"] and auth_meta["has_tokens"]:
                    return ProviderStatus(
                        provider_id=self.provider_id,
                        display_name=self.display_name,
                        status="auth_expired",
                        enabled=True,
                        detail="auth.json exists but `codex login status` reported unauthenticated. Run `codex login`.",
                        endpoint=f"cli://{Path(binary).name}",
                        capabilities=caps,
                    )
                return ProviderStatus(
                    provider_id=self.provider_id,
                    display_name=self.display_name,
                    status="disconnected",
                    enabled=True,
                    detail="Codex CLI installed but not signed in. Run `codex login`.",
                    endpoint=f"cli://{Path(binary).name}",
                    capabilities=caps,
                )

            models = _collect_models(codex_home, config)
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="connected",
                enabled=True,
                detail=f"Codex OAuth authenticated (mode={auth_meta['auth_mode'] or 'cli'}); {len(models)} model(s) ready.",
                endpoint=f"cli://{Path(binary).name}",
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
        binary = _find_codex_bin()
        if not binary:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", error="codex CLI not installed.",
            )

        timeout = float(config.get("timeout_sec") or 240)
        sandbox_mode = "workspace-write" if permissions.get("workspace_write", True) else "read-only"
        prompt = f"{system_prompt}\n\n---\n\n{user_prompt}"
        if session_handle:
            argv = [binary, "exec", "resume", session_handle, "--json", "-m", model_id, "--sandbox", sandbox_mode]
        else:
            argv = [binary, "exec", "--json", "-m", model_id, "--sandbox", sandbox_mode]
            if workspace_root:
                argv.extend(["-C", workspace_root])
        if effort in ("low", "medium", "high", "xhigh"):
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        argv.append("-")

        # Hold _CODEX_AUTH_LOCK strictly during pre-flight auth metadata probe, NOT across the full turn.
        codex_home = _codex_home()
        with _CODEX_AUTH_LOCK:
            _inspect_auth_json(codex_home)

        try:
            proc = subprocess.run(
                argv,
                input=prompt.encode("utf-8"),
                cwd=workspace_root or None,
                capture_output=True,
                timeout=timeout,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"codex exec failed: {type(exc).__name__}",
            )

        if proc.returncode != 0:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"codex exec exited {proc.returncode}; check `codex login status` and model ID.",
            )

        thread_id = session_handle
        texts: list[str] = []
        reported_raw = ""
        in_tok = 0
        out_tok = 0
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or "")
            if not reported_raw:
                cand = ev.get("model")
                if not (isinstance(cand, str) and cand.strip()):
                    sess_obj = ev.get("session")
                    if isinstance(sess_obj, dict):
                        cand = sess_obj.get("model")
                if not (isinstance(cand, str) and cand.strip()):
                    turn_obj = ev.get("turn")
                    if isinstance(turn_obj, dict):
                        cand = turn_obj.get("model")
                if isinstance(cand, str) and cand.strip():
                    reported_raw = cand.strip()
            if etype == "thread.started" and ev.get("thread_id"):
                thread_id = str(ev["thread_id"])
            elif etype == "item.completed":
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                if item.get("type") in ("agent_message", "message") and item.get("text"):
                    texts.append(str(item["text"]))
            elif etype == "turn.completed":
                usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                in_tok += int(usage.get("input_tokens") or 0)
                out_tok += int(usage.get("output_tokens") or 0)

        final_text = "\n".join(texts).strip()
        if not final_text:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model=reported_raw or "unverified", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error="codex exec returned no assistant message.",
                model_verified=False,
            )

        if reported_raw:
            if not models_match(model_id, reported_raw):
                return ProviderTurnResult(
                    ok=False,
                    provider_id=self.provider_id,
                    requested_model=model_id,
                    reported_model=reported_raw,
                    text="",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=f"MODEL_MISMATCH: requested '{model_id}' but Codex CLI reported '{reported_raw}'.",
                    model_verified=False,
                )
            reported = reported_raw
            model_verified = True
        else:
            reported = "unverified"
            model_verified = False

        r_sha, r_path = write_receipt(
            receipts_dir, self.provider_id, model_id, reported, prompt, final_text,
            {"input_tokens": in_tok, "output_tokens": out_tok},
            model_verified=model_verified,
        )
        return ProviderTurnResult(
            ok=True,
            provider_id=self.provider_id,
            requested_model=model_id,
            reported_model=reported,
            text=final_text,
            session_handle=thread_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            receipt_sha256=r_sha,
            receipt_path=r_path,
            model_verified=model_verified,
        )

"""Claude Code CLI adapter with auth status probe, --resume continuity, and dynamic permissions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from .base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult, cached_which, models_match, write_receipt

sys.dont_write_bytecode = True

DEFAULT_CLAUDE_MODELS: list[tuple[str, str]] = [
    ("sonnet", "Claude Sonnet (alias)"),
    ("opus", "Claude Opus (alias)"),
    ("haiku", "Claude Haiku (alias)"),
    ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
    ("claude-opus-4-6", "Claude Opus 4.6"),
]


_models_match = models_match


def _reserve_isolated_dir(parent_dir: Path | None = None) -> Path:
    base = parent_dir if parent_dir is not None else Path(tempfile.gettempdir())
    for _ in range(8):
        candidate = base / f"agora-claude-{secrets.token_hex(8)}"
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError("Failed to reserve exclusive isolated Claude working directory.")


def _find_claude_bin() -> str | None:
    override = os.environ.get("AGORA_CLAUDE_BIN", "").strip()
    if override:
        return cached_which(override)
    return cached_which("claude")


def _collect_models(config: dict[str, Any]) -> list[ModelInfo]:
    out: list[ModelInfo] = []
    seen: set[str] = set()

    def _add(mid: str, label: str = "") -> None:
        m = mid.strip()
        if m and m not in seen:
            seen.add(m)
            out.append(
                ModelInfo(
                    provider_id="claude-cli",
                    model_id=m,
                    display_name=label or m,
                    efforts=["low", "medium", "high", "max"],
                    supports_vision=True,
                    supports_tools=True,
                )
            )

    env_models = os.environ.get("AGORA_CLAUDE_MODELS", "").strip()
    if env_models:
        for item in env_models.split(","):
            _add(item)
    for cm in config.get("custom_models") or []:
        _add(str(cm))
    for mid, label in DEFAULT_CLAUDE_MODELS:
        _add(mid, label)
    return out


class ClaudeCliAdapter(ProviderAdapter):
    provider_id = "claude-cli"
    display_name = "Claude CLI"

    def probe(self, config: dict[str, Any], enabled: bool = True) -> ProviderStatus:
        caps = {
            "can_read_workspace": True,
            "can_edit_workspace": True,
            "can_run_shell": True,
            "supports_vision": True,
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

        binary = _find_claude_bin()
        if not binary:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="not_installed",
                enabled=True,
                detail="claude CLI not found on PATH (or set AGORA_CLAUDE_BIN). Install Claude Code and run `claude auth login`.",
                capabilities=caps,
            )

        try:
            probe_timeout = float(os.environ.get("AGORA_CLAUDE_PROBE_TIMEOUT_SEC", "5.0"))
        except ValueError:
            probe_timeout = 5.0
        probe_timeout = max(0.5, min(10.0, probe_timeout))
        try:
            proc = subprocess.run(
                [binary, "auth", "status"],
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
                detail=f"Failed to run `claude auth status`: {type(exc).__name__}",
                capabilities=caps,
            )

        logged_in = False
        sub_type = ""
        try:
            data = json.loads((proc.stdout or "").strip())
            if isinstance(data, dict):
                logged_in = bool(data.get("loggedIn"))
                sub_type = str(data.get("subscriptionType") or "")
        except ValueError:
            logged_in = proc.returncode == 0 and "not logged in" not in (proc.stdout or "").lower()

        if not logged_in:
            return ProviderStatus(
                provider_id=self.provider_id,
                display_name=self.display_name,
                status="disconnected",
                enabled=True,
                detail="Claude CLI installed but not authenticated. Run `claude auth login`.",
                endpoint=f"cli://{Path(binary).name}",
                capabilities=caps,
            )

        models = _collect_models(config)
        sub_note = f" ({sub_type})" if sub_type else ""
        return ProviderStatus(
            provider_id=self.provider_id,
            display_name=self.display_name,
            status="connected",
            enabled=True,
            detail=f"Claude CLI authenticated{sub_note}; {len(models)} model(s) ready.",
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
        binary = _find_claude_bin()
        if not binary:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", error="claude CLI not installed.",
            )

        timeout = float(config.get("timeout_sec") or 240)
        prompt = f"{system_prompt}\n\n---\n\n{user_prompt}"
        argv = [binary, "-p", "--output-format", "json", "--model", model_id]
        if session_handle:
            argv.extend(["--resume", session_handle])
        if effort in ("low", "medium", "high", "max"):
            argv.extend(["--effort", effort])

        # Dynamic tool mapping aligned with Option B default (workspace_write=True) + Coordinator overrides.
        can_read = bool(permissions.get("workspace_read", True))
        can_write = bool(permissions.get("workspace_write", True))
        can_shell = bool(permissions.get("shell_exec", False))
        allowed_tools: list[str] = []
        if can_read:
            allowed_tools.extend(["Read", "Glob", "Grep"])
        if can_write:
            allowed_tools.extend(["Edit", "Write"])
        if can_shell:
            allowed_tools.append("Bash")

        if allowed_tools:
            argv.extend(["--allowedTools", ",".join(allowed_tools)])
        else:
            argv.extend(["--tools", ""])

        argv.extend(["--strict-mcp-config", "--disallowedTools", "mcp__*"])

        def _invoke(cwd_path: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                argv,
                input=prompt.encode("utf-8"),
                cwd=cwd_path,
                capture_output=True,
                timeout=timeout,
                shell=False,
                check=False,
            )

        try:
            if workspace_root and Path(workspace_root).is_dir():
                proc = _invoke(workspace_root)
            else:
                tmp_cwd = _reserve_isolated_dir()
                try:
                    proc = _invoke(str(tmp_cwd))
                finally:
                    shutil.rmtree(tmp_cwd, ignore_errors=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"claude CLI failed: {type(exc).__name__}",
            )

        if proc.returncode != 0:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=f"claude CLI exited {proc.returncode}; verify `claude auth status` and model ID.",
            )

        try:
            data = json.loads(proc.stdout.decode("utf-8-sig", errors="replace"))
        except ValueError:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error="claude CLI returned invalid JSON.",
            )

        if not isinstance(data, dict) or data.get("is_error"):
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error="claude CLI returned an error result.",
            )

        text = str(data.get("result") or "").strip()
        if not text:
            return ProviderTurnResult(
                ok=False, provider_id=self.provider_id, requested_model=model_id,
                reported_model="", text="", elapsed_ms=int((time.monotonic() - t0) * 1000),
                error="claude CLI returned an empty result.",
            )

        reported_raw = str(data.get("model") or "").strip()
        model_verified = False
        if reported_raw:
            if not models_match(model_id, reported_raw):
                return ProviderTurnResult(
                    ok=False,
                    provider_id=self.provider_id,
                    requested_model=model_id,
                    reported_model=reported_raw,
                    text="",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=f"MODEL_MISMATCH: requested '{model_id}' but Claude CLI reported '{reported_raw}'.",
                    model_verified=False,
                )
            reported = reported_raw
            model_verified = True
        elif isinstance(data.get("modelUsage"), dict) and data["modelUsage"]:
            keys = [str(k).strip() for k in data["modelUsage"].keys() if str(k).strip()]
            matched = [k for k in keys if models_match(model_id, k)]
            if not matched:
                return ProviderTurnResult(
                    ok=False,
                    provider_id=self.provider_id,
                    requested_model=model_id,
                    reported_model=",".join(sorted(keys)),
                    text="",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=f"MODEL_MISMATCH: requested '{model_id}' but Claude CLI modelUsage reported {sorted(keys)}.",
                    model_verified=False,
                )
            reported = matched[0]
            model_verified = True
        else:
            reported = "unverified"
            model_verified = False

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        new_handle = str(data.get("session_id") or session_handle)

        r_sha, r_path = write_receipt(
            receipts_dir, self.provider_id, model_id, reported, prompt, text,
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

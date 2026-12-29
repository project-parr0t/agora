"""AGY Native provider catalog adapter (delegated via invoke_subagent / send_message)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

from .base import ModelInfo, ProviderAdapter, ProviderStatus, ProviderTurnResult

sys.dont_write_bytecode = True

DEFAULT_AGY_MODELS: list[tuple[str, str, list[str]]] = [
    ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)", ["low", "medium", "high", "xhigh"]),
    ("gemini-4-neon-high", "Gemini Neon (High)", ["low", "medium", "high", "xhigh"]),
    ("gemini-4-neon-medium", "Gemini Neon (Medium)", ["low", "medium", "high"]),
    ("gemini-helium-high", "Gemini Helium (High)", ["low", "medium", "high", "xhigh"]),
    ("gemini-helium-medium", "Gemini Helium (Medium)", ["low", "medium", "high"]),
    ("gemini-carbon-high", "Gemini Carbon (High)", ["low", "medium", "high"]),
    ("gemini-carbon-medium", "Gemini Carbon (Medium)", ["low", "medium", "high"]),
    ("gemini-hydrogen-high", "Gemini Hydrogen (High)", ["low", "medium", "high"]),
    ("pro", "AGY Pro", ["low", "medium", "high"]),
    ("flash", "AGY Flash", ["low", "medium", "high"]),
    ("flash_lite", "AGY Flash Lite", ["low", "medium"]),
]


class AgyNativeAdapter(ProviderAdapter):
    provider_id = "agy-native"
    display_name = "AGY Native"

    def probe(self, config: dict[str, Any], enabled: bool = True) -> ProviderStatus:
        caps = {
            "can_read_workspace": True,
            "can_edit_workspace": True,
            "can_run_shell": True,
            "supports_vision": True,
            "native_subagent": True,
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

        env_override = os.environ.get("AGORA_AGY_MODELS", "").strip()
        models: list[ModelInfo] = []
        if env_override:
            for item in [x.strip() for x in env_override.split(",") if x.strip()]:
                models.append(
                    ModelInfo(
                        provider_id=self.provider_id,
                        model_id=item,
                        display_name=item,
                        efforts=["low", "medium", "high"],
                        supports_vision=True,
                        supports_tools=True,
                    )
                )
        else:
            for mid, label, efforts in DEFAULT_AGY_MODELS:
                models.append(
                    ModelInfo(
                        provider_id=self.provider_id,
                        model_id=mid,
                        display_name=label,
                        efforts=efforts,
                        supports_vision=True,
                        supports_tools=True,
                    )
                )

        existing = {m.model_id for m in models}
        for custom in config.get("custom_models") or []:
            cm = str(custom).strip()
            if cm and cm not in existing:
                models.append(
                    ModelInfo(
                        provider_id=self.provider_id,
                        model_id=cm,
                        display_name=cm,
                        efforts=["low", "medium", "high"],
                        supports_vision=True,
                        supports_tools=True,
                    )
                )
                existing.add(cm)

        return ProviderStatus(
            provider_id=self.provider_id,
            display_name=self.display_name,
            status="connected",
            enabled=True,
            detail="Native Antigravity subagent host ready (invoke_subagent / send_message).",
            endpoint="host://antigravity",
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
        return ProviderTurnResult(
            ok=False,
            provider_id=self.provider_id,
            requested_model=model_id,
            reported_model="",
            text="",
            error="AGY Native agents execute via Coordinator invoke_subagent / send_message.",
        )

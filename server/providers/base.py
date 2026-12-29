"""Base interfaces, capability models, and receipt helpers for Agora providers."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
from typing import Any

sys.dont_write_bytecode = True


class ProviderUnavailableError(RuntimeError):
    """Raised when a requested provider/model is disconnected or disabled (No Silent Fallback)."""


_CLAUDE_ALIAS_RE_MAP = {
    "sonnet": re.compile(r"^claude-sonnet(?:-\d+(?:-\d+)*)?(?:-\d{8})?$"),
    "opus": re.compile(r"^claude-opus(?:-\d+(?:-\d+)*)?(?:-\d{8})?$"),
    "haiku": re.compile(r"^claude-haiku(?:-\d+(?:-\d+)*)?(?:-\d{8})?$"),
}
_DATED_SNAPSHOT_RE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")


def models_match(requested: str, reported: str) -> bool:
    """Return True iff reported model matches requested model strictly.

    Exact match is required except for:
    - Claude shorthand aliases (sonnet / opus / haiku) matching Claude's versioned IDs
    - Dated snapshot suffixes (-YYYY-MM-DD or -YYYYMMDD) on the exact same base model ID
    Distinct model families like gpt-5 vs gpt-5-mini / gpt-5-nano / gpt-5-codex return False.
    """
    req = (requested or "").strip().lower()
    rep = (reported or "").strip().lower()
    if not req or not rep:
        return False
    if req == rep:
        return True
    if req.startswith("vllm/") and req[5:] == rep:
        return True
    alias_re = _CLAUDE_ALIAS_RE_MAP.get(req)
    if alias_re is not None:
        return bool(alias_re.fullmatch(rep))
    if rep.startswith(req + "-"):
        suffix = rep[len(req):]
        return bool(_DATED_SNAPSHOT_RE.fullmatch(suffix))
    return False


@dataclass
class ModelInfo:
    provider_id: str
    model_id: str
    display_name: str = ""
    efforts: list[str] = field(default_factory=list)
    supports_vision: bool = False
    supports_tools: bool = True
    available: bool = True
    unavailable_reason: str = ""

    @property
    def full_id(self) -> str:
        return f"{self.provider_id}:{self.model_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "full_id": self.full_id,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "display_name": self.display_name or self.model_id,
            "efforts": list(self.efforts),
            "supports_vision": self.supports_vision,
            "supports_tools": self.supports_tools,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
        }


@dataclass
class ProviderStatus:
    provider_id: str
    display_name: str
    status: str  # connected | disconnected | auth_expired | unreachable | not_installed | disabled
    enabled: bool
    detail: str = ""
    endpoint: str = ""
    models: list[ModelInfo] = field(default_factory=list)
    capabilities: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "status": self.status,
            "enabled": self.enabled,
            "detail": self.detail,
            "endpoint": self.endpoint,
            "capabilities": dict(self.capabilities),
            "active_model_count": sum(1 for m in self.models if m.available and self.enabled and self.status == "connected"),
            "models": [m.to_dict() for m in self.models],
        }


@dataclass
class ProviderTurnResult:
    ok: bool
    provider_id: str
    requested_model: str
    reported_model: str
    text: str
    session_handle: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed_ms: int = 0
    receipt_sha256: str = ""
    receipt_path: str = ""
    error: str = ""
    model_verified: bool = True


def write_receipt(
    receipts_dir: Path,
    provider_id: str,
    requested_model: str,
    reported_model: str,
    prompt_text: str,
    answer_text: str,
    usage: dict[str, Any] | None = None,
    *,
    model_verified: bool = True,
) -> tuple[str, str]:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    run_tag = secrets.token_hex(6)
    prompt_sha = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    answer_sha = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()
    payload = {
        "provider_id": provider_id,
        "requested_model": requested_model,
        "reported_model": reported_model,
        "model_verified": bool(model_verified),
        "prompt_sha256": prompt_sha,
        "answer_sha256": answer_sha,
        "usage": {k: v for k, v in (usage or {}).items() if isinstance(v, int)},
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    receipt_sha = hashlib.sha256(encoded).hexdigest()
    rpath = receipts_dir / f"{provider_id}-{run_tag}.receipt.json"
    with rpath.open("xb") as fh:
        fh.write(encoded)
    return receipt_sha, str(rpath)


class ProviderAdapter:
    provider_id: str = ""
    display_name: str = ""

    def probe(self, config: dict[str, Any], enabled: bool = True) -> ProviderStatus:
        raise NotImplementedError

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
        raise NotImplementedError

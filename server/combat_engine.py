"""Compatibility facade re-exporting verification-native disposition functions.

Legacy integrity HP has been fully removed in favor of Findings + Quality Gates + Claims
in server.verification_engine.
"""
from __future__ import annotations

from .verification_engine import (
    VALID_DISPOSITIONS,
    VALID_ELIMINATION_MODES,
    VALID_FINDING_CATEGORIES,
    VALID_FINDING_VERDICTS,
    VALID_SEVERITIES,
    adjudicate_finding,
    annihilate_cluster,
    cast_elimination_vote,
    normalize_elimination_mode,
    recompute_cluster_verification_status,
    respond_to_finding,
    submit_finding,
)

__all__ = [
    "VALID_DISPOSITIONS",
    "VALID_ELIMINATION_MODES",
    "VALID_FINDING_CATEGORIES",
    "VALID_FINDING_VERDICTS",
    "VALID_SEVERITIES",
    "adjudicate_finding",
    "annihilate_cluster",
    "cast_elimination_vote",
    "normalize_elimination_mode",
    "recompute_cluster_verification_status",
    "respond_to_finding",
    "submit_finding",
]

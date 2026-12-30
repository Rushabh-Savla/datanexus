"""SAM 3.1 verifier factory routing exclusively to remote MaaS inference."""

from __future__ import annotations

from app.curation.filtering.sam3_common import (
    DEFAULT_THRESHOLD,
    MODEL_NAME,
    MODEL_REVISION,
    OUTCOME_ACCEPT,
    OUTCOME_ERROR,
    OUTCOME_REJECT,
    OUTCOME_REVIEW,
    VlmVerdict,
    clean_concept_prompt,
    compute_sam3_cache_key,
)
from app.curation.filtering.sam3_maas import Sam3MaasVerifier

__all__ = [
    "DEFAULT_THRESHOLD",
    "MODEL_NAME",
    "MODEL_REVISION",
    "OUTCOME_ACCEPT",
    "OUTCOME_ERROR",
    "OUTCOME_REJECT",
    "OUTCOME_REVIEW",
    "Sam3MaasVerifier",
    "VlmVerdict",
    "clean_concept_prompt",
    "compute_sam3_cache_key",
    "get_sam3_verifier",
]


def get_sam3_verifier(default_threshold: float = DEFAULT_THRESHOLD) -> Sam3MaasVerifier:
    """Return the configured SAM 3 MaaS verifier.

    Local SAM 3 inference has been removed; only ``SAM3_BACKEND=maas`` is supported.
    """
    from app.core.config import get_settings

    settings = get_settings()
    backend = (settings.sam3_backend or "maas").strip().lower()
    if backend != "maas":
        raise RuntimeError(
            f"Unsupported SAM3_BACKEND={settings.sam3_backend!r}: "
            "local SAM3 has been removed; only 'maas' is supported."
        )
    return Sam3MaasVerifier(default_threshold=default_threshold)

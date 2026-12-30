"""Shared SAM 3.1 constants, outcome enums, prompt cleaning, and cache key helpers.

Kept free of PyTorch and local model dependencies so MaaS inference and
lightweight callers can import shared definitions without GPU/ML libraries.
"""

from __future__ import annotations

import hashlib
import re
from enum import Enum

from app.curation.filtering import query_expansion

MODEL_NAME = "Meta-SAM-3.1"
MODEL_REVISION = "sam3.1_multiplex"
DEFAULT_THRESHOLD = 0.40

# Outcomes for asset status mapping
OUTCOME_ACCEPT = "accept"
OUTCOME_REJECT = "reject"
OUTCOME_REVIEW = "review"
OUTCOME_ERROR = "error"


class VlmVerdict(str, Enum):
    YES = "YES"
    NO = "NO"
    UNCERTAIN = "UNCERTAIN"
    ERROR = "ERROR"


def clean_concept_prompt(text: str) -> str:
    """Extracts a concise, clean concept noun phrase for SAM 3 text prompt."""
    cleaned = query_expansion.normalize_query(text).strip()
    cleaned = re.sub(r"^(a|an|the)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(dataset|datasets|photos?|images?|pictures?)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(".,!?\"' ")
    return cleaned if cleaned else text.strip()


def compute_sam3_cache_key(
    fingerprint: str,
    concept: str,
    model_name: str = MODEL_NAME,
    revision: str = MODEL_REVISION,
) -> str:
    """Builds a deterministic Redis cache key incorporating image hash and concept."""
    norm_concept = " ".join(concept.strip().lower().split())
    raw = f"{fingerprint}|{norm_concept}|{model_name}|{revision}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"sam3_score:{digest}"

"""Remote Meta SAM 3 MaaS client targeting X-AnyLabeling-Server (/v1/datanexus/infer).

Drop-in compatible with Sam3Verifier's infer_concept / evaluate_asset / verify*
interfaces so DataNexus can run Detection, Instance Segmentation, Semantic
Segmentation, and OCR ROI cropping without loading local GPU weights.
"""

from __future__ import annotations

import base64
import io
import logging
import math
import random
import time
import zlib
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageOps

from app.core.config import get_settings
from app.curation.filtering import query_expansion
from app.curation.filtering.sam3_common import (
    DEFAULT_THRESHOLD,
    OUTCOME_ACCEPT,
    OUTCOME_ERROR,
    OUTCOME_REJECT,
    VlmVerdict,
    compute_sam3_cache_key,
)

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {500, 502, 503, 504}


class _MaasProcessorShim:
    """Mimics Sam3Processor.set_image() by encoding the image to raw base64."""

    def set_image(self, image: Image.Image) -> dict[str, Any]:
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        return {
            "image_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "original_width": rgb.width,
            "original_height": rgb.height,
        }


def _decode_maas_masks(masks_obj: dict[str, Any] | None) -> np.ndarray | None:
    """Decodes zlib-compressed base64 mask payload from /v1/datanexus/infer."""
    if not masks_obj or not isinstance(masks_obj, dict):
        return None
    data_b64 = masks_obj.get("data_b64") or ""
    shape = masks_obj.get("shape")
    if not data_b64 or not shape or len(shape) != 3 or int(shape[0]) == 0:
        return None
    raw = zlib.decompress(base64.b64decode(data_b64))
    dtype_str = str(masks_obj.get("dtype") or "bool").lower()
    if dtype_str == "uint8_prob":
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(tuple(int(x) for x in shape))
        return arr.astype(np.float32) / 255.0
    return np.frombuffer(raw, dtype=np.bool_).reshape(tuple(int(x) for x in shape))


class Sam3MaasVerifier:
    """Remote SAM 3 verifier backed by X-AnyLabeling-Server /v1/datanexus/infer."""

    def __init__(
        self,
        default_threshold: float = DEFAULT_THRESHOLD,
        *,
        base_url: str | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        settings = get_settings()
        self.default_threshold = float(default_threshold)
        self.model_id = "Meta-SAM-3-MaaS"
        raw_url = (base_url or settings.maas_sam3_url or settings.maas_base_url).rstrip("/")
        self._endpoint = raw_url if raw_url.endswith("/v1/datanexus/infer") else f"{raw_url}/v1/datanexus/infer"
        self._timeout_s = float(timeout_s if timeout_s is not None else settings.maas_timeout_s)
        self._max_retries = int(max_retries if max_retries is not None else settings.maas_max_retries)
        self._processor = _MaasProcessorShim()

    @staticmethod
    def _load_pil(image_item: Any) -> Image.Image:
        if isinstance(image_item, Image.Image):
            return ImageOps.exif_transpose(image_item).convert("RGB")
        path = Path(image_item)
        with Image.open(path) as im:
            return ImageOps.exif_transpose(im).convert("RGB")

    @staticmethod
    def _get_cached_score(cache_key: str) -> float | None:
        try:
            from app.curation.core.redis_client import get_redis

            r = get_redis()
            if r is not None:
                val = r.get(cache_key)
                if val is not None:
                    return float(val)
        except Exception:
            pass
        return None

    @staticmethod
    def _set_cached_score(cache_key: str, score: float) -> None:
        try:
            from app.curation.core.redis_client import get_redis

            r = get_redis()
            if r is not None:
                r.setex(cache_key, 86400, str(score))
        except Exception:
            pass

    def _post_infer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/datanexus/infer with bounded exponential backoff retries."""
        timeout = httpx.Timeout(connect=5.0, read=self._timeout_s, write=30.0, pool=5.0)
        last_exc: Exception | None = None
        for attempt in range(max(1, self._max_retries)):
            try:
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(self._endpoint, json=payload)
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries - 1:
                    wait_s = 0.5 * (2**attempt) + random.uniform(0.0, 0.25)
                    logger.warning(
                        "[SAM 3 MaaS] HTTP %s from %s; retrying in %.2fs (attempt %d/%d)",
                        resp.status_code,
                        self._endpoint,
                        wait_s,
                        attempt + 1,
                        self._max_retries,
                    )
                    time.sleep(wait_s)
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < self._max_retries - 1:
                    wait_s = 0.5 * (2**attempt) + random.uniform(0.0, 0.25)
                    logger.warning(
                        "[SAM 3 MaaS] Network/timeout error (%s); retrying in %.2fs (attempt %d/%d)",
                        exc,
                        wait_s,
                        attempt + 1,
                        self._max_retries,
                    )
                    time.sleep(wait_s)
                    continue
                raise
            except httpx.HTTPStatusError:
                raise
        assert last_exc is not None
        raise last_exc

    def infer_batch_concepts(
        self,
        state: dict[str, Any],
        concepts: list[str],
        *,
        need_masks: bool = True,
        need_boxes: bool = True,
        min_score: float = 0.0,
        mask_threshold: float = 0.5,
        return_mask_probabilities: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Runs /v1/datanexus/infer for one or more concepts against a single image."""
        clean_concepts = [c.strip() or "object" for c in concepts]
        payload = {
            "image_b64": state["image_b64"],
            "concepts": clean_concepts,
            "min_score": float(min_score),
            "need_boxes": bool(need_boxes),
            "need_masks": bool(need_masks),
            "mask_threshold": float(mask_threshold),
            "return_mask_probabilities": bool(return_mask_probabilities),
        }
        data = self._post_infer(payload)
        img_size = data.get("image_size")
        infer_size = (int(img_size[0]), int(img_size[1])) if isinstance(img_size, list) and len(img_size) == 2 else None
        raw_results = data.get("results") or {}

        parsed: dict[str, dict[str, Any]] = {}
        for concept_key in clean_concepts:
            entry = raw_results.get(concept_key) or {}
            scores_list = entry.get("scores") or []
            scores_np = np.asarray(scores_list, dtype=np.float32)
            valid_mask = np.isfinite(scores_np) if len(scores_np) > 0 else np.array([], dtype=bool)
            scores_np = scores_np[valid_mask] if len(scores_np) > 0 else scores_np

            raw_boxes = entry.get("boxes")
            boxes_np = None
            if need_boxes and raw_boxes is not None and len(raw_boxes) > 0:
                boxes_np = np.asarray(raw_boxes, dtype=np.float32)
                if len(valid_mask) == len(boxes_np) and not np.all(valid_mask):
                    boxes_np = boxes_np[valid_mask]

            masks_np = _decode_maas_masks(entry.get("masks")) if need_masks else None
            if masks_np is not None and len(valid_mask) == len(masks_np) and not np.all(valid_mask):
                masks_np = masks_np[valid_mask]

            max_score = float(np.max(scores_np)) if len(scores_np) > 0 else 0.0
            parsed[concept_key] = {
                "scores": scores_np,
                "boxes": boxes_np,
                "masks": masks_np,
                "max_score": max_score,
                "image_size": infer_size,
                "state": state,
            }
        return parsed

    def infer_concept(
        self,
        state: dict[str, Any],
        concept: str,
        *,
        need_masks: bool = True,
        need_boxes: bool = True,
        min_score: float = 0.0,
        mask_threshold: float = 0.5,
        return_mask_probabilities: bool = False,
    ) -> dict[str, Any]:
        """Single-concept wrapper matching Sam3Verifier.infer_concept()."""
        if not isinstance(state, dict) or "image_b64" not in state:
            state = self._processor.set_image(self._load_pil(state))
        clean = (concept or "").strip() or "object"
        batch = self.infer_batch_concepts(
            state,
            [clean],
            need_masks=need_masks,
            need_boxes=need_boxes,
            min_score=min_score,
            mask_threshold=mask_threshold,
            return_mask_probabilities=return_mask_probabilities,
        )
        return batch[clean]

    def evaluate_asset(
        self,
        image_item: Any,
        query: str,
        threshold: float = DEFAULT_THRESHOLD,
        fingerprint: str | None = None,
    ) -> tuple[str, float | None]:
        """Evaluates a single asset against the configured confidence threshold via MaaS."""
        try:
            threshold = float(threshold)
            if math.isnan(threshold) or threshold < 0.0 or threshold > 1.0:
                threshold = self.default_threshold
        except (TypeError, ValueError):
            threshold = self.default_threshold

        if fingerprint:
            cache_key = compute_sam3_cache_key(fingerprint, query)
            cached_score = self._get_cached_score(cache_key)
            if cached_score is not None:
                outcome = OUTCOME_ACCEPT if cached_score >= threshold else OUTCOME_REJECT
                return outcome, cached_score

        try:
            pil_img = self._load_pil(image_item)
            state = self._processor.set_image(pil_img)
        except Exception as e:
            logger.warning("[SAM 3 MaaS] Could not open image: %s", e)
            return OUTCOME_ERROR, None

        try:
            if " AND " in query:
                sub_queries = [q.strip() for q in query.split(" AND ") if q.strip()]
                batch = self.infer_batch_concepts(state, sub_queries, need_masks=False, need_boxes=False)
                concept_scores = [batch[s]["max_score"] for s in sub_queries]
                concept_passes = [bool(np.any(batch[s]["scores"] >= threshold)) for s in sub_queries]
                winning_score = float(min(concept_scores)) if concept_scores else 0.0
                outcome = OUTCOME_ACCEPT if all(concept_passes) else OUTCOME_REJECT
            elif " OR " in query or "," in query:
                sep = " OR " if " OR " in query else ","
                sub_queries = [q.strip() for q in query.split(sep) if q.strip()]
                batch = self.infer_batch_concepts(state, sub_queries, need_masks=False, need_boxes=False)
                concept_scores = [batch[s]["max_score"] for s in sub_queries]
                concept_passes = [bool(np.any(batch[s]["scores"] >= threshold)) for s in sub_queries]
                winning_score = float(max(concept_scores)) if concept_scores else 0.0
                outcome = OUTCOME_ACCEPT if any(concept_passes) else OUTCOME_REJECT
            else:
                subjects = query_expansion.derive_classes(query) or query_expansion.query_subjects(query)
                if len(subjects) > 1:
                    batch = self.infer_batch_concepts(state, subjects, need_masks=False, need_boxes=False)
                    concept_scores = [batch[s]["max_score"] for s in subjects]
                    concept_passes = [bool(np.any(batch[s]["scores"] >= threshold)) for s in subjects]
                    winning_score = float(max(concept_scores)) if concept_scores else 0.0
                    outcome = OUTCOME_ACCEPT if any(concept_passes) else OUTCOME_REJECT
                else:
                    target = subjects[0] if subjects else query
                    res = self.infer_concept(state, target, need_masks=False, need_boxes=False)
                    winning_score = res["max_score"]
                    outcome = OUTCOME_ACCEPT if bool(np.any(res["scores"] >= threshold)) else OUTCOME_REJECT

            if fingerprint:
                self._set_cached_score(compute_sam3_cache_key(fingerprint, query), winning_score)

            return outcome, winning_score
        except Exception as e:
            logger.error("[SAM 3 MaaS] Inference failed: %s", e)
            return OUTCOME_ERROR, None

    def verify(
        self,
        image_path: Any,
        query: str,
        box: tuple[float, float, float, float] | None = None,
        threshold: float = DEFAULT_THRESHOLD,
    ) -> bool:
        outcome, _ = self.evaluate_asset(image_path, query, threshold=threshold)
        return outcome == OUTCOME_ACCEPT

    def verify_batch(
        self,
        image_paths: list[Any],
        query: str,
        threshold: float = DEFAULT_THRESHOLD,
    ) -> list[bool | None]:
        results: list[bool | None] = []
        for path in image_paths:
            outcome, _ = self.evaluate_asset(path, query, threshold=threshold)
            results.append(True if outcome == OUTCOME_ACCEPT else (False if outcome == OUTCOME_REJECT else None))
        return results

    def verify_batch_any(
        self,
        image_paths: list[Any],
        subjects: list[str],
        threshold: float = DEFAULT_THRESHOLD,
    ) -> list[bool | None]:
        return self.verify_batch(image_paths, " OR ".join(subjects), threshold=threshold)

    def verify_query_complex(
        self,
        image_paths: list[Any],
        query: str,
        threshold: float = DEFAULT_THRESHOLD,
    ) -> list[VlmVerdict]:
        verdicts: list[VlmVerdict] = []
        for path in image_paths:
            outcome, _ = self.evaluate_asset(path, query, threshold=threshold)
            if outcome == OUTCOME_ACCEPT:
                verdicts.append(VlmVerdict.YES)
            elif outcome == OUTCOME_REJECT:
                verdicts.append(VlmVerdict.NO)
            else:
                verdicts.append(VlmVerdict.ERROR)
        return verdicts

    def verify_batch_verdicts(
        self,
        image_paths: list[Any],
        query: str,
        fingerprints: list[str] | None = None,
        batch_size: int = 8,
        logical_operator: str = "EXACT",
        threshold: float = DEFAULT_THRESHOLD,
    ) -> list[VlmVerdict]:
        verdicts: list[VlmVerdict] = []
        for idx, item in enumerate(image_paths):
            fp = fingerprints[idx] if fingerprints and idx < len(fingerprints) else None
            outcome, _ = self.evaluate_asset(item, query, threshold=threshold, fingerprint=fp)
            if outcome == OUTCOME_ACCEPT:
                verdicts.append(VlmVerdict.YES)
            elif outcome == OUTCOME_REJECT:
                verdicts.append(VlmVerdict.NO)
            else:
                verdicts.append(VlmVerdict.ERROR)
        return verdicts

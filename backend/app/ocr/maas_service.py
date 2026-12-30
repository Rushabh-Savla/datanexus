"""Remote PaddleOCR-VL-1.5 MaaS client targeting X-AnyLabeling-Server (/v1/predict)."""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx
from PIL import Image

from app.core.config import get_settings
from app.ocr.service import OcrInferenceResult, OcrLineResult, PaddleOcrService

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {500, 502, 503, 504}
_NON_RETRYABLE_ERROR_CODES = {"MODEL_NOT_FOUND", "INVALID_IMAGE"}


class MaasOcrService:
    """Thread-safe MaaS OCR client compatible with PaddleOcrService.recognize_image()."""

    _instance: Optional["MaasOcrService"] = None
    _init_lock = threading.Lock()

    def __init__(self) -> None:
        settings = get_settings()
        raw_url = (settings.maas_ocr_url or settings.maas_base_url).rstrip("/")
        self._endpoint = raw_url if raw_url.endswith("/v1/predict") else f"{raw_url}/v1/predict"
        self._model = settings.maas_ocr_model or "paddleocr_vl_1_5"
        self._task = (settings.maas_ocr_task or "ocr").strip().lower()
        self._api_key = (settings.maas_api_key or "").strip()
        self._timeout_s = float(settings.maas_timeout_s)
        self._max_retries = max(1, int(settings.maas_max_retries))
        self._max_concurrency = max(1, int(settings.maas_ocr_max_concurrency))
        self._local_sem = threading.Semaphore(self._max_concurrency)

    @classmethod
    def get_instance(cls) -> "MaasOcrService":
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @contextlib.contextmanager
    def _concurrency_guard(self) -> Iterator[None]:
        """Serialize OCR calls across worker processes when MAAS_OCR_MAX_CONCURRENCY=1."""
        if self._max_concurrency == 1:
            try:
                from app.curation.core.redis_client import get_redis

                r = get_redis()
                if r is not None:
                    lock = r.lock("maas:paddleocr_vl_1_5:infer_lock", timeout=max(30, int(self._timeout_s) + 15), blocking_timeout=self._timeout_s)
                    acquired = lock.acquire(blocking=True)
                    if not acquired:
                        raise TimeoutError("Timed out waiting for MaaS OCR concurrency lock")
                    try:
                        yield
                        return
                    finally:
                        try:
                            lock.release()
                        except Exception:
                            pass
            except TimeoutError:
                raise
            except Exception as exc:
                logger.debug("[OCR MaaS] Redis lock unavailable (%s); falling back to process semaphore", exc)

        with self._local_sem:
            yield

    def _post_predict(self, img_rgb: Image.Image, current_task: str) -> Dict[str, Any]:
        buf = io.BytesIO()
        img_rgb.save(buf, format="JPEG", quality=95)
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Token"] = self._api_key

        payload = {
            "model": self._model,
            "image": img_b64,
            "params": {"current_task": current_task},
        }
        timeout = httpx.Timeout(connect=5.0, read=self._timeout_s, write=30.0, pool=5.0)
        last_exc: Optional[Exception] = None

        for attempt in range(self._max_retries):
            try:
                with self._concurrency_guard():
                    with httpx.Client(timeout=timeout) as client:
                        resp = client.post(self._endpoint, json=payload, headers=headers)

                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries - 1:
                    wait_s = 0.5 * (2**attempt) + random.uniform(0.0, 0.25)
                    logger.warning(
                        "[OCR MaaS] HTTP %s from %s; retrying in %.2fs (attempt %d/%d)",
                        resp.status_code,
                        self._endpoint,
                        wait_s,
                        attempt + 1,
                        self._max_retries,
                    )
                    time.sleep(wait_s)
                    continue

                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    raise RuntimeError(f"Unexpected MaaS OCR response type: {type(body).__name__}")
                if body.get("success") is not True:
                    err = body.get("error") or {}
                    code = str(err.get("code") or "MAAS_ERROR")
                    msg = str(err.get("message") or body)
                    if code in _NON_RETRYABLE_ERROR_CODES or attempt >= self._max_retries - 1:
                        raise RuntimeError(f"MaaS OCR failed [{code}]: {msg}")
                    wait_s = 0.5 * (2**attempt) + random.uniform(0.0, 0.25)
                    logger.warning("[OCR MaaS] Server error [%s]: %s; retrying in %.2fs", code, msg, wait_s)
                    time.sleep(wait_s)
                    continue
                return body
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < self._max_retries - 1:
                    wait_s = 0.5 * (2**attempt) + random.uniform(0.0, 0.25)
                    logger.warning(
                        "[OCR MaaS] Network/timeout error (%s); retrying in %.2fs (attempt %d/%d)",
                        exc,
                        wait_s,
                        attempt + 1,
                        self._max_retries,
                    )
                    time.sleep(wait_s)
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def recognize_image(
        self,
        image_path: Path,
        crop_bbox: Optional[Tuple[float, float, float, float]] = None,
        crop_output_path: Optional[Path] = None,
    ) -> OcrInferenceResult:
        """Run OCR via X-AnyLabeling-Server /v1/predict (paddleocr_vl_1_5)."""
        img_rgb = PaddleOcrService._load_rgb_image(image_path)

        crop_source = "full_image"
        crop_saved: Optional[str] = None
        infer_img = img_rgb
        effective_task = self._task

        if crop_bbox is not None:
            infer_img = PaddleOcrService._crop_with_padding(img_rgb, crop_bbox, pad_ratio=0.06)
            crop_source = "sam3_region"
            effective_task = "ocr"
            if crop_output_path is not None:
                crop_output_path.parent.mkdir(parents=True, exist_ok=True)
                infer_img.save(crop_output_path, format="JPEG", quality=95)
                crop_saved = str(crop_output_path)

        body = self._post_predict(infer_img, effective_task)
        data = body.get("data") or {}

        lines: List[OcrLineResult] = []
        scores_present: List[float] = []

        if effective_task == "spotting":
            shapes = data.get("shapes") or []
            det_boxes: List[Tuple[float, float, float, float]] = []
            for shp in shapes:
                if not isinstance(shp, dict):
                    continue
                txt = " ".join(str(shp.get("description") or "").strip().split())
                raw_score = shp.get("score")
                score_val = float(raw_score) if raw_score is not None else None
                if txt:
                    lines.append(OcrLineResult(text=txt, confidence=score_val))
                    if score_val is not None:
                        scores_present.append(score_val)
                pts = shp.get("points") or []
                if len(pts) >= 2:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                    det_boxes.append((min(xs), min(ys), max(xs), max(ys)))

            if crop_bbox is None and det_boxes and crop_output_path is not None:
                union_bbox = (
                    min(b[0] for b in det_boxes),
                    min(b[1] for b in det_boxes),
                    max(b[2] for b in det_boxes),
                    max(b[3] for b in det_boxes),
                )
                text_crop = PaddleOcrService._crop_with_padding(img_rgb, union_bbox, pad_ratio=0.08)
                crop_output_path.parent.mkdir(parents=True, exist_ok=True)
                text_crop.save(crop_output_path, format="JPEG", quality=95)
                crop_saved = str(crop_output_path)
                crop_source = "maas_spotting"

            combined_text = " ".join(line.text for line in lines).strip()
        else:
            desc = " ".join(str(data.get("description") or "").strip().split())
            if desc:
                lines.append(OcrLineResult(text=desc, confidence=None))
            combined_text = desc

        avg_conf: Optional[float] = (
            round(sum(scores_present) / len(scores_present), 4)
            if scores_present
            else None
        )

        return OcrInferenceResult(
            text=combined_text,
            confidence=avg_conf,
            lines=lines,
            engine_name="PaddleOCR-VL-1.5-MaaS",
            model_version=self._model,
            device="maas",
            crop_source=crop_source,
            crop_saved_path=crop_saved,
        )

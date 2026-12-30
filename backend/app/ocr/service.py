"""Reusable PaddleOCR inference service with GPU/CPU fallback and model caching."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps

from app.core.config import get_settings

logger = logging.getLogger(__name__)


@dataclass
class OcrLineResult:
    text: str
    confidence: Optional[float] = None


@dataclass
class OcrInferenceResult:
    text: str
    confidence: Optional[float]
    lines: List[OcrLineResult] = field(default_factory=list)
    engine_name: str = "PaddleOCR"
    model_version: str = "PP-OCR"
    device: str = "cpu"
    crop_source: str = "full_image"  # "sam3_region", "paddle_det", "full_image"
    crop_saved_path: Optional[str] = None


class PaddleOcrService:
    """Thread-safe singleton managing PaddleOCR model lifecycle and inference."""

    _instance: Optional["PaddleOcrService"] = None
    _init_lock = threading.Lock()

    def __init__(self) -> None:
        self._ocr: Any = None
        self._device: str = "cpu"
        self._model_version: str = "PaddleOCR"
        self._infer_lock = threading.Lock()
        self._initialized = False

    @classmethod
    def get_instance(cls) -> "PaddleOcrService":
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _resolve_device(self, configured: str) -> str:
        pref = (configured or "auto").strip().lower()
        if pref == "cpu":
            return "cpu"
        try:
            import paddle

            has_cuda = bool(
                paddle.device.is_compiled_with_cuda()
                and paddle.device.cuda.device_count() > 0
            )
            if has_cuda:
                return "gpu:0"
        except Exception as exc:
            logger.warning("Could not query Paddle CUDA availability, using CPU: %s", exc)
        return "cpu"

    def ensure_initialized(self) -> None:
        if self._initialized and self._ocr is not None:
            return
        with self._init_lock:
            if self._initialized and self._ocr is not None:
                return

            settings = get_settings()
            model_dir = Path(settings.paddleocr_model_dir)
            model_dir.mkdir(parents=True, exist_ok=True)
            os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(model_dir))
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

            try:
                import paddleocr
                from paddleocr import PaddleOCR
            except ImportError as exc:
                raise RuntimeError(
                    "PaddleOCR is not installed in the current environment. "
                    "Install 'paddleocr' and 'paddlepaddle' / 'paddlepaddle-gpu'."
                ) from exc

            device = self._resolve_device(settings.paddleocr_device)
            ocr_version = getattr(paddleocr, "__version__", "unknown")

            def _build_engine(target_device: str) -> Any:
                kwargs: Dict[str, Any] = {
                    "lang": settings.paddleocr_lang,
                    "device": target_device,
                    "use_doc_orientation_classify": settings.paddleocr_use_doc_orientation_classify,
                    "use_doc_unwarping": settings.paddleocr_use_doc_unwarping,
                    "use_textline_orientation": settings.paddleocr_use_textline_orientation,
                    "text_det_limit_side_len": settings.paddleocr_det_limit_side_len,
                }
                if target_device == "cpu":
                    kwargs["enable_mkldnn"] = False
                return PaddleOCR(**kwargs)

            try:
                logger.info(
                    "Initializing PaddleOCR v%s (lang=%s, device=%s, cache=%s)",
                    ocr_version,
                    settings.paddleocr_lang,
                    device,
                    model_dir,
                )
                self._ocr = _build_engine(device)
                self._device = device
            except Exception as gpu_exc:
                if device != "cpu":
                    logger.warning(
                        "PaddleOCR GPU initialization failed (%s); falling back to CPU.",
                        gpu_exc,
                    )
                    self._ocr = _build_engine("cpu")
                    self._device = "cpu"
                else:
                    raise

            self._model_version = f"PaddleOCR-{ocr_version}-{settings.paddleocr_lang}"
            self._initialized = True
            logger.info(
                "PaddleOCR ready (model=%s, device=%s)",
                self._model_version,
                self._device,
            )

    @staticmethod
    def _load_rgb_image(image_path: Path) -> Image.Image:
        if not image_path.exists() or not image_path.is_file():
            raise FileNotFoundError(f"Image file not found: {image_path}")
        if image_path.stat().st_size <= 0:
            raise ValueError(f"Image file is empty: {image_path}")
        with Image.open(image_path) as im:
            im.load()
            transposed = ImageOps.exif_transpose(im)
            return transposed.convert("RGB")

    @staticmethod
    def _crop_with_padding(
        img: Image.Image,
        bbox_xyxy: Tuple[float, float, float, float],
        pad_ratio: float = 0.05,
    ) -> Image.Image:
        w, h = img.size
        x0, y0, x1, y1 = [float(v) for v in bbox_xyxy]
        bw = max(1.0, x1 - x0)
        bh = max(1.0, y1 - y0)
        px = bw * pad_ratio
        py = bh * pad_ratio
        cx0 = max(0, int(round(x0 - px)))
        cy0 = max(0, int(round(y0 - py)))
        cx1 = min(w, int(round(x1 + px)))
        cy1 = min(h, int(round(y1 + py)))
        if cx1 <= cx0 or cy1 <= cy0:
            return img
        return img.crop((cx0, cy0, cx1, cy1))

    def _run_predict(self, img_rgb: Image.Image) -> Tuple[List[OcrLineResult], Optional[Tuple[float, float, float, float]]]:
        img_bgr = np.array(img_rgb)[:, :, ::-1].copy()
        with self._infer_lock:
            if hasattr(self._ocr, "predict"):
                results = list(self._ocr.predict(img_bgr))
            else:
                results = list(self._ocr.ocr(img_bgr))

        lines: List[OcrLineResult] = []
        det_boxes: List[Tuple[float, float, float, float]] = []

        for res in results:
            if isinstance(res, dict) or (hasattr(res, "keys") and "rec_texts" in res):
                rec_texts = res.get("rec_texts") or []
                rec_scores = res.get("rec_scores") or []
                dt_polys = res.get("dt_polys") or res.get("rec_polys") or []
                for idx, txt in enumerate(rec_texts):
                    cleaned = str(txt or "").strip()
                    if not cleaned:
                        continue
                    score = float(rec_scores[idx]) if idx < len(rec_scores) else 0.0
                    lines.append(OcrLineResult(text=cleaned, confidence=score))
                for poly in dt_polys:
                    try:
                        pts = np.asarray(poly, dtype=float)
                        if pts.ndim == 2 and pts.shape[0] >= 2:
                            det_boxes.append((
                                float(pts[:, 0].min()),
                                float(pts[:, 1].min()),
                                float(pts[:, 0].max()),
                                float(pts[:, 1].max()),
                            ))
                    except Exception:
                        pass
            elif isinstance(res, list):
                # Legacy PaddleOCR 2.x list-of-lines format: [[poly, (text, conf)], ...]
                for entry in res:
                    if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                        continue
                    poly, rec = entry[0], entry[1]
                    if isinstance(rec, (list, tuple)) and len(rec) >= 2:
                        cleaned = str(rec[0] or "").strip()
                        score = float(rec[1] or 0.0)
                        if cleaned:
                            lines.append(OcrLineResult(text=cleaned, confidence=score))
                    try:
                        pts = np.asarray(poly, dtype=float)
                        if pts.ndim == 2 and pts.shape[0] >= 2:
                            det_boxes.append((
                                float(pts[:, 0].min()),
                                float(pts[:, 1].min()),
                                float(pts[:, 0].max()),
                                float(pts[:, 1].max()),
                            ))
                    except Exception:
                        pass

        union_bbox: Optional[Tuple[float, float, float, float]] = None
        if det_boxes:
            union_bbox = (
                min(b[0] for b in det_boxes),
                min(b[1] for b in det_boxes),
                max(b[2] for b in det_boxes),
                max(b[3] for b in det_boxes),
            )
        return lines, union_bbox

    def recognize_image(
        self,
        image_path: Path,
        crop_bbox: Optional[Tuple[float, float, float, float]] = None,
        crop_output_path: Optional[Path] = None,
    ) -> OcrInferenceResult:
        """Run genuine PaddleOCR detection + recognition on an image or target crop.

        Coordinates are used internally only for preparing crops; they are never
        returned as final annotation labels.
        """
        self.ensure_initialized()
        img_rgb = self._load_rgb_image(image_path)

        crop_source = "full_image"
        crop_saved: Optional[str] = None
        infer_img = img_rgb

        if crop_bbox is not None:
            infer_img = self._crop_with_padding(img_rgb, crop_bbox, pad_ratio=0.06)
            crop_source = "sam3_region"
            if crop_output_path is not None:
                crop_output_path.parent.mkdir(parents=True, exist_ok=True)
                infer_img.save(crop_output_path, format="JPEG", quality=95)
                crop_saved = str(crop_output_path)

        lines, union_bbox = self._run_predict(infer_img)

        if crop_bbox is None and union_bbox is not None and crop_output_path is not None:
            text_crop = self._crop_with_padding(img_rgb, union_bbox, pad_ratio=0.08)
            crop_output_path.parent.mkdir(parents=True, exist_ok=True)
            text_crop.save(crop_output_path, format="JPEG", quality=95)
            crop_saved = str(crop_output_path)
            crop_source = "paddle_det"

        combined_text = " ".join(line.text for line in lines).strip()
        avg_conf = (
            round(sum(line.confidence for line in lines) / len(lines), 4)
            if lines
            else 0.0
        )

        return OcrInferenceResult(
            text=combined_text,
            confidence=avg_conf,
            lines=lines,
            engine_name="PaddleOCR",
            model_version=self._model_version,
            device=self._device,
            crop_source=crop_source,
            crop_saved_path=crop_saved,
        )


def get_ocr_service() -> Any:
    """Return the configured OCR service singleton (local PaddleOCR or MaaS)."""
    settings = get_settings()
    if (settings.ocr_backend or "local").strip().lower() == "maas":
        from app.ocr.maas_service import MaasOcrService

        return MaasOcrService.get_instance()
    return PaddleOcrService.get_instance()

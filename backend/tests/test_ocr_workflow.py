"""Integration and unit tests for the DataNexus PaddleOCR annotation workflow."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import pytest

from app.workers.sync_worker.transfer import validate_xanylabeling_schema


def test_validate_xanylabeling_schema_ocr_text_only():
    payload = {
        "version": "2.4.0",
        "flags": {"task_type": "OCR", "text": "MH02AB1234"},
        "shapes": [],
        "imagePath": "plate.jpg",
        "imageWidth": 320,
        "imageHeight": 100,
    }
    valid, err = validate_xanylabeling_schema(payload, task_type="OCR")
    assert valid is True, f"Expected valid text-only OCR payload, got: {err}"


def test_paddleocr_real_inference_on_plate_image(tmp_path: Path):
    """Verify genuine PaddleOCR detection + recognition on an alphanumeric plate image."""
    try:
        import paddleocr  # noqa: F401
    except ImportError:
        pytest.skip("paddleocr not installed in this Python environment")

    from app.ocr.service import PaddleOcrService

    img_path = tmp_path / "plate_test.jpg"
    img = Image.new("RGB", (480, 140), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 56)
    except Exception:
        font = ImageFont.load_default()
    draw.rectangle([10, 10, 470, 130], outline=(20, 20, 20), width=4)
    draw.text((40, 38), "MH02AB1234", fill=(10, 10, 10), font=font)
    img.save(img_path, format="JPEG", quality=95)

    crop_path = tmp_path / "plate_crop.jpg"
    svc = PaddleOcrService.get_instance()
    res = svc.recognize_image(img_path, crop_output_path=crop_path)

    assert res.engine_name == "PaddleOCR"
    assert res.text, "Expected PaddleOCR to recognize text from the plate image"
    normalized = "".join(ch for ch in res.text.upper() if ch.isalnum())
    assert "MH02" in normalized or "1234" in normalized, f"Unexpected OCR text: {res.text!r}"
    assert res.confidence > 0.0
    assert crop_path.exists()

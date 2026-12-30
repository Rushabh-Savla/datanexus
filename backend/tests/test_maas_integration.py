"""Unit tests for MaaS SAM 3 and MaaS PaddleOCR-VL-1.5 adapters."""

from __future__ import annotations

import base64
import zlib
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from app.curation.filtering.sam3_maas import Sam3MaasVerifier
from app.ocr.maas_service import MaasOcrService


def _make_test_image(tmp_path: Path, size=(64, 48)) -> Path:
    p = tmp_path / "sample.png"
    Image.new("RGB", size, color=(200, 30, 30)).save(p, format="PNG")
    return p


def test_sam3_maas_infer_concept_decodes_boxes_and_zlib_masks(monkeypatch, tmp_path: Path):
    img_path = _make_test_image(tmp_path, size=(64, 48))
    mask_arr = np.zeros((1, 48, 64), dtype=np.bool_)
    mask_arr[0, 10:20, 5:25] = True
    compressed = base64.b64encode(zlib.compress(mask_arr.tobytes(), level=1)).decode("ascii")

    calls = {"count": 0}

    def fake_post(self, url, json=None, **kwargs):
        calls["count"] += 1
        assert url == "http://maas.test:8001/v1/datanexus/infer"
        assert "data:image" not in json["image_b64"]
        assert json["concepts"] == ["number plate"]
        if calls["count"] == 1:
            return httpx.Response(503, request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={
                "image_size": [64, 48],
                "results": {
                    "number plate": {
                        "scores": [0.91],
                        "boxes": [[5.0, 10.0, 25.0, 20.0]],
                        "masks": {"shape": [1, 48, 64], "dtype": "bool", "data_b64": compressed},
                        "max_score": 0.91,
                    }
                },
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    monkeypatch.setattr("time.sleep", lambda *_: None)

    verifier = Sam3MaasVerifier(base_url="http://maas.test:8001", max_retries=2)
    state = verifier._processor.set_image(verifier._load_pil(img_path))
    res = verifier.infer_concept(state, "number plate", need_masks=True, need_boxes=True)

    assert calls["count"] == 2
    assert res["max_score"] == pytest.approx(0.91)
    assert res["image_size"] == (64, 48)
    assert res["boxes"].shape == (1, 4)
    assert res["masks"].shape == (1, 48, 64)
    assert bool(res["masks"][0, 12, 10]) is True


def test_maas_ocr_service_ocr_and_error_envelope(monkeypatch, tmp_path: Path):
    img_path = _make_test_image(tmp_path, size=(100, 50))
    svc = MaasOcrService()
    svc._endpoint = "http://maas.test:8001/v1/predict"
    svc._api_key = "secret-tok"
    svc._max_retries = 2

    def fake_post_ok(self, url, json=None, headers=None, **kwargs):
        assert url == "http://maas.test:8001/v1/predict"
        assert headers["Token"] == "secret-tok"
        assert json["model"] == "paddleocr_vl_1_5"
        assert json["params"]["current_task"] == "ocr"
        return httpx.Response(
            200,
            json={"success": True, "data": {"shapes": [], "description": "MH 12 AB 1234"}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post_ok)
    res = svc.recognize_image(img_path, crop_bbox=(10.0, 10.0, 80.0, 40.0))
    assert res.text == "MH 12 AB 1234"
    assert res.confidence is None
    assert res.crop_source == "sam3_region"
    assert res.engine_name == "PaddleOCR-VL-1.5-MaaS"

    def fake_post_err(self, url, json=None, headers=None, **kwargs):
        return httpx.Response(
            200,
            json={"success": False, "error": {"code": "MODEL_NOT_FOUND", "message": "not loaded"}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post_err)
    with pytest.raises(RuntimeError, match="MODEL_NOT_FOUND"):
        svc.recognize_image(img_path)

"""Idempotent PaddleOCR processing pipeline for OCR projects and datasets."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.annotation.models import Dataset, DatasetFile
from app.core.config import get_settings
from app.curation.connectors.nas.base import join_relpath, open_client
from app.curation.db.models.asset import Asset
from app.curation.db.models.job import Job
from app.curation.domain.nas_video_sequence import catalog_asset_id
from app.curation.services.nas_config_service import get_active_storage_params
from app.curation.services.threshold_utils import (
    resolve_job_relevance_threshold,
    resolve_ocr_confidence_threshold,
)
from app.ocr.models import OcrAnnotation
from app.ocr.service import OcrInferenceResult, get_ocr_service
from app.project.models import AiPrediction, Project

logger = logging.getLogger(__name__)


def _extract_internal_sam3_regions(
    db: Session,
    asset: Optional[Asset],
    project_id: uuid.UUID,
    sam3_conf_threshold: float = 0.0,
) -> List[Tuple[Tuple[float, float, float, float], float]]:
    """Look up all internal SAM3.1 target regions meeting sam3_conf_threshold.

    Returns list of ((x0, y0, x1, y1), sam3_confidence) ordered by confidence DESC.
    Coordinates are used strictly internally to crop target regions (e.g.
    number plates) and are never emitted as OCR annotation labels.
    """
    if asset is None:
        return []

    regions: List[Tuple[Tuple[float, float, float, float], float]] = []
    preds = (
        db.query(AiPrediction)
        .filter(
            AiPrediction.project_id == project_id,
            AiPrediction.asset_id == asset.id,
        )
        .order_by(AiPrediction.confidence.desc(), AiPrediction.created_at.desc())
        .all()
    )
    for pred in preds:
        conf = float(pred.confidence or 0.0)
        if conf < sam3_conf_threshold:
            continue
        if isinstance(pred.bbox_xyxy, list) and len(pred.bbox_xyxy) >= 4:
            try:
                bbox = (
                    float(pred.bbox_xyxy[0]),
                    float(pred.bbox_xyxy[1]),
                    float(pred.bbox_xyxy[2]),
                    float(pred.bbox_xyxy[3]),
                )
                regions.append((bbox, conf))
            except (TypeError, ValueError):
                continue
    if regions:
        return regions

    from app.curation.storage.ram_buffer import resolve_ram_staging_root
    ram_root = resolve_ram_staging_root(get_settings())
    json_candidates = [
        ram_root / "sam3_annotations" / str(asset.job_id) / f"{asset.id}.json",
        get_settings().work_root / "_shared_cache" / "sam3_annotations" / str(asset.job_id) / f"{asset.id}.json",
    ]
    if asset.annotation_nas_path and Path(str(asset.annotation_nas_path)).exists():
        json_candidates.append(Path(str(asset.annotation_nas_path)))

    for cache_json in json_candidates:
        if not cache_json.exists():
            continue
        try:
            payload = json.loads(cache_json.read_text(encoding="utf-8"))
            internal_regions = (payload.get("flags") or {}).get("internal_ocr_regions") or []
            for reg in internal_regions:
                bbox = reg.get("bbox")
                score = float(reg.get("sam3_confidence") or 0.0)
                if isinstance(bbox, list) and len(bbox) >= 4 and score >= sam3_conf_threshold:
                    regions.append(((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])), score))
            shapes = payload.get("shapes") or []
            for s in shapes:
                pts = s.get("points") or []
                if len(pts) < 2:
                    continue
                score = float(s.get("score") or 0.0)
                if score < sam3_conf_threshold:
                    continue
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                regions.append(((min(xs), min(ys), max(xs), max(ys)), score))
            if regions:
                regions.sort(key=lambda r: r[1], reverse=True)
                return regions
        except Exception:
            pass
    return regions


def _resolve_local_image_for_file(
    dataset: Dataset,
    df: DatasetFile,
    staging_dir: Path,
) -> Optional[Path]:
    """Locate an image on local dataset mount or download it from NAS into staging."""
    rel = (df.normalized_path or "").lstrip("/")
    candidates = [
        Path("/data") / dataset.remote_path / rel,
        Path("/data/datasets") / dataset.name / rel,
        Path("/tmp/nas_annotation_mock/data/datasets") / dataset.name / rel,
    ]
    for c in candidates:
        if c.exists() and c.is_file() and c.stat().st_size > 0:
            return c

    params = get_active_storage_params()
    if params:
        remote_file = join_relpath(dataset.remote_path, rel)
        local_dst = staging_dir / df.basename
        local_dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open_client(params) as client:
                if client.exists(remote_file):
                    client.download(remote_file, local_dst)
                    if local_dst.exists() and local_dst.stat().st_size > 0:
                        return local_dst
        except Exception as exc:
            logger.warning("Failed to download %s from NAS for OCR: %s", remote_file, exc)
    return None


def process_dataset_files_with_paddleocr(
    db: Session,
    project: Project,
    dataset: Dataset,
    dataset_files: Optional[List[DatasetFile]] = None,
    *,
    force_retry: bool = False,
) -> Dict[str, Any]:
    """Run PaddleOCR idempotently on image files belonging to an OCR project dataset."""
    if dataset_files is None:
        dataset_files = (
            db.query(DatasetFile)
            .filter(
                DatasetFile.dataset_id == dataset.id,
                DatasetFile.category == "IMAGE",
                DatasetFile.file_state == "ELIGIBLE",
            )
            .order_by(DatasetFile.id)
            .all()
        )

    import shutil
    from app.curation.storage.ram_buffer import assert_ram_tmpfs, resolve_ram_staging_root

    ocr_service = get_ocr_service()
    ram_root = resolve_ram_staging_root(get_settings())
    assert_ram_tmpfs(ram_root, get_settings())
    staging_dir = ram_root / "_ocr_staging" / f"dataset_{dataset.id}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    crops_local_dir = Path("/data") / dataset.remote_path / "ocr_crops"
    crops_local_dir.mkdir(parents=True, exist_ok=True)
    nas_params = get_active_storage_params()

    processed = 0
    completed = 0
    failed = 0
    skipped = 0

    try:
        return _run_ocr_loop(
            db=db,
            project=project,
            dataset=dataset,
            dataset_files=dataset_files,
            force_retry=force_retry,
            ocr_service=ocr_service,
            staging_dir=staging_dir,
            crops_local_dir=crops_local_dir,
            nas_params=nas_params,
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _run_ocr_loop(
    *,
    db: Session,
    project: Project,
    dataset: Dataset,
    dataset_files: List[DatasetFile],
    force_retry: bool,
    ocr_service: Any,
    staging_dir: Path,
    crops_local_dir: Path,
    nas_params: Any,
) -> Dict[str, Any]:
    processed = 0
    completed = 0
    failed = 0
    skipped = 0

    for df in dataset_files:
        existing = (
            db.query(OcrAnnotation)
            .filter(
                OcrAnnotation.project_id == project.id,
                OcrAnnotation.dataset_file_id == df.id,
            )
            .first()
        )
        if existing and existing.ocr_status == "COMPLETED" and not force_retry:
            skipped += 1
            continue

        asset_uuid = catalog_asset_id(df.basename)
        asset = db.get(Asset, asset_uuid) if asset_uuid else None
        job_obj = db.get(Job, asset.job_id) if (asset and asset.job_id) else None
        job_cfg = getattr(job_obj, "config", None) if job_obj else None

        sam3_conf_threshold = resolve_job_relevance_threshold(
            job_cfg, project.ai_config, default=0.30
        )
        ocr_conf_threshold = resolve_ocr_confidence_threshold(
            job_cfg, project.ai_config, default=0.50
        )

        if existing is None:
            record = OcrAnnotation(
                project_id=project.id,
                job_id=asset.job_id if asset else None,
                asset_id=asset.id if asset else None,
                dataset_id=dataset.id,
                dataset_file_id=df.id,
                original_image_path=df.normalized_path,
                ocr_status="PROCESSING",
                annotation_status="PENDING",
                review_status="PENDING",
                processing_started_at=datetime.now(timezone.utc),
            )
            db.add(record)
            db.flush()
        else:
            record = existing
            record.ocr_status = "PROCESSING"
            record.ocr_error = None
            record.processing_started_at = datetime.now(timezone.utc)
            db.flush()

        processed += 1
        local_img = _resolve_local_image_for_file(dataset, df, staging_dir)
        if local_img is None:
            record.ocr_status = "FAILED"
            record.ocr_error = f"Source image could not be located: {df.normalized_path}"
            record.processing_completed_at = datetime.now(timezone.utc)
            failed += 1
            db.commit()
            continue

        sam3_regions = _extract_internal_sam3_regions(
            db, asset, project.id, sam3_conf_threshold=sam3_conf_threshold
        )
        crop_filename = f"{Path(df.basename).stem}_crop.jpg"
        crop_local_path = crops_local_dir / crop_filename

        try:
            candidates: List[Dict[str, Any]] = []
            if sam3_regions:
                for r_idx, (bbox, sam3_score) in enumerate(sam3_regions):
                    cand_crop_path = crops_local_dir / f"{Path(df.basename).stem}_cand_{r_idx}.jpg"
                    r_res = ocr_service.recognize_image(
                        local_img,
                        crop_bbox=bbox,
                        crop_output_path=cand_crop_path,
                    )
                    conf_ok = True if r_res.confidence is None else (r_res.confidence >= ocr_conf_threshold)
                    passed_both = (
                        sam3_score >= sam3_conf_threshold
                        and conf_ok
                        and bool(r_res.text.strip())
                    )
                    candidates.append({
                        "result": r_res,
                        "sam3_confidence": round(sam3_score, 4),
                        "ocr_confidence": round(r_res.confidence, 4) if r_res.confidence is not None else None,
                        "text": r_res.text,
                        "bbox": list(bbox),
                        "passed_both": passed_both,
                        "crop_path": cand_crop_path,
                    })
            else:
                full_res = ocr_service.recognize_image(
                    local_img,
                    crop_bbox=None,
                    crop_output_path=crop_local_path,
                )
                full_conf_ok = True if full_res.confidence is None else (full_res.confidence >= ocr_conf_threshold)
                candidates.append({
                    "result": full_res,
                    "sam3_confidence": None,
                    "ocr_confidence": round(full_res.confidence, 4) if full_res.confidence is not None else None,
                    "text": full_res.text,
                    "passed_both": (
                        full_conf_ok
                        and bool(full_res.text.strip())
                    ),
                    "crop_path": crop_local_path if full_res.crop_saved_path else None,
                })

            matching = [c for c in candidates if c["passed_both"]]
            if matching:
                matching.sort(key=lambda c: (
                    round((c.get("bbox") or [0, 0, 0, 0])[1] / 20.0),
                    (c.get("bbox") or [0, 0, 0, 0])[0],
                ))
                best = max(matching, key=lambda c: (c["ocr_confidence"] if c["ocr_confidence"] is not None else (c["sam3_confidence"] or 0.0)))
                combined_text = "\n".join(str(c["text"]).strip() for c in matching if str(c["text"]).strip())
            else:
                non_empty = [c for c in candidates if str(c["text"] or "").strip()]
                pool = non_empty if non_empty else candidates
                best = max(pool, key=lambda c: (c["ocr_confidence"] if c["ocr_confidence"] is not None else (c["sam3_confidence"] or 0.0)))
                combined_text = str(best["result"].text or "").strip()

            res: OcrInferenceResult = best["result"]
            # Copy winning candidate crop to canonical crop_local_path and clean up temp candidate crops
            winning_crop = best.get("crop_path")
            if winning_crop and Path(winning_crop).exists():
                if Path(winning_crop) != crop_local_path:
                    crop_local_path.write_bytes(Path(winning_crop).read_bytes())
                res.crop_saved_path = str(crop_local_path)
            for c in candidates:
                cp = c.get("crop_path")
                if cp and Path(cp) != crop_local_path and Path(cp).exists():
                    Path(cp).unlink(missing_ok=True)

            crop_rel_path: Optional[str] = None
            if res.crop_saved_path and Path(res.crop_saved_path).exists():
                crop_rel_path = f"ocr_crops/{crop_filename}"
                if nas_params and dataset.remote_path:
                    try:
                        with open_client(nas_params) as client:
                            client.upload(
                                Path(res.crop_saved_path),
                                join_relpath(dataset.remote_path, crop_rel_path),
                            )
                    except Exception as nas_exc:
                        logger.warning("Could not upload OCR crop to NAS: %s", nas_exc)

            record.raw_prediction = combined_text
            record.confidence = res.confidence
            record.ocr_crop_path = crop_rel_path
            record.ocr_status = "COMPLETED"
            record.ocr_error = (
                None
                if best["passed_both"]
                else (
                    f"Best OCR confidence ({res.confidence:.2f}) below threshold ({ocr_conf_threshold:.2f})"
                    if (res.text.strip() and res.confidence is not None)
                    else "No text recognized above confidence threshold"
                )
            )
            record.engine_name = res.engine_name
            record.model_version = res.model_version
            record.processing_completed_at = datetime.now(timezone.utc)
            record.ocr_metadata = {
                "crop_source": res.crop_source,
                "device": res.device,
                "sam3_conf_threshold": sam3_conf_threshold,
                "ocr_conf_threshold": ocr_conf_threshold,
                "sam3_confidence": best.get("sam3_confidence"),
                "passed_both_thresholds": best["passed_both"],
                "candidates_evaluated": len(candidates),
                "candidates": [
                    {
                        "text": c["text"],
                        "sam3_confidence": c["sam3_confidence"],
                        "ocr_confidence": c["ocr_confidence"],
                        "passed_both": c["passed_both"],
                    }
                    for c in candidates
                ],
                "line_count": len(res.lines),
                "lines": [{"text": l.text, "confidence": l.confidence} for l in res.lines],
            }

            history = list(record.history or [])
            history.append({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "actor": "PaddleOCR",
                "action": "OCR_INFERENCE",
                "new_text": res.text,
                "confidence": res.confidence,
            })
            record.history = history

            # Write clean text-only OCR label JSON (no geometric coordinates or X-AnyLabeling shapes)
            try:
                ocr_shapes = []
                for c in (matching or [best]):
                    b = c.get("bbox")
                    if b and len(b) == 4 and str(c.get("text") or "").strip():
                        ocr_shapes.append({
                            "label": "text",
                            "score": c.get("sam3_confidence"),
                            "points": [[b[0], b[1]], [b[2], b[3]]],
                            "group_id": None,
                            "description": str(c["text"]).strip(),
                            "difficult": False,
                            "shape_type": "rectangle",
                            "flags": {},
                            "attributes": {},
                        })
                with Image.open(local_img) as _im:
                    _w, _h = _im.size
                ocr_label_payload = {
                    "version": "4.3.4",
                    "flags": {},
                    "checked": False,
                    "shapes": ocr_shapes,
                    "imagePath": df.basename,
                    "imageData": None,
                    "imageHeight": _h,
                    "imageWidth": _w,
                    "description": combined_text,
                    "task_type": "OCR",
                    "text": combined_text,
                    "confidence": round(float(res.confidence), 4) if res.confidence is not None else None,
                    "engine": res.engine_name,
                }
                sidecar_path = Path("/data") / dataset.remote_path / Path(df.normalized_path).with_suffix(".json")
                sidecar_path.parent.mkdir(parents=True, exist_ok=True)
                sidecar_path.write_text(json.dumps(ocr_label_payload, indent=2), encoding="utf-8")
                if nas_params and asset and asset.annotation_nas_path and str(asset.annotation_nas_path).startswith("nas://"):
                    try:
                        remote_ann = str(asset.annotation_nas_path)[6:]
                        with open_client(nas_params) as client:
                            client.upload(sidecar_path, remote_ann)
                    except Exception as nas_ann_exc:
                        logger.debug("Could not update remote OCR label JSON %s: %s", asset.annotation_nas_path, nas_ann_exc)
            except Exception as sidecar_exc:
                logger.debug("Could not write OCR label JSON for %s: %s", df.basename, sidecar_exc)

            completed += 1
            db.commit()
        except Exception as exc:
            logger.exception("PaddleOCR inference failed for file %s (dataset %s)", df.basename, dataset.id)
            record.ocr_status = "FAILED"
            record.ocr_error = str(exc)
            record.processing_completed_at = datetime.now(timezone.utc)
            failed += 1
            db.commit()

    return {
        "status": "ok",
        "project_id": str(project.id),
        "dataset_id": dataset.id,
        "processed": processed,
        "completed": completed,
        "failed": failed,
        "skipped": skipped,
    }

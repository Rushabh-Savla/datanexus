"""FastAPI endpoints for OCR processing, annotation workspace, and crop serving."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.annotation.database import get_db
from app.annotation.dependencies import get_current_user, require_role
from app.annotation.models import (
    AnnotationSubmission,
    Assignment,
    AssignmentItem,
    AuditEvent,
    Dataset,
    DatasetFile,
    User,
)
from app.curation.domain.nas_video_sequence import catalog_asset_id
from app.ocr.models import OcrAnnotation
from app.ocr.schemas import (
    OcrAssignmentItemOut,
    OcrProcessRequest,
    OcrProcessResponse,
    OcrSubmitRequest,
    OcrSubmitResponse,
)
from app.project.models import Project

router = APIRouter(prefix="/api/v1/ocr", tags=["OCR Annotation"])


def _build_text_only_ocr_payload(
    *,
    filename: str,
    transcription: str,
    raw_prediction: Optional[str],
    confidence: Optional[float],
    is_unreadable: bool,
    is_manually_corrected: bool,
    engine_name: str,
    model_version: Optional[str],
) -> dict:
    """Build a strictly text-only OCR submission payload (no geometric shapes)."""
    return {
        "task_type": "OCR",
        "label": transcription,
        "text": transcription,
        "raw_prediction": raw_prediction,
        "confidence": confidence,
        "unreadable": is_unreadable,
        "manually_corrected": is_manually_corrected,
        "engine": engine_name,
        "model_version": model_version,
    }


@router.post("/projects/{project_id}/process", response_model=OcrProcessResponse)
def trigger_project_ocr_processing(
    project_id: uuid.UUID,
    req: OcrProcessRequest = OcrProcessRequest(),
    current_user: User = Depends(require_role(["ADMIN", "SUPER_ADMIN"])),
    db: Session = Depends(get_db),
):
    """Queue background PaddleOCR processing for all datasets in an OCR project."""
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    if (project.task_type or "").upper().strip() not in ("OCR", "TEXT_RECOGNITION"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OCR processing is only available for OCR projects",
        )

    from app.curation.tasks.filtering_tasks import process_project_ocr_task

    task = process_project_ocr_task.delay(str(project_id), force_retry=req.force_retry)
    return OcrProcessResponse(
        status="queued",
        task_id=str(task.id),
        message="PaddleOCR processing queued.",
    )


@router.get("/assignments/{assignment_id}/items", response_model=List[OcrAssignmentItemOut])
def get_ocr_assignment_items(
    assignment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all items in an OCR assignment along with PaddleOCR predictions and review state."""
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this assignment")

    dataset = db.get(Dataset, assignment.dataset_id)
    project_id = dataset.project_id if dataset else None

    rows = (
        db.query(AssignmentItem, DatasetFile)
        .join(DatasetFile, DatasetFile.id == AssignmentItem.file_id)
        .filter(AssignmentItem.assignment_id == assignment_id)
        .order_by(AssignmentItem.ordinal)
        .all()
    )

    file_ids = [df.id for _, df in rows]
    ocr_map: dict[int, OcrAnnotation] = {}
    if file_ids and project_id:
        ocr_records = (
            db.query(OcrAnnotation)
            .filter(
                OcrAnnotation.project_id == project_id,
                OcrAnnotation.dataset_file_id.in_(file_ids),
            )
            .all()
        )
        for rec in ocr_records:
            if rec.dataset_file_id is not None:
                ocr_map[rec.dataset_file_id] = rec

    out: List[OcrAssignmentItemOut] = []
    for item, df in rows:
        ocr = ocr_map.get(df.id)
        raw_pred = ocr.raw_prediction if ocr else None
        final_txt = ocr.final_transcription if ocr else None
        effective = (
            final_txt
            if final_txt is not None
            else (raw_pred or "")
        )
        out.append(
            OcrAssignmentItemOut(
                ocr_id=ocr.id if ocr else None,
                assignment_id=assignment.id,
                assignment_item_id=item.id,
                file_id=df.id,
                ordinal=item.ordinal,
                filename=df.basename,
                normalized_path=df.normalized_path,
                item_state=item.item_state,
                item_error=item.error,
                original_image_url=f"/api/v1/annotation/assignments/{assignment.id}/images/{df.id}",
                crop_image_url=(
                    f"/api/v1/ocr/items/{ocr.id}/crop"
                    if (ocr and ocr.ocr_crop_path)
                    else None
                ),
                raw_prediction=raw_pred,
                final_transcription=final_txt,
                effective_transcription=effective,
                confidence=ocr.confidence if ocr else None,
                ocr_status=ocr.ocr_status if ocr else "PENDING",
                ocr_error=ocr.ocr_error if ocr else None,
                annotation_status=ocr.annotation_status if ocr else "PENDING",
                is_unreadable=ocr.is_unreadable if ocr else False,
                is_manually_corrected=ocr.is_manually_corrected if ocr else False,
                review_status=ocr.review_status if ocr else "PENDING",
                review_comment=ocr.review_comment if ocr else item.error,
                engine_name=ocr.engine_name if ocr else "PaddleOCR",
                model_version=ocr.model_version if ocr else None,
                history=list(ocr.history or []) if ocr else [],
                updated_at=ocr.updated_at if ocr else item.updated_at,
            )
        )
    return out


@router.get("/items/{ocr_id}/crop")
def get_ocr_crop_image(
    ocr_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Serve the derived OCR text-region crop image."""
    ocr = db.get(OcrAnnotation, ocr_id)
    if not ocr or not ocr.ocr_crop_path or not ocr.dataset_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OCR crop not found")

    if current_user.role == "ANNOTATOR" and ocr.assigned_annotator_id not in (None, current_user.id):
        # Verify via Assignment if assigned_annotator_id wasn't backfilled
        if ocr.assignment_item_id:
            ai = db.get(AssignmentItem, ocr.assignment_item_id)
            asgn = db.get(Assignment, ai.assignment_id) if ai else None
            if not asgn or asgn.annotator_id != current_user.id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    dataset = db.get(Dataset, ocr.dataset_id)
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found")

    rel = ocr.ocr_crop_path.lstrip("/")
    candidates = [
        Path("/data") / dataset.remote_path / rel,
        Path("/data/datasets") / dataset.name / rel,
        Path("/tmp/nas_annotation_mock/data/datasets") / dataset.name / rel,
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return FileResponse(p, media_type="image/jpeg")

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OCR crop file missing on storage")


@router.post("/assignments/{assignment_id}/items/{file_id}/submit", response_model=OcrSubmitResponse)
def submit_ocr_annotation(
    assignment_id: int,
    file_id: int,
    req: OcrSubmitRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Confirm, manually correct, or mark unreadable an OCR-assigned image."""
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot submit for another annotator")

    item = (
        db.query(AssignmentItem)
        .filter(
            AssignmentItem.assignment_id == assignment_id,
            AssignmentItem.file_id == file_id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment item not found")

    if (item.item_state or "").upper() in ("VERIFIED_COMPLETE", "COMPLETED", "DUMPED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Item is already finalized ({item.item_state})",
        )

    dataset = db.get(Dataset, assignment.dataset_id)
    df = db.get(DatasetFile, file_id)
    if not dataset or not df or not dataset.project_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project dataset file not found")

    action = (req.action or "").strip().lower()
    if action not in ("confirm", "correct", "unreadable"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="action must be 'confirm', 'correct', or 'unreadable'",
        )

    ocr = (
        db.query(OcrAnnotation)
        .filter(
            OcrAnnotation.project_id == dataset.project_id,
            OcrAnnotation.dataset_file_id == file_id,
        )
        .first()
    )
    if ocr is None:
        asset_uuid = catalog_asset_id(df.basename)
        ocr = OcrAnnotation(
            project_id=dataset.project_id,
            asset_id=asset_uuid,
            dataset_id=dataset.id,
            dataset_file_id=df.id,
            assignment_item_id=item.id,
            original_image_path=df.normalized_path,
            ocr_status="COMPLETED",
        )
        db.add(ocr)
        db.flush()

    prev_text = ocr.final_transcription if ocr.final_transcription is not None else ocr.raw_prediction
    is_unreadable = action == "unreadable"
    if is_unreadable:
        final_text = ""
        is_corrected = False
        ann_status = "UNREADABLE"
    elif action == "confirm":
        final_text = (req.transcription if req.transcription is not None else (ocr.raw_prediction or "")).strip()
        if not final_text:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot confirm an empty transcription. Provide text or mark as unreadable.",
            )
        is_corrected = final_text != (ocr.raw_prediction or "").strip()
        ann_status = "CORRECTED" if is_corrected else "CONFIRMED"
    else:
        final_text = (req.transcription or "").strip()
        if not final_text:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Corrected transcription cannot be empty. Use 'unreadable' if text cannot be read.",
            )
        is_corrected = final_text != (ocr.raw_prediction or "").strip()
        ann_status = "CORRECTED" if is_corrected else "CONFIRMED"

    now = datetime.now(timezone.utc)
    ocr.assignment_item_id = item.id
    ocr.assigned_annotator_id = assignment.annotator_id
    ocr.final_transcription = final_text
    ocr.is_unreadable = is_unreadable
    ocr.is_manually_corrected = is_corrected
    ocr.annotation_status = ann_status
    ocr.review_status = "PENDING"
    ocr.annotated_at = now

    history = list(ocr.history or [])
    history.append({
        "timestamp": now.isoformat(),
        "actor_id": current_user.id,
        "actor_username": current_user.username,
        "action": f"ANNOTATOR_{action.upper()}",
        "previous_text": prev_text,
        "new_text": final_text,
        "comment": req.comment,
    })
    ocr.history = history

    payload = _build_text_only_ocr_payload(
        filename=df.basename,
        transcription=final_text,
        raw_prediction=ocr.raw_prediction,
        confidence=ocr.confidence,
        is_unreadable=is_unreadable,
        is_manually_corrected=is_corrected,
        engine_name=ocr.engine_name,
        model_version=ocr.model_version,
    )
    raw_json_str = json.dumps(payload, indent=2)
    content_hash = hashlib.sha256(raw_json_str.encode("utf-8")).hexdigest()
    idempotency_key = f"ocr-{assignment.id}-{file_id}-{now.timestamp()}"

    sub = AnnotationSubmission(
        assignment_id=assignment.id,
        file_id=file_id,
        annotator_id=current_user.id,
        ownership_generation=assignment.lease_generation,
        idempotency_key=idempotency_key,
        content_hash=content_hash,
        raw_content=raw_json_str,
        validation_state="VALID",
        error=None,
    )
    db.add(sub)
    db.flush()

    was_rejected = (item.item_state or "").upper() == "REJECTED"
    item.item_state = "RE_SUBMITTED" if was_rejected else "SUBMITTED"
    item.error = None
    item.updated_at = now

    db.add(
        AuditEvent(
            user_id=current_user.id,
            action="OCR_ANNOTATION_SUBMITTED",
            resource_type="assignment_item",
            resource_id=str(item.id),
            details={
                "assignment_id": assignment.id,
                "file_id": file_id,
                "ocr_id": str(ocr.id),
                "action": action,
                "is_unreadable": is_unreadable,
                "is_manually_corrected": is_corrected,
            },
        )
    )
    db.commit()

    return OcrSubmitResponse(
        status="ok",
        ocr_id=ocr.id,
        assignment_item_id=item.id,
        item_state=item.item_state,
        annotation_status=ocr.annotation_status,
        raw_prediction=ocr.raw_prediction,
        final_transcription=ocr.final_transcription,
        is_unreadable=ocr.is_unreadable,
        is_manually_corrected=ocr.is_manually_corrected,
        submission_id=sub.id,
    )

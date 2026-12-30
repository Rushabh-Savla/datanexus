"""Additive v2 contract: exact payload receipts; legacy aggregate receipts remain v1."""
import hashlib
import json
import math
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.annotation.database import get_db
from app.annotation.dependencies import get_current_user
from app.annotation.models import Assignment, AssignmentItem, AnnotationSubmission, SubmissionOperation, SyncJob, User
from app.annotation.progress import ACTIVE_ASSIGNMENTS, FINAL_STATES, WORK_STATES, record_first_submission
from app.annotation.config import settings
from app.workers.sync_worker.transfer import validate_xanylabeling_schema

router = APIRouter(prefix="/submissions/revisions", tags=["Exact annotation revisions"])


def work_round(assignment, queue):
    return f"{assignment.id}:{assignment.lease_generation}:{queue}"


class RevisionItem(BaseModel):
    model_config = {"extra": "forbid"}
    operation_id: UUID
    client_revision_id: UUID
    file_id: int = Field(gt=0)
    queue: Literal["original", "rework"]
    work_round_id: str = Field(max_length=100)
    base_revision_id: int | None = Field(default=None, gt=0)
    submitted_payload_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    annotation_utf8: str = Field(max_length=8 * 1024 * 1024)

    @field_validator("annotation_utf8")
    @classmethod
    def valid_utf8(cls, value):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Annotation must be valid UTF-8") from None
        return value


class RevisionBatch(BaseModel):
    model_config = {"extra": "forbid"}
    assignment_id: int = Field(gt=0)
    ownership_generation: int = Field(gt=0)
    items: list[RevisionItem] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def unique_items(self):
        if len({i.operation_id for i in self.items}) != len(self.items) or len({i.file_id for i in self.items}) != len(self.items):
            raise ValueError("Each operation and image may occur only once per batch")
        return self


class ReconcileRequest(BaseModel):
    operation_ids: list[UUID] = Field(min_length=1, max_length=50)


async def read_batch(request: Request):
    """Bound allocation before parsing JSON, including chunked requests."""
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 16 * 1024 * 1024:
            raise HTTPException(413, "Revision batch exceeds 16 MiB; use smaller batches")
    try:
        return RevisionBatch.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid revision batch; check fields, unique IDs and UTF-8 content") from None


@router.post("/reconcile")
def reconcile(req: ReconcileRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Query by submitting identity: another account cannot discover a receipt.
    operations = {o.operation_id: o for o in db.scalars(select(SubmissionOperation).where(
        SubmissionOperation.operation_id.in_([str(i) for i in req.operation_ids]),
        SubmissionOperation.annotator_id == user.id,
    ))}
    receipts = [operations[str(i)].receipt if str(i) in operations else {"operation_id": str(i), "status": "unknown"}
                for i in req.operation_ids]
    ids = {r["server_revision_id"] for r in receipts if r.get("status") in {"stored_exact", "duplicate_exact"}}
    jobs = db.scalars(select(SyncJob).where(SyncJob.idempotency_key.in_([f"upload_sub_{i}" for i in ids]))).all()
    return {"protocol_version": 2, "results": receipts, "upload_states": {
        str(job.payload["submission_id"]): {"state": job.status, "error": job.error} for job in jobs
    }}


@router.post("/bulk")
def submit_revisions(req: RevisionBatch = Depends(read_batch), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Operation IDs are global. Serialize retries even if a caller changes assignment.
    for operation in sorted(str(i.operation_id) for i in req.items):
        lock_id = int.from_bytes(hashlib.sha256(operation.encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
    # All submit paths and upload workers share this lock, including across processes.
    assignment = db.scalar(select(Assignment).where(Assignment.id == req.assignment_id).with_for_update())
    if not assignment:
        raise HTTPException(404, "Assignment not found")
    results = []
    for revision in req.items:
        operation_id = str(revision.operation_id)
        request_hash = hashlib.sha256(json.dumps({
            **revision.model_dump(mode="json"), "assignment_id": req.assignment_id,
            "ownership_generation": req.ownership_generation,
        }, sort_keys=True).encode()).hexdigest()
        existing = db.get(SubmissionOperation, operation_id)
        if existing:
            if existing.annotator_id != user.id:
                raise HTTPException(403, "Operation belongs to another identity")
            if existing.request_sha256 != request_hash:
                raise HTTPException(409, "Operation ID was reused with a different request")
            results.append(existing.receipt)
            continue
        if assignment.annotator_id != user.id:
            raise HTTPException(403, "Assignment belongs to another annotator")
        item = db.scalar(select(AssignmentItem).where(
            AssignmentItem.assignment_id == assignment.id, AssignmentItem.file_id == revision.file_id))
        if not item:
            raise HTTPException(404, "Image is not a member of this assignment")
        latest = db.scalar(select(AnnotationSubmission).where(
            AnnotationSubmission.assignment_id == assignment.id,
            AnnotationSubmission.file_id == revision.file_id,
            AnnotationSubmission.validation_state != "INVALID_SCHEMA",
        ).order_by(AnnotationSubmission.id.desc()).limit(1))
        receipt = {
            "operation_id": operation_id, "client_revision_id": str(revision.client_revision_id),
            "assignment_id": assignment.id, "file_id": revision.file_id,
            "ownership_generation": req.ownership_generation, "work_round_id": revision.work_round_id,
            "status": "ownership_conflict", "server_revision_id": latest.id if latest else None,
            "stored_payload_sha256": None, "persisted_at": None,
        }
        same_payload = (latest is not None and latest.raw_content == revision.annotation_utf8
                        and hashlib.sha256(revision.annotation_utf8.encode()).hexdigest() == revision.submitted_payload_sha256)
        rework = item.item_state == "REJECTED" or (item.item_state == "ANNOTATING" and bool(item.error))
        if req.ownership_generation != assignment.lease_generation or revision.work_round_id != work_round(assignment, revision.queue):
            pass
        elif assignment.status not in ACTIVE_ASSIGNMENTS and not (assignment.status in {"COMPLETED", "SUBMITTED_FOR_REVIEW"} and same_payload):
            pass
        elif item.item_state in FINAL_STATES or revision.base_revision_id != (latest.id if latest else None):
            receipt["status"] = "revision_conflict"
            # A different operation can prove an identical finalized/current revision.
            if same_payload and latest.ownership_generation == req.ownership_generation and not rework:
                receipt.update(status="duplicate_exact", stored_payload_sha256=hashlib.sha256(latest.raw_content.encode()).hexdigest(),
                               persisted_at=latest.created_at.isoformat())
        elif (revision.queue == "rework") != rework:
            receipt["status"] = "revision_conflict"
        elif item.item_state not in {"PENDING", "DOWNLOADING", "ANNOTATING", "REJECTED", "FAILED", "SUBMITTED", "UPLOAD_PENDING", "RE_SUBMITTED"}:
            receipt["status"] = "revision_conflict"
        else:
            raw = revision.annotation_utf8.encode("utf-8")
            error = None
            if len(raw) > settings.MAX_UPLOAD_SIZE_BYTES:
                error = "Annotation exceeds upload limit"
            elif hashlib.sha256(raw).hexdigest() != revision.submitted_payload_sha256:
                error = "Payload digest does not match annotation UTF-8 bytes"
            else:
                try:
                    def invalid_constant(value):
                        raise ValueError(f"Invalid JSON constant: {value}")
                    def finite_float(value):
                        number = float(value)
                        if not math.isfinite(number):
                            raise ValueError("JSON numbers must be finite")
                        return number
                    data = json.loads(revision.annotation_utf8, parse_constant=invalid_constant, parse_float=finite_float)
                    task_type = assignment.dataset.project.task_type if assignment.dataset.project else None
                    valid, error = validate_xanylabeling_schema(data, task_type=task_type)
                    if not valid:
                        error = error or "Invalid annotation"
                except (ValueError, TypeError, AttributeError, RecursionError) as exc:
                    error = str(exc)
            if error:
                receipt.update(status="validation_rejected", reason=error)
            else:
                sub = AnnotationSubmission(assignment_id=assignment.id, file_id=item.file_id,
                    annotator_id=user.id, ownership_generation=req.ownership_generation,
                    idempotency_key=f"revision_{operation_id}", content_hash=revision.submitted_payload_sha256,
                    raw_content=revision.annotation_utf8, validation_state="VALID")
                db.add(sub)
                db.flush()
                item.item_state = "RE_SUBMITTED" if revision.queue == "rework" else "UPLOAD_PENDING"
                item.error = None
                record_first_submission(db, assignment.id, item.file_id, user.id)
                db.add(SyncJob(job_type="UPLOAD_ANNOTATION", status="QUEUED",
                    payload={"submission_id": sub.id, "assignment_id": assignment.id, "file_id": item.file_id},
                    idempotency_key=f"upload_sub_{sub.id}"))
                if assignment.status in {"READY", "PREPARING"}:
                    assignment.status = "IN_PROGRESS"
                receipt.update(status="stored_exact", server_revision_id=sub.id,
                    stored_payload_sha256=sub.content_hash, persisted_at=sub.created_at.isoformat(), nas_upload_state="pending")
        db.add(SubmissionOperation(operation_id=operation_id, assignment_id=assignment.id,
            annotator_id=user.id, request_sha256=request_hash, receipt=receipt))
        results.append(receipt)
    if any(r["status"] == "stored_exact" for r in results) and assignment.status in ACTIVE_ASSIGNMENTS:
        db.flush()
        unfinished = db.scalar(select(AssignmentItem.id).where(
            AssignmentItem.assignment_id == assignment.id, AssignmentItem.item_state.in_(WORK_STATES)
        ).limit(1))
        if unfinished is None:
            assignment.status = "SUBMITTED_FOR_REVIEW"
    db.commit()
    return {"protocol_version": 2, "results": results}

import hashlib
import json
from typing import List, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.annotation.database import get_db
from datetime import datetime, timezone
from app.annotation.models import (
    Assignment,
    AssignmentItem,
    DatasetFile,
    User,
    ActiveImageClaim,
    AuditEvent,
    AnnotationSubmission,
    BackgroundDeclaration,
)
from app.annotation.schemas import (
    AssignmentCreate,
    AssignmentOut,
    AssignmentManifest,
    AssignmentManifestItem,
    AssignmentItemOut,
)
from app.annotation.dependencies import get_current_user, require_role
from app.annotation.assignment_service import (
    create_atomic_assignment,
    pause_assignment,
    resume_assignment,
    cancel_assignment,
)
import logging

logger = logging.getLogger(__name__)

from app.annotation.progress import progress_for_assignments, work_queue
from app.annotation.models import FirstSubmission

router = APIRouter(prefix="/assignments", tags=["Assignments"])


def _enrich_assignments(db: Session, assignments: List[Assignment]) -> List[AssignmentOut]:
    if not assignments:
        return []
    from sqlalchemy import func
    from app.annotation.models import Dataset
    from app.project.models import Project

    a_ids = [a.id for a in assignments]
    ds_ids = list({a.dataset_id for a in assignments})
    u_ids = list({a.annotator_id for a in assignments})

    ds_rows = db.query(Dataset).filter(Dataset.id.in_(ds_ids)).all()
    ds_map = {d.id: d.title or d.name for d in ds_rows}
    proj_ids = list({d.project_id for d in ds_rows if d.project_id})
    proj_task_map = (
        {p.id: p.task_type for p in db.query(Project).filter(Project.id.in_(proj_ids)).all()}
        if proj_ids
        else {}
    )
    ds_task_map = {d.id: proj_task_map.get(d.project_id) for d in ds_rows}
    u_map = {u.id: u.username for u in db.query(User).filter(User.id.in_(u_ids)).all()}

    counts_rows = (
        db.query(AssignmentItem.assignment_id, AssignmentItem.item_state, func.count(AssignmentItem.id))
        .filter(AssignmentItem.assignment_id.in_(a_ids))
        .group_by(AssignmentItem.assignment_id, AssignmentItem.item_state)
        .all()
    )
    state_counts: dict[int, dict[str, int]] = {}
    for aid, st, cnt in counts_rows:
        state_counts.setdefault(aid, {})[str(st).upper()] = int(cnt)

    progress = progress_for_assignments(db, assignments)
    out: List[AssignmentOut] = []
    for a in assignments:
        sc = state_counts.get(a.id, {})
        accepted = sc.get("VERIFIED_COMPLETE", 0) + sc.get("COMPLETED", 0)
        rejected = sc.get("REJECTED", 0)
        pending_rev = (
            sc.get("SUBMITTED", 0)
            + sc.get("UPLOAD_PENDING", 0)
            + sc.get("BACKGROUND_DECLARED", 0)
            + sc.get("RE_SUBMITTED", 0)
        )
        completed = accepted + pending_rev
        ds_label = ds_map.get(a.dataset_id, f"Dataset #{a.dataset_id}")
        out.append(
            AssignmentOut(
                id=a.id,
                name=f"{ds_label} — Batch #{a.id}",
                dataset_id=a.dataset_id,
                dataset_name=ds_label,
                task_type=ds_task_map.get(a.dataset_id),
                directory_scope=a.directory_scope,
                scope_type=a.scope_type,
                annotator_id=a.annotator_id,
                assignee_id=a.annotator_id,
                assignee_username=u_map.get(a.annotator_id),
                creator_id=a.creator_id,
                requested_count=a.requested_count,
                allocated_count=a.allocated_count,
                target_file_count=a.allocated_count,
                completed_count=completed,
                progress=progress[a.id],
                accepted_count=accepted,
                rejected_count=rejected,
                pending_review_count=pending_rev,
                batch_size=a.batch_size,
                status=a.status,
                catalog_version=a.catalog_version,
                workspace_path=a.workspace_path,
                lease_generation=a.lease_generation,
                ownership_generation=a.lease_generation,
                lease_expires_at=a.lease_expires_at,
                created_at=a.created_at,
                updated_at=a.updated_at,
            )
        )
    return out


@router.get("", response_model=List[AssignmentOut])
def list_assignments(
    annotator_id: Optional[int] = None,
    status_filter: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(Assignment)
    if current_user.role == "ANNOTATOR":
        # Annotator only sees their own assignments
        query = query.filter(Assignment.annotator_id == current_user.id)
    elif annotator_id:
        query = query.filter(Assignment.annotator_id == annotator_id)

    if status_filter:
        query = query.filter(Assignment.status == status_filter.upper())

    return _enrich_assignments(db, query.order_by(Assignment.id.desc()).all())


@router.post("", response_model=AssignmentOut, status_code=status.HTTP_201_CREATED)
def create_assignment(
    req: AssignmentCreate,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    try:
        assignment = create_atomic_assignment(
            db=db,
            dataset_id=req.dataset_id,
            directory_scope=req.directory_scope,
            scope_type=req.scope_type,
            annotator_id=req.annotator_id,
            creator_id=current_user.id,
            requested_count=req.requested_count,
            idempotency_key=req.idempotency_key,
            batch_size=req.batch_size,
            allow_partial=True,
        )
        return _enrich_assignments(db, [assignment])[0]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/{assignment_id}", response_model=AssignmentOut)
def get_assignment(
    assignment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to this assignment")

    return _enrich_assignments(db, [assignment])[0]


@router.get("/{assignment_id}/items", response_model=List[AssignmentItemOut])
def get_assignment_items(
    assignment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    items = (
        db.query(AssignmentItem, DatasetFile)
        .join(DatasetFile, AssignmentItem.file_id == DatasetFile.id)
        .filter(AssignmentItem.assignment_id == assignment_id)
        .order_by(AssignmentItem.ordinal.asc())
        .all()
    )

    out = []
    for item, f in items:
        out.append(
            AssignmentItemOut(
                id=item.id,
                assignment_id=item.assignment_id,
                file_id=item.file_id,
                ordinal=item.ordinal,
                item_state=item.item_state,
                error=item.error,
                file_path=f.normalized_path,
                file_size=f.size,
            )
        )
    return out


@router.get("/{assignment_id}/manifest", response_model=AssignmentManifest)
def get_assignment_manifest(
    assignment_id: int,
    include_completed: bool = False,
    queue: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Returns authorized manifest items for an assignment.
    By default returns only remaining workable items so switching devices resumes where the annotator left off.
    """
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot access another user's assignment")

    items_query = (
        db.query(AssignmentItem, DatasetFile)
        .join(DatasetFile, AssignmentItem.file_id == DatasetFile.id)
        .filter(AssignmentItem.assignment_id == assignment_id)
    )
    if queue not in (None, "original", "rework"):
        raise HTTPException(422, "queue must be original or rework")
    items = items_query.order_by(AssignmentItem.ordinal.asc()).all()
    facts = {r.file_id for r in db.query(FirstSubmission).filter(FirstSubmission.assignment_id == assignment_id)}
    latest = {}
    from sqlalchemy import func
    for file_id, revision_id in db.query(AnnotationSubmission.file_id, func.max(AnnotationSubmission.id)).filter(
            AnnotationSubmission.assignment_id == assignment_id,
            AnnotationSubmission.validation_state != "INVALID_SCHEMA").group_by(AnnotationSubmission.file_id):
        latest[file_id] = revision_id
    if not include_completed:
        items = [(i, f) for i, f in items if work_queue(i, f.id in facts) is not None]
    if queue:
        items = [(i, f) for i, f in items if work_queue(i, f.id in facts) == queue]
    progress = progress_for_assignments(db, [assignment])[assignment_id]

    manifest_items = [
        AssignmentManifestItem(
            item_id=item.id,
            file_id=f.id,
            queue=work_queue(item, f.id in facts),
            work_round_id=f"{assignment.id}:{assignment.lease_generation}:{work_queue(item, f.id in facts)}" if work_queue(item, f.id in facts) else None,
            latest_revision_id=latest.get(f.id),
            ordinal=item.ordinal,
            relative_path=f.normalized_path,
            size=f.size,
            fingerprint=f.fingerprint,
            item_state=item.item_state,
            rejection_reason=item.error if item.item_state in ("REJECTED", "ANNOTATING") and item.error else None,
        )
        for item, f in items
    ]

    scope = "full_current_membership" if include_completed and queue is None else "remaining_work"
    snapshot = hashlib.sha256(json.dumps({"scope": scope, "generation": assignment.lease_generation, "progress": progress,
        "items": [i.model_dump(mode="json") for i in manifest_items]}, sort_keys=True).encode()).hexdigest()
    return AssignmentManifest(
        scope=scope, returned_count=len(manifest_items), snapshot_id=snapshot,
        assigned_current_count=progress["assigned_current_count"], progress=progress,
        project_id=assignment.dataset.project_id,
        annotator_id=assignment.annotator_id,
        assignment_id=assignment.id,
        catalog_version=assignment.catalog_version,
        lease_generation=assignment.lease_generation,
        total_count=len(manifest_items),
        items=manifest_items,
    )


@router.get("/{assignment_id}/progress")
def get_assignment_progress(assignment_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(404, "Assignment not found")
    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(403, "Access denied")
    return progress_for_assignments(db, [assignment])[assignment_id]


@router.post("/{assignment_id}/pause", response_model=AssignmentOut)
def pause(
    assignment_id: int,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    try:
        return pause_assignment(db, assignment_id, current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/{assignment_id}/resume", response_model=AssignmentOut)
def resume(
    assignment_id: int,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    try:
        return resume_assignment(db, assignment_id, current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/{assignment_id}/cancel", response_model=AssignmentOut)
def cancel(
    assignment_id: int,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    try:
        return cancel_assignment(db, assignment_id, current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/{assignment_id}/submit-completion")
def submit_completion(
    assignment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).with_for_update().first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if current_user.role == "ANNOTATOR" and assignment.annotator_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot submit another user's assignment")

    if assignment.status == "COMPLETED":
        return {"message": "Assignment is already completed.", "status": assignment.status}

    prior_submission = (
        db.query(AuditEvent.id)
        .filter(
            AuditEvent.resource_type.in_(["ASSIGNMENT", "assignment"]),
            AuditEvent.resource_id == str(assignment.id),
            AuditEvent.action.in_(["ASSIGNMENT_SUBMITTED_FOR_COMPLETION", "ASSIGNMENT_RESUBMITTED"]),
        )
        .first()
    )
    is_resubmit = prior_submission is not None or assignment.status in ("REWORK", "REJECTED", "SUBMITTED_FOR_REVIEW")
    action_name = "ASSIGNMENT_RESUBMITTED" if is_resubmit else "ASSIGNMENT_SUBMITTED_FOR_COMPLETION"

    assignment.status = "SUBMITTED_FOR_REVIEW"
    db.add(
        AuditEvent(
            user_id=current_user.id,
            action=action_name,
            resource_type="ASSIGNMENT",
            resource_id=str(assignment.id),
            details={
                "assignment_id": assignment.id,
                "assignment_name": getattr(assignment, "name", None) or f"Batch #{assignment.id}",
                "message": f"Annotator {current_user.username} {'resubmitted' if is_resubmit else 'submitted'} assignment #{assignment.id} for review.",
            },
        )
    )
    db.commit()
    db.refresh(assignment)
    return {"message": f"Assignment #{assignment_id} submitted for master completion review.", "status": assignment.status}


@router.post("/{assignment_id}/approve-completion")
def approve_completion(
    assignment_id: int,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).with_for_update().first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    from app.annotation.progress import FINAL_STATES, PENDING_REVIEW
    unfinished = db.query(AssignmentItem.id).filter(
        AssignmentItem.assignment_id == assignment.id,
        AssignmentItem.item_state.notin_(FINAL_STATES | PENDING_REVIEW),
    ).first()
    if unfinished:
        raise HTTPException(409, "Unsubmitted or failed images remain; accept submitted items separately")

    assignment.status = "COMPLETED"

    # Mark all non-dumped items in the assignment as VERIFIED_COMPLETE (approved as a whole assignment)
    db.query(AssignmentItem).filter(
        AssignmentItem.assignment_id == assignment.id,
        AssignmentItem.item_state != "DUMPED",
    ).update(
        {AssignmentItem.item_state: "VERIFIED_COMPLETE", AssignmentItem.error: None},
        synchronize_session=False,
    )

    db.query(AnnotationSubmission).filter(
        AnnotationSubmission.assignment_id == assignment.id,
        AnnotationSubmission.validation_state != "DUMPED",
    ).update(
        {AnnotationSubmission.validation_state: "APPROVED", AnnotationSubmission.error: None},
        synchronize_session=False,
    )

    # Approve all background declarations under this assignment
    db.query(BackgroundDeclaration).filter(BackgroundDeclaration.assignment_id == assignment.id).update(
        {
            BackgroundDeclaration.approval_state: "APPROVED",
            BackgroundDeclaration.approved_by: current_user.id,
            BackgroundDeclaration.approved_at: datetime.now(timezone.utc),
        },
        synchronize_session=False,
    )

    # Release active image claims
    file_ids = [
        row.file_id
        for row in db.query(ActiveImageClaim.file_id)
        .filter(ActiveImageClaim.assignment_id == assignment.id)
        .all()
    ]
    claims_deleted = (
        db.query(ActiveImageClaim)
        .filter(ActiveImageClaim.assignment_id == assignment.id)
        .delete(synchronize_session=False)
    )
    if file_ids:
        db.query(DatasetFile).filter(DatasetFile.id.in_(file_ids)).update(
            {DatasetFile.file_state: "ASSIGNED"},
            synchronize_session=False,
        )

    # Consolidate all annotated & non-annotated images + sidecar JSONs back to the main project directory
    try:
        from app.annotation.assignment_service import consolidate_assignment_to_main_directory
        consolidate_assignment_to_main_directory(db, assignment)
    except Exception as exc:
        logger.warning(f"Error consolidating assignment {assignment.id} files to main directory: {exc}")

    db.add(
        AuditEvent(
            user_id=current_user.id,
            action="ASSIGNMENT_COMPLETION_APPROVED",
            resource_type="ASSIGNMENT",
            resource_id=assignment.id,
            details=f"Master {current_user.username} approved completion of complete assignment #{assignment.id}. All items verified complete, {claims_deleted} active claims released, and files consolidated to main folder.",
        )
    )
    db.commit()
    db.refresh(assignment)
    return {
        "message": f"Complete assignment #{assignment_id} approved! All {assignment.allocated_count} images & annotations consolidated to main folder.",
        "status": assignment.status,
    }


@router.post("/{assignment_id}/accept-submitted")
def accept_submitted_items(
    assignment_id: int,
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    """Bulk-accept only items currently pending review without finalizing unsubmitted items."""
    from app.annotation.routers.submissions import _store_review_bucket_file
    from app.ocr.models import OcrAnnotation

    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).with_for_update().first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    pending_states = [
        "SUBMITTED",
        "UPLOAD_PENDING",
        "RE_SUBMITTED",
        "BACKGROUND_DECLARED",
        "BACKGROUND_REVIEW",
    ]
    target_items = (
        db.query(AssignmentItem)
        .filter(
            AssignmentItem.assignment_id == assignment.id,
            AssignmentItem.item_state.in_(pending_states),
        )
        .all()
    )
    if not target_items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No submitted items pending review in this assignment.",
        )

    accepted_file_ids = [itm.file_id for itm in target_items]
    file_map = {
        f.id: f
        for f in db.query(DatasetFile).filter(DatasetFile.id.in_(accepted_file_ids)).all()
    }

    subs = (
        db.query(AnnotationSubmission)
        .filter(
            AnnotationSubmission.assignment_id == assignment.id,
            AnnotationSubmission.file_id.in_(accepted_file_ids),
        )
        .order_by(AnnotationSubmission.id.desc())
        .all()
    )
    latest_sub_map: dict[int, AnnotationSubmission] = {}
    for sub in subs:
        if sub.file_id not in latest_sub_map:
            latest_sub_map[sub.file_id] = sub

    ocr_map = {
        rec.dataset_file_id: rec
        for rec in db.query(OcrAnnotation)
        .filter(OcrAnnotation.dataset_file_id.in_(accepted_file_ids))
        .all()
    }

    now = datetime.now(timezone.utc)
    for itm in target_items:
        itm.item_state = "VERIFIED_COMPLETE"
        itm.error = None

        latest_sub = latest_sub_map.get(itm.file_id)
        if latest_sub:
            latest_sub.validation_state = "APPROVED"
            latest_sub.error = None

        file_rec = file_map.get(itm.file_id)
        try:
            _store_review_bucket_file(db, assignment, file_rec, latest_sub, "accepted")
        except Exception as exc:
            logger.warning(f"Review bucket store warning for item {itm.id}: {exc}")

        ocr_rec = ocr_map.get(itm.file_id)
        if ocr_rec is not None:
            ocr_rec.assignment_item_id = itm.id
            ocr_rec.reviewed_by = current_user.id
            ocr_rec.reviewed_at = now
            ocr_rec.review_status = "APPROVED"
            ocr_rec.annotation_status = "APPROVED"
            ocr_rec.review_comment = None
            history = list(ocr_rec.history or [])
            history.append({
                "timestamp": now.isoformat(),
                "actor_id": current_user.id,
                "actor_username": current_user.username,
                "action": "ADMIN_ACCEPT",
                "comment": "",
            })
            ocr_rec.history = history

    # Approve background declarations only for the accepted files
    db.query(BackgroundDeclaration).filter(
        BackgroundDeclaration.assignment_id == assignment.id,
        BackgroundDeclaration.file_id.in_(accepted_file_ids),
    ).update(
        {
            BackgroundDeclaration.approval_state: "APPROVED",
            BackgroundDeclaration.approved_by: current_user.id,
            BackgroundDeclaration.approved_at: now,
        },
        synchronize_session=False,
    )

    db.flush()

    # Only finalize the whole assignment if no unreviewed or rejected items remain
    unreviewed_count = (
        db.query(AssignmentItem)
        .filter(
            AssignmentItem.assignment_id == assignment.id,
            AssignmentItem.item_state.notin_(["VERIFIED_COMPLETE", "COMPLETED", "REJECTED", "DUMPED"]),
        )
        .count()
    )
    rejected_count = (
        db.query(AssignmentItem)
        .filter(
            AssignmentItem.assignment_id == assignment.id,
            AssignmentItem.item_state == "REJECTED",
        )
        .count()
    )

    if unreviewed_count == 0 and rejected_count == 0:
        assignment.status = "COMPLETED"
        claim_file_ids = [
            row.file_id
            for row in db.query(ActiveImageClaim.file_id)
            .filter(ActiveImageClaim.assignment_id == assignment.id)
            .all()
        ]
        db.query(ActiveImageClaim).filter(ActiveImageClaim.assignment_id == assignment.id).delete(
            synchronize_session=False
        )
        if claim_file_ids:
            db.query(DatasetFile).filter(DatasetFile.id.in_(claim_file_ids)).update(
                {DatasetFile.file_state: "ASSIGNED"},
                synchronize_session=False,
            )
        try:
            from app.annotation.assignment_service import consolidate_assignment_to_main_directory
            consolidate_assignment_to_main_directory(db, assignment)
        except Exception as exc:
            logger.warning(f"Consolidation warning for assignment {assignment.id}: {exc}")

    db.add(
        AuditEvent(
            user_id=current_user.id,
            action="ANNOTATION_BULK_ACCEPTED",
            resource_type="ASSIGNMENT",
            resource_id=assignment.id,
            details=f"Admin {current_user.username} accepted {len(target_items)} pending-review item(s) in assignment #{assignment.id} ({unreviewed_count} unreviewed remaining).",
        )
    )
    db.commit()
    db.refresh(assignment)
    return {
        "accepted_count": len(target_items),
        "remaining_unreviewed": unreviewed_count,
        "status": assignment.status,
        "message": f"Accepted {len(target_items)} submitted item(s). {unreviewed_count} item(s) still remaining.",
    }


class DenyCompletionRequest(BaseModel):
    reason: Optional[str] = None


@router.post("/{assignment_id}/deny-completion")
def deny_completion(
    assignment_id: int,
    reason: Optional[str] = None,
    body: Optional[DenyCompletionRequest] = Body(default=None),
    current_user: User = Depends(require_role(["ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).with_for_update().first()
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    raw_reason = (body.reason if body and body.reason else reason) or ""
    rework_reason = raw_reason.strip() or "Supervisor rejected assignment and requested rework."
    assignment.status = "IN_PROGRESS"

    # Reject background declarations
    db.query(BackgroundDeclaration).filter(BackgroundDeclaration.assignment_id == assignment.id).update(
        {
            BackgroundDeclaration.approval_state: "REJECTED",
            BackgroundDeclaration.approved_by: current_user.id,
        },
        synchronize_session=False,
    )

    # Move pending-review items into REJECTED state (they stay in Rejected section until admin clicks Send Back to Annotator)
    pending_states = [
        "SUBMITTED",
        "UPLOAD_PENDING",
        "RE_SUBMITTED",
        "BACKGROUND_DECLARED",
        "BACKGROUND_REVIEW",
        "FAILED",
    ]
    target_items = (
        db.query(AssignmentItem)
        .filter(
            AssignmentItem.assignment_id == assignment.id,
            AssignmentItem.item_state.in_(pending_states),
        )
        .all()
    )
    if not target_items:
        target_items = (
            db.query(AssignmentItem)
            .filter(
                AssignmentItem.assignment_id == assignment.id,
                AssignmentItem.item_state.notin_(["DUMPED", "VERIFIED_COMPLETE", "COMPLETED"]),
            )
            .all()
        )
    if not target_items:
        target_items = (
            db.query(AssignmentItem)
            .filter(
                AssignmentItem.assignment_id == assignment.id,
                AssignmentItem.item_state != "DUMPED",
            )
            .all()
        )

    rejected_file_ids = []
    for itm in target_items:
        itm.item_state = "REJECTED"
        itm.error = rework_reason
        rejected_file_ids.append(itm.file_id)

    if rejected_file_ids:
        # Mark latest submissions for these files as REJECTED
        subs = (
            db.query(AnnotationSubmission)
            .filter(
                AnnotationSubmission.assignment_id == assignment.id,
                AnnotationSubmission.file_id.in_(rejected_file_ids),
            )
            .order_by(AnnotationSubmission.id.desc())
            .all()
        )
        seen_fids: set[int] = set()
        for sub in subs:
            if sub.file_id not in seen_fids:
                seen_fids.add(sub.file_id)
                sub.validation_state = "REJECTED"
                sub.error = rework_reason

        # Ensure ActiveImageClaim exists so files remain claimed until reworked or released
        existing_claims = {
            fid
            for (fid,) in db.query(ActiveImageClaim.file_id)
            .filter(ActiveImageClaim.file_id.in_(rejected_file_ids))
            .all()
        }
        for fid in rejected_file_ids:
            if fid not in existing_claims:
                db.add(
                    ActiveImageClaim(
                        file_id=fid,
                        assignment_id=assignment.id,
                        annotator_id=assignment.annotator_id,
                        claim_generation=assignment.lease_generation or 1,
                    )
                )

    db.add(
        AuditEvent(
            user_id=current_user.id,
            action="ASSIGNMENT_COMPLETION_DENIED",
            resource_type="ASSIGNMENT",
            resource_id=assignment.id,
            details=f"Master {current_user.username} rejected {len(target_items)} image(s) in assignment #{assignment.id}: {rework_reason}",
        )
    )
    db.commit()
    db.refresh(assignment)
    return {
        "message": f"Assignment #{assignment_id}: {len(target_items)} image(s) moved to Rejected section.",
        "status": assignment.status,
        "rejected_count": len(target_items),
        "reason": rework_reason,
    }




"""Service for moving completed collection runs into annotation."""

import logging
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.annotation.models import AuditEvent, Dataset
from app.core.config import get_settings
from app.curation.db.models.job import Job
from app.curation.domain.enums import JobStatus
from app.handoff.models import DatasetSource
from app.project.models import Project
from app.core.slugify import job_folder_name

logger = logging.getLogger(__name__)


def send_job_to_annotation(
    db: Session,
    job_id: uuid.UUID,
    current_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Attach a completed run to its annotation dataset and queue preparation."""
    job = db.query(Job).filter(Job.id == job_id).with_for_update().first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Sourcing job {job_id} not found")

    link = get_job_handoff_status(db, job_id)
    is_new = link is None
    if link:
        dataset = db.get(Dataset, link.dataset_id)
    else:
        if job.status not in (JobStatus.COMPLETED, JobStatus.COMPLETED_PARTIAL):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Collection must finish before annotation preparation.")

        settings = get_settings()
        project = None
        if job.project_id:
            project = db.query(Project).filter(Project.id == job.project_id).with_for_update().one()
        name = f"project-{project.id}" if project else job_folder_name(job.name, job.id)
        dataset = db.query(Dataset).filter(Dataset.name == name).first() if project else None

        if dataset is None:
            base_name = name
            counter = 1
            while db.query(Dataset.id).filter(Dataset.name == name).first() is not None:
                name = f"{base_name}-{counter}"
                counter += 1
            dataset_root = Path("/data") / settings.dataset_root
            dataset = Dataset(
                name=name,
                title=f"{project.name[:242]} Dataset Pool" if project else (job.name or f"Job {str(job.id)[:8]}"),
                remote_name=settings.default_remote_name,
                remote_path=str(dataset_root / name),
                catalog_state="SCANNING",
                project_status="ACTIVE",
                project_id=job.project_id,
            )
            db.add(dataset)
            db.flush()

        link = DatasetSource(dataset_id=dataset.id, job_id=job_id, created_by=current_user_id)
        db.add(link)
        if current_user_id:
            db.add(AuditEvent(
                user_id=current_user_id,
                action="JOB_HANDOFF_TO_ANNOTATION",
                resource_type="dataset",
                resource_id=str(dataset.id),
                details={"job_id": str(job_id), "dataset_name": dataset.name},
            ))

    result = {
        "status": "ok",
        "is_new": is_new,
        "dataset_id": dataset.id,
        "dataset_name": dataset.name,
        "job_id": job_id,
        "catalog_scan_job_id": None,
    }
    if not is_new and link.preparation_status != "ERROR":
        db.commit()
        return {**result, "message": f"Annotation preparation is {link.preparation_status.lower()}."}

    link.preparation_status = "QUEUED"
    if not dataset.current_catalog_version:
        dataset.catalog_state = "SCANNING"
    db.commit()

    try:
        from app.curation.tasks.filtering_tasks import auto_annotate_dataset_task

        auto_annotate_dataset_task.delay(str(job_id), result["dataset_id"])
    except Exception as exc:
        logger.exception("Could not queue annotation preparation for job %s", job_id)
        db.refresh(link, with_for_update=True)
        if link.preparation_status == "QUEUED":
            link.preparation_status = "ERROR"
            dataset = db.get(Dataset, result["dataset_id"])
            if not dataset.current_catalog_version:
                dataset.catalog_state = "ERROR"
        db.commit()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Could not queue annotation preparation. Retry the handoff.") from exc

    return {**result, "message": "Annotation preparation queued."}


def get_job_handoff_status(db: Session, job_id: uuid.UUID) -> Optional[DatasetSource]:
    return db.query(DatasetSource).filter(DatasetSource.job_id == job_id).order_by(DatasetSource.id).first()


def _get_job_dataset_file_ids(
    db: Session,
    job_id: uuid.UUID,
    dataset_id: int,
) -> tuple[list[int], list[int]]:
    """Return (all_job_file_ids, eligible_job_file_ids) inside `dataset_id` strictly for `job_id`."""
    from sqlalchemy import and_, exists
    from app.annotation.models import ActiveImageClaim, AssignmentItem, DatasetFile
    from app.curation.db.models.asset import Asset
    from app.curation.domain.nas_video_sequence import catalog_asset_id

    job_asset_ids = {
        row[0]
        for row in db.query(Asset.id).filter(Asset.job_id == job_id).all()
    }
    if not job_asset_ids:
        return [], []

    has_active_claim = exists().where(ActiveImageClaim.file_id == DatasetFile.id)
    is_already_complete = exists().where(
        and_(
            AssignmentItem.file_id == DatasetFile.id,
            AssignmentItem.item_state == "VERIFIED_COMPLETE",
        )
    )

    rows = (
        db.query(
            DatasetFile.id,
            DatasetFile.basename,
            DatasetFile.file_state,
            has_active_claim.label("claimed"),
            is_already_complete.label("verified"),
        )
        .filter(
            DatasetFile.dataset_id == dataset_id,
            DatasetFile.category == "IMAGE",
        )
        .order_by(DatasetFile.normalized_path.asc(), DatasetFile.id.asc())
        .all()
    )

    all_ids: list[int] = []
    eligible_ids: list[int] = []
    for fid, basename, file_state, claimed, verified in rows:
        aid = catalog_asset_id(basename)
        if aid not in job_asset_ids:
            continue
        all_ids.append(fid)
        if file_state == "ELIGIBLE" and not claimed and not verified:
            eligible_ids.append(fid)
    return all_ids, eligible_ids


def get_job_annotation_summary(db: Session, job_id: uuid.UUID) -> Dict[str, Any]:
    """Return job-isolated annotation preparation counts and existing batch assignments."""
    from sqlalchemy import func
    from app.annotation.models import Assignment, AssignmentItem, User
    from app.curation.db.models.asset import Asset
    from app.curation.domain.enums import ASSET_ACCEPTED_STATUSES

    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")

    total_job_images = (
        db.query(func.count(Asset.id))
        .filter(Asset.job_id == job_id, Asset.status.in_(ASSET_ACCEPTED_STATUSES))
        .scalar()
        or 0
    )

    link = get_job_handoff_status(db, job_id)
    if not link:
        return {
            "job_id": job_id,
            "job_status": job.status.value if hasattr(job.status, "value") else str(job.status),
            "dataset_id": None,
            "dataset_name": None,
            "preparation_status": None,
            "total_job_images": int(total_job_images),
            "prepared_job_images": 0,
            "eligible_job_images": 0,
            "assigned_job_images": 0,
            "assignments": [],
        }

    ds = db.get(Dataset, link.dataset_id)
    all_ids, eligible_ids = _get_job_dataset_file_ids(db, job_id, link.dataset_id)

    assignments_out: list[dict[str, Any]] = []
    if all_ids:
        counts_by_assignment = dict(
            db.query(AssignmentItem.assignment_id, func.count(AssignmentItem.id))
            .filter(AssignmentItem.file_id.in_(all_ids))
            .group_by(AssignmentItem.assignment_id)
            .all()
        )
        if counts_by_assignment:
            rows = (
                db.query(Assignment, User.username)
                .join(User, User.id == Assignment.annotator_id)
                .filter(Assignment.id.in_(list(counts_by_assignment.keys())))
                .order_by(Assignment.id.desc())
                .all()
            )
            for a, username in rows:
                assignments_out.append({
                    "id": a.id,
                    "annotator_id": a.annotator_id,
                    "annotator_username": username,
                    "status": a.status,
                    "job_item_count": int(counts_by_assignment.get(a.id, 0)),
                    "allocated_count": a.allocated_count,
                    "created_at": a.created_at,
                })

    return {
        "job_id": job_id,
        "job_status": job.status.value if hasattr(job.status, "value") else str(job.status),
        "dataset_id": link.dataset_id,
        "dataset_name": ds.name if ds else None,
        "preparation_status": link.preparation_status,
        "total_job_images": int(total_job_images),
        "prepared_job_images": len(all_ids),
        "eligible_job_images": len(eligible_ids),
        "assigned_job_images": max(0, len(all_ids) - len(eligible_ids)),
        "assignments": assignments_out,
    }


def create_job_annotation_batches(
    db: Session,
    job_id: uuid.UUID,
    *,
    annotator_id: int,
    batch_size: int,
    total_count: Optional[int],
    current_user_id: int,
) -> Dict[str, Any]:
    """Create one or more annotation batches strictly from images collected in `job_id`."""
    from app.annotation.assignment_service import create_atomic_assignment

    link = get_job_handoff_status(db, job_id)
    if not link:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Send this job for annotation preparation first before creating batches.",
        )
    if link.preparation_status != "READY":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Job annotation preparation is {link.preparation_status.lower()}; wait until it is READY.",
        )

    _, eligible_ids = _get_job_dataset_file_ids(db, job_id, link.dataset_id)
    if not eligible_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No unassigned images remain from this job.",
        )

    target_total = min(total_count if total_count is not None else batch_size, len(eligible_ids))
    selected = eligible_ids[:target_total]

    created_ids: list[int] = []
    total_assigned = 0
    for i in range(0, len(selected), batch_size):
        chunk = selected[i : i + batch_size]
        try:
            assignment = create_atomic_assignment(
                db=db,
                dataset_id=link.dataset_id,
                directory_scope="/",
                scope_type="RECURSIVE",
                annotator_id=annotator_id,
                creator_id=current_user_id,
                requested_count=len(chunk),
                batch_size=len(chunk),
                allow_partial=True,
                selected_file_ids=chunk,
                commit=False,
            )
        except ValueError as exc:
            db.rollback()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        created_ids.append(assignment.id)
        total_assigned += assignment.allocated_count

    db.commit()
    return {
        "created_count": len(created_ids),
        "total_assigned": total_assigned,
        "assignment_ids": created_ids,
        "message": f"Created {len(created_ids)} batch(es) with {total_assigned} image(s) from this job.",
    }

"""Persistent, observable version jobs on an isolated non-GPU worker queue."""
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from app.db.session import session_scope
from app.project.models import DatasetVersion, Project
from app.curation.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


def update_progress(version_id, stage, done, total):
    with session_scope() as db:
        version = db.get(DatasetVersion, version_id)
        if version is None:
            raise RuntimeError("Version request no longer exists")
        version.manifest = {**version.manifest, "status": "running", "stage": stage,
                            "processed": done, "total": total,
                            "updated_at": datetime.now(timezone.utc).isoformat()}


@celery_app.task(name="app.project.version_tasks.freeze_dataset_version", queue="versioning",
                 soft_time_limit=42600, time_limit=43200, acks_late=True, reject_on_worker_lost=True)
def freeze_dataset_version(version_id: str):
    from app.project.dvc_service import DvcVersionService
    key = uuid.UUID(version_id)
    try:
        with session_scope() as db:
            version = db.get(DatasetVersion, key)
            if version is None or version.manifest.get("status") == "completed":
                return
            project = db.get(Project, version.project_id)
            if project is None:
                raise ValueError("Project was deleted")
            tag, fmt = version.version_tag, version.export_format
            description = version.manifest.get("description")
            project_id = project.id
            db.expunge(project)
        update_progress(key, "starting", 0, 0)
        with session_scope() as db:
            result = DvcVersionService.freeze_version(
                db, project, tag, export_format=fmt, description=description,
                progress=lambda stage, done, total: update_progress(key, stage, done, total))
        with session_scope() as db:
            version = db.get(DatasetVersion, key)
            version.total_images = result["total_images"]
            version.total_annotations = result["total_annotations"]
            version.storage_path = result["storage_path"]
            version.manifest = {**version.manifest, **result, "status": "completed", "stage": "completed"}
        try:
            DvcVersionService.cleanup_local_cache(project_id)
        except OSError:
            logger.warning("Version saved on NAS; local cache cleanup deferred", exc_info=True)
        logger.info("Dataset version completed: project=%s version=%s", project_id, tag)
    except Exception:
        # Detailed errors stay server-side; never persist NAS credentials or raw subprocess output.
        logger.exception("Dataset version job failed: version=%s", version_id)
        with session_scope() as db:
            version = db.get(DatasetVersion, key)
            if version is not None:
                version.manifest = {**version.manifest, "status": "failed", "stage": "failed",
                                    "error": "Snapshot failed. Check server version-job logs before retrying."}
        raise

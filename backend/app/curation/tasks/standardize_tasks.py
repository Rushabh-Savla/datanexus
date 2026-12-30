"""standardize_and_promote — validate, checksum, stage in RAM, upsert Asset.

Exposed both as a plain function (called inline by ingest tasks) and as a
Celery task (for connectors/paths that want per-item dispatch and standalone testing).
All intermediate decoding, validation, hashing, embedding, and staging occur
strictly in RAM without disk-backed fallback.
"""

import logging
import uuid

from app.core.config import get_settings
from app.curation.connectors.base import RawAssetDraft
from app.curation.db.repositories.asset_repository import AssetRepository
from app.curation.domain.enums import AssetStatus, SourceType
from app.curation.services.standardization_service import AssetRejected, StandardizationService
from app.curation.storage.local_filesystem import LocalFilesystemStorage
from app.curation.storage.ram_buffer import (
    LocalStagingManager,
    RamCandidateBuffer,
)
from app.curation.tasks.celery_app import celery_app
from app.db.session import session_scope

logger = logging.getLogger(__name__)


def standardize_and_promote_sync(
    job_id: uuid.UUID,
    job_source_task_id: uuid.UUID,
    source_type: SourceType,
    draft: RawAssetDraft,
    min_resolution: tuple[int, int] = (64, 64),
    relevance_score: float | None = None,
) -> tuple[AssetStatus, bool]:
    """Read downloaded image from permanent storage into RAM-only buffer,
    validate/fingerprint in RAM, and stage into RAM tmpfs workspace."""
    settings = get_settings()
    storage = LocalFilesystemStorage(settings.nas_root)

    # Throttle safely if RAM staging is approaching its configured limit
    staging_mgr = LocalStagingManager()
    file_size = (
        draft.local_tmp_path.stat().st_size
        if draft.local_tmp_path and draft.local_tmp_path.exists()
        else 0
    )
    staging_mgr.wait_for_ram_capacity(required_bytes=file_size, timeout_s=120.0)

    # Read permanent download bytes strictly into RAM (never SpooledTemporaryFile disk spill)
    created_buffer = False
    if getattr(draft, "buffer", None) is None and draft.local_tmp_path and draft.local_tmp_path.exists():
        buf = RamCandidateBuffer(initial_reservation=file_size, timeout_s=60.0)
        try:
            buf.load_from_path(draft.local_tmp_path)
            draft.buffer = buf
            created_buffer = True
        except Exception:
            buf.close()
            raise

    try:
        with session_scope() as db:
            asset_repo = AssetRepository(db)
            service = StandardizationService(asset_repo, storage, min_resolution)
            try:
                asset, created = service.standardize_and_promote(
                    job_id, job_source_task_id, source_type, draft, relevance_score=relevance_score
                )
                return asset.status, created
            except AssetRejected as e:
                logger.info(f"Rejected asset {draft.source_item_id}: {e}")
                raise
    finally:
        if created_buffer and draft.buffer:
            draft.buffer.close()
            draft.buffer = None


@celery_app.task(name="app.tasks.standardize_tasks.standardize_and_promote", bind=True)
def standardize_and_promote_task(
    self, job_id: str, job_source_task_id: str, source_type: str, draft_dict: dict
):
    from pathlib import Path

    draft = RawAssetDraft(
        source_item_id=draft_dict["source_item_id"],
        source_url=draft_dict.get("source_url"),
        dataset_identifier=draft_dict.get("dataset_identifier"),
        license=draft_dict.get("license"),
        local_tmp_path=Path(draft_dict["local_tmp_path"]),
        original_name=draft_dict.get("original_name"),
        annotation_tmp_path=(
            Path(draft_dict["annotation_tmp_path"]) if draft_dict.get("annotation_tmp_path") else None
        ),
        annotation_format=draft_dict.get("annotation_format"),
        width=draft_dict.get("width"),
        height=draft_dict.get("height"),
        classes=draft_dict.get("classes", []),
        metadata=draft_dict.get("metadata", {}),
    )
    return standardize_and_promote_sync(
        uuid.UUID(job_id), uuid.UUID(job_source_task_id), SourceType(source_type), draft
    )

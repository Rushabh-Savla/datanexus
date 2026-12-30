"""Reclaiming the scratch space the pipeline leaves behind.

cleanup_local deletes the intermediate local files for a JobSourceTask once
its items have been promoted to NAS and recorded in the DB: raw video files,
extracted zip contents, kagglehub cache blobs and the per-task workdir.

It was written correctly and then never called. With no call site anywhere --
not in the task chain, not in the Beat schedule -- every job since deployment
left its scratch directory behind: 3.3 GB across 32,985 files on this host,
against 307 MB of actual delivered assets. purge_orphan_work_dirs below is
the safety net for the directories already stranded that way, since no
JobSourceTask is going to come back and clean them up now.
"""

import logging
import shutil
import time
import uuid
from pathlib import Path

from app.core.config import get_settings
from app.db.session import session_scope
from app.curation.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.tasks.cleanup_tasks.cleanup_local")
def cleanup_local(job_source_task_id: str) -> dict:
    from sqlalchemy import select
    from app.curation.db.models.asset import Asset
    from app.curation.domain.enums import AssetStatus

    settings = get_settings()
    workdir = settings.work_root / job_source_task_id
    try:
        task_uuid = uuid.UUID(job_source_task_id)
        with session_scope() as db:
            has_retryable = (
                db.execute(
                    select(Asset.id)
                    .where(
                        Asset.job_source_task_id == task_uuid,
                        Asset.status == AssetStatus.RETRY_PENDING,
                    )
                    .limit(1)
                ).scalar_one_or_none()
                is not None
            )
            if has_retryable:
                return {"job_source_task_id": job_source_task_id, "workdir_removed": False, "reason": "retry_pending"}
    except (ValueError, Exception):
        pass

    removed = False
    if workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
        removed = True
        logger.info(f"Cleaned up workdir: {workdir}")
    return {"job_source_task_id": job_source_task_id, "workdir_removed": removed}


def cleanup_kaggle_cache(slug: str) -> None:
    """Best-effort removal of kagglehub's cached dataset blob once every image
    from it has been promoted — today the cache is kept forever."""
    try:
        import kagglehub

        cached_path = Path(kagglehub.dataset_download(slug))
        # dataset_download() is itself idempotent/cached, so calling it here just
        # resolves the existing cache path without re-downloading.
        if cached_path.exists():
            shutil.rmtree(cached_path, ignore_errors=True)
            logger.info(f"Cleaned up kagglehub cache for {slug}: {cached_path}")
    except Exception as e:
        logger.warning(f"Failed to clean up kagglehub cache for {slug}: {e}")


@celery_app.task(name="app.tasks.cleanup_tasks.cleanup_job_storage")
def cleanup_job_storage(job_id: str, asset_paths: list[str]) -> dict:
    """Best-effort deletion of an asset batch or deleted job's remote/promoted files."""
    from app.curation.storage import asset_files

    deleted_count = asset_files.delete_batch(asset_paths)
    logger.info(f"Cleaned up {deleted_count} remote/promoted asset file(s) for job {job_id}")
    return {"job_id": job_id, "deleted_files": deleted_count}


@celery_app.task(name="app.tasks.cleanup_tasks.cleanup_shared_cache")
def cleanup_shared_cache(force: bool = False) -> dict:
    """Removes cached dataset index, archive, and extracted files in _shared_cache.

    If force=False, checks whether any other jobs are currently active (DISCOVERING or RUNNING).
    If no other jobs are active, completely empties _shared_cache to reclaim all local SSD disk space.
    """
    from sqlalchemy import func, select
    from app.curation.db.models.job import Job
    from app.db.session import session_scope
    from app.curation.domain.enums import JobStatus

    if not force:
        with session_scope() as db:
            active_jobs = db.execute(
                select(func.count(Job.id)).where(Job.status.in_([JobStatus.DISCOVERING, JobStatus.RUNNING]))
            ).scalar() or 0
            if active_jobs > 0:
                logger.info(f"{active_jobs} job(s) still active; skipping _shared_cache cleanup")
                return {"status": "skipped", "reason": "active_jobs_running", "active_jobs": active_jobs}

    settings = get_settings()
    shared_cache_dir = settings.work_root / "_shared_cache"
    reclaimed_bytes = 0
    removed_items = 0

    PROTECTED_DIRS = {
        "nas_sftp",
        "kaggle",
        "coco",
        "pascal_voc",
        "sun_rgbd",
        "davis",
        "visual_genome",
        "open_images",
        "kitti",
        "nuimages",
        "youtube",
    }

    if shared_cache_dir.exists():
        for entry in shared_cache_dir.iterdir():
            if entry.name in PROTECTED_DIRS or entry.name.startswith("nas_") or entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                    shutil.rmtree(entry, ignore_errors=True)
                    reclaimed_bytes += size
                    removed_items += 1
                elif entry.is_file():
                    size = entry.stat().st_size
                    entry.unlink(missing_ok=True)
                    reclaimed_bytes += size
                    removed_items += 1
            except Exception as e:
                logger.warning(f"Failed to remove shared cache entry {entry}: {e}")

    logger.info(
        f"[CLEANUP] Reclaimed {reclaimed_bytes / (1024 * 1024):.1f} MB from _shared_cache ({removed_items} items removed)."
    )
    return {"status": "cleaned", "reclaimed_bytes": reclaimed_bytes, "items_removed": removed_items}


# A workdir younger than this is assumed to belong to a task that is still
# running. Mtime is the only evidence available here: a directory whose task
# Active tasks may still be writing into a scratch workdir; ignore anything
# modified within the last 60 seconds, with no multi-hour retention hold.
_ACTIVE_WRITE_GRACE_S = 60


@celery_app.task(name="app.tasks.cleanup_tasks.purge_orphan_work_dirs")
def purge_orphan_work_dirs() -> dict:
    """Beat-scheduled sweep for scratch and finished download directories.

    Deletes a task scratch directory under WORK_ROOT immediately once:
      * its name is a UUID that maps to a terminal JobSourceTask (or deleted job);
      * it has not been modified within the last 60 seconds;
      * no assets under that task are RETRY_PENDING or still awaiting NAS offload.

    Also sweeps `<work_root>/downloads/job_<job_id>` immediately (with zero
    retention delay) when batches finish NAS upload or when a job is terminal
    with no RETRY_PENDING or active transfers.
    """
    import uuid as _uuid

    from sqlalchemy import select

    from app.curation.db.models.asset import Asset
    from app.curation.db.models.job_source_task import JobSourceTask
    from app.db.session import session_scope
    from app.curation.domain.enums import JOB_SOURCE_TASK_TERMINAL_STATUSES, AssetStatus
    from app.curation.storage import asset_files

    settings = get_settings()
    work_root = settings.work_root
    if not work_root.exists():
        return {"scanned": 0, "removed": 0, "reclaimed_bytes": 0}

    now = time.time()
    candidates: list[Path] = []
    for entry in work_root.iterdir():
        if not entry.is_dir() or entry.name.startswith("_") or entry.name in ("staging", "nas_cache", "exports", "downloads"):
            continue
        try:
            # Active tasks modify their workdir; ignore anything touched within the last 60 seconds
            if now - entry.stat().st_mtime < _ACTIVE_WRITE_GRACE_S:
                continue
        except OSError:
            continue
        candidates.append(entry)

    task_ids: dict[Path, _uuid.UUID] = {}
    for entry in candidates:
        try:
            task_ids[entry] = _uuid.UUID(entry.name)
        except ValueError:
            # Not a task workdir at all; leave it alone rather than guess.
            continue

    removed = 0
    skipped_pending_offload = 0
    reclaimed = 0

    if task_ids:
        with session_scope() as db:
            rows = db.execute(
                select(JobSourceTask.id, JobSourceTask.status).where(
                    JobSourceTask.id.in_(list(task_ids.values()))
                )
            ).all()
            status_by_id = {row[0]: row[1] for row in rows}

            # Keep workdirs that still back pending NAS offloads or retryable assets.
            pending_offload_task_ids = set(
                db.execute(
                    select(Asset.job_source_task_id)
                    .where(
                        Asset.job_source_task_id.in_(list(task_ids.values())),
                        Asset.status.in_([
                            AssetStatus.RELEVANCE_PASSED,
                            AssetStatus.READY_FOR_UPLOAD,
                            AssetStatus.UPLOADING,
                            AssetStatus.RETRY_PENDING,
                        ]),
                        Asset.nas_path.is_not(None),
                        ~Asset.nas_path.like(f"{asset_files.NAS_SCHEME}%"),
                    )
                    .distinct()
                ).scalars().all()
            )

        for entry, task_id in task_ids.items():
            status = status_by_id.get(task_id)
            # Absent => the task (or its whole job) was deleted; terminal => it is
            # finished and will not resume. Anything else is still live and must NEVER be deleted.
            if status is not None and status not in JOB_SOURCE_TASK_TERMINAL_STATUSES:
                continue

            try:
                files = [f for f in entry.rglob("*") if f.is_file()]
                size = sum(f.stat().st_size for f in files)
            except OSError:
                size = 0

            if task_id in pending_offload_task_ids:
                skipped_pending_offload += 1
                logger.warning(
                    f"purge_orphan_work_dirs: skipping {entry} — still has image(s) "
                    "awaiting NAS offload or retry"
                )
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
            reclaimed += size

        if removed:
            logger.info(
                f"purge_orphan_work_dirs: removed {removed} orphaned workdir(s), "
                f"reclaimed {reclaimed / 1e9:.2f} GB"
            )

    # Sweep orphaned or finished staging directories
    staging_root = work_root / "staging"
    if staging_root.exists() and staging_root.is_dir():
        from app.curation.db.models.job import Job
        from app.curation.domain.enums import JOB_TERMINAL_STATUSES

        with session_scope() as db:
            from app.curation.db.models.image_batch import NasTransferBatch, ImageBatch
            from app.curation.domain.enums import TransferStatus, BatchStatus

            for job_dir in staging_root.iterdir():
                if not job_dir.is_dir() or not job_dir.name.startswith("job_"):
                    continue
                raw_id = job_dir.name.removeprefix("job_")
                try:
                    j_uuid = _uuid.UUID(raw_id)
                except ValueError:
                    continue
                job_row = db.get(Job, j_uuid)
                if job_row is None or job_row.status in JOB_TERMINAL_STATUSES:
                    if job_row is not None:
                        has_active = db.execute(
                            select(NasTransferBatch.id).where(
                                NasTransferBatch.job_id == j_uuid,
                                NasTransferBatch.transfer_status.in_([
                                    TransferStatus.PENDING,
                                    TransferStatus.UPLOADING,
                                    TransferStatus.VERIFIED,
                                ]),
                            ).limit(1)
                        ).scalar_one_or_none() is not None

                        has_in_flight = db.execute(
                            select(ImageBatch.id).where(
                                ImageBatch.job_id == j_uuid,
                                ImageBatch.status.in_([
                                    BatchStatus.READY_FOR_UPLOAD,
                                    BatchStatus.UPLOADING,
                                    BatchStatus.NAS_UPLOADING,
                                    BatchStatus.NAS_PENDING,
                                    BatchStatus.VERIFYING,
                                ]),
                            ).limit(1)
                        ).scalar_one_or_none() is not None

                        if has_active or has_in_flight:
                            logger.info(
                                f"purge_orphan_work_dirs: skipping {job_dir} — "
                                "job is terminal but still has active NAS transfers or in-flight batches"
                            )
                            continue

                    try:
                        s_size = sum(f.stat().st_size for f in job_dir.rglob("*") if f.is_file())
                    except OSError:
                        s_size = 0
                    shutil.rmtree(job_dir, ignore_errors=True)
                    removed += 1
                    reclaimed += s_size
                    logger.info(f"purge_orphan_work_dirs: removed stale staging dir {job_dir}")

    # Sweep orphaned or terminal RAM staging directories
    from app.curation.storage.ram_buffer import resolve_ram_staging_root

    ram_root = resolve_ram_staging_root(settings)
    if ram_root.exists() and ram_root.is_dir():
        from app.curation.db.models.job import Job
        from app.curation.db.models.image_batch import NasTransferBatch, ImageBatch
        from app.curation.domain.enums import JOB_TERMINAL_STATUSES, TransferStatus, BatchStatus

        with session_scope() as db:
            for sub in list(ram_root.iterdir()):
                if not sub.is_dir():
                    continue
                if sub.name.startswith("job_"):
                    raw_id = sub.name.removeprefix("job_")
                    try:
                        j_uuid = _uuid.UUID(raw_id)
                    except ValueError:
                        continue
                    job_row = db.get(Job, j_uuid)
                    if job_row is not None and job_row.status not in JOB_TERMINAL_STATUSES:
                        completed_batches = db.execute(
                            select(ImageBatch).where(
                                ImageBatch.job_id == j_uuid,
                                ImageBatch.status == BatchStatus.COMPLETED,
                            )
                        ).scalars().all()
                        for cb in completed_batches:
                            b_dir = sub / f"batch_{cb.batch_index:03d}"
                            if not b_dir.is_dir():
                                continue
                            active_transfer = db.execute(
                                select(NasTransferBatch.id).where(
                                    NasTransferBatch.batch_id == cb.id,
                                    NasTransferBatch.transfer_status.in_([
                                        TransferStatus.PENDING, TransferStatus.UPLOADING, TransferStatus.VERIFIED,
                                    ]),
                                ).limit(1)
                            ).scalar_one_or_none()
                            pending_asset = db.execute(
                                select(Asset.id).where(
                                    Asset.status.in_([
                                        AssetStatus.RELEVANCE_PASSED, AssetStatus.READY_FOR_UPLOAD, AssetStatus.UPLOADING,
                                    ]),
                                    Asset.nas_path.like(f"{b_dir}/%"),
                                ).limit(1)
                            ).scalar_one_or_none()
                            if active_transfer is None and pending_asset is None:
                                shutil.rmtree(b_dir, ignore_errors=True)
                                removed += 1
                        continue
                    if job_row is None or job_row.status in JOB_TERMINAL_STATUSES:
                        if job_row is not None:
                            has_active = db.execute(
                                select(NasTransferBatch.id).where(
                                    NasTransferBatch.job_id == j_uuid,
                                    NasTransferBatch.transfer_status.in_([
                                        TransferStatus.PENDING,
                                        TransferStatus.UPLOADING,
                                        TransferStatus.VERIFIED,
                                    ]),
                                ).limit(1)
                            ).scalar_one_or_none() is not None
                            if has_active:
                                continue
                        shutil.rmtree(sub, ignore_errors=True)
                        removed += 1

        from app.curation.storage.ram_buffer import LocalStagingManager
        LocalStagingManager(staging_path=ram_root).is_staging_backpressure_active()

    # Sweep finished/orphan download source directories with zero retention hold.
    # For active jobs, also prune individual files belonging to assets that are
    # already uploaded (COMPLETED/NAS_VERIFIED) or discarded (REJECTED/DUPLICATE/SURPLUS).
    downloads_root = work_root / "downloads"
    if downloads_root.exists() and downloads_root.is_dir():
        from app.curation.db.models.job import Job
        from app.curation.db.models.image_batch import NasTransferBatch
        from app.curation.domain.enums import JOB_TERMINAL_STATUSES, TransferStatus
        from app.curation.storage.ram_buffer import cleanup_download_source_files

        with session_scope() as db:
            for dl_dir in list(downloads_root.iterdir()):
                if not dl_dir.is_dir() or not dl_dir.name.startswith("job_"):
                    continue
                raw_id = dl_dir.name.removeprefix("job_")
                try:
                    j_uuid = _uuid.UUID(raw_id)
                except ValueError:
                    continue
                job_row = db.get(Job, j_uuid)
                if job_row is not None and job_row.status not in JOB_TERMINAL_STATUSES:
                    # Job still active: remove download files for assets no longer needed.
                    finished_assets = db.execute(
                        select(Asset).where(
                            Asset.job_id == j_uuid,
                            Asset.status.in_([
                                AssetStatus.COMPLETED,
                                AssetStatus.NAS_VERIFIED,
                                AssetStatus.RELEVANCE_REJECTED,
                                AssetStatus.DUPLICATE,
                                AssetStatus.SURPLUS,
                            ]),
                        )
                    ).scalars().all()
                    pruned = cleanup_download_source_files(finished_assets, settings=settings)
                    if pruned:
                        removed += pruned
                    continue

                if job_row is not None:
                    has_retry = db.execute(
                        select(Asset.id).where(
                            Asset.job_id == j_uuid,
                            Asset.status == AssetStatus.RETRY_PENDING,
                        ).limit(1)
                    ).scalar_one_or_none() is not None
                    has_active_tx = db.execute(
                        select(NasTransferBatch.id).where(
                            NasTransferBatch.job_id == j_uuid,
                            NasTransferBatch.transfer_status.in_([
                                TransferStatus.PENDING,
                                TransferStatus.UPLOADING,
                                TransferStatus.VERIFIED,
                            ]),
                        ).limit(1)
                    ).scalar_one_or_none() is not None
                    has_pending_local = db.execute(
                        select(Asset.id).where(
                            Asset.job_id == j_uuid,
                            Asset.status.in_([
                                AssetStatus.RELEVANCE_PASSED,
                                AssetStatus.READY_FOR_UPLOAD,
                                AssetStatus.UPLOADING,
                            ]),
                            Asset.nas_path.is_not(None),
                            ~Asset.nas_path.like(f"{asset_files.NAS_SCHEME}%"),
                        ).limit(1)
                    ).scalar_one_or_none() is not None
                    if has_retry or has_active_tx or has_pending_local:
                        continue
                try:
                    d_size = sum(f.stat().st_size for f in dl_dir.rglob("*") if f.is_file())
                except OSError:
                    d_size = 0
                shutil.rmtree(dl_dir, ignore_errors=True)
                removed += 1
                reclaimed += d_size
                logger.info(f"purge_orphan_work_dirs: removed downloads dir {dl_dir}")

    # Note: _shared_cache contains persistent indexed dataset assets (COCO, VOC, etc.)
    # and is managed safely by cleanup_shared_cache() with PROTECTED_DIRS.
    return {
        "scanned": len(candidates),
        "removed": removed,
        "skipped_pending_offload": skipped_pending_offload,
        "reclaimed_bytes": reclaimed,
    }

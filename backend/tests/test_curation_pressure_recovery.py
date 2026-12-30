"""Regression checks for memory admission, batch re-entry and safe RAM drain."""
import json
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.curation.domain.enums import AssetStatus, BatchStatus, JobStatus, SourceType
from app.curation.storage import ram_buffer
from app.curation.tasks import batch_orchestration as batches
from app.curation.tasks import orchestration_tasks as orchestration


@pytest.mark.parametrize("stats,expected", [
    ("inactive_file 600\nslab_reclaimable 200\nanon 100\nshmem 50\nslab_unreclaimable 30\n", 180),
    ("inactive_file 500\nslab_reclaimable 100\nanon 100\nshmem 50\nslab_unreclaimable 30\n", 300),
    (None, 900),
    ("invalid statistics", 900),
])
def test_cgroup_pressure_keeps_tmpfs_and_anon_but_excludes_cache(monkeypatch, stats, expected):
    files = {"memory.current": "900", "memory.max": "1000"}
    if stats is not None:
        files["memory.stat"] = stats
    monkeypatch.setattr(Path, "exists", lambda p: p.name in files)
    monkeypatch.setattr(Path, "read_text", lambda p, **kw: files[p.name])
    assert ram_buffer.get_container_memory_pressure() == (expected, 1000, expected / 1000)


def test_empty_dedup_does_not_load_project_reference_embeddings(monkeypatch):
    db = Mock()
    db.execute.return_value.scalars.return_value.all.return_value = []
    monkeypatch.setattr(batches, "CrossBatchDeduplicator", Mock())
    orchestrator = batches.BatchOrchestrator.__new__(batches.BatchOrchestrator)
    orchestrator.db, orchestrator.job_id = db, uuid.uuid4()
    assert orchestrator.run_cross_batch_deduplication(uuid.uuid4()) == 0
    assert db.execute.call_count == 1
    db.get.assert_not_called()


@pytest.mark.parametrize("status", [BatchStatus.READY_FOR_UPLOAD, BatchStatus.UPLOADING,
    BatchStatus.NAS_PENDING, BatchStatus.NAS_UPLOADING, BatchStatus.VERIFYING, BatchStatus.NAS_VERIFIED])
@pytest.mark.parametrize("has_transfer", [True, False])
def test_upload_reentry_never_associates_rollover(monkeypatch, status, has_transfer):
    from app.curation.services import job_counters
    from app.curation.tasks import nas_tasks
    db = Mock()
    db.scalar.side_effect = [JobStatus.RUNNING, uuid.uuid4()] if has_transfer else [JobStatus.RUNNING, None, 10, 0]
    batch = SimpleNamespace(id=uuid.uuid4(), status=status)
    orch = Mock()
    orch.get_or_create_active_batch.side_effect = [batch, None]
    monkeypatch.setattr(batches, "session_scope", lambda: nullcontext(db))
    monkeypatch.setattr(batches, "BatchOrchestrator", Mock(return_value=orch))
    monkeypatch.setattr(job_counters, "reconcile", Mock())
    upload = Mock()
    finish = Mock()
    monkeypatch.setattr(nas_tasks.process_nas_upload_queue, "delay", upload)
    monkeypatch.setattr(orchestration.evaluate_job_completion, "delay", finish)
    result = batches._process_active_batch(uuid.uuid4())
    assert result["status"] == ("waiting_for_upload" if has_transfer else "completed")
    orch.associate_unbatched_assets.assert_not_called()
    orch.run_cross_batch_deduplication.assert_not_called()
    if has_transfer:
        orch.batch_repo.set_status.assert_not_called()
        upload.assert_called_once()
    else:
        orch.batch_repo.set_status.assert_called_once_with(batch.id, BatchStatus.COMPLETED, force=True)
        finish.assert_called_once()


@pytest.mark.parametrize("status,window_status", [(BatchStatus.UPLOADING, "OPEN"), (BatchStatus.PROCESSING, "FULL")])
def test_topup_drains_existing_window_instead_of_starting_round(monkeypatch, status, window_status):
    db = Mock()
    job = SimpleNamespace(status=JobStatus.RUNNING)
    monkeypatch.setattr(orchestration, "session_scope", lambda: nullcontext(db))
    monkeypatch.setattr(orchestration, "JobRepository", lambda db: SimpleNamespace(get=lambda _: job))
    monkeypatch.setattr(orchestration, "CancellationService", lambda redis: SimpleNamespace(is_cancelled=lambda _: False, is_paused=lambda _: False))
    monkeypatch.setattr(orchestration, "get_redis", Mock())
    monkeypatch.setattr(orchestration, "ImageBatchRepository", lambda db: SimpleNamespace(get_active_batch=lambda _: SimpleNamespace(id=uuid.uuid4(), status=status)))
    db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(status=window_status)
    dispatch = Mock()
    monkeypatch.setattr(batches.process_active_batch, "delay", dispatch)
    job_id = str(uuid.uuid4())
    orchestration.plan_topup_round.run(job_id)
    dispatch.assert_called_once_with(job_id)
    db.commit.assert_not_called()


@pytest.mark.parametrize("backpressure", [True, False])
def test_manifest_drains_under_pressure_and_cleans_rolled_over_files(tmp_path, monkeypatch, backpressure):
    job_id, batch_id = uuid.uuid4(), uuid.uuid4()
    ram_root, permanent = tmp_path / "ram", tmp_path / "permanent"
    old = ram_root / f"job_{job_id}" / "batch_001"
    old.mkdir(parents=True)
    source = tmp_path / "download.jpg" if backpressure else old / "rollover.jpg"
    source.write_bytes(b"image-data")
    asset = SimpleNamespace(id=uuid.uuid4(), status=AssetStatus.RELEVANCE_PASSED,
        nas_path=str(old / "missing.jpg") if backpressure else str(source),
        annotation_nas_path=None, asset_metadata={"nas_image_import": True, "download_source_path": str(source)},
        source_type=SourceType.NAS_SHARE, source_item_id="image", checksum_sha256=None, phash=None, classes=[])
    db = Mock()
    def result(rows):
        value = Mock()
        value.scalars.return_value.all.return_value = rows
        return value
    # Accepted assets, already uploaded, completed old batches, pending asset, transfer.
    db.execute.side_effect = [result([asset]), result([]), result([SimpleNamespace(id=uuid.uuid4(), batch_index=1)]), Mock(scalar_one_or_none=lambda: asset.id), Mock(scalar_one_or_none=lambda: None)]
    orch = batches.BatchOrchestrator.__new__(batches.BatchOrchestrator)
    orch.db, orch.job_id = db, job_id
    orch.settings = SimpleNamespace(nas_root=permanent)
    orch.batch_repo, orch.job_repo = Mock(), Mock()
    orch.batch_repo.get.return_value = SimpleNamespace(id=batch_id, batch_index=2, target_image_count=600)
    orch.job_repo.get.return_value = SimpleNamespace(query="test")
    monkeypatch.setattr(ram_buffer, "resolve_ram_staging_root", lambda _: ram_root)
    monkeypatch.setattr(ram_buffer, "ensure_ram_staged_asset", Mock(side_effect=ram_buffer.StagingBackpressureError("full")))
    manager = Mock()
    monkeypatch.setattr(ram_buffer, "LocalStagingManager", Mock(return_value=manager))
    manifest = orch.create_batch_manifest(batch_id)
    payload = json.loads(manifest.read_text())
    saved = Path(payload["items"][0]["local_path"])
    assert saved.read_bytes() == b"image-data"
    assert saved.is_relative_to(permanent)
    assert source.exists() == backpressure  # Download references survive; old RAM copies do not.
    assert old.exists()  # Pending rolled-over assets protected the old directory from pruning.
    db.commit.assert_called_once()
    manager.is_staging_backpressure_active.assert_called_once()


@pytest.mark.parametrize("protected", [None, "transfer", "asset"])
def test_active_job_cleanup_only_removes_unreferenced_completed_ram_batches(tmp_path, monkeypatch, protected):
    from app.core import config
    from app.db import session
    from app.curation.tasks import cleanup_tasks
    work, ram = tmp_path / "work", tmp_path / "ram"
    work.mkdir()
    job_id, batch_id = uuid.uuid4(), uuid.uuid4()
    completed_dir = ram / f"job_{job_id}" / "batch_001"
    completed_dir.mkdir(parents=True)
    (completed_dir / "image.jpg").write_bytes(b"keep-if-referenced")
    live_dir = completed_dir.parent / "batch_002"
    live_dir.mkdir()
    (live_dir / "image.jpg").write_bytes(b"live")
    db = Mock()
    db.get.return_value = SimpleNamespace(status=JobStatus.RUNNING)
    completed = Mock()
    completed.scalars.return_value.all.return_value = [SimpleNamespace(id=batch_id, batch_index=1)]
    db.execute.side_effect = [completed,
        Mock(scalar_one_or_none=lambda: uuid.uuid4() if protected == "transfer" else None),
        Mock(scalar_one_or_none=lambda: uuid.uuid4() if protected == "asset" else None)]
    monkeypatch.setattr(cleanup_tasks, "get_settings", lambda: SimpleNamespace(work_root=work))
    monkeypatch.setattr(session, "session_scope", lambda: nullcontext(db))
    monkeypatch.setattr(ram_buffer, "resolve_ram_staging_root", lambda _: ram)
    manager = Mock()
    monkeypatch.setattr(ram_buffer, "LocalStagingManager", Mock(return_value=manager))
    result = cleanup_tasks.purge_orphan_work_dirs.run()
    assert completed_dir.exists() == (protected is not None)
    assert (live_dir / "image.jpg").read_bytes() == b"live"
    assert result["removed"] == (1 if protected is None else 0)
    manager.is_staging_backpressure_active.assert_called_once()

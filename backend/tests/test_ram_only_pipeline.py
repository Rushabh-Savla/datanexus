"""Verification tests for Permanent Downloads -> RAM-Only Processing -> Permanent Final Storage."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from app.core.config import get_settings
from app.curation.connectors.base import RawAssetDraft
from app.curation.db.models.asset import Asset
from app.curation.db.models.candidate_reservation import CandidateReservation
from app.curation.db.models.candidate_window import CandidateWindow
from app.curation.db.models.image_batch import ImageBatch
from app.curation.db.models.job import Job
from app.curation.db.models.job_source_task import JobSourceTask
from app.curation.domain.enums import AssetStatus, BatchStatus, JobStatus, SourceType
from app.curation.services.standardization_service import StandardizationService
from app.curation.storage.local_filesystem import LocalFilesystemStorage
from app.curation.storage.ram_buffer import (
    LocalStagingManager,
    MemoryManager,
    RAMBudgetExceededError,
    RamCandidateBuffer,
    SpooledCandidateBuffer,
    StagingBackpressureError,
    assert_ram_tmpfs,
    ensure_ram_staged_asset,
    is_tmpfs_path,
    resolve_ram_staging_root,
)
from app.curation.storage.window_staging import WindowStagingManager
from app.curation.tasks.batch_orchestration import BatchOrchestrator
from app.db.session import session_scope


def _make_jpeg_bytes(width: int = 128, height: int = 128, color: tuple[int, int, int] = (200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class RamOnlyStoragePipelineTests(unittest.TestCase):
    def test_01_tmpfs_enforcement_and_no_disk_fallback(self):
        settings = get_settings()
        ram_root = resolve_ram_staging_root(settings)
        self.assertTrue(is_tmpfs_path(ram_root), f"Expected {ram_root} to be tmpfs")
        assert_ram_tmpfs(ram_root, settings)

        disk_path = Path("/app/staging")
        if disk_path.exists():
            self.assertFalse(is_tmpfs_path(disk_path))
            with self.assertRaises(RuntimeError):
                assert_ram_tmpfs(disk_path, settings)

    def test_02_ram_buffer_no_disk_spill_beyond_1gb_and_budget_enforced(self):
        # 1. Verify > 5MB (old spool cap) stays purely in RAM with 0 files created in /tmp
        before_tmp = set(os.listdir("/tmp"))
        mm_small = MemoryManager(max_bytes=64 * 1024 * 1024, allow_local_fallback=True)
        baseline = mm_small.get_allocated_bytes()
        payload_8mb = b"\xab" * (8 * 1024 * 1024)
        with SpooledCandidateBuffer(memory_manager=mm_small, initial_reservation=1024) as buf:
            buf.write(payload_8mb)
            self.assertFalse(buf.is_rolled_to_disk)
            self.assertEqual(buf.total_bytes, len(payload_8mb))
            self.assertEqual(mm_small.get_allocated_bytes(), baseline + len(payload_8mb))
        self.assertEqual(mm_small.get_allocated_bytes(), baseline)
        after_tmp = set(os.listdir("/tmp"))
        self.assertEqual(before_tmp, after_tmp, "Buffer must not create any spill file in /tmp")

        # 2. Verify > 1 GiB (old ram_buffer cap) stays purely in RAM without disk spill
        gib_plus = (1024 + 64) * 1024 * 1024  # 1.0625 GiB
        mm_large = MemoryManager(max_bytes=1536 * 1024 * 1024, allow_local_fallback=True)
        chunk_64mb = b"\xcd" * (64 * 1024 * 1024)
        with RamCandidateBuffer(memory_manager=mm_large, initial_reservation=len(chunk_64mb)) as buf:
            for _ in range(17):  # 17 * 64 MiB = 1088 MiB > 1 GiB
                buf.write(chunk_64mb)
            self.assertFalse(buf.is_rolled_to_disk)
            self.assertEqual(buf.total_bytes, gib_plus)
            self.assertEqual(set(os.listdir("/tmp")), before_tmp)
        self.assertEqual(mm_large.get_allocated_bytes(), baseline)

        # 3. Exceeding RAM budget must fail closed (raise RAMBudgetExceededError), never spill
        mm_tiny = MemoryManager(max_bytes=baseline + 1024 * 1024, allow_local_fallback=True)
        with self.assertRaises(RAMBudgetExceededError):
            with RamCandidateBuffer(memory_manager=mm_tiny, initial_reservation=512 * 1024) as buf:
                buf.write(b"\xef" * (2 * 1024 * 1024))
        self.assertEqual(mm_tiny.get_allocated_bytes(), baseline)

    def test_03_backpressure_hysteresis_and_throttling(self):
        ram_root = resolve_ram_staging_root()
        test_dir = ram_root / f"_bp_test_{uuid.uuid4().hex[:8]}"
        try:
            mgr = LocalStagingManager(staging_path=test_dir, max_bytes=10 * 1024 * 1024)
            # Clear any shared state first
            mgr.is_staging_backpressure_active()

            # Write 8.5 MB (85% >= 80% high watermark) -> triggers backpressure
            f1 = test_dir / "chunk1.bin"
            f1.write_bytes(b"x" * (8_500_000))
            self.assertTrue(mgr.is_staging_backpressure_active())

            # Drop to 7.2 MB (72% between 65% and 80%) -> must remain paused (hysteresis)
            f1.write_bytes(b"x" * (7_200_000))
            self.assertTrue(mgr.is_staging_backpressure_active())

            # Drop to 5.0 MB (50% <= 65% resume watermark) -> resumes
            f1.write_bytes(b"x" * (5_000_000))
            self.assertFalse(mgr.is_staging_backpressure_active())

            # Throttling wait_for_ram_capacity blocks while >= 80%, then unblocks once freed
            f1.write_bytes(b"x" * (8_500_000))
            self.assertTrue(mgr.is_staging_backpressure_active())

            def _release_later():
                time.sleep(0.4)
                f1.unlink(missing_ok=True)

            t = threading.Thread(target=_release_later)
            t.start()
            t0 = time.monotonic()
            mgr.wait_for_ram_capacity(required_bytes=1024, timeout_s=5.0, poll_interval_s=0.1)
            elapsed = time.monotonic() - t0
            t.join()
            self.assertGreaterEqual(elapsed, 0.3)
            self.assertFalse(mgr.is_staging_backpressure_active())
        finally:
            shutil.rmtree(test_dir, ignore_errors=True)
            # Reset shared redis backpressure state
            LocalStagingManager().is_staging_backpressure_active()

    def test_04_concurrent_workers_ram_isolation(self):
        mgr = WindowStagingManager()
        job_a = uuid.uuid4()
        job_b = uuid.uuid4()
        errors: list[Exception] = []

        def _worker(job_id: uuid.UUID, color: tuple[int, int, int]):
            try:
                img_bytes = _make_jpeg_bytes(96, 96, color)
                for idx in range(5):
                    aid = uuid.uuid4()
                    p = mgr.stage_accepted_image(job_id, 1, 1, aid, "jpg", img_bytes)
                    self.assertTrue(p.is_file())
                    self.assertEqual(p.read_bytes(), img_bytes)
                time.sleep(0.05)
                self.assertTrue(mgr.cleanup_window_staging(job_id, 1, 1))
                self.assertFalse(mgr.get_window_staging_dir(job_id, 1, 1).exists())
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(job_a, (255, 0, 0)))
        t2 = threading.Thread(target=_worker, args=(job_b, (0, 255, 0)))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(errors, [])

    def test_05_end_to_end_permanent_download_ram_processing_restart_retry_and_final_output(self):
        settings = get_settings()
        ram_root = resolve_ram_staging_root(settings)
        job_id = uuid.uuid4()
        task_id = uuid.uuid4()
        batch_id = uuid.uuid4()
        window_id = uuid.uuid4()
        res_id = uuid.uuid4()
        asset_id = uuid.uuid4()

        dl_scratch = settings.work_root / f"_test_dl_{job_id}"
        dl_scratch.mkdir(parents=True, exist_ok=True)
        img_bytes = _make_jpeg_bytes(160, 120, (30, 140, 220))
        img_sha = hashlib.sha256(img_bytes).hexdigest()
        dl_file = dl_scratch / "sample.jpg"
        dl_file.write_bytes(img_bytes)

        ann_payload = {
            "version": "2.4.0",
            "flags": {"task_type": "OBJECT_DETECTION"},
            "shapes": [
                {
                    "label": "car",
                    "score": 0.91,
                    "points": [[10.0, 10.0], [100.0, 90.0]],
                    "group_id": None,
                    "shape_type": "rectangle",
                    "flags": {},
                    "mask": None,
                }
            ],
            "imagePath": "../images/sample.jpg",
            "imageData": None,
            "imageHeight": 120,
            "imageWidth": 160,
        }
        ann_file = dl_scratch / "sample.json"
        ann_file.write_text(json.dumps(ann_payload), encoding="utf-8")

        try:
            with session_scope() as db:
                job = Job(
                    id=job_id,
                    name=f"ram-e2e-{str(job_id)[:8]}",
                    query="car",
                    sources=[SourceType.WEB.value],
                    target_count=1,
                    status=JobStatus.RUNNING,
                    config={"batch_mode": True},
                )
                task = JobSourceTask(
                    id=task_id,
                    job_id=job_id,
                    source_type=SourceType.WEB.value,
                )
                batch = ImageBatch(
                    id=batch_id,
                    job_id=job_id,
                    batch_index=1,
                    target_image_count=1,
                    status=BatchStatus.DOWNLOADING,
                )
                window = CandidateWindow(
                    id=window_id,
                    batch_id=batch_id,
                    job_id=job_id,
                    window_index=1,
                    candidate_limit=10,
                    status="OPEN",
                )
                reservation = CandidateReservation(
                    id=res_id,
                    window_id=window_id,
                    batch_id=batch_id,
                    job_id=job_id,
                    job_source_task_id=task_id,
                    source_type=SourceType.WEB.value,
                    source_item_id="test_item_1",
                    status="RESERVED",
                    asset_id=None,
                )
                db.add(job)
                db.flush()
                db.add(task)
                db.add(batch)
                db.flush()
                db.add(window)
                db.flush()
                db.add(reservation)
                db.commit()

            # Step 1 -> Step 2: Standardize from permanent download via RAM buffer into RAM tmpfs staging
            draft = RawAssetDraft(
                source_item_id="test_item_1",
                source_url="https://example.com/sample.jpg",
                dataset_identifier="car",
                license="CC0",
                local_tmp_path=dl_file,
                original_name="sample.jpg",
                annotation_tmp_path=ann_file,
                annotation_format="coco_json",
                width=160,
                height=120,
                classes=["car"],
                metadata={
                    "candidate_reservation_id": str(res_id),
                    "candidate_window_id": str(window_id),
                    "candidate_window_index": 1,
                },
            )
            with RamCandidateBuffer(initial_reservation=len(img_bytes)) as rbuf:
                rbuf.load_from_path(dl_file)
                draft.buffer = rbuf
                with session_scope() as db:
                    from app.curation.db.repositories.asset_repository import AssetRepository
                    svc = StandardizationService(
                        AssetRepository(db),
                        LocalFilesystemStorage(settings.nas_root),
                        min_resolution=(64, 64),
                    )
                    asset, created = svc.standardize_and_promote(
                        job_id, task_id, SourceType.WEB, draft, relevance_score=0.91
                    )
                    self.assertTrue(created)
                    actual_asset_id = asset.id
                    ram_img_path = Path(asset.nas_path)
                    ram_ann_path = Path(asset.annotation_nas_path)
                    perm_dl_path = Path(asset.asset_metadata["download_source_path"])
                    perm_ann_dl_path = Path(asset.asset_metadata["download_annotation_path"])

            # Verify RAM staging is strictly on tmpfs and permanent download is on NVMe work_root
            self.assertTrue(is_tmpfs_path(ram_img_path))
            self.assertTrue(ram_img_path.is_file())
            self.assertTrue(ram_ann_path.is_file())
            self.assertFalse(is_tmpfs_path(perm_dl_path))
            self.assertTrue(perm_dl_path.is_file())
            self.assertTrue(perm_ann_dl_path.is_file())
            self.assertEqual(hashlib.sha256(perm_dl_path.read_bytes()).hexdigest(), img_sha)

            # Simulate container restart / RETRY_PENDING: wipe RAM tmpfs completely
            shutil.rmtree(ram_root / f"job_{job_id}")
            self.assertFalse(ram_img_path.exists())
            self.assertFalse(ram_ann_path.exists())

            with session_scope() as db:
                a = db.get(Asset, actual_asset_id)
                a.status = AssetStatus.RETRY_PENDING
                db.commit()

                # Retry reconstructs RAM workspace from permanent NVMe download storage
                a = db.get(Asset, actual_asset_id)
                reconstructed = ensure_ram_staged_asset(a)
                self.assertIsNotNone(reconstructed)
                self.assertTrue(reconstructed.is_file())
                self.assertTrue(is_tmpfs_path(reconstructed))
                self.assertTrue(ram_ann_path.is_file())
                self.assertEqual(hashlib.sha256(reconstructed.read_bytes()).hexdigest(), img_sha)
                a.status = AssetStatus.RELEVANCE_PASSED
                db.commit()

            # Step 3: Finalize batch -> persists permanent outputs to nas_root & cleans up RAM staging
            with session_scope() as db:
                orch = BatchOrchestrator(db, job_id)
                manifest_path = orch.create_batch_manifest(batch_id)
                self.assertIsNotNone(manifest_path)
                self.assertTrue(manifest_path.is_file())
                self.assertFalse(is_tmpfs_path(manifest_path))

                a = db.get(Asset, actual_asset_id)
                perm_final_img = Path(a.nas_path)
                perm_final_ann = Path(a.annotation_nas_path)
                self.assertTrue(perm_final_img.is_file())
                self.assertTrue(perm_final_ann.is_file())
                self.assertFalse(is_tmpfs_path(perm_final_img))
                self.assertEqual(hashlib.sha256(perm_final_img.read_bytes()).hexdigest(), img_sha)

            # Confirm RAM workspace was completely cleaned up after Step 3 persistence
            self.assertFalse((ram_root / f"job_{job_id}").exists())

            # Option B: simulate batch upload completion (NAS_VERIFIED -> COMPLETED)
            # and verify download source files are pruned immediately with zero 6-hour wait.
            from app.curation.storage.ram_buffer import cleanup_download_source_files
            from app.curation.tasks.cleanup_tasks import purge_orphan_work_dirs

            with session_scope() as db:
                a = db.get(Asset, actual_asset_id)
                a.status = AssetStatus.COMPLETED
                a.nas_path = f"nas://remote/{actual_asset_id}.jpg"
                db.commit()
                pruned = cleanup_download_source_files([a])
                self.assertEqual(pruned, 2)
            self.assertFalse(perm_dl_path.exists())
            self.assertFalse(perm_ann_dl_path.exists())

            # Recreate a terminal download file and verify purge_orphan_work_dirs
            # deletes it immediately without any 6-hour TTL hold.
            perm_dl_path.parent.mkdir(parents=True, exist_ok=True)
            perm_dl_path.write_bytes(img_bytes)
            with session_scope() as db:
                job_row = db.get(Job, job_id)
                job_row.status = JobStatus.COMPLETED
                db.commit()
            purge_orphan_work_dirs()
            self.assertFalse((settings.work_root / "downloads" / f"job_{job_id}").exists())

        finally:
            with session_scope() as db:
                job_row = db.get(Job, job_id)
                if job_row is not None:
                    db.delete(job_row)
                    db.commit()
            shutil.rmtree(dl_scratch, ignore_errors=True)
            shutil.rmtree(settings.work_root / "downloads" / f"job_{job_id}", ignore_errors=True)
            shutil.rmtree(settings.nas_root / f"job_{job_id}", ignore_errors=True)
            shutil.rmtree(ram_root / f"job_{job_id}", ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

# NAS-backed asynchronous DVC versioning — 29 December 2026

Deployed image: `datanexus-api:20261229T140818Z-nas-dvc`.

## Behavior

Freeze now persists a queued version and returns HTTP 202 immediately. A dedicated CPU-only Celery worker consumes `versioning`, with concurrency one and late acknowledgements. Versions exposes queued/running/completed/failed state and stages/counts. The page polls every three seconds while a version is pending and enables Download ZIP only after completion. Duplicate active requests return HTTP 409 instead of waiting on a project lock.

The short admission transaction takes a NOWAIT project-row lock. Asset, annotation and manual-file metadata are read and detached before NAS IO, ending that database transaction. Image embeddings are deferred. Progress writes use separate short transactions. Missing NAS files fail the snapshot rather than silently publishing incomplete data.

Sources are read through one persistent SFTP client per freeze. Actual DVC objects are pushed through the official DVC SSH backend to:

`nas_data/ai_data_collection/.datanexus_dvc/dvc/objects`

Git bundles containing recoverable version metadata are saved under:

`nas_data/ai_data_collection/.datanexus_dvc/dvc/repos/<project UUID>/`

These paths are relative to the configured SFTP share/root. This namespace is separate from original source folders. The saved NAS default storage path (`data_automation` at the SFTP root) was not writable, so the active deployment explicitly sets `DVC_NAS_ROOT` to the verified shared-storage namespace above.

The server retains a Git metadata repository; local images/annotations/DVC cache are disposable and removed after successful NAS push and version-row completion. The legacy `/data/dvc_remote` remains untouched as a rollback copy. Existing immutable Git tags are preserved. Their download worktrees use the NAS location recorded in the migrated version manifest even if an old tag's tracked configuration names the old local remote.

Credentials are stored only in ignored `.dvc/config.local` files with mode 0600; they are not command arguments, Git contents, ZIP contents or version manifests. Downloads use unique ZIP filenames and isolated temporary caches. Filesystem project locks serialize freezing, worktree preparation and cache cleanup across processes. Archive members retain their directory structure.

The export-format preference is metadata only; snapshots preserve source annotations. The modal now states this instead of implying format conversion.

## Changes

- `backend/app/project/dvc_service.py`: NAS SSH remote configuration, persistent source connection, short metadata transaction, progress callback, strict source errors, NAS Git bundle backup, cross-process locks, cache cleanup and migrated-version retrieval.
- `backend/app/project/version_tasks.py`: background execution, stage reporting, completed/failed state and local-cache cleanup.
- `backend/app/project/router.py`: immediate 202 admission, conflict rejection, dispatch-failure reporting and pending-download rejection.
- `backend/app/curation/tasks/celery_app.py`: registration and routing for the versioning queue.
- `backend/pyproject.toml`, `backend/uv.lock`: declare and lock SSH-capable DVC. The lock had been out of sync with pre-existing declared DVC/OCR dependencies; the deployed tested runtime was retained rather than reinstalling all dependencies. Only `dvc-ssh==4.3.0` and `sshfs==2026.12.0` were added to the runtime image.
- `deploy/Dockerfile.curation`: package the SSH backend and current application code on the tested runtime.
- `docker-compose.yml`, `deploy/progress.override.yml`: independent non-GPU version worker, NAS root configuration and versioned image selection.
- `frontend/src/pages/projects/ProjectDetailPage.tsx`: background-job feedback, polling, progress/failure display and download availability.
- `backend/tests/test_dvc_runtime.py`, `backend/tests/test_nas_version_jobs.py`: offline DVC operations, admission/duplicate/broker-failure behavior, private credential configuration, persistent NAS sessions and strict missing-source handling.
- `scripts/migrate-dvc-to-nas.py`: migrate all legacy version objects using `dvc push --all-commits`, save a NAS Git bundle, then update version manifests. The legacy local object store is preserved.

## Verification

- Python compilation, dependency-lock consistency (`uv lock --check --offline`), active Compose validation and frontend TypeScript/Vite build passed.
- 21 targeted tests passed in 25.39 seconds; one Celery task-queue attribute deprecation warning.
- Full-size new `v1.1` freeze returned 202 in 0.13 seconds and completed in 256.7 seconds with 12,000 images and 12,000 annotations. The worker reported success in 254.44 seconds. Both v1.0 and v1.1 are completed.
- Live isolated NAS test created v1/v2, removed the local cache, and retrieved both versions with their original bytes. Temporary source/test directories were removed.
- Live HTTP test returned 202 in 0.13 seconds and 0.02 seconds; duplicate admissions returned 409. Real Redis/Celery execution updated progress, completed both snapshots and served authenticated ZIP downloads with expected contents. Temporary project/job/asset/version records were removed; original projects were not modified by this fixture.
- The original long-running Dog `v1.0` request completed just before API restart. Its 12,000 images and 12,000 annotations were migrated to the NAS without changing its Git tag.
- Cold recovery of that real `v1.0` through the gateway passed: 12,000 image members, 12,000 annotation members and all ZIP CRC checks. Local project cache was removed before recovery. Elapsed time: 157.7 seconds.
- Existing database lock backlog cleared after the old synchronous requests were stopped. No schema migration was needed.
- API and version worker have zero restarts and no OOM flag. API/gateway health returned HTTP 200.

## Operational limits

A first snapshot must still read/hash source files and preserve immutable objects on NAS; it does not merely save editable source paths. Temporary disk capacity is required for staging and ZIP retrieval. The server root disk remains close to full; unrelated images/data were not pruned.

Separate pre-existing NVIDIA runtime/CDI damage still prevents `worker-io`, `worker-batch`, `worker-nas` and `worker-gpu` from starting. DVC uses the new CPU-only worker and does not depend on those services. This deployment does not repair the host NVIDIA Container Toolkit.

Very large or slow downloads can still exceed the gateway's existing 300-second read timeout; creation itself no longer depends on that timeout. The tested full dataset download finished within it. Worker interruption and arbitrary NAS outages are reported/recoverable operational conditions, not a zero-error guarantee.

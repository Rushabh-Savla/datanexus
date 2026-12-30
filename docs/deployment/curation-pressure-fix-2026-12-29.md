# Curation memory and batch recovery update — 29 December 2026

Image: `datanexus-api:20261229T115711Z-curation`.

## Changes

- `backend/app/curation/storage/ram_buffer.py`: cgroup v2 pressure excludes inactive file and reclaimable slab cache, while retaining anonymous, tmpfs and unreclaimable slab usage. Missing/malformed optional statistics retain the raw reading.
- `backend/app/curation/tasks/batch_orchestration.py`: empty promoted-candidate dedup returns before loading project references; batch lock expires after 300 seconds; upload-stage re-entry preserves asset associations, resumes existing transfers and reconciles fully uploaded batches before dispatching the next batch. Manifest preparation prunes safe completed RAM directories, can drain from permanent download references under backpressure, and deletes copied rollover RAM files only after the permanent manifest and DB paths commit. Active transfers and pending local assets protect completed folders from pruning.
- `backend/app/curation/tasks/orchestration_tasks.py`: top-ups yield to upload-stage batches or a latest FULL candidate window instead of acquiring more candidates.
- `backend/app/curation/tasks/cleanup_tasks.py`: active jobs can release completed batch RAM directories only when no active transfer or unuploaded asset references them; refreshes backpressure afterward.
- `docker-compose.yml`: raised DB to 640 MiB, Redis to 512 MiB, API to 768 MiB, batch worker to 1536 MiB and Flower to 384 MiB. IO remains 4 GiB and Beat remains 256 MiB.
- `deploy/progress.override.yml`: applies the same limits to the actual running Compose project and selects the tagged backend image for application services. There is no standalone orchestration worker in this stack; the 4 GiB IO worker consumes that queue.
- `deploy/Dockerfile.curation`: packages backend code on the existing tested CUDA/dependency runtime without reinstalling dependencies.
- `backend/tests/test_curation_pressure_recovery.py`: regressions for effective memory accounting, empty dedup, upload re-entry, top-up guards, pressure-safe manifest drain, rollover-file removal and protected completed-directory cleanup.
- `backend/tests/test_batch_processing_worker.py`: checks the 300-second lock expiry.

## Validation observed

- `python -m py_compile` passed for all four modified Python modules. Host compilation used a writable `PYTHONPYCACHEPREFIX` because existing caches are root-owned.
- Active configuration: `scripts/progress-stack.sh config --quiet` passed.
- Development configuration: `docker compose --env-file /home/easemyai/Documents/datanexus/.env config --no-env-resolution --quiet` passed. This checkout has no `.env`; production credentials were not copied into it.
- 39 tests passed in 21.50 seconds against the final built image: `test_ram_only_pipeline.py`, `test_curation_pressure_recovery.py`, `test_batch_processing_worker.py`, and `test_nas_queue_isolation.py`. One existing `datetime.utcnow()` deprecation warning. PostgreSQL and Redis were disposable, on a separate Docker network with synthetic data and separate storage. Test containers and network were removed afterward.
- Workers reported no active tasks before shutdown; all five existing jobs and 44 batches were completed. Counts remained five and 44 after recreation.
- A private predeployment PostgreSQL dump, Compose snapshot and release image/source hashes are retained in `.release-artifacts/20261229T115711Z-curation/`. These are ignored by Git. Database schema was already at migration head `0009_annotation_resume`; no schema changes were introduced by this fix.
- Application services were stopped gracefully. Redis and PostgreSQL were stopped gracefully before increasing their memory limits. The configured Redis port is **16378**, not 6378.
- `redis-cli -p 16378 BGSAVE` returned `Background saving started`; subsequent persistence status showed `rdb_bgsave_in_progress:0` and `rdb_last_bgsave_status:ok`.
- Gateway `/health` returned HTTP 200 with `status:ok`.
- `purge_orphan_work_dirs.run()` returned `scanned:8, removed:0, skipped_pending_offload:0, reclaimed_bytes:0`; no cleanup exception. Importing the application still logs an existing deferred mapper-configuration warning.
- API effective memory pressure was approximately 0.228 and RAM staging backpressure was `False`.

## Remaining deployment blocker

The host driver works (`NVIDIA RTX A4000, 580.196.11`), but NVIDIA Container Toolkit was removed by the earlier host package repair. The stale `/var/run/cdi/nvidia.yaml` references the absent `libnvidia-egl-gbm.so.1.1.3`; the host now has `1.1.4`. Consequently `worker-io`, `worker-batch`, `worker-nas` and `worker-gpu` cannot start. All inherit GPU requests from the existing configuration. Their startup attempts failed before launching application code.

API, PostgreSQL, Redis, Beat, Flower, sync, reporting and gateway run with zero Docker restarts and no OOM flag. Approximate observed memory usage: API 151/768 MiB, PostgreSQL 32/640 MiB, Redis 6/512 MiB, Beat 144/256 MiB and Flower 146/384 MiB. Worker IO verification and an all-workers-running claim remain blocked.

The host repair simulation installs exactly four packages and removes none:

```bash
sudo apt-get install nvidia-container-toolkit=1.19.1-1 nvidia-container-toolkit-base=1.19.1-1 libnvidia-container1=1.19.1-1 libnvidia-container-tools=1.19.1-1
sudo nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml
```

Sudo requires the user's password, so these commands have not been executed by the agent. CDI regeneration follows NVIDIA's [official documentation](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html).

After host repair:

```bash
scripts/progress-stack.sh --profile gpu up -d --no-deps --no-build worker-io worker-batch worker-nas worker-gpu
docker exec unified_worker_io nvidia-smi
docker exec unified_worker_io /app/.venv/bin/python -c 'from app.curation.storage.ram_buffer import get_container_memory_pressure, LocalStagingManager; print(get_container_memory_pressure()); print(LocalStagingManager().is_staging_backpressure_active())'
```

Recheck all container status/restart counts and worker queues after startup. No new live collection job was started; multi-batch recovery paths were exercised by isolated regression tests, not a production load test. The requested five-minute lock expiry can elapse during a long processing pass; it is a bound on crash recovery time, not lease renewal.

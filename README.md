# DataNexus

DataNexus collects images, filters and deduplicates candidates, prepares datasets, assigns annotation work, and records submissions, reviews, and reports. React and Nginx provide the web interface; FastAPI serves the API; PostgreSQL stores application records; Redis and Celery coordinate background work.

## Current production deployment

The server uses versioned Docker images for application code and retains its existing database and media storage. The main deployment folder is:

```text
/mnt/stroage_1/projects/unified_platform/
├── docker-compose.yml
├── .env
└── releases/
    └── 20261224T123837Z/
        ├── release.json
        ├── reviewed-server-source.tar.gz
        ├── server-upgrade-2026-12-24.md
        └── production-plan-v3/
            ├── release.compose.json
            ├── rollback.compose.json
            └── nginx/
```

The root `docker-compose.yml` includes the private release configuration using a relative path. Keep the `releases/` directory: the running deployment uses its server configuration and nginx configuration. Release files are excluded from Git tracking on the server.

| Component | Production value |
| --- | --- |
| Server | `192.168.1.26` |
| Backend, API and worker image | `datanexus-api:20261224T123837Z` |
| Frontend/gateway image | `datanexus-web:20261224T123837Z` |
| Web interface | `http://192.168.1.26:8082/` |
| API documentation | `http://192.168.1.26:8082/api/docs` |
| Health endpoint | `http://192.168.1.26:8082/health` |
| Desktop client server URL | `http://192.168.1.26:8083` |
| Additional gateway listener | `http://192.168.1.26:8084/` |
| API container port | `8000` |
| PostgreSQL / Redis host ports | `5436` / `6378` |
| Flower host port | `5555` |

These are server-specific values, not mandatory ports baked into the application images. The development checkout uses different defaults, including gateway port `18082` and API port `18000`.

The private `release.compose.json` snapshots the server's actual environment and contains credentials. Editing the retained checkout's `.env` alone does not update that snapshot. Change the private server configuration or generate a reviewed replacement when changing settings. Preserve signing keys, credential-encryption keys, existing volume names, and NAS paths during updates. Do not commit private release files.

The server's retained source checkout may be older than its running images. For source matching this release, use `reviewed-server-source.tar.gz`; it includes the reviewed server-specific changes. The server's external SAM3 inference service and separate annotation-controller/video stacks were not replaced by this application upgrade.

## End-to-end workflow

1. **Create a project and configure collection.** Choose labels, task type, sources, target count, and AI/storage settings. Available inputs include web images, Kaggle, Roboflow, YouTube, supported dataset connectors, and NAS images or videos, depending on configuration.
2. **Download to SSD storage.** Source archives and downloaded image files use the work volume. Dataset connectors can reuse a shared cache. Permanent download references support retries without relying on RAM surviving a restart.
3. **Filter candidates in bounded windows.** Workers standardize images, evaluate configured quality/relevance rules, and perform duplicate checks. SAM3 supports filtering and draft annotation; the production release retains the server's remote SAM3 integration.
4. **Persist and deliver accepted images.** Accepted images and manifests use RAM-backed staging during processing. Final files are persisted to durable local storage or transferred to NAS with verification. RAM cleanup follows the applicable durable-persistence/transfer path. Nonempty finalized batches can be delivered before the nominal batch target is reached; collection can continue to fill the job's shortfall.
5. **Prepare the annotation dataset pool.** Collection results are linked to a project dataset. NAS imports can reuse matching sidecar labels; missing labels can receive generated drafts. Ambiguous or incompatible labels require review.
6. **Assign and annotate.** Assign prepared images to an annotator. The desktop client retrieves manifests, downloads its workspace, and opens X-AnyLabeling. Downloaded files or opened images do not by themselves prove annotation completion.
7. **Submit, resume, and rework.** The server records submissions, revision receipts, confirmed background declarations, and review state. Server-acknowledged progress supports resuming on another authorized workstation. Unsynced local drafts still need submission. Historical annotation progress and the current rework queue are tracked separately.
8. **Review, export, and report.** Reviewers approve or return work, managers inspect assignment distribution, and configured export/versioning and reporting workflows produce dataset outputs and reports.

OCR transcription/correction and configured remote model backends are additional workflows. They require their corresponding inference service or dependencies; their presence in the code does not mean every optional backend is configured on every deployment.

## Storage, progress, and recovery

```text
Source ZIPs / images
        ↓
SSD work volume: shared source cache and durable downloads
        ↓
Bounded candidate windows → RAM filtering and staging
        ↓
Durable local output or verified NAS delivery
        ↓
Dataset preparation → assignments → annotation → review
```

| Setting or behavior | Current behavior |
| --- | --- |
| Shared RAM staging | 2 GiB tmpfs capacity and staging quota on production; allocated as used, not a reservation of all system RAM |
| Staging backpressure | Pause around 80%; resume at or below 65%; container memory pressure can trigger an earlier pause |
| Candidate window / accepted batch defaults | 600 images each; effective sizes can vary with remaining targets and job configuration |
| NAS processing | A separate `worker-nas` consumes the NAS queue, keeping delivery/recovery independent of long download tasks |
| NAS reconciliation | A periodic check runs every 30 seconds to discover actionable transfers and recover retained late batch assets |
| Storage panel | Dashboard readings refresh every 15 seconds; show filesystem usage, tmpfs backing, capacity, update time, and stale/error states |
| Project order | Projects with running/discovering jobs first, newest job start first; other projects follow by latest job start, with no-job projects last |

The download-volume usage is filesystem-wide and includes other data on that filesystem. Storage capacity does not prove that a collection job is advancing: compare download, filtering, accepted, and delivery counters over time and inspect worker logs. Recovery respects retry eligibility; missing source files, exhausted retries, or unavailable external services may still need investigation.

PostgreSQL stores sourcing records in `curation` and annotation records in `annotation`. Dataset lineage links collection jobs to prepared datasets. Redis stores task coordination and queue state. Actual image/annotation bytes remain in NAS or configured persistent platform storage; database entries retain their paths and relationships. Submitted annotation content and revision receipts are also stored in PostgreSQL where recorded.

## Desktop client and annotation progress

Use **Team → Desktop App → Download** for the packaged client. The production image contains the client under `/app/local-app`; a host `local-app/` code mount is not required for that production download. Workstation credentials, local `.env`, `config.env`, and saved login files are excluded from the release package.

The desktop application runs on annotator workstations, not in the web gateway. Configure it with the production server URL and sign in using the assigned account. Existing server-side progress is authoritative; retain unsynced drafts before changing workstation or reinstalling the client. Use the updated client to access the latest progress/resume behavior.

The development repository's [local-app guide](local-app/README.md) covers workstation setup. If a development deployment mounts a client directory for packaging, keep personal workstation credentials out of that directory.

## Production operations

Run these commands on the server:

```bash
cd /mnt/stroage_1/projects/unified_platform

docker compose --profile '*' ps
docker compose --profile '*' logs --tail 100 api worker-nas worker-batch
docker compose --profile '*' logs --tail 100 worker-io worker-orchestration worker-gpu
docker compose --profile '*' logs --tail 100 sync-worker worker-reporting
curl -fsS http://127.0.0.1:8082/health
```

| Service | Responsibility |
| --- | --- |
| `api`, `nginx` | Application API and web gateway |
| `worker-io`, `worker-io-slow` | Source I/O and configured slow-source tasks |
| `worker-orchestration` | Source/job coordination callbacks |
| `worker-batch` | Batch processing and shortfall coordination |
| `worker-gpu` | Filtering and automatic annotation tasks; configured inference can be remote |
| `worker-nas` | NAS delivery, health checks, and transfer reconciliation |
| `sync-worker` | Catalog/workspace and annotation synchronization jobs |
| `worker-reporting`, `beat`, `flower` | Reports, scheduled dispatch, and task monitoring |
| `db`, `redis` | Persistent application database and task broker/state |

Do not use a source-development startup script as the production update procedure. The deployed API startup does not recreate users or automatically apply migrations. Source edits in the retained checkout do not change the code already packaged in the running images.

## Updating production without replacing its data

1. Review the source/version difference and retain server-specific integrations.
2. Build versioned application images and verify the transferred image IDs/checksums.
3. Back up PostgreSQL, Redis state, and server deployment configuration; test database restoration in isolation.
4. Rehearse required migrations and compare existing records before touching production.
5. Review the server plan: retain its ports, environment, signing/encryption keys, existing volumes, networks, and NAS paths. Include every existing worker and any new queue consumer.
6. Drain application writes and active tasks, capture a final database/state backup, and apply reviewed migrations explicitly.
7. Replace application containers while keeping PostgreSQL, Redis, and existing data storage in place. Check readiness, data counts, assignments, file readability, and job activity before declaring the upgrade complete.

For this server, the agreed backup scope is **PostgreSQL, Redis state, and configuration/source only**. No NAS image/annotation JSON or work-media backup archives are retained. Existing NAS files remain in place. Backups stay outside the project at `/mnt/stroage_1/backups/`.

Keep previous images and the private rollback configuration. Code rollback and database restoration are separate operations: restoring an older dump after new submissions would discard newer work. Do not automatically downgrade the database.

Never use `docker compose down -v`, volume pruning, Redis queue flushing, `alembic stamp`, or a local development database restore as a routine production update step.

The [24 December deployment report](docs/deployment/server-upgrade-2026-12-24.md) records migration revisions, original-data verification, backup locations, and rollback limitations. A copy is also stored inside the production release directory.

## Development repository

The source checkout contains backend code/migrations/tests, the React frontend, desktop-client source, Docker definitions, and operational tools. Its source-mounted development Compose setup differs from the deployed production image configuration.

| Path | Responsibility |
| --- | --- |
| [backend/app/project/](backend/app/project/), [backend/app/curation/](backend/app/curation/) | Projects, collection, source connectors, filtering, storage, and exports |
| [backend/app/annotation/](backend/app/annotation/), [backend/app/handoff/](backend/app/handoff/) | Assignments, submissions/review, dataset preparation, and lineage |
| [backend/app/workers/](backend/app/workers/) | Worker entrypoints and sync implementation |
| [backend/alembic/](backend/alembic/), [backend/tests/](backend/tests/) | Database migrations and tests |
| [frontend/src/](frontend/src/) | Admin and annotation UI |
| [local-app/](local-app/README.md) | Desktop application source and launchers |
| [docs/](docs/) | User, architecture, deployment, and migration documentation |

Use a separate development checkout/environment. Backend development uses Python 3.13 and uv; frontend development uses Node.js 22.12+ and npm. Install backend dependencies with `uv sync --locked` in `backend/`; use `npm ci`, `npx vitest run`, and `npm run build` in `frontend/`. Database integration tests require a disposable `test_*` database, separate Redis/storage, and disabled production integrations. Do not point tests at the production `.env` or NAS output destination.

The image-release build/planning tools are documented in `deploy/image-release/README.md` in the development checkout. For broader reference, see the [user guide](docs/guides/USER_GUIDE.md), [database migration guide](docs/guides/DATABASE_MIGRATION.md), and [deployment guide](docs/guides/DEPLOYMENT.md). Where older source-development instructions differ, the current production configuration and release-specific report are authoritative.

## Verification recorded for release 20261224T123837Z

- 35 automated annotation-progress, recovery, storage, and ordering checks passed on the isolated restored database.
- All 29 pre-existing application tables retained identical row counts and content fingerprints across both rehearsal and production migrations; the migrations added three feature tables.
- Live health/readiness, dashboard counts, assignment access, an existing NAS image, remote SAM3 inference, shared RAM staging, and the packaged desktop download were checked.
- The later folder consolidation recreated only nginx; other application, database, and Redis container IDs were unchanged.

These are checks performed for this release, not a guarantee that every optional integration or future collection job has been exercised.

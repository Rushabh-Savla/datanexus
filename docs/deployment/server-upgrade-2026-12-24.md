# Production image upgrade — 24 December 2026

Destination: `easemyai@192.168.1.26`, deployment entrypoint
`/mnt/stroage_1/projects/unified_platform/docker-compose.yml`.

Application release: `20261224T123837Z`.

- Backend/API/workers: `datanexus-api:20261224T123837Z`.
- Web frontend: `datanexus-web:20261224T123837Z`.
- Reviewed merged source: `reviewed-server-source.tar.gz` in the server release directory.
- Server release directory: `/mnt/stroage_1/projects/unified_platform/releases/20261224T123837Z`.
- Private production configuration: `production-plan-v3/release.compose.json` in that directory.
- The deployment entrypoint includes that private configuration. API, workers and frontend
  now run packaged image code rather than mounting the source checkout.
- Original source checkouts and the server's `.env` remain in place. Server-specific SAM3
  HTTP inference changes were merged into the release; the separate inference process,
  annotation-controller stack and video stack were left unchanged.

## Preserved server configuration and storage

Public gateway ports remain **8082, 8083, 8084**. PostgreSQL remains on **5436**,
Redis on **6378**, and Flower on **5555**. The API still listens on internal port **8000**.
The original signing and credential-encryption key digests were compared successfully.

The original database/Redis containers, external volume names, networks, NAS paths,
work data, staging data, credentials mounts and model-cache mounts were retained.
A separate shared tmpfs volume, `unified_platform_release_ram_staging_2g`, supplies
2 GiB RAM staging. The new NAS worker consumes the NAS queue independently of downloads.

The private release configuration snapshots the server's actual environment. It contains
secrets and must remain private (mode 0600 under a mode 0700 directory). It must not be
committed. Editing the old checkout's `.env` alone does not change that snapshot; update
the private server configuration or generate a reviewed replacement when changing settings.

## Backup scope

At the user's request, backups retain **PostgreSQL, Redis state, and deployment
configuration/source only**. No NAS image/annotation JSON or work-media backup archives
were retained. Initially generated media-copy archives were removed; original files were
not moved or deleted.

Backup directory on the server:
`/mnt/stroage_1/backups/datanexus-upgrade-20261224T1236`.

Important files:

- `pre-upgrade-final.dump`: final custom-format PostgreSQL backup taken after application drain.
- `baseline.dump`: earlier backup, restored and rehearsed before production changes.
- `database-globals.sql`: PostgreSQL roles/global definitions.
- `redis-pre-upgrade.rdb`: Redis state snapshot.
- `server-configuration-and-code.tar.gz`: original private configuration and source.
- `docker-compose.original.yml`, `nginx-original.conf`: original deployment/routing configuration.

Copies of PostgreSQL/configuration backups were also retained on the development machine
under the private, Git-ignored `.release-artifacts/server-backup/` directory.

## Migration and verification evidence

The database advanced from `0007_project_dataset_pool` to `0009_annotation_resume`.
The reviewed migrations add OCR and durable annotation-history/submission-operation tables.
No original application table was rewritten by the migration.

The baseline was restored into an isolated internal-network test PostgreSQL instance. All
29 original tables retained identical row counts and content fingerprints after migration.
The same comparison passed on production while application writes were drained. Evidence
JSON files are retained privately in the server release directory:

- `before-migration-fingerprints.json`, `after-migration-fingerprints.json` (rehearsal).
- `production-before-migration.json`, `production-after-migration.json` (production).
- `infrastructure-before.json` (original PostgreSQL/Redis container identities).

Baseline values preserved across production migration:

| Record type | Count |
|---|---:|
| Users | 13 |
| Projects | 11 |
| Curation jobs | 33 |
| Assets | 54,704 |
| Annotation submissions | 21,197 |
| Assignments | 43 |

Verification: 35 automated progress/recovery/storage/order tests passed on the restored
copy. The existing remote SAM3 integration accepted an inference request from the merged
release. Live API health, readiness, dashboard counts, assignment listing, NAS image
readability/integrity, shared tmpfs capacity and sanitized desktop-client download passed.
No collection job was started solely to test this deployment.

## Operations and rollback

Inspect the deployed application using:

```bash
cd /mnt/stroage_1/projects/unified_platform
docker compose --profile '*' ps
```

Keep the server release directory: the production entrypoint references its configuration
and captured nginx configuration. Keep the previous images and source checkouts as well.

`production-plan-v3/rollback.compose.json` pins original application image IDs and original
source/data mounts. Its API startup bypasses old automatic migration/bootstrap commands.
It was configuration-validated; a complete production rollback was not executed.

Rollback must first drain writes and account for the new NAS worker. Do not blindly
restore an old database dump after new user writes: that would lose newer work. Do not
run schema downgrades without a compatibility/recovery review. The feature migrations
are additive, and code rollback is a separate operation from database restoration.

Never use `docker compose down -v`, volume pruning, Redis queue flushing, `alembic stamp`,
or a development database restore as part of a normal application update.

## Consolidated project layout

The release directory was moved under `unified_platform/releases/20261224T123837Z`.
The root `docker-compose.yml` now includes the private release configuration using a
relative path. `/releases/` is excluded from the server repository's Git tracking.
All existing volumes, public ports, networks and runtime environment values were preserved.
Only nginx was recreated to update its configuration bind mount; API, worker, PostgreSQL
and Redis container identities were verified unchanged. PostgreSQL/configuration backups
remain outside the project under `/mnt/stroage_1/backups/`.

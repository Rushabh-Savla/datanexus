DataNexus image release
======================

This bundle contains application images and planning tools, never a database, uploaded
media, NAS credentials, workstation credentials, or the local .env file. The API image
uses the exact locally tested dependency-runtime image, pinned by image ID in release.json.
It is a release snapshot, including current uncommitted fixes; Git HEAD alone does not
identify its contents. release.json records SHA-256 hashes of packaged source files.

1. Build on the development machine

   python3 scripts/build-image-release.py \
     --desktop-source /path/to/fixed-desktop-client \
     --output /path/to/new-release-directory

The build does not restart or change running services. The archive includes both images.
The desktop installer source is allowlisted; local .env, config.env, login tokens, virtual
environments, and caches are excluded. Existing dependency declarations must match the
tested runtime; a dependency change requires a separate fresh base build and testing.

2. Inspect the destination (read-only; safe to share the resulting inventory)

   python3 server-inventory.py --project EXISTING_PROJECT > server-inventory.json

Do not assume the server's Compose project name, host ports, or volume names match local.
The inventory intentionally omits environment values and volume driver credentials.

3. Transfer and verify on the destination

   sha256sum -c SHA256SUMS
   docker image load -i datanexus-RELEASE.images.tar.gz

Loading images does not replace running containers. Check available space before transfer.
Do not overwrite the running server's code folders or Compose file during this step.

4. Generate a PRIVATE plan on the destination

   python3 plan-server-release.py --project EXISTING_PROJECT \
     --release ./release.json --output /private/path/to/new-server-plan

The planner reads the live containers and their original Compose configuration. It:
- requires loaded image IDs to match release.json and the server architecture;
- refuses discrepancies between configured and live published ports and storage mounts;
- preserves the server's current environment, signing/encryption keys, storage, and ports;
- makes existing volume and network names explicit and external (never creates replacements);
- replaces code/frontend mounts with packaged images, retains other mounts;
- copies the running gateway's /etc/nginx configuration for unchanged routing/TLS behavior;
- adds NAS and batch workers if missing, using the existing IO worker's environment/storage;
- removes API bootstrap-user creation and automatic migration from its startup command;
- emits rollback configuration pinned to the currently running image IDs.

IMPORTANT: Generated Compose JSON files contain existing SERVER SECRETS. They are mode 0600
inside a mode 0700 directory. Do not post, commit, or transfer these private plans publicly.
The planner never stops containers, modifies the DB, migrates, or applies the plan.

5. Rehearsal and deployment (operator review required; not an automatic script)

Before any production write:
- Review the exact old/new code and schema difference, including pending Alembic revisions.
- Verify GPU/driver compatibility, resources, queue consumers, RAM tmpfs sharing and limits.
  The planner preserves existing mounts; it cannot invent a missing shared tmpfs correctly.
- Restore PostgreSQL into isolated test storage. Use synthetic or explicitly approved media
  samples as needed; do not copy original NAS media unless included in the agreed backup scope. Use a separate
  Redis, DB and NAS destination; disable Beat/outbound production integrations in the clone.
- Stop new writes and scheduled dispatch; drain annotation uploads and running Celery tasks.
  Do not kill tasks holding the only RAM copy of an image. Preserve Redis; do not flush queues.
- Capture a consistent PostgreSQL backup, Redis state, server .env/credentials/keys,
  original Compose files, Alembic revision, and count baselines. Follow the owner's backup
  scope for external files: this server retains DB/state/configuration/source backups only;
  original NAS images and annotation JSON stay in place without media backup copies.
  Test restoration, not merely existence of the backup file. Keep an off-host copy.

Migrations must be explicitly reviewed and applied AFTER backup and before startup. Do not
use alembic stamp, reset schemas, seed/reset users, or restore the development database.
Use the release image's Alembic with the server's existing credentials and exact DB endpoint.

Apply only the reviewed APPLICATION service names with --no-deps --no-build; keep the
existing database and Redis containers running. Never use down -v, volume prune, --renew-anon-volumes,
or --remove-orphans. Do not run a bare `up` against an unreviewed configuration.

Validate original data counts, file readability, credentials, annotator resume, queued tasks,
NAS checksums, active job advancement, storage reporting and project ordering. Verify all
producers/consumers use compatible code and the new nas_transfer queue has a live consumer.

Rollback: keep the previous images, original server source folders and frontend build, plus
the migration revision and backups. The rollback Compose file is a starting point for code
rollback only. Do NOT blindly downgrade a DB or restore a backup after new production writes:
that can lose newer work. DB rollback requires a separate reviewed compatibility/recovery plan.

# Local-app implementation handoff

Implement the local-app half of cross-device progress. Backend changes are available
in `/home/easemyai/datanexus-progress-fix` on `fix/cross-device-progress`.
Read `docs/implementation/cross-device-annotation-progress.md` there for the exact
implemented contract. Work in an isolated checkout and preserve existing changes.
Do not submit test data to the running production service.

Implement in this order:

1. Stop deletion/acknowledgment based on aggregate counts or image IDs. Preserve RAM,
   SSD, backups and queued payloads. A receipt for revision A must never delete B.
   `storage.mark_submitted` currently ignores revision_hash and RAM cleanup unlinks
   files before later hash-aware handling. Retain files while editor writers are active.
2. Persist immutable source revisions, finalized outgoing payloads and submission
   operations BEFORE sending. Finalize `_prepare_submission_task_types` first, then
   freeze payload bytes/digest and operation ID. Store the source-to-payload relationship.
3. Use `/api/v1/submissions/revisions/bulk` and `/reconcile` exactly as documented.
   Persist/validate each receipt's operation, client revision, assignment/file,
   generation/work round and stored digest. Only stored_exact/duplicate_exact with
   matching fields acknowledge that snapshot. Unknown outcomes retain content and
   retry/reconcile the same operation ID and unchanged payload. Conflicts preserve edits.
4. Use assignment.progress for backend lifetime/current-member/original remaining/
   rework counts. Keep completed_count as current-review progress and daily counts
   separate. Do not subtract lifetime historical membership from current assignment size.
   Show incomplete history and status conflicts; never infer zero on refresh failure.
5. Treat remaining manifests as eligibility lists, not deallocation snapshots.
   Full membership can update membership only after a complete successful response.
   Neither manifest type acknowledges an annotation revision. Continue monitoring
   retained unsent alternatives even when an item leaves the remaining list.
6. Scope caches by deployment/server + stable authenticated user ID + assignment/file.
   Use additive, restartable migration. Preserve ambiguous legacy rows/files without
   presenting them as authoritative progress. Bind operations and responses to immutable
   identity/session context; account switches cannot redirect an operation or UI result.
7. Select concrete missing file IDs and request bundle file_ids with original/rework
   queue. Verify inventory and stage returned annotations without overwriting unsent
   revisions. Capture latest_revision_id/work_round_id for submission conflict checks.
8. Adapt activity sync separately: enroll a user-owned device; send X-Device-Token,
   batches <=50, lease_generation, file_checksum, JSON_CREATED/JSON_MODIFIED and
   annotation_metadata. Parse per-event results with accepted/duplicate/rejected,
   reason and expected_version. Preserve original queued events and freeze any adapted
   wire payload separately. Do not fabricate missing historical generations or treat
   activity acceptance as annotation persistence.

Backend constraints:
- v2 batches contain assignment_id/ownership_generation at the root, items as in docs.
- Work-round ID is currently assignment:generation:queue, advertised in manifests.
- Full manifests describe current rows, not historical ownership snapshots.
- Legacy writes to v2-protected images return conflict/upgrade-required errors.
- The backend does not perform local archive cleanup or migration.
- Assignment #7 is outside automatic repair. Never mark unknown history complete.

Test against an ephemeral migrated backend and two independent temporary ROOTs:
2,000 assigned -> Device 1 submits 200 -> fresh Device 2 and web show 200/1,800;
same/next-day relogin; rejection with separate corrections; lost responses;
partial receipts; A acknowledged while B is edited; stale ownership/base revisions;
account/server switches with colliding IDs; empty/failed/full/remaining manifests;
advancing downloads and rework labels; mixed activity receipts; restartable migration.
Assert file bytes/hashes and durable records, not only UI text. Run existing relevant
regressions. Do not claim complete rollout until two real workstation/editor smoke
checks pass. Return changed files, executed results, remaining limits and rollout notes.

# Cross-device annotation progress and exact revision receipts

Implementation date: 2026-12-24. Scope: backend/web changes in branch
`fix/cross-device-progress`, isolated checkout `/home/easemyai/datanexus-progress-fix`.
The original running checkout and its database were not modified.
This document describes implemented server capabilities and the required local-client rollout.

## Problem and verified cause

The local app reconstructed lifetime progress from allocated rows in its device-local
SQLite store. The remaining-only server manifest omitted submitted rows; registration
hid those rows, so a fresh device displayed zero submitted. This was not a daily reset
of server submission history. Activity receipts, NAS upload completion and reviewer
acceptance are separate from durable annotation submission.

A separate local-client defect can delete revision B when an older receipt for A
arrives. This backend release cannot make an unchanged client's cleanup safe. Do not
consider the full cross-device release complete until the local update below passes.

## Flow

```mermaid
flowchart TD
  A[Sign in on any device] --> B[GET assignments and backend progress]
  B --> C[GET full membership or remaining-work manifest]
  C --> D[Choose missing eligible image IDs and queue]
  D --> E[Download bundle and annotation revision inventory]
  E --> F[Client preserves immutable source and finalized submission bytes]
  F --> G[POST exact revision with stable operation ID and base revision]
  G --> H{Ownership and current revision match?}
  H -->|No| I[Conflict receipt: retain local revision]
  H -->|Yes| J[Commit payload, receipt, first-submission fact and upload job]
  J --> K[Exact receipt identifies stored UTF-8 bytes]
  G -->|Response lost| L[Reconcile original operation ID]
  L --> K
  J --> M[Serialized worker skips superseded uploads]
  K --> N[Client acknowledges only matching immutable snapshot]
  N --> B
```

## Durable data

Migration `0009_annotation_resume` adds:

* `annotation.first_submissions`: one first durable submission fact per assignment/file,
  attributed to the submitting user. Review changes do not delete it.
* `annotation.submission_operations`: immutable operation identity, request fingerprint,
  actor and per-revision receipt. Original annotation bytes remain in
  `annotation.annotation_submissions.raw_content`.

Legacy submission and background-declaration handlers also record the first fact.
Backfill uses existing submission evidence in VALID/APPROVED/REJECTED/STALE_GENERATION
states with non-null content, plus background declarations. It does not infer facts
from assignment-item completion flags. These legacy validation states are evidence
from the existing database, not new byte-level v2 receipts. Invalid-schema rows are
excluded. Historical manual/import approvals without submission evidence remain
explicitly unknown. No item states, annotations or assignment #7 are repaired.

## Progress contract

Assignment responses contain additive `progress` fields. They are also available at
`GET /api/v1/assignments/{id}/progress`. Both `/api/v1` compatibility routes and
`/api/v1/annotation` routes share handlers.

| Field | Meaning |
| --- | --- |
| assigned_current_count | Current item rows excluding CANCELLED |
| lifetime_submitted_count | Distinct assignment/file first-submission facts, including historical members |
| submitted_ever_current_count | First-submission facts among current members |
| original_remaining_count | Explicitly workable original items without a first-submission fact |
| rework_remaining_count | REJECTED items or ANNOTATING items with a rejection reason |
| history_unknown_count | Current non-initial states without first-submission evidence |
| history_coverage | complete or partial for the above evidence coverage |
| status_inconsistent | COMPLETED assignment still contains workable item states |
| work_available | Assignment permits work and has original/rework items |

`completed_count` retains its old current-review-state meaning. It is not renamed or
silently changed to lifetime progress. Two rejected images may reduce that old field
while lifetime submissions remain 200 and correction obligations become 2.
Unknown/finalized states are not automatically offered as original downloads.
Daily statistics and timezone reporting are unchanged.

## Manifests and downloads

`GET /assignments/{id}/manifest` remains remaining-work by default.
`include_completed=true` returns full current membership. Optional `queue` filters
original/rework. New fields: `scope`, `complete`, `returned_count`,
`assigned_current_count`, `snapshot_id`, and `progress`. Existing `total_count` still
means returned rows. Snapshot IDs fingerprint the returned states/context/progress;
there is no pagination in this implementation and they are not historical snapshots.
Items expose `queue`, `work_round_id`, `latest_revision_id`.

Work-round IDs currently derive from assignment ID, ownership generation and queue.
They are not a new independent per-image correction-round ledger. Current revision
comparison prevents stale replacements within that context.

`GET /assignments/{id}/bundle` accepts repeated `file_ids` (at most 250),
`queue=original|rework`, `include_annotations=true|false`, and `limit`.
Explicit IDs that are no longer eligible return 409. Request the next missing IDs
rather than repeatedly asking for the first N remaining items. Existing no-ID requests
retain first-N behavior for compatibility. Closed/paused assignments cannot download
work through this endpoint; image-preview access remains separate.

Bundles contain `_bundle_inventory.json` with included IDs, generation and annotation
revision IDs. The latest stored annotation takes precedence over cached labels.
Annotation inclusion is honored. Cache identity includes membership, generation,
annotation revisions and existing sidecar hashes, avoiding stale subset collisions.

## Exact revision submission protocol (version 2)

`POST /api/v1/submissions/revisions/bulk`:

```json
{
  "assignment_id": 52,
  "ownership_generation": 3,
  "items": [{
    "operation_id": "c11ad607-d203-4df4-a01e-80d03cfa407d",
    "client_revision_id": "d6583123-9171-4bf9-99b0-a83764224388",
    "file_id": 101,
    "queue": "original",
    "work_round_id": "52:3:original",
    "base_revision_id": null,
    "submitted_payload_sha256": "<SHA-256 of exact annotation_utf8 UTF-8 bytes>",
    "annotation_utf8": "{\"shapes\": []}"
  }]
}
```

Finalize compatibility transformations before freezing this operation. Keep source
sidecar bytes/digest distinct from the submitted representation. Server validation is
still task-dependent; the example is a structural envelope, not a guaranteed valid
annotation for every task. Limits: 50 distinct operations/images, 16 MiB HTTP body,
per-annotation configured UTF-8 upload limit plus a maximum of 8,388,608 characters,
valid UTF-8 and finite JSON numbers. Choose batch size by serialized bytes as well as item count.

Per-item outcomes are `stored_exact`, `duplicate_exact`, `revision_conflict`,
`ownership_conflict`, or `validation_rejected`. Receipts bind operation/client revision,
assignment/file, generation/work round, server revision and stored payload SHA-256.
Only exact outcomes with matching identity/digest can acknowledge a local snapshot.
Missing or malformed outcomes do not acknowledge anything.

The server hashes and preserves exact submitted annotation bytes. A base-revision
comparison and assignment row lock serialize concurrent writes. Reusing an operation
ID with different input returns 409. A retry of the identical operation returns its
original receipt without adding revisions or upload jobs. Unsupported extra fields,
duplicate IDs and invalid Unicode fail validation before writes.

`POST /api/v1/submissions/revisions/reconcile`:

```json
{"operation_ids": ["c11ad607-d203-4df4-a01e-80d03cfa407d"]}
```

Returns `protocol_version: 2`, `results` containing original receipts or `unknown`.
Only the original submitting user can retrieve an operation receipt, including after
reassignment. Receipts do not expose other users' operations. NAS job status is returned
separately under `upload_states`; it is not authority for deleting arbitrary local data.

A client with an unknown outcome must reconcile/retry the SAME immutable operation.
An unknown lookup is not proof a concurrent original request cannot still commit.
Never regenerate the operation ID or change its payload during a retry.

Legacy aggregate receipts remain non-exact. Legacy writes to images already protected
by the revision protocol are rejected rather than silently replacing them. Old clients
must upgrade before continuing those images.

## Upload ordering

Single and batch workers hold an assignment row lock while checking and publishing.
They skip superseded, rejected, dumped, invalid or cancelled submissions; legacy and
v2 writers take the same assignment lock. Review/dispatch mutations use that lock too.
Thus a delayed A cannot publish after B and overwrite B's annotation. Jobs in separate
assignments can continue concurrently. This favors integrity over same-assignment
upload concurrency; slow NAS operations can delay submissions for that assignment.
NAS hardware/power-loss durability still depends on deployment storage guarantees.

## Web behavior

Assignment list/detail views and manual-assignment tables use backend first-submission progress, display corrections
separately, and refresh when the window regains focus. Detail refresh failures retain
previous data and clearly label it stale; failed item requests no longer become empty
successes. Partial history and contradictory completion states are visible.
Whole-assignment approval now rejects unfinished/failed items; partial acceptance uses
its existing dedicated action. Ordinary allocation excludes images already submitted
by the same user, including negative declarations and historical contributions.
There is no new implicit reassignment override. Current reviewer disposition remains separate. Other project-wide analytics retain
current-state semantics and must not be relabeled as lifetime first submissions.

## Deployment and rollback

1. Review the task-only diff against isolated baseline `d6f975e`; preserve unrelated work.
2. Back up the database and local workstation state.
3. Apply migration 0009 before starting this backend/web build; never roll new code
   onto an unmigrated database. Restart API and sync workers together.
4. Apply and test the local-client preservation/protocol update before enabling v2
   submissions for annotators. Do not rely on an old client's aggregate cleanup.
5. Verify the 2,000/200/1,800 case in staging on two actual workstations.

No production migration, service restart or live submission was performed here.
Rollback application code while retaining the additive tables and receipts. Dropping
these tables would discard newly accumulated history; it is not a routine rollback.
Local archive eviction/retention is outside this backend release.

## Test scope and evidence

See [cross-device-progress-test-results.md](cross-device-progress-test-results.md) for actual executed results and limits.
Tests use an isolated PostgreSQL container/database, real HTTP handlers and auth,
independent device cookie jars, and temporary image/NAS files. Production NAS,
production database, and workstation annotations are never test fixtures.
The desktop/editor is not modified or certified by these backend tests.

# Annotation resume verification

Date: 2026-12-24. Task baseline: `d6f975e` (snapshot of existing work before this fix).
All changes and tests were isolated from the running application.

## Executed checks

| Check | Result | Evidence |
| --- | --- | --- |
| New HTTP/PostgreSQL/filesystem/migration suite | 27 passed | [JUnit](evidence/annotation-progress.xml) |
| Final annotation-fetch guard: targeted download contract rerun | 1 passed | [JUnit](evidence/download-contract.xml) |
| Entire existing frontend suite plus new progress rendering tests | 91 passed, 12 files | [JUnit](evidence/frontend.xml) |
| Web TypeScript + production Vite build | Passed | `npm run build` under Node 22 |
| Existing X-AnyLabeling/curation suite | 5 passed, 3 failed | [JUnit](evidence/curation-regression.xml) |
| Same 3 failing tests against pre-change code | Same 3 failures reproduced | [Baseline JUnit](evidence/curation-baseline.xml) |
| Task diff whitespace check and test-runner shell syntax | Passed | `git diff --check`, `bash -n` |

The three existing failures are:

* `test_e2e_10_other_supported_tasks_images`: export requires accepted OCR annotations.
* `test_curation_export_service_labelme_and_xanylabeling`: expected ZIP annotation path missing.
* `test_sam3_mask_fineness_controls_polygon_detail`: expected generated annotation file missing.

They reproduce on the pre-change snapshot. Their implementation was not changed here;
the broader suite is therefore **not entirely green**, although the new feature suite is.
Build warnings concern existing large chunks and a mixed static/dynamic NAS import.
The feature test warning is an existing Pydantic class-based configuration deprecation.

## New test coverage

* Real login on independent clients and both web/desktop API prefixes.
* 2,000 allocated, 200 exact submissions, fresh client receives 200 lifetime/1,800 remaining.
* Aged submission timestamps and renewed login do not reset counters.
* Full and remaining manifests keep the same authoritative progress.
* Lost response: original operation reconciles after a newer revision is stored.
* Concurrent submissions produce one stored revision and one conflict.
* Different requests cannot reuse an operation ID; another user cannot retrieve receipts.
* Rejection decreases current-review progress while preserving first-submission history.
* Rework submission does not count the same image twice.
* Partial validation, wrong digests, non-finite numeric payloads and stale generations.
* Explicit download IDs advance; original/rework queues and annotation inclusion are honored.
* Correct stored annotation revision included for fresh-device rework.
* Empty remaining work does not reset progress; complete assignment keeps its history.
* Unknown/finalized states without evidence are held rather than offered as original work.
* Delayed single and batch uploads cannot overwrite a newer published revision.
* A real PostgreSQL lock wait verifies concurrent upload/submission serialization.
* Legacy submission and negative/background declarations create first-submission facts.
* Legacy writes cannot replace exact-protocol revisions, including finalized images.
* Original submitting user can retrieve their old receipt after ownership changes.
* Duplicate operation/image IDs, oversized item counts and invalid UTF-8 fail before writes.
* Invalid assignment membership rolls back the whole batch and its history/operations.
* Whole-assignment approval rejects unfinished work; manager overview counters agree.
* Normal allocation excludes an image already submitted by the same user.
* Upgrade from migration 0008 backfills valid/rejected/background evidence, excludes
  invalid-schema evidence, preserves annotation bytes/states, and is restartable.
* Web rendering uses backend lifetime progress even with no local item rows; failed
  refreshes preserve the previous count and show staleness; unknown history/status
  contradictions are visible.

## Reproduce

Requires Docker, the existing backend runtime image `unified_platform-api`, a cached
or available `postgres:16-alpine` image, and host Python/pip for downloading test wheels.
No host Python package installation is performed.

```bash
bash backend/tests/run_annotation_progress_checks.sh
```

The script creates an internal Docker network, tmpfs PostgreSQL, a named test_* DB
and an ephemeral test runner, applies migrations there, executes tests and removes its
containers/network. It mounts backend source read-only. Its test network cannot reach
production NAS, Redis or the production API. Test evidence is written separately.

Frontend commands using a suitable Node environment:

```bash
cd frontend
npx vitest run
npm run build
```

## Scope and outstanding acceptance

These are end-to-end API/database/file-transfer tests with real handlers, authentication
and PostgreSQL. Local NAS storage is a temporary filesystem substitute. Frontend tests
use jsdom and controlled API responses; they are not a real-browser acceptance run.

Not performed: production migration/deployment, production NAS fault injection,
hardware power-loss testing, load qualification, or a real desktop/editor session.
The local application was intentionally left unchanged for the supplied implementation
handoff. The existing local revision-cleanup defect remains until that update is applied.
The full user objective is not release-certified until the local update passes against
these backend contracts and two actual workstations complete the smoke checklist.
No existing annotations, backups, production submissions or assignment #7 were edited.

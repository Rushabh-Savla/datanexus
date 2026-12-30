# DVC runtime fix — 29 December 2026

API image: `datanexus-api:20261229T120602Z-dvc`.

The API launches with `/app/.venv/bin/python` without activating that virtualenv in `PATH`. DVC 3.67.1 was installed in the virtualenv, but the bare `dvc` executable lookup failed.

Changes:

- `backend/app/project/dvc_service.py`: all DVC subprocesses use `sys.executable -m dvc`; availability checks inspect the Python module instead of shell PATH. Asset ordering uses the actual `discovered_at` field and ID, replacing the nonexistent `Asset.created_at`. Completed human annotations come from the latest valid persisted `AnnotationSubmission.raw_content`, replacing the nonexistent `AssignmentItem.final_annotation_path`.
- `backend/tests/test_dvc_runtime.py`: tests command resolution and missing-module handling, then runs actual Git and DVC commands in an isolated temporary repository. Creates and pushes v1 and v2, exports both through Git worktrees and DVC pull, and verifies historical image contents and the latest completed human JSON override. The virtualenv directory is intentionally absent from PATH.
- `deploy/progress.override.yml`: API selects the new image; other services retain their existing image configuration.

Validation: all three tests passed in 19.70 seconds. Python compilation and Compose validation passed. No existing dataset version was created or modified during testing. Runtime checks verify DVC execution inside the restarted API and gateway health.

The test used mocked database results, synthetic files and a temporary local DVC remote. It did not exercise a production NAS download or create a version in an existing project. An existing deferred SQLAlchemy mapper-configuration warning still appears on standalone module import.

Release source hash, image ID and previous override are retained privately in `.release-artifacts/20261229T120602Z-dvc/`.

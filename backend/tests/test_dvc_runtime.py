"""DVC version creation/export must work without activating the API virtualenv."""
import os
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.project import dvc_service as dvc
from app.curation.domain.enums import SourceType


def test_dvc_commands_use_current_python(monkeypatch, tmp_path):
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(dvc.subprocess, "run", run)
    dvc._run_cmd(["dvc", "pull", "--force"], tmp_path)
    assert run.call_args.args[0] == [sys.executable, "-m", "dvc", "pull", "--force"]
    dvc._run_cmd(["git", "status"], tmp_path)
    assert run.call_args.args[0] == ["git", "status"]


def test_missing_dvc_fails_before_querying_or_writing(monkeypatch):
    monkeypatch.setattr(dvc.importlib.util, "find_spec", lambda _: None)
    db = Mock()
    with pytest.raises(RuntimeError, match="API Python environment"):
        dvc.DvcVersionService.freeze_version(db, SimpleNamespace(id=uuid.uuid4()), "v1")
    db.execute.assert_not_called()


def test_real_dvc_versions_and_export_with_venv_missing_from_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("DVC_NO_ANALYTICS", "true")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    assert dvc.shutil.which("dvc") is None
    monkeypatch.setattr(dvc, "DVC_REPOS_ROOT", tmp_path / "repos")
    monkeypatch.setattr(dvc, "DVC_REMOTE_ROOT", tmp_path / "remote")
    monkeypatch.setattr(dvc, "get_active_storage_params", lambda: None)
    def local_remote(repo):
        dvc.DVC_REMOTE_ROOT.mkdir(exist_ok=True)
        dvc._run_cmd(["dvc", "remote", "add", "-d", "-f", "nas_dvc", str(dvc.DVC_REMOTE_ROOT)], repo)
        return str(dvc.DVC_REMOTE_ROOT)
    monkeypatch.setattr(dvc.DvcVersionService, "_configure_remote", staticmethod(local_remote))
    image, annotation = tmp_path / "input.jpg", tmp_path / "input.json"
    image.write_bytes(b"synthetic-image-v1")
    annotation.write_text('{"shapes": []}')
    asset = SimpleNamespace(id=uuid.uuid4(), nas_path=str(image), annotation_nas_path=str(annotation),
        source_type=SourceType.WEB, created_at=datetime.now(timezone.utc))
    project = SimpleNamespace(id=uuid.uuid4(), name="Isolated DVC test", project_code="DVC_TEST", task_type="OBJECT_DETECTION")
    db = Mock()
    def result(rows):
        res = Mock()
        res.scalars.return_value.all.return_value = rows
        res.all.return_value = rows
        return res
    # Current AssignmentItem has no final_annotation_path; persisted valid
    # submission content must override the original curated JSON instead.
    human_content = '{"shapes": [{"label": "human-corrected"}]}'
    older = SimpleNamespace(raw_content='{"shapes": [{"label": "old"}]}')
    latest = SimpleNamespace(raw_content=human_content)
    dataset_file = SimpleNamespace(basename="input.jpg")
    db.execute.side_effect = [result([asset]), result([(older, dataset_file), (latest, dataset_file)]), result([]), result([])] * 2
    v1 = dvc.DvcVersionService.freeze_version(db, project, "v1")
    assert v1["total_images"] == v1["total_annotations"] == 1
    # Replace the source inode so hardlinks in the first DVC snapshot stay immutable.
    image.unlink()
    image.write_bytes(b"synthetic-image-v2")
    v2 = dvc.DvcVersionService.freeze_version(db, project, "v2")
    assert v1["git_commit"] != v2["git_commit"]
    for tag, expected in [("v1", b"synthetic-image-v1"), ("v2", b"synthetic-image-v2")]:
        archive = dvc.DvcVersionService.build_zip_for_version(SimpleNamespace(
            storage_path=v1["storage_path"], version_tag=tag, project_id=project.id))
        try:
            with zipfile.ZipFile(archive) as zf:
                images = [name for name in zf.namelist() if name.startswith("images/")]
                assert len(images) == 1
                assert zf.read(images[0]) == expected
                annotations = [name for name in zf.namelist() if name.startswith("annotations/")]
                assert len(annotations) == 1
                assert zf.read(annotations[0]).decode() == human_content
                assert "dataset_meta.json" in zf.namelist()
        finally:
            archive.unlink(missing_ok=True)

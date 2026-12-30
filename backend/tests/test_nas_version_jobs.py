"""Version admission returns immediately and keeps credentials out of tracked metadata."""
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from app.project.schemas import DatasetVersionCreateRequest
from app.project import router as routes
from app.project import version_tasks
from app.project import dvc_service as dvc
from app.curation.connectors.nas.base import NasConnectionParams


def test_create_queues_without_running_nas_io(monkeypatch):
    db = Mock()
    project_id=uuid.uuid4()
    db.execute.return_value.scalar_one_or_none.return_value=SimpleNamespace(task_type='OBJECT_DETECTION')
    monkeypatch.setattr(routes.ProjectService,'list_project_versions',lambda db,pid:[])
    dispatch=Mock()
    monkeypatch.setattr(version_tasks.freeze_dataset_version,'apply_async',dispatch)
    request=DatasetVersionCreateRequest(version_tag='v1')
    result=routes.create_project_version(project_id,request,SimpleNamespace(id=1),db)
    assert result.manifest['status']=='queued'
    assert result.total_images==0
    db.commit.assert_called_once()
    dispatch.assert_called_once_with(args=[str(result.id)],task_id=str(result.id),queue='versioning')


@pytest.mark.parametrize('state',['queued','running'])
def test_duplicate_active_request_is_rejected(monkeypatch,state):
    db=Mock()
    monkeypatch.setattr(routes.ProjectService,'list_project_versions',lambda db,pid:[SimpleNamespace(manifest={'status':state},version_tag='v1')])
    dispatch=Mock()
    monkeypatch.setattr(version_tasks.freeze_dataset_version,'apply_async',dispatch)
    with pytest.raises(HTTPException) as exc:
        routes.create_project_version(uuid.uuid4(),DatasetVersionCreateRequest(version_tag='v2'),SimpleNamespace(id=1),db)
    assert exc.value.status_code==409
    dispatch.assert_not_called()


def test_broker_failure_is_recorded(monkeypatch):
    db=Mock()
    monkeypatch.setattr(routes.ProjectService,'list_project_versions',lambda db,pid:[])
    monkeypatch.setattr(version_tasks.freeze_dataset_version,'apply_async',Mock(side_effect=ConnectionError('offline')))
    with pytest.raises(HTTPException) as exc:
        routes.create_project_version(uuid.uuid4(),DatasetVersionCreateRequest(version_tag='v1'),SimpleNamespace(id=1),db)
    assert exc.value.status_code==503
    version=db.add.call_args.args[0]
    assert version.manifest['status']=='failed'


def test_nas_config_is_private_and_not_a_local_remote(monkeypatch,tmp_path):
    params=NasConnectionParams(protocol='sftp',host='example.invalid',username='test-user',password='dummy-password')
    monkeypatch.setattr(dvc,'get_active_storage_params',lambda:params)
    monkeypatch.setenv('DVC_NAS_ROOT','safe-share/dvc-test')
    repo=tmp_path/'repo'
    dvc.DvcVersionService._ensure_repo(repo)
    tracked=(repo/'.dvc/config').read_text()
    private=repo/'.dvc/config.local'
    assert 'ssh://' in tracked
    assert '/data/dvc_remote' not in tracked
    assert 'dummy-password' not in tracked
    assert 'dummy-password' in private.read_text()
    assert private.stat().st_mode & 0o777==0o600
    assert dvc._run_cmd(['git','check-ignore','.dvc/config.local'],repo).returncode==0


def test_no_nas_never_falls_back_to_local_storage(monkeypatch,tmp_path):
    monkeypatch.setattr(dvc,'get_active_storage_params',lambda:None)
    with pytest.raises(RuntimeError,match='active SFTP NAS'):
        dvc.DvcVersionService._configure_remote(tmp_path)


def test_source_reads_reuse_the_existing_nas_session(monkeypatch,tmp_path):
    connection=Mock()
    connection.download.side_effect=lambda remote,local:local.write_bytes(b'image')
    opened=Mock(side_effect=AssertionError('must reuse existing connection'))
    monkeypatch.setattr(dvc,'open_client',opened)
    params=NasConnectionParams(protocol='sftp',host='example.invalid')
    for name in ['first.jpg','second.jpg']:
        path=dvc._resolve_local_or_nas('nas://images/'+name,params,tmp_path,name,client=connection)
        assert path.read_bytes()==b'image'
    assert connection.download.call_count==2
    opened.assert_not_called()


def test_missing_nas_source_fails_instead_of_freezing_a_partial_version(tmp_path):
    connection=Mock()
    connection.download.side_effect=OSError('missing source')
    with pytest.raises(RuntimeError,match='NAS read failed'):
        dvc._resolve_local_or_nas('nas://missing.jpg',NasConnectionParams(protocol='sftp'),tmp_path,'missing.jpg',client=connection)

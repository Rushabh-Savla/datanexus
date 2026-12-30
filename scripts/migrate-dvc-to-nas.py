import json, tempfile
from pathlib import Path
from sqlalchemy import select
from app.db.session import session_scope
from app.project.models import DatasetVersion
from app.project.dvc_service import DvcVersionService, DVC_REPOS_ROOT, _run_cmd, _get_project_lock, _nas_storage_root
from app.curation.services.nas_config_service import get_active_storage_params
from app.curation.connectors.nas.base import open_client
with session_scope() as db:
    versions=[(v.id,v.project_id,v.version_tag) for v in db.scalars(select(DatasetVersion)).all() if v.manifest.get('dvc_managed') and not str(v.manifest.get('dvc_remote','')).startswith('ssh://')]
for project_id in sorted({v[1] for v in versions},key=str):
    repo=DVC_REPOS_ROOT/str(project_id)
    with _get_project_lock(project_id):
        # Legacy local object store stays intact throughout migration.
        remote=DvcVersionService._configure_remote(repo)
        print('Migrating existing version objects to NAS',flush=True)
        _run_cmd(['dvc','push','--all-commits'],repo)
        params=get_active_storage_params()
        with tempfile.TemporaryDirectory(prefix='nas-migration-') as temp:
            bundle=Path(temp)/'repository.bundle'
            _run_cmd(['git','bundle','create',str(bundle),'--all'],repo)
            with open_client(params) as client:
                client.upload(bundle,_nas_storage_root(params)+'/dvc/repos/'+str(project_id)+'/migration.bundle')
        with session_scope() as db:
            for key,pid,tag in versions:
                if pid==project_id:
                    v=db.get(DatasetVersion,key)
                    v.manifest={**v.manifest,'dvc_remote':remote,'status':'completed','stage':'completed','nas_migrated':True}
        print('Migration committed; legacy local remote retained',flush=True)
print('Migration finished',flush=True)

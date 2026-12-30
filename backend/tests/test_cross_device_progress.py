"""Real HTTP handlers + disposable PostgreSQL + temporary image/NAS files.

Run only with TEST_DATABASE_URL pointing to a migrated test_* database.
No live service, production database, Redis or NAS is contacted.
"""
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.annotation.models import (Assignment, AssignmentItem, Dataset, DatasetFile,
    AnnotationSubmission, FirstSubmission, SubmissionOperation, SyncJob)
from app.auth.models import User
from app.auth import router as auth
from app.annotation.routers import assignments, datasets, images, revisions, submissions
from app.core.security import hash_password
from app.db.session import get_db
from app.db.registry import ensure_mappers_configured
from app.workers.sync_worker import transfer


@pytest.fixture
def system(tmp_path, monkeypatch):
    url = os.getenv("TEST_DATABASE_URL", "")
    if not url or not (make_url(url).database or "").startswith("test_"):
        pytest.skip("Requires a disposable migrated test_* PostgreSQL database")
    ensure_mappers_configured()
    engine = create_engine(url)
    app = FastAPI()
    app.include_router(auth.router)
    for prefix in ("/api/v1", "/api/v1/annotation"):
        for router in (assignments.router, datasets.router, images.router, revisions.router, submissions.router):
            app.include_router(router, prefix=prefix)
    def connection():
        with Session(engine) as db:
            yield db
    app.dependency_overrides[get_db] = connection
    monkeypatch.setattr(auth, "check_login_rate_limit", lambda *a: None)
    monkeypatch.setattr(auth, "clear_login_rate_limit", lambda *a: None)
    monkeypatch.setenv("CONTROLLER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(datasets, "get_preparation_progress", lambda *a: None)
    suffix = uuid4().hex
    password = "disposable-test-password"
    with Session(engine) as db:
        owner = User(username=f"owner-{suffix}", password_hash=hash_password(password), role="ANNOTATOR")
        other = User(username=f"other-{suffix}", password_hash=owner.password_hash, role="ANNOTATOR")
        manager = User(username=f"manager-{suffix}", password_hash=owner.password_hash, role="MANAGER")
        db.add_all([owner, other, manager]); db.flush()
        ds = Dataset(name=f"dataset-{suffix}", remote_name="test", remote_path="test", current_catalog_version="1")
        db.add(ds); db.flush()
        assignment = Assignment(dataset_id=ds.id, annotator_id=owner.id, creator_id=owner.id,
            directory_scope="", scope_type="RECURSIVE", requested_count=2000, allocated_count=2000,
            catalog_version="1", status="READY", workspace_path="test-assignment")
        db.add(assignment); db.flush()
        files = [DatasetFile(dataset_id=ds.id, normalized_path=f"{i}.jpg", basename=f"{i}.jpg",
            extension=".jpg", category="IMAGE", size=7, catalog_version="1") for i in range(2000)]
        db.add_all(files); db.flush()
        db.add_all([AssignmentItem(assignment_id=assignment.id, file_id=f.id, ordinal=i) for i, f in enumerate(files)])
        db.commit()
        aid, fids, username, othername, uid, managername = assignment.id, [f.id for f in files], owner.username, other.username, owner.id, manager.username
    cache = tmp_path / "cache" / f"assignment_{aid}"
    (cache / "images").mkdir(parents=True)
    # Only requested test images need bytes; metadata covers the full assignment.
    for i in range(10):
        (cache / "images" / f"{i}.jpg").write_bytes(b"fixture")
        (cache / "images" / f"{i}.json").write_text('{"shapes": []}')
    (cache / "manifest.json").write_text(json.dumps({"items": []}))
    def login(name=username):
        client = TestClient(app)
        response = client.post("/api/v1/auth/login", json={"username": name, "password": password})
        assert response.status_code == 200, response.text
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        return client
    yield SimpleNamespace(app=app, engine=engine, aid=aid, fids=fids, login=login,
        othername=othername, uid=uid, tmp=tmp_path, managername=managername)
    engine.dispose()


def payload(s, index=0, *, base=None, text=None, queue="original", generation=1):
    raw = text or json.dumps({"imagePath":f"{index}.jpg", "shapes": [{"label":"car", "shape_type":"rectangle", "points":[[0,0],[10,10]]}]})
    return {"assignment_id":s.aid, "ownership_generation":generation, "items":[{
        "operation_id":str(uuid4()), "client_revision_id":str(uuid4()), "file_id":s.fids[index],
        "queue":queue, "work_round_id":f"{s.aid}:{generation}:{queue}", "base_revision_id":base,
        "annotation_utf8":raw, "submitted_payload_sha256":hashlib.sha256(raw.encode()).hexdigest(),
    }]}


def submit(client, body):
    r = client.post("/api/v1/submissions/revisions/bulk", json=body)
    assert r.status_code == 200, r.text
    return r.json()["results"][0]


def test_two_devices_200_of_2000_and_both_api_prefixes(system):
    s=system; device1=s.login()
    for offset in range(0,200,50):
        body=payload(s,offset)
        body["items"]=[payload(s,i)["items"][0] for i in range(offset,offset+50)]
        response=device1.post("/api/v1/submissions/revisions/bulk",json=body)
        assert response.status_code==200, response.text
        assert {r["status"] for r in response.json()["results"]}=={"stored_exact"}
    device1.close()
    device2=s.login()  # Independent cookie jar; no device-1 cache.
    for prefix in ("/api/v1", "/api/v1/annotation"):
        assignment=device2.get(f"{prefix}/assignments/{s.aid}").json()
        p=assignment["progress"]
        assert (p["assigned_current_count"],p["lifetime_submitted_count"],p["original_remaining_count"])==(2000,200,1800)
        remaining=device2.get(f"{prefix}/assignments/{s.aid}/manifest").json()
        full=device2.get(f"{prefix}/assignments/{s.aid}/manifest?include_completed=true").json()
        assert remaining["scope"]=="remaining_work" and remaining["returned_count"]==1800
        assert full["scope"]=="full_current_membership" and full["returned_count"]==2000
        assert remaining["progress"]==full["progress"]==p
    # Persisted history does not depend on calendar dates.
    with Session(s.engine) as db:
        for fact in db.scalars(select(FirstSubmission).where(FirstSubmission.assignment_id==s.aid)):
            fact.submitted_at=datetime.now(timezone.utc)-timedelta(days=1)
        db.commit()
    assert s.login().get(f"/api/v1/assignments/{s.aid}/progress").json()["lifetime_submitted_count"]==200


def test_lost_response_reconciles_original_operation_after_new_revision(system):
    s=system; c=s.login(); a=payload(s); receipt_a=submit(c,a)
    b=payload(s,base=receipt_a["server_revision_id"],text=a["items"][0]["annotation_utf8"]+"\n")
    receipt_b=submit(c,b)
    assert receipt_b["status"]=="stored_exact"
    assert submit(c,a)==receipt_a
    recovered=s.login().post("/api/v1/submissions/revisions/reconcile",json={"operation_ids":[a["items"][0]["operation_id"]]}).json()["results"][0]
    assert recovered==receipt_a and recovered["server_revision_id"]!=receipt_b["server_revision_id"]
    with Session(s.engine) as db:
        assert db.scalar(select(func.count()).select_from(AnnotationSubmission).where(AnnotationSubmission.assignment_id==s.aid))==2
        assert db.scalar(select(func.count()).select_from(FirstSubmission).where(FirstSubmission.assignment_id==s.aid))==1


def test_two_simultaneous_revisions_cannot_overwrite_each_other(system):
    s=system
    bodies=[payload(s,text=payload(s)["items"][0]["annotation_utf8"]+ending) for ending in ("\n","\n\n")]
    def send(body):
        with s.login() as c:
            return submit(c,body)["status"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send,bodies))==["revision_conflict","stored_exact"]


def test_operation_identity_and_account_isolation(system):
    s=system;c=s.login();body=payload(s);receipt=submit(c,body)
    changed=json.loads(json.dumps(body));changed["items"][0]["annotation_utf8"]+="\n"
    assert c.post("/api/v1/submissions/revisions/bulk",json=changed).status_code==409
    other=s.login(s.othername)
    assert other.get(f"/api/v1/assignments/{s.aid}").status_code==403
    assert other.post("/api/v1/submissions/revisions/bulk",json=body).status_code==403
    assert other.post("/api/v1/submissions/revisions/reconcile",json={"operation_ids":[receipt["operation_id"]]}).json()["results"][0]["status"]=="unknown"


def test_rejection_keeps_history_and_adds_correction(system):
    s=system;c=s.login();a=submit(c,payload(s))
    with Session(s.engine) as db:
        item=db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid,AssignmentItem.file_id==s.fids[0]))
        item.item_state="REJECTED";item.error="Correct the box";db.commit()
    data=c.get(f"/api/v1/assignments/{s.aid}").json()
    assert data["completed_count"]==0
    assert data["progress"]["lifetime_submitted_count"]==1
    assert data["progress"]["original_remaining_count"]==1999
    assert data["progress"]["rework_remaining_count"]==1
    receipt=submit(c,payload(s,base=a["server_revision_id"],queue="rework"))
    assert receipt["status"]=="stored_exact"
    assert c.get(f"/api/v1/assignments/{s.aid}/progress").json()["lifetime_submitted_count"]==1


def test_partial_validation_and_unknown_operation_preserve_content(system):
    s=system;c=s.login();body=payload(s)
    invalid=payload(s,1,text='{"shapes":"invalid"}')["items"][0]
    body["items"].append(invalid)
    results=c.post("/api/v1/submissions/revisions/bulk",json=body).json()["results"]
    assert [r["status"] for r in results]==["stored_exact","validation_rejected"]
    unknown=c.post("/api/v1/submissions/revisions/reconcile",json={"operation_ids":[str(uuid4())]}).json()["results"][0]
    assert unknown["status"]=="unknown"
    with Session(s.engine) as db:
        assert db.scalar(select(func.count()).select_from(FirstSubmission).where(FirstSubmission.assignment_id==s.aid))==1


def test_digest_mismatch_and_stale_generation_are_not_success(system):
    s=system;c=s.login();bad=payload(s);bad["items"][0]["submitted_payload_sha256"]="0"*64
    assert submit(c,bad)["status"]=="validation_rejected"
    assert submit(c,payload(s,generation=2))["status"]=="ownership_conflict"
    nonfinite=payload(s,text='{"shapes": [], "score": 1e999}')
    assert submit(c,nonfinite)["status"]=="validation_rejected"


def test_explicit_downloads_advance_and_honor_queue_and_labels(system):
    s=system;c=s.login()
    for index in (0,1):
        r=c.get(f"/api/v1/assignments/{s.aid}/bundle",params={"file_ids":s.fids[index],"queue":"original","include_annotations":"false"})
        assert r.status_code==200,r.text
        with ZipFile(BytesIO(r.content)) as archive:
            assert f"{index}.jpg" in archive.namelist()
            assert not any(n.endswith('.json') and n!='_bundle_inventory.json' for n in archive.namelist())
    receipt=submit(c,payload(s,0))
    with Session(s.engine) as db:
        item=db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid,AssignmentItem.file_id==s.fids[0]))
        item.item_state="REJECTED";item.error="fix";db.commit()
    params={"file_ids":s.fids[0],"queue":"rework","include_annotations":"true"}
    r=c.get(f"/api/v1/assignments/{s.aid}/bundle",params=params)
    assert r.status_code==200,r.text
    with ZipFile(BytesIO(r.content)) as archive:
        assert archive.read("0.json").decode()==payload(s)["items"][0]["annotation_utf8"]
        assert json.loads(archive.read("_bundle_inventory.json"))["revision_ids"][str(s.fids[0])]==receipt["server_revision_id"]
    params["queue"]="original"
    assert c.get(f"/api/v1/assignments/{s.aid}/bundle",params=params).status_code==409


def test_empty_remaining_and_inconsistent_history_are_explicit(system):
    s=system;c=s.login()
    with Session(s.engine) as db:
        for item in db.scalars(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid)):
            item.item_state="VERIFIED_COMPLETE"
        db.get(Assignment,s.aid).status="COMPLETED";db.commit()
    m=c.get(f"/api/v1/assignments/{s.aid}/manifest").json()
    assert m["returned_count"]==0 and m["progress"]["history_unknown_count"]==2000
    assert m["progress"]["original_remaining_count"]==0
    with Session(s.engine) as db:
        item=db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid).limit(1))
        item.item_state="ANNOTATING";db.commit()
    assert c.get(f"/api/v1/assignments/{s.aid}/progress").json()["status_inconsistent"]
    assert c.get(f"/api/v1/assignments/{s.aid}/bundle").status_code==409


def test_delayed_upload_cannot_publish_older_revision(system,monkeypatch):
    s=system;c=s.login();body=payload(s);a=submit(c,body)
    newer=body["items"][0]["annotation_utf8"]+"\n"
    b=submit(c,payload(s,base=a["server_revision_id"],text=newer))
    monkeypatch.setattr(transfer,"extract_or_generate_mask_bytes",lambda *a:None)
    with Session(s.engine) as db:
        transfer.upload_and_verify_annotation(db,b["server_revision_id"],mock_base_dir=s.tmp/'nas')
        stored=list((s.tmp/'nas').rglob('0.json'))
        assert stored and stored[0].read_text()==newer
        before=stored[0].read_bytes()
        transfer.upload_and_verify_annotation(db,a["server_revision_id"],mock_base_dir=s.tmp/'nas')
        transfer.upload_and_verify_annotations_batch(db,[a["server_revision_id"]],mock_base_dir=s.tmp/'nas')
        assert stored[0].read_bytes()==before


def test_legacy_and_background_submissions_update_durable_history(system):
    s=system;c=s.login();raw=json.loads(payload(s)["items"][0]["annotation_utf8"])
    r=c.post("/api/v1/submissions/bulk",json={"assignment_id":s.aid,"ownership_generation":1,"items":[{
        "file_id":s.fids[0],"idempotency_key":str(uuid4()),"content_hash":"a"*64,"annotation_json":raw}]})
    assert r.status_code==200,r.text
    r=c.post("/api/v1/submissions/background",json={"assignment_id":s.aid,"file_id":s.fids[1],"reason":"negative"})
    assert r.status_code==200,r.text
    p=c.get(f"/api/v1/assignments/{s.aid}/progress").json()
    assert p["lifetime_submitted_count"]==2 and p["original_remaining_count"]==1998


def test_finalized_exact_content_and_legacy_upgrade_guard(system):
    s=system;c=s.login();body=payload(s);receipt=submit(c,body)
    with Session(s.engine) as db:
        item=db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid,AssignmentItem.file_id==s.fids[0]))
        item.item_state="VERIFIED_COMPLETE";db.commit()
    assert submit(c,payload(s))["status"]=="duplicate_exact"
    assert submit(c,payload(s,text=body["items"][0]["annotation_utf8"]+'\n'))["status"]=="revision_conflict"
    bad=payload(s);bad["items"][0]["submitted_payload_sha256"]="0"*64
    assert submit(c,bad)["status"]!="duplicate_exact"
    legacy={"assignment_id":s.aid,"file_id":s.fids[0],"ownership_generation":1,
        "idempotency_key":str(uuid4()),"content_hash":"a"*64,"annotation_json":json.loads(body["items"][0]["annotation_utf8"])}
    assert c.post('/api/v1/submissions',json=legacy).status_code==409
    bulk={"assignment_id":s.aid,"ownership_generation":1,"items":[{k:v for k,v in legacy.items() if k not in {'assignment_id','ownership_generation'}}]}
    assert c.post('/api/v1/submissions/bulk',json=bulk).json()['errors_count']==1
    assert c.post('/api/v1/submissions/background',json={"assignment_id":s.aid,"file_id":s.fids[0],"reason":"negative"}).status_code==409
    assert receipt['stored_payload_sha256']==body['items'][0]['submitted_payload_sha256']


def test_reassignment_keeps_original_receipt_private_and_retrievable(system):
    s=system;c=s.login();body=payload(s);receipt=submit(c,body)
    with Session(s.engine) as db:
        other=db.scalar(select(User).where(User.username==s.othername))
        a=db.get(Assignment,s.aid);a.annotator_id=other.id;a.lease_generation+=1;db.commit()
    assert c.get(f'/api/v1/assignments/{s.aid}').status_code==403
    assert c.post('/api/v1/submissions/revisions/reconcile',json={'operation_ids':[receipt['operation_id']]}).json()['results'][0]==receipt
    assert submit(c,body)==receipt
    assert c.post('/api/v1/submissions/revisions/bulk',json=payload(s,1)).status_code==403


@pytest.mark.parametrize('state',['FUTURE_STATE','DUMPED','COMPLETED','BACKGROUND_REVIEW'])
def test_unproven_or_unknown_states_are_not_original_downloads(system,state):
    s=system;c=s.login()
    with Session(s.engine) as db:
        i=db.scalar(select(AssignmentItem).where(AssignmentItem.assignment_id==s.aid,AssignmentItem.file_id==s.fids[0]))
        i.item_state=state;db.commit()
    p=c.get(f'/api/v1/assignments/{s.aid}/progress').json()
    assert p['history_unknown_count']==1 and p['original_remaining_count']==1999
    r=c.get(f'/api/v1/assignments/{s.aid}/bundle',params={'file_ids':s.fids[0],'queue':'original'})
    assert r.status_code==409


@pytest.mark.parametrize('change',['duplicate_operation','duplicate_image','invalid_utf8','too_many_items'])
def test_malformed_batches_make_no_partial_writes(system,change):
    s=system;c=s.login();body=payload(s)
    if change=='invalid_utf8':
        body['items'][0]['annotation_utf8']='\ud800'
    elif change=='too_many_items':
        body['items']=[payload(s,i)['items'][0] for i in range(51)]
    else:
        second=payload(s,1)['items'][0]
        second['operation_id' if change=='duplicate_operation' else 'file_id']=body['items'][0]['operation_id' if change=='duplicate_operation' else 'file_id']
        body['items'].append(second)
    # Explicit dumps keeps the intentionally invalid Unicode escaped on the wire.
    r=c.post('/api/v1/submissions/revisions/bulk',content=json.dumps(body),headers={'Content-Type':'application/json'})
    assert r.status_code==422
    with Session(s.engine) as db:
        assert db.scalar(select(func.count()).select_from(SubmissionOperation).where(SubmissionOperation.assignment_id==s.aid))==0


def test_partial_assignment_cannot_be_finalized_and_overview_agrees(system):
    s=system;c=s.login();submit(c,payload(s))
    manager=s.login(s.managername)
    assert manager.post(f'/api/v1/assignments/{s.aid}/approve-completion').status_code==409
    response=manager.get('/api/v1/annotation/datasets/overview')
    assert response.status_code==200,response.text
    row=next(a for p in response.json()['projects'] for a in p['assignments'] if a['id']==s.aid)
    assert row['progress']['lifetime_submitted_count']==1
    assert row['progress']['original_remaining_count']==1999


def test_normal_allocator_does_not_reassign_submitted_image_to_same_user(system):
    from app.annotation.assignment_service import create_atomic_assignment
    s=system;c=s.login();submit(c,payload(s))
    with Session(s.engine) as db:
        a=db.get(Assignment,s.aid)
        with pytest.raises(ValueError,match='0 eligible'):
            create_atomic_assignment(db,a.dataset_id,'','RECURSIVE',s.uid,s.uid,1,selected_file_ids=[s.fids[0]])


def test_fully_submitted_assignment_has_empty_work_and_retains_progress(system):
    s=system;c=s.login()
    with Session(s.engine) as db:
        db.query(AssignmentItem).filter(AssignmentItem.assignment_id==s.aid,AssignmentItem.file_id.notin_(s.fids[:2])).delete(synchronize_session=False)
        a=db.get(Assignment,s.aid);a.allocated_count=2;a.requested_count=2;db.commit()
    submit(c,payload(s,0));submit(c,payload(s,1))
    fresh=s.login()
    a=fresh.get(f'/api/v1/assignments/{s.aid}').json()
    assert a['status']=='SUBMITTED_FOR_REVIEW'
    assert a['progress']['lifetime_submitted_count']==2
    assert a['progress']['original_remaining_count']==0
    assert not a['progress']['work_available']
    assert fresh.get(f'/api/v1/assignments/{s.aid}/manifest').json()['returned_count']==0


def test_invalid_membership_rolls_back_the_whole_batch(system):
    s=system;c=s.login();body=payload(s)
    bad=payload(s,1)['items'][0];bad['file_id']=2**62
    body['items'].append(bad)
    assert c.post('/api/v1/submissions/revisions/bulk',json=body).status_code==404
    with Session(s.engine) as db:
        for model in (SubmissionOperation,FirstSubmission,AnnotationSubmission):
            assert db.scalar(select(func.count()).select_from(model).where(model.assignment_id==s.aid))==0


def test_upload_and_concurrent_submission_serialize_publication(system,monkeypatch):
    from threading import Event
    s=system;c=s.login();a=submit(c,payload(s));entered=Event();release=Event()
    from app.annotation import nas_service
    original_resolve=nas_service.resolve_local_storage_path
    def pause_publication(*args,**kwargs):
        entered.set()
        assert release.wait(10), 'Test release not signaled'
        return original_resolve(*args,**kwargs)
    monkeypatch.setattr(nas_service,'resolve_local_storage_path',pause_publication)
    monkeypatch.setattr(transfer,'extract_or_generate_mask_bytes',lambda *a:None)
    body=payload(s,base=a['server_revision_id'],text=payload(s)['items'][0]['annotation_utf8']+'\n')
    def upload():
        with Session(s.engine) as db:
            return transfer.upload_and_verify_annotation(db,a['server_revision_id'],mock_base_dir=s.tmp/'nas')
    def send():
        with s.login() as client:
            return submit(client,body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(upload)
        assert entered.wait(10)
        second=pool.submit(send)
        try:
            # Observe the PostgreSQL lock wait, rather than depending on a scheduling sleep.
            import time
            deadline=time.monotonic()+5
            blocked=False
            while time.monotonic()<deadline:
                with s.engine.connect() as db:
                    from sqlalchemy import text
                    blocked=bool(db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'")))
                if blocked: break
                time.sleep(.02)
            assert blocked and not second.done()
        finally:
            release.set()
        assert first.result(timeout=10)
        b=second.result(timeout=10)
        assert b['status']=='stored_exact'
    monkeypatch.setattr(nas_service,'resolve_local_storage_path',original_resolve)
    with Session(s.engine) as db:
        transfer.upload_and_verify_annotation(db,b['server_revision_id'],mock_base_dir=s.tmp/'nas')
    assert next((s.tmp/'nas').rglob('0.json')).read_text()==body['items'][0]['annotation_utf8']

"""Upgrade/backfill against a separately created disposable PostgreSQL database."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def test_upgrade_backfills_evidence_without_rewriting_history():
    source = os.getenv("TEST_DATABASE_URL", "")
    if not source or not (make_url(source).database or "").startswith("test_"):
        pytest.skip("Requires isolated test_* PostgreSQL")
    name = "test_progress_migration_" + uuid4().hex[:12]
    admin = create_engine(make_url(source), isolation_level="AUTOCOMMIT")
    url = make_url(source).set(database=name)
    with admin.connect() as db:
        db.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(url)
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    def migrate(revision):
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", revision],
            cwd=Path(__file__).resolve().parents[1], env=env, check=True, capture_output=True)
    try:
        migrate("0008_add_ocr_annotations")
        from sqlalchemy.orm import Session
        from app.db.registry import ensure_mappers_configured
        from app.auth.models import User
        from app.annotation.models import Dataset, Assignment, DatasetFile, AssignmentItem, AnnotationSubmission, BackgroundDeclaration
        ensure_mappers_configured()
        with Session(engine) as db:
            owner=User(username="migration",password_hash="test",role="ANNOTATOR")
            ds=Dataset(name="migration",remote_name="test",remote_path="test")
            db.add_all([owner,ds]);db.flush()
            assignment=Assignment(dataset_id=ds.id,annotator_id=owner.id,creator_id=owner.id,
                directory_scope="",scope_type="RECURSIVE",requested_count=4,allocated_count=4,catalog_version="1")
            db.add(assignment);db.flush()
            fids=[]
            for i in range(4):
                f=DatasetFile(dataset_id=ds.id,normalized_path=f"{i}.jpg",basename=f"{i}.jpg",
                    extension=".jpg",category="IMAGE",catalog_version="1")
                db.add(f);db.flush();fids.append(f.id)
                db.add(AssignmentItem(assignment_id=assignment.id,file_id=f.id,ordinal=i,item_state="VERIFIED_COMPLETE"))
            for i,state in enumerate(["VALID","REJECTED","INVALID_SCHEMA"]):
                db.add(AnnotationSubmission(assignment_id=assignment.id,file_id=fids[i],annotator_id=owner.id,
                    ownership_generation=1,idempotency_key=str(i),content_hash="test",raw_content='{ "shapes": [] }',validation_state=state))
            db.add(BackgroundDeclaration(assignment_id=assignment.id,file_id=fids[3],annotator_id=owner.id))
            db.commit()
            before=db.execute(text("SELECT id,raw_content,validation_state FROM annotation.annotation_submissions ORDER BY id")).all()
        migrate("head")
        migrate("head")  # Restarting upgrade is idempotent.
        with engine.connect() as db:
            assert set(db.execute(text("SELECT file_id FROM annotation.first_submissions")).scalars())=={fids[0],fids[1],fids[3]}
            assert db.execute(text("SELECT id,raw_content,validation_state FROM annotation.annotation_submissions ORDER BY id")).all()==before
            assert db.execute(text("SELECT count(*) FROM annotation.assignment_items WHERE item_state='VERIFIED_COMPLETE'")).scalar_one()==4
    finally:
        engine.dispose()
        with admin.connect() as db:
            db.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()

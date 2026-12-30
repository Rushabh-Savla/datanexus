"""Project ordering follows job starts, with active jobs ahead of inactive ones."""
from uuid import UUID
from sqlalchemy import create_engine, text
from app.project.models import Project
from app.project.service import ProjectService


def test_project_order_follows_running_jobs_before_pagination():
    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text("ATTACH DATABASE ':memory:' AS curation"))
        db.execute(text('CREATE TABLE curation.projects (id TEXT, updated_at TEXT)'))
        db.execute(text('CREATE TABLE curation.jobs (project_id TEXT, status TEXT, started_at TEXT, created_at TEXT)'))
        for i in range(1, 7):
            db.execute(text('INSERT INTO curation.projects VALUES (:id, :updated)'),
                       {'id': UUID(int=i).hex, 'updated': f'2026-12-{i:02d}'})
        # Project 1 is old, but its job actually started most recently.
        jobs = [
            (1, 'running', '2026-12-24', '2026-12-01'),
            (2, 'running', '2026-12-23', '2026-12-22'),
            (2, 'completed', '2026-12-25', '2026-12-25'),
            (3, 'completed', '2026-12-26', '2026-12-26'),
            (4, 'discovering', None, '2026-12-22'),
            (5, 'completed', '2026-12-21', '2026-12-21'),
        ]
        for i, status, started, created in jobs:
            db.execute(text('INSERT INTO curation.jobs VALUES (:id,:status,:started,:created)'),
                       {'id': UUID(int=i).hex, 'status': status, 'started': started, 'created': created})
        query = ProjectService._projects_by_job_activity().with_only_columns(Project.id)
        assert list(db.execute(query).scalars()) == [UUID(int=i) for i in [1, 2, 4, 3, 5, 6]]
        assert list(db.execute(query.limit(2)).scalars()) == [UUID(int=1), UUID(int=2)]
        assert list(db.execute(query.offset(2).limit(2)).scalars()) == [UUID(int=4), UUID(int=3)]

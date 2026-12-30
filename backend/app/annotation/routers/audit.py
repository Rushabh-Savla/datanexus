"""Activity & Audit Trail endpoints for admin visibility (who created/did what)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.annotation.database import get_db
from app.annotation.dependencies import require_role
from app.annotation.models import Assignment, AssignmentItem, AuditEvent, Dataset, User
from app.curation.db.models.job import Job
from app.project.models import Project

router = APIRouter(prefix="/audit", tags=["Audit & Activity"])


def _resolve_target_url(
    ev: AuditEvent,
    details: Dict[str, Any],
    assignment_map: Dict[int, Assignment],
    item_to_assignment: Dict[int, int],
    dataset_to_project: Dict[int, str],
) -> Optional[str]:
    action = (ev.action or "").upper()
    rtype = (ev.resource_type or "").lower()
    rid = str(ev.resource_id or "")

    if action == "PROJECT_DELETED":
        return "/projects"

    if rtype == "project" or action in ("PROJECT_CREATED", "VERSION_CREATED"):
        pid = details.get("project_id") or rid
        return f"/projects/{pid}" if pid else "/projects"

    if rtype == "job" or action in ("JOB_CREATED", "HANDOFF_COMPLETED", "AUTO_ANNOTATION_COMPLETED"):
        jid = details.get("job_id") or rid
        if jid:
            return f"/jobs/{jid}"
        pid = details.get("project_id")
        return f"/projects/{pid}" if pid else "/jobs"

    if rtype == "assignment":
        aid = details.get("assignment_id") or rid
        return f"/annotation/assignments/{aid}" if aid else "/annotation"

    if rtype == "assignment_item":
        aid = details.get("assignment_id")
        if not aid and rid.isdigit():
            aid = item_to_assignment.get(int(rid))
        return f"/annotation/assignments/{aid}" if aid else "/annotation"

    if rtype == "dataset":
        pid = details.get("project_id")
        if not pid and rid.isdigit():
            pid = dataset_to_project.get(int(rid))
        if pid:
            return f"/projects/{pid}"
        return f"/annotation/datasets/{rid}" if rid else "/annotation"

    if rtype == "user" or action in ("USER_CREATED", "USER_DELETED", "USER_UPDATED"):
        return "/team"

    return None


@router.get("")
def list_audit_events(
    limit: int = Query(default=200, ge=1, le=500),
    action: Optional[str] = None,
    current_user: User = Depends(require_role(["SUPER_ADMIN", "ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    """Return user & workflow audit events enriched with actor username, readable details, and target_url."""
    users_by_id = {u.id: u.username for u in db.query(User.id, User.username).all()}
    projects_by_id = {str(p.id): p.name for p in db.query(Project.id, Project.name).all()}

    q = db.query(AuditEvent).filter(AuditEvent.resource_type != "REPORT_EVENT")
    if action:
        q = q.filter(AuditEvent.action == action.strip().upper())
    rows = q.order_by(desc(AuditEvent.created_at), desc(AuditEvent.id)).limit(limit).all()

    assignment_ids: set[int] = set()
    item_ids: set[int] = set()
    dataset_ids: set[int] = set()
    for ev in rows:
        rtype = (ev.resource_type or "").lower()
        rid = str(ev.resource_id or "")
        if rtype == "assignment" and rid.isdigit():
            assignment_ids.add(int(rid))
        elif rtype == "assignment_item" and rid.isdigit():
            item_ids.add(int(rid))
        elif rtype == "dataset" and rid.isdigit():
            dataset_ids.add(int(rid))

    item_to_assignment: Dict[int, int] = {}
    if item_ids:
        for item_id, aid in (
            db.query(AssignmentItem.id, AssignmentItem.assignment_id)
            .filter(AssignmentItem.id.in_(item_ids))
            .all()
        ):
            item_to_assignment[item_id] = aid
            assignment_ids.add(aid)

    assignment_map: Dict[int, Assignment] = (
        {a.id: a for a in db.query(Assignment).filter(Assignment.id.in_(assignment_ids)).all()}
        if assignment_ids
        else {}
    )
    for a in assignment_map.values():
        if a.dataset_id:
            dataset_ids.add(a.dataset_id)

    dataset_to_project: Dict[int, str] = {}
    if dataset_ids:
        for ds_id, proj_id in (
            db.query(Dataset.id, Dataset.project_id)
            .filter(Dataset.id.in_(dataset_ids), Dataset.project_id.isnot(None))
            .all()
        ):
            dataset_to_project[ds_id] = str(proj_id)

    out: List[Dict[str, Any]] = []
    for ev in rows:
        if isinstance(ev.details, dict):
            details = dict(ev.details)
        elif ev.details:
            details = {"message": str(ev.details)}
        else:
            details = {}

        actor_id = ev.user_id or details.get("annotator_id") or details.get("reviewer_id")
        try:
            actor_id_int = int(actor_id) if actor_id is not None else None
        except (TypeError, ValueError):
            actor_id_int = None

        username = users_by_id.get(actor_id_int) if actor_id_int is not None else None
        if not username and details.get("username"):
            username = str(details["username"])
        if not username and ev.resource_type == "auth" and ev.resource_id:
            username = ev.resource_id

        rtype = (ev.resource_type or "").lower()
        rid = str(ev.resource_id or "")
        if rtype == "assignment" and rid.isdigit():
            a = assignment_map.get(int(rid))
            if a:
                details.setdefault("assignment_id", a.id)
                details.setdefault("assignment_name", getattr(a, "name", None) or f"Batch #{a.id}")
                if a.dataset_id and a.dataset_id in dataset_to_project:
                    details.setdefault("project_id", dataset_to_project[a.dataset_id])
        elif rtype == "assignment_item" and rid.isdigit():
            aid = item_to_assignment.get(int(rid))
            if aid:
                details.setdefault("assignment_id", aid)
                a = assignment_map.get(aid)
                if a:
                    details.setdefault("assignment_name", getattr(a, "name", None) or f"Batch #{a.id}")
                    if a.dataset_id and a.dataset_id in dataset_to_project:
                        details.setdefault("project_id", dataset_to_project[a.dataset_id])

        proj_id = details.get("project_id")
        if proj_id and str(proj_id) in projects_by_id and "project_name" not in details:
            details["project_name"] = projects_by_id[str(proj_id)]

        target_url = _resolve_target_url(
            ev, details, assignment_map, item_to_assignment, dataset_to_project
        )

        out.append(
            {
                "id": ev.id,
                "action": ev.action,
                "user_id": ev.user_id,
                "username": username,
                "resource_type": ev.resource_type,
                "resource_id": ev.resource_id,
                "details": details,
                "target_url": target_url,
                "ip_address": ev.ip_address,
                "created_at": ev.created_at.isoformat() if ev.created_at else None,
            }
        )

    # Backfill existing Projects, Jobs/Tasks, and Assignments that predate explicit AuditEvent logging
    # so the unified activity timeline shows all historical creations too.
    if not action or action.strip().upper() in ("PROJECT_CREATED", "JOB_CREATED", "ASSIGNMENT_CREATED"):
        existing_project_ids = {
            str(e["resource_id"]) for e in out if e["action"] == "PROJECT_CREATED"
        }
        existing_job_ids = {
            str(e["resource_id"]) for e in out if e["action"] == "JOB_CREATED"
        }
        existing_assignment_ids = {
            str(e["resource_id"]) for e in out if e["action"] == "ASSIGNMENT_CREATED"
        }

        all_projects = db.query(Project).order_by(desc(Project.created_at)).limit(100).all()
        proj_by_id = {p.id: p for p in all_projects}

        if not action or action.strip().upper() == "PROJECT_CREATED":
            for p in all_projects:
                if str(p.id) in existing_project_ids:
                    continue
                out.append(
                    {
                        "id": f"proj-{p.id}",
                        "action": "PROJECT_CREATED",
                        "user_id": p.created_by,
                        "username": users_by_id.get(p.created_by) if p.created_by else "System",
                        "resource_type": "project",
                        "resource_id": str(p.id),
                        "details": {
                            "project_id": str(p.id),
                            "project_name": p.name,
                            "project_code": p.project_code,
                            "task_type": p.task_type,
                        },
                        "target_url": f"/projects/{p.id}",
                        "ip_address": None,
                        "created_at": p.created_at.isoformat() if p.created_at else None,
                    }
                )

        if not action or action.strip().upper() == "JOB_CREATED":
            recent_jobs = db.query(Job).order_by(desc(Job.created_at)).limit(100).all()
            for j in recent_jobs:
                if str(j.id) in existing_job_ids:
                    continue
                p = proj_by_id.get(j.project_id) if j.project_id else None
                creator_id = p.created_by if p else None
                out.append(
                    {
                        "id": f"job-{j.id}",
                        "action": "JOB_CREATED",
                        "user_id": creator_id,
                        "username": users_by_id.get(creator_id) if creator_id else "System",
                        "resource_type": "job",
                        "resource_id": str(j.id),
                        "details": {
                            "job_id": str(j.id),
                            "job_name": j.name or j.query,
                            "project_id": str(j.project_id) if j.project_id else None,
                            "project_name": p.name if p else "Standalone",
                        },
                        "target_url": f"/jobs/{j.id}",
                        "ip_address": None,
                        "created_at": j.created_at.isoformat() if j.created_at else None,
                    }
                )

        if not action or action.strip().upper() == "ASSIGNMENT_CREATED":
            recent_assignments = db.query(Assignment).order_by(desc(Assignment.created_at)).limit(100).all()
            ds_ids_extra = {a.dataset_id for a in recent_assignments if a.dataset_id}
            ds_map = (
                {d.id: d for d in db.query(Dataset).filter(Dataset.id.in_(ds_ids_extra)).all()}
                if ds_ids_extra
                else {}
            )
            for a in recent_assignments:
                if str(a.id) in existing_assignment_ids:
                    continue
                ds = ds_map.get(a.dataset_id) if a.dataset_id else None
                p = proj_by_id.get(ds.project_id) if (ds and ds.project_id) else None
                out.append(
                    {
                        "id": f"asgn-{a.id}",
                        "action": "ASSIGNMENT_CREATED",
                        "user_id": a.annotator_id,
                        "username": users_by_id.get(a.annotator_id) if a.annotator_id else "System",
                        "resource_type": "assignment",
                        "resource_id": str(a.id),
                        "details": {
                            "assignment_id": a.id,
                            "assignment_name": getattr(a, "name", None) or f"Batch #{a.id}",
                            "project_id": str(p.id) if p else None,
                            "project_name": p.name if p else (ds.title if ds else None),
                        },
                        "target_url": f"/annotation/assignments/{a.id}",
                        "ip_address": None,
                        "created_at": a.created_at.isoformat() if a.created_at else None,
                    }
                )

    out.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return out[:limit]


@router.get("/overview")
def get_activity_overview(
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(require_role(["SUPER_ADMIN", "ADMIN", "MANAGER"])),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Return who created which projects, collection jobs, and assignments."""
    users_by_id = {u.id: u.username for u in db.query(User.id, User.username).all()}

    projects = (
        db.query(Project)
        .order_by(desc(Project.created_at))
        .limit(limit)
        .all()
    )
    proj_map = {p.id: p for p in projects}

    # Include any projects referenced by recent jobs
    jobs = (
        db.query(Job)
        .order_by(desc(Job.created_at))
        .limit(limit)
        .all()
    )
    missing_proj_ids = {j.project_id for j in jobs if j.project_id and j.project_id not in proj_map}
    if missing_proj_ids:
        for p in db.query(Project).filter(Project.id.in_(missing_proj_ids)).all():
            proj_map[p.id] = p

    assignments = (
        db.query(Assignment)
        .order_by(desc(Assignment.created_at))
        .limit(limit)
        .all()
    )
    ds_ids = {a.dataset_id for a in assignments if a.dataset_id}
    datasets_by_id = (
        {d.id: d for d in db.query(Dataset).filter(Dataset.id.in_(ds_ids)).all()}
        if ds_ids
        else {}
    )

    project_rows = [
        {
            "id": str(p.id),
            "name": p.name,
            "project_code": p.project_code,
            "project_type": getattr(p, "project_type", None) or getattr(p, "mode", "COLLECTION"),
            "task_type": p.task_type,
            "created_by_id": p.created_by,
            "created_by_username": users_by_id.get(p.created_by) if p.created_by else "System",
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in projects
    ]

    job_rows = []
    for j in jobs:
        p = proj_map.get(j.project_id) if j.project_id else None
        creator_id = p.created_by if p else None
        job_rows.append(
            {
                "id": str(j.id),
                "name": j.name or j.query,
                "query": j.query,
                "project_id": str(j.project_id) if j.project_id else None,
                "project_name": p.name if p else "Standalone",
                "status": j.status.value if hasattr(j.status, "value") else str(j.status),
                "target_count": j.target_count,
                "accepted_count": j.accepted_count,
                "downloaded_count": j.downloaded_count,
                "created_by_username": users_by_id.get(creator_id) if creator_id else "System",
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
        )

    assignment_rows = []
    for a in assignments:
        ds = datasets_by_id.get(a.dataset_id) if a.dataset_id else None
        p = proj_map.get(ds.project_id) if (ds and ds.project_id) else None
        assignment_rows.append(
            {
                "id": a.id,
                "name": getattr(a, "name", None) or f"Batch #{a.id}",
                "project_id": str(p.id) if p else None,
                "project_name": p.name if p else (ds.title if ds else "—"),
                "annotator_username": users_by_id.get(a.annotator_id) if a.annotator_id else "Unassigned",
                "status": a.status,
                "allocated_count": a.allocated_count,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
        )

    return {
        "projects": project_rows,
        "jobs": job_rows,
        "assignments": assignment_rows,
    }

"""Durable submission history and explicit eligibility, independent of device caches."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.annotation.models import AssignmentItem, FirstSubmission

FINAL_STATES = {"VERIFIED_COMPLETE", "COMPLETED", "DUMPED"}
PENDING_REVIEW = {"SUBMITTED", "UPLOAD_PENDING", "RE_SUBMITTED", "BACKGROUND_DECLARED", "BACKGROUND_REVIEW"}
WORK_STATES = {"PENDING", "DOWNLOADING", "ANNOTATING", "REJECTED", "FAILED"}
ACTIVE_ASSIGNMENTS = {"READY", "IN_PROGRESS", "PREPARING", "REWORK", "REJECTED"}


def record_first_submission(db, assignment_id, file_id, annotator_id):
    """Insert once in the submission transaction; reviews never erase this fact."""
    db.execute(insert(FirstSubmission).values(
        assignment_id=assignment_id, file_id=file_id, annotator_id=annotator_id,
    ).on_conflict_do_nothing(index_elements=["assignment_id", "file_id"]))


def work_queue(item, submitted_ever):
    state = (item.item_state or "").upper()
    if state not in WORK_STATES:
        return None
    if state == "REJECTED" or (state == "ANNOTATING" and item.error):
        return "rework"
    # A previously submitted image needs explicit rejection before another edit.
    return None if submitted_ever else "original"


def progress_for_assignments(db, assignments):
    ids = [a.id for a in assignments]
    if not ids:
        return {}
    facts = {}
    for fact in db.scalars(select(FirstSubmission).where(FirstSubmission.assignment_id.in_(ids))):
        facts.setdefault(fact.assignment_id, set()).add(fact.file_id)
    groups = {aid: [] for aid in ids}
    for item in db.scalars(select(AssignmentItem).where(AssignmentItem.assignment_id.in_(ids))):
        groups[item.assignment_id].append(item)
    result = {}
    for assignment in assignments:
        items = groups[assignment.id]
        history = facts.get(assignment.id, set())
        members = [i for i in items if i.item_state != "CANCELLED"]
        unknown = [i for i in members if i.file_id not in history
                   and i.item_state not in {"PENDING", "DOWNLOADING", "ANNOTATING", "FAILED"}]
        original = sum(work_queue(i, i.file_id in history) == "original" for i in members)
        rework = sum(work_queue(i, i.file_id in history) == "rework" for i in members)
        inconsistent = assignment.status == "COMPLETED" and any(i.item_state in WORK_STATES for i in members)
        result[assignment.id] = {
            "assigned_current_count": len(members),
            "lifetime_submitted_count": len(history),
            "submitted_ever_current_count": sum(i.file_id in history for i in members),
            "original_remaining_count": original,
            "rework_remaining_count": rework,
            "history_unknown_count": len(unknown),
            "history_coverage": "partial" if unknown else "complete",
            "status_inconsistent": inconsistent,
            "work_available": assignment.status in ACTIVE_ASSIGNMENTS and not inconsistent and bool(original + rework),
        }
    return result

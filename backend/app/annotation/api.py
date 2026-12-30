"""Annotation Platform API aggregator."""

from fastapi import APIRouter
from app.annotation.routers import (
    assignments,
    audit,
    datasets,
    images,
    nas,
    submissions,
    sync_jobs,
    health,
)

router = APIRouter(prefix="/api/v1/annotation")

router.include_router(assignments.router)
router.include_router(images.router)
router.include_router(datasets.router)
router.include_router(submissions.router)
router.include_router(nas.router)
router.include_router(sync_jobs.router)
router.include_router(audit.router)
router.include_router(health.router)

__all__ = ["router"]

# Additive exact-revision protocol, available on both API prefixes.
from app.annotation.routers.revisions import router as revision_router
router.include_router(revision_router)

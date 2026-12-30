"""Pydantic schemas for Curation-to-Annotation Hand-off."""

from datetime import datetime
import uuid
from typing import List, Optional
from pydantic import BaseModel, Field


class HandoffResponse(BaseModel):
    status: str
    is_new: bool
    dataset_id: int
    dataset_name: str
    job_id: uuid.UUID
    catalog_scan_job_id: Optional[int] = None
    message: str


class HandoffStatusOut(BaseModel):
    job_id: uuid.UUID
    dataset_id: Optional[int] = None
    dataset_name: Optional[str] = None
    created_at: Optional[datetime] = None
    preparation_status: Optional[str] = None


class JobAssignmentItemOut(BaseModel):
    id: int
    annotator_id: int
    annotator_username: str
    status: str
    job_item_count: int
    allocated_count: int
    created_at: Optional[datetime] = None


class JobAnnotationSummaryOut(BaseModel):
    job_id: uuid.UUID
    job_status: str
    dataset_id: Optional[int] = None
    dataset_name: Optional[str] = None
    preparation_status: Optional[str] = None
    total_job_images: int = 0
    prepared_job_images: int = 0
    eligible_job_images: int = 0
    assigned_job_images: int = 0
    assignments: List[JobAssignmentItemOut] = Field(default_factory=list)


class JobCreateBatchesRequest(BaseModel):
    annotator_id: int
    batch_size: int = Field(default=100, ge=1, le=5000)
    total_count: Optional[int] = Field(default=None, ge=1)


class JobCreateBatchesResponse(BaseModel):
    created_count: int
    total_assigned: int
    assignment_ids: List[int]
    message: str

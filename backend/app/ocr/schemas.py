"""Pydantic schemas for OCR annotation workflow."""

from datetime import datetime
import uuid
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class OcrAssignmentItemOut(BaseModel):
    ocr_id: Optional[uuid.UUID] = None
    assignment_id: int
    assignment_item_id: int
    file_id: int
    ordinal: int
    filename: str
    normalized_path: str
    item_state: str
    item_error: Optional[str] = None
    original_image_url: str
    crop_image_url: Optional[str] = None
    raw_prediction: Optional[str] = None
    final_transcription: Optional[str] = None
    effective_transcription: str = ""
    confidence: Optional[float] = None
    ocr_status: str = "PENDING"
    ocr_error: Optional[str] = None
    annotation_status: str = "PENDING"
    is_unreadable: bool = False
    is_manually_corrected: bool = False
    review_status: str = "PENDING"
    review_comment: Optional[str] = None
    engine_name: str = "PaddleOCR"
    model_version: Optional[str] = None
    history: List[Dict[str, Any]] = Field(default_factory=list)
    updated_at: Optional[datetime] = None


class OcrSubmitRequest(BaseModel):
    action: str = Field(..., description="'confirm', 'correct', or 'unreadable'")
    transcription: Optional[str] = Field(None, description="Recognized text transcription")
    comment: Optional[str] = Field(None, description="Optional note")


class OcrSubmitResponse(BaseModel):
    status: str
    ocr_id: uuid.UUID
    assignment_item_id: int
    item_state: str
    annotation_status: str
    raw_prediction: Optional[str] = None
    final_transcription: Optional[str] = None
    is_unreadable: bool
    is_manually_corrected: bool
    submission_id: int


class OcrProcessRequest(BaseModel):
    force_retry: bool = False


class OcrProcessResponse(BaseModel):
    status: str
    task_id: Optional[str] = None
    message: str


class OcrProjectStatsOut(BaseModel):
    total_collected: int = 0
    ocr_completed: int = 0
    ocr_pending: int = 0
    ocr_failed: int = 0
    awaiting_annotation: int = 0
    assigned: int = 0
    annotations_completed: int = 0
    annotations_accepted: int = 0
    annotations_rejected: int = 0
    unreadable_count: int = 0
    manually_corrected_count: int = 0

"""Database models for OCR text-transcription annotations."""

from datetime import datetime
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OcrAnnotation(Base):
    """Persistent OCR text-transcription annotation record.

    Stores the raw PaddleOCR prediction alongside the annotator-confirmed or
    manually corrected final transcription, preserving full audit history.
    """

    __tablename__ = "ocr_annotations"
    __table_args__ = (
        UniqueConstraint("project_id", "dataset_file_id", name="uq_ocr_project_dataset_file"),
        Index("idx_ocr_annotations_project", "project_id"),
        Index("idx_ocr_annotations_asset", "asset_id"),
        Index("idx_ocr_annotations_dataset_file", "dataset_file_id"),
        Index("idx_ocr_annotations_ocr_status", "ocr_status"),
        Index("idx_ocr_annotations_annotation_status", "annotation_status"),
        Index("idx_ocr_annotations_review_status", "review_status"),
        {"schema": "curation", "extend_existing": True},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("curation.projects.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("curation.jobs.id", ondelete="SET NULL"), nullable=True
    )
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("curation.assets.id", ondelete="CASCADE"), nullable=True
    )
    dataset_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("annotation.datasets.id", ondelete="CASCADE"), nullable=True
    )
    dataset_file_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("annotation.dataset_files.id", ondelete="CASCADE"), nullable=True
    )
    assignment_item_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("annotation.assignment_items.id", ondelete="SET NULL"), nullable=True
    )

    original_image_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ocr_crop_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Raw PaddleOCR output (never overwritten by human edits)
    raw_prediction: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Human-confirmed or manually corrected transcription
    final_transcription: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Processing & annotation lifecycle states
    ocr_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )  # PENDING, PROCESSING, COMPLETED, FAILED
    ocr_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    annotation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )  # PENDING, CONFIRMED, CORRECTED, UNREADABLE, SUBMITTED, APPROVED, REJECTED
    is_unreadable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_manually_corrected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    assigned_annotator_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("annotation.users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("annotation.users.id", ondelete="SET NULL"), nullable=True
    )
    review_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )  # PENDING, APPROVED, REJECTED
    review_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    engine_name: Mapped[str] = mapped_column(String(64), nullable=False, default="PaddleOCR")
    model_version: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    processing_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    annotated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    history: Mapped[List[Dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    ocr_metadata: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

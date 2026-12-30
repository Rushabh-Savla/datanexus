"""Add ocr_annotations table for PaddleOCR text-transcription workflow.

Revision ID: 0008_add_ocr_annotations
Revises: 0007_project_dataset_pool
Create Date: 2026-12-18 16:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0008_add_ocr_annotations"
down_revision: Union[str, Sequence[str], None] = "0007_project_dataset_pool"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ocr_annotations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("curation.projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("curation.jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("asset_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("curation.assets.id", ondelete="CASCADE"), nullable=True),
        sa.Column("dataset_id", sa.BigInteger(), sa.ForeignKey("annotation.datasets.id", ondelete="CASCADE"), nullable=True),
        sa.Column("dataset_file_id", sa.BigInteger(), sa.ForeignKey("annotation.dataset_files.id", ondelete="CASCADE"), nullable=True),
        sa.Column("assignment_item_id", sa.BigInteger(), sa.ForeignKey("annotation.assignment_items.id", ondelete="SET NULL"), nullable=True),
        sa.Column("original_image_path", sa.Text(), nullable=True),
        sa.Column("ocr_crop_path", sa.Text(), nullable=True),
        sa.Column("raw_prediction", sa.Text(), nullable=True),
        sa.Column("final_transcription", sa.Text(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("ocr_status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("ocr_error", sa.Text(), nullable=True),
        sa.Column("annotation_status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("is_unreadable", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_manually_corrected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("assigned_annotator_id", sa.BigInteger(), sa.ForeignKey("annotation.users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewed_by", sa.BigInteger(), sa.ForeignKey("annotation.users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("review_status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("engine_name", sa.String(length=64), nullable=False, server_default="PaddleOCR"),
        sa.Column("model_version", sa.String(length=128), nullable=True),
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processing_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("annotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("history", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("ocr_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "dataset_file_id", name="uq_ocr_project_dataset_file"),
        schema="curation",
    )
    op.create_index("idx_ocr_annotations_project", "ocr_annotations", ["project_id"], schema="curation")
    op.create_index("idx_ocr_annotations_asset", "ocr_annotations", ["asset_id"], schema="curation")
    op.create_index("idx_ocr_annotations_dataset_file", "ocr_annotations", ["dataset_file_id"], schema="curation")
    op.create_index("idx_ocr_annotations_ocr_status", "ocr_annotations", ["ocr_status"], schema="curation")
    op.create_index("idx_ocr_annotations_annotation_status", "ocr_annotations", ["annotation_status"], schema="curation")
    op.create_index("idx_ocr_annotations_review_status", "ocr_annotations", ["review_status"], schema="curation")


def downgrade() -> None:
    op.drop_index("idx_ocr_annotations_review_status", table_name="ocr_annotations", schema="curation")
    op.drop_index("idx_ocr_annotations_annotation_status", table_name="ocr_annotations", schema="curation")
    op.drop_index("idx_ocr_annotations_ocr_status", table_name="ocr_annotations", schema="curation")
    op.drop_index("idx_ocr_annotations_dataset_file", table_name="ocr_annotations", schema="curation")
    op.drop_index("idx_ocr_annotations_asset", table_name="ocr_annotations", schema="curation")
    op.drop_index("idx_ocr_annotations_project", table_name="ocr_annotations", schema="curation")
    op.drop_table("ocr_annotations", schema="curation")

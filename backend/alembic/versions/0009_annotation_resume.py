"""Durable annotation history and exact submission operations.

Only proven submission rows are backfilled; item states are never rewritten.
"""
from alembic import op
import sqlalchemy as sa

revision = "0009_annotation_resume"
down_revision = "0008_add_ocr_annotations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("first_submissions",
        sa.Column("assignment_id", sa.BigInteger(), sa.ForeignKey("annotation.assignments.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("file_id", sa.BigInteger(), sa.ForeignKey("annotation.dataset_files.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("annotator_id", sa.BigInteger(), sa.ForeignKey("annotation.users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False), schema="annotation")
    op.create_table("submission_operations",
        sa.Column("operation_id", sa.String(36), primary_key=True),
        sa.Column("assignment_id", sa.BigInteger(), sa.ForeignKey("annotation.assignments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("annotator_id", sa.BigInteger(), sa.ForeignKey("annotation.users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("receipt", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), schema="annotation")
    op.create_index("ix_annotation_submission_operations_assignment_id", "submission_operations", ["assignment_id"], schema="annotation")
    op.execute("""
        INSERT INTO annotation.first_submissions
            (assignment_id, file_id, annotator_id, submitted_at)
        SELECT DISTINCT ON (assignment_id, file_id)
            assignment_id, file_id, annotator_id, created_at
        FROM (
            SELECT assignment_id, file_id, annotator_id, created_at
            FROM annotation.annotation_submissions
            WHERE validation_state IN ('VALID', 'APPROVED', 'REJECTED', 'STALE_GENERATION')
              AND raw_content IS NOT NULL
            UNION ALL
            SELECT assignment_id, file_id, annotator_id, created_at
            FROM annotation.background_declarations
        ) evidence
        ORDER BY assignment_id, file_id, created_at, annotator_id
        ON CONFLICT DO NOTHING
    """)


def downgrade():
    op.drop_table("submission_operations", schema="annotation")
    op.drop_table("first_submissions", schema="annotation")

"""submission artifacts (zip uploads + AI review)

Revision ID: 20261203_0002
Revises: 20261112_0001
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261203_0002"
down_revision = "20261112_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "submission_artifacts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("submission_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("ai_status", sa.String(length=32), nullable=False),
        sa.Column("ai_review", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("submission_id"),
    )
    op.create_index("ix_submission_artifacts_submission_id", "submission_artifacts", ["submission_id"])
    op.create_index("ix_submission_artifacts_project_id", "submission_artifacts", ["project_id"])


def downgrade() -> None:
    op.drop_table("submission_artifacts")

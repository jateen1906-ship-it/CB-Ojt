"""add project applications

Revision ID: c4a1d2e3f5a6
Revises: b9cee0566959
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c4a1d2e3f5a6"
down_revision = "b9cee0566959"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_applications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("freelancer_id", sa.Uuid(), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Enum("PENDING", "ACCEPTED", "REJECTED", "WITHDRAWN", name="application_status", native_enum=False),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "freelancer_id", name="uq_project_applications_project_freelancer"),
    )
    op.create_index("ix_project_applications_project_id", "project_applications", ["project_id"])
    op.create_index("ix_project_applications_freelancer_id", "project_applications", ["freelancer_id"])
    op.create_index("ix_project_applications_status", "project_applications", ["status"])


def downgrade() -> None:
    op.drop_table("project_applications")

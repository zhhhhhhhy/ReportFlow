"""add template version archive lifecycle

Revision ID: 0004_template_lifecycle
Revises: 0003_artifact_lifecycle
Create Date: 2026-08-11
"""

from alembic import op
import sqlalchemy as sa


revision = "0004_template_lifecycle"
down_revision = "0003_artifact_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "template_versions",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_template_versions_status_archive",
        "template_versions",
        ["status", "archived_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_template_versions_status_archive",
        table_name="template_versions",
    )
    op.drop_column("template_versions", "archived_at")

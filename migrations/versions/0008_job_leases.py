"""add fenced generation job leases

Revision ID: 0008_job_leases
Revises: 0007_security_events
Create Date: 2026-08-11

The columns remain nullable in this expand migration so Workers from the prior
release can continue draining during a rolling deployment. New Workers always
claim with both fields populated and fence terminal writes by lease token.
"""

from alembic import op
import sqlalchemy as sa


revision = "0008_job_leases"
down_revision = "0007_security_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "generation_jobs",
        sa.Column("lease_token", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "generation_jobs",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_generation_jobs_lease_expiry",
        "generation_jobs",
        ["status", "lease_expires_at"],
    )
    op.create_index(
        "ix_generation_jobs_status_created",
        "generation_jobs",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_generation_jobs_status_created", table_name="generation_jobs")
    op.drop_index("ix_generation_jobs_lease_expiry", table_name="generation_jobs")
    op.drop_column("generation_jobs", "lease_expires_at")
    op.drop_column("generation_jobs", "lease_token")

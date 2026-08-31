"""durable job outbox

Revision ID: 0002_job_outbox
Revises: 0001_initial
Create Date: 2026-08-10
"""

from alembic import op
import sqlalchemy as sa


revision = "0002_job_outbox"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_outbox",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("generation_jobs.id"), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("published_message_id", sa.String(length=128)),
        sa.Column("last_error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("job_id", name="uq_job_outbox_job"),
    )
    op.create_index("ix_job_outbox_dispatch", "job_outbox", ["status", "available_at"])
    # Recover jobs created before the outbox migration. The 32-character
    # digest is sufficient for this internal opaque key and avoids requiring
    # a database UUID extension.
    op.execute(
        sa.text(
            """
            INSERT INTO job_outbox
                (id, job_id, kind, payload, status, attempts, available_at, created_at, updated_at)
            SELECT
                md5(random()::text || clock_timestamp()::text || generation_jobs.id),
                generation_jobs.id,
                'generate_report',
                json_build_object('job_id', generation_jobs.id, 'kind', 'generate_report'),
                'pending',
                0,
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            FROM generation_jobs
            WHERE generation_jobs.status IN ('queued', 'failed_retryable')
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_job_outbox_dispatch", table_name="job_outbox")
    op.drop_table("job_outbox")

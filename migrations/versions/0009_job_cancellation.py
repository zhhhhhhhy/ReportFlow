"""close the generation job cancellation lifecycle

Revision ID: 0009_job_cancellation
Revises: 0008_job_leases
Create Date: 2026-08-11

Cancellation is represented durably on the job row and can suppress an outbox
message that has not yet been published. Running Workers are fenced by clearing
the lease in the same locked transaction, so they cannot commit an artifact.
"""

from alembic import op
import sqlalchemy as sa


revision = "0009_job_cancellation"
down_revision = "0008_job_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "generation_jobs",
        sa.Column("canceled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE generation_jobs "
        "SET canceled_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) "
        "WHERE status = 'canceled'"
    )
    op.create_check_constraint(
        "ck_generation_job_cancel_timestamp",
        "generation_jobs",
        "(status = 'canceled' AND canceled_at IS NOT NULL) OR "
        "(status <> 'canceled' AND canceled_at IS NULL)",
    )

    op.drop_constraint("ck_job_outbox_status", "job_outbox", type_="check")
    op.create_check_constraint(
        "ck_job_outbox_status",
        "job_outbox",
        "status IN ('pending', 'publishing', 'published', 'canceled')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_job_outbox_status", "job_outbox", type_="check")
    op.execute(
        "UPDATE job_outbox "
        "SET status = 'published', "
        "published_at = COALESCE(published_at, updated_at, created_at, CURRENT_TIMESTAMP), "
        "published_message_id = COALESCE(published_message_id, 'canceled-before-publication'), "
        "locked_until = NULL, last_error = NULL "
        "WHERE status = 'canceled'"
    )
    op.create_check_constraint(
        "ck_job_outbox_status",
        "job_outbox",
        "status IN ('pending', 'publishing', 'published')",
    )

    op.drop_constraint(
        "ck_generation_job_cancel_timestamp",
        "generation_jobs",
        type_="check",
    )
    op.drop_column("generation_jobs", "canceled_at")

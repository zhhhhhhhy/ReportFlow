"""add one-way idempotency-key digests

Revision ID: 0011_idempotency_digest
Revises: 0010_cleanup_claims
Create Date: 2026-08-11

This expand migration retains the nullable legacy column and deliberately avoids
an unbounded data backfill inside the schema transaction. Operators roll out
digest-aware binaries in approved dual-write mode, drain old binaries, and run
the bounded scrub command before switching to digest-only mode.
"""

from alembic import op
import sqlalchemy as sa


revision = "0011_idempotency_digest"
down_revision = "0010_cleanup_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "generation_jobs",
        sa.Column("idempotency_key_digest", sa.String(length=64), nullable=True),
    )
    op.create_check_constraint(
        "ck_generation_job_idempotency_digest",
        "generation_jobs",
        "idempotency_key_digest IS NULL OR "
        "(length(idempotency_key_digest) = 64 AND "
        "idempotency_key_digest = lower(idempotency_key_digest))",
        postgresql_not_valid=True,
    )
    op.execute(
        "ALTER TABLE generation_jobs "
        "VALIDATE CONSTRAINT ck_generation_job_idempotency_digest"
    )
    with op.get_context().autocommit_block():
        op.create_index(
            "ux_generation_tenant_idempotency_digest",
            "generation_jobs",
            ["tenant_id", "idempotency_key_digest"],
            unique=True,
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ux_generation_tenant_idempotency_digest",
            table_name="generation_jobs",
            postgresql_concurrently=True,
        )
    op.drop_constraint(
        "ck_generation_job_idempotency_digest",
        "generation_jobs",
        type_="check",
    )
    op.drop_column("generation_jobs", "idempotency_key_digest")

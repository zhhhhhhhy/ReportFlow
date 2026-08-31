"""add fenced retention-cleanup claims

Revision ID: 0010_cleanup_claims
Revises: 0009_job_cancellation
Create Date: 2026-08-11

The nullable columns form an expand migration. Existing Workers can finish
their current loop while the rollout drains them; operators must keep cleanup
disabled during a mixed-version rollout because older Workers do not fence on
the claim token.
"""

from alembic import op
import sqlalchemy as sa


revision = "0010_cleanup_claims"
down_revision = "0009_job_cancellation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "artifacts",
        sa.Column("cleanup_claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "artifacts",
        sa.Column("cleanup_claim_token", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_artifacts_cleanup_claim",
        "artifacts",
        ["deleted_at", "expires_at", "cleanup_claimed_at"],
    )

    op.add_column(
        "image_assets",
        sa.Column("cleanup_claim_token", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_image_assets_cleanup_claim",
        "image_assets",
        ["deleted_at", "expires_at", "cleanup_claimed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_image_assets_cleanup_claim",
        table_name="image_assets",
    )
    op.drop_column("image_assets", "cleanup_claim_token")

    op.drop_index(
        "ix_artifacts_cleanup_claim",
        table_name="artifacts",
    )
    op.drop_column("artifacts", "cleanup_claim_token")
    op.drop_column("artifacts", "cleanup_claimed_at")

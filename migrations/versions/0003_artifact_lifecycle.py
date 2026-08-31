"""add artifact lifecycle tombstone"""

from alembic import op
import sqlalchemy as sa

revision = "0003_artifact_lifecycle"
down_revision = "0002_job_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable by design: existing artifacts are never backfilled or deleted.
    op.add_column(
        "artifacts",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_artifacts_retention",
        "artifacts",
        ["expires_at", "deleted_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_artifacts_retention", table_name="artifacts")
    op.drop_column("artifacts", "deleted_at")

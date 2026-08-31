"""tenant-scoped image assets and generation references

Revision ID: 0006_image_assets
Revises: 0005_state_constraints
Create Date: 2026-08-11
"""

from alembic import op
import sqlalchemy as sa


revision = "0006_image_assets"
down_revision = "0005_state_constraints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "image_assets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("object_key", sa.String(length=1024), nullable=False),
        sa.Column("content_type", sa.String(length=255), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("cleanup_claimed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("size_bytes > 0", name="ck_image_asset_size_positive"),
    )
    op.create_index("ix_image_assets_tenant_created", "image_assets", ["tenant_id", "created_at"])
    op.create_table(
        "generation_job_image_assets",
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("generation_jobs.id"), primary_key=True),
        sa.Column("asset_id", sa.String(length=36), sa.ForeignKey("image_assets.id"), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("job_id", "asset_id", name="uq_generation_job_image_asset"),
    )
    op.create_index(
        "ix_generation_job_image_assets_asset",
        "generation_job_image_assets",
        ["asset_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_generation_job_image_assets_asset",
        table_name="generation_job_image_assets",
    )
    op.drop_table("generation_job_image_assets")
    op.drop_index("ix_image_assets_tenant_created", table_name="image_assets")
    op.drop_table("image_assets")

"""durable security decision events

Revision ID: 0007_security_events
Revises: 0006_image_assets
Create Date: 2026-08-11
"""

from alembic import op
import sqlalchemy as sa


revision = "0007_security_events"
down_revision = "0006_image_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "security_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_security_events_tenant_created",
        "security_events",
        ["tenant_id", "created_at"],
    )
    op.create_index(
        "ix_security_events_action_created",
        "security_events",
        ["action", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_security_events_action_created", table_name="security_events")
    op.drop_index("ix_security_events_tenant_created", table_name="security_events")
    op.drop_table("security_events")

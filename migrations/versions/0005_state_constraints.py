"""state machine and data invariant constraints

Revision ID: 0005_state_constraints
Revises: 0004_template_lifecycle
Create Date: 2026-08-11
"""

from alembic import op


revision = "0005_state_constraints"
down_revision = "0004_template_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_membership_role",
        "memberships",
        "role IN ('member', 'editor', 'admin')",
    )
    op.create_check_constraint(
        "ck_template_version_status",
        "template_versions",
        "status IN ('ready', 'archived')",
    )
    op.create_check_constraint(
        "ck_template_archive_timestamp",
        "template_versions",
        "(status = 'ready' AND archived_at IS NULL) OR "
        "(status = 'archived' AND archived_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_template_version_positive",
        "template_versions",
        "version > 0",
    )
    op.create_check_constraint(
        "ck_template_original_size_nonnegative",
        "template_versions",
        "original_size_bytes >= 0",
    )
    op.create_check_constraint(
        "ck_generation_job_status",
        "generation_jobs",
        "status IN ('queued', 'running', 'succeeded', 'failed_retryable', 'failed_final', 'canceled')",
    )
    op.create_check_constraint(
        "ck_generation_job_attempts_nonnegative",
        "generation_jobs",
        "attempts >= 0",
    )
    op.create_check_constraint(
        "ck_job_outbox_status",
        "job_outbox",
        "status IN ('pending', 'publishing', 'published')",
    )
    op.create_check_constraint(
        "ck_job_outbox_attempts_nonnegative",
        "job_outbox",
        "attempts >= 0",
    )
    op.create_check_constraint(
        "ck_artifact_size_nonnegative",
        "artifacts",
        "size_bytes >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_artifact_size_nonnegative", "artifacts", type_="check")
    op.drop_constraint("ck_job_outbox_attempts_nonnegative", "job_outbox", type_="check")
    op.drop_constraint("ck_job_outbox_status", "job_outbox", type_="check")
    op.drop_constraint("ck_generation_job_attempts_nonnegative", "generation_jobs", type_="check")
    op.drop_constraint("ck_generation_job_status", "generation_jobs", type_="check")
    op.drop_constraint("ck_template_original_size_nonnegative", "template_versions", type_="check")
    op.drop_constraint("ck_template_version_positive", "template_versions", type_="check")
    op.drop_constraint("ck_template_archive_timestamp", "template_versions", type_="check")
    op.drop_constraint("ck_template_version_status", "template_versions", type_="check")
    op.drop_constraint("ck_membership_role", "memberships", type_="check")

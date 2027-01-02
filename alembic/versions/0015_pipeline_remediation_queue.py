"""Durable remediation queue on pipelines (ADR-0010 handover plumbing).

Revision ID: 0015_pipeline_remediation
Revises: 0014_worker_role

Recording the final workflow-log outcome of a `received` pipeline sets remediation_status =
pending in the same update. The worker claims pending rows with a lease in
remediation_next_attempt_at. Existing pipelines keep a NULL remediation_status: they were never
queued. This revision does not lift the remediation hold.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015_pipeline_remediation"
down_revision: str | None = "0014_worker_role"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("pipelines", sa.Column("remediation_status", sa.String(32)))
    op.add_column(
        "pipelines",
        sa.Column("remediation_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("pipelines", sa.Column("remediation_next_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("pipelines", sa.Column("remediation_failure_code", sa.String(64)))
    op.create_index(
        "ix_pipelines_remediation_due",
        "pipelines",
        ["remediation_status", "remediation_next_attempt_at"],
    )
    op.execute(
        "GRANT UPDATE (remediation_status, remediation_attempts, remediation_next_attempt_at, "
        "remediation_failure_code) ON pipelines TO akesis_worker"
    )


def downgrade() -> None:
    op.drop_index("ix_pipelines_remediation_due", table_name="pipelines")
    op.drop_column("pipelines", "remediation_failure_code")
    op.drop_column("pipelines", "remediation_next_attempt_at")
    op.drop_column("pipelines", "remediation_attempts")
    op.drop_column("pipelines", "remediation_status")

"""Allow evidence-backed AI drafts from permissioned provider records.

Revision ID: 0011_perm_provider_evidence
Revises: 0010_sector_taxonomy
Create Date: 2026-11-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_perm_provider_evidence"
down_revision: Union[str, None] = "0010_sector_taxonomy"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "ai_workflow_runs",
        "source_id",
        existing_type=sa.Uuid(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "ai_workflow_runs",
        "rss_item_id",
        existing_type=sa.Uuid(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "ai_workflow_runs",
        sa.Column("requested_sector_slug", sa.String(length=100), nullable=True),
    )
    op.alter_column(
        "ai_workflow_evidence",
        "source_id",
        existing_type=sa.Uuid(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "ai_workflow_evidence",
        "rss_item_id",
        existing_type=sa.Uuid(as_uuid=True),
        nullable=True,
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("source_provider", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("publisher", sa.String(length=250), nullable=True),
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("source_url", sa.Text(), nullable=True),
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("source_published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("license", sa.String(length=250), nullable=True),
    )
    op.add_column(
        "ai_workflow_evidence",
        sa.Column("retrieval_method", sa.String(length=250), nullable=True),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0011 is forward-only; preserve permissioned source evidence and run lineage."
    )


"""Persist explicit publisher ownership verification and its audit trail.

Revision ID: 0012_publisher_verification
Revises: 0011_perm_provider_evidence
Create Date: 2026-11-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012_publisher_verification"
down_revision: Union[str, None] = "0011_perm_provider_evidence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "publisher_verifications",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("organization_key", sa.String(length=253), nullable=False, unique=True),
        sa.Column("display_name", sa.String(length=250), nullable=False),
        sa.Column("domains", sa.JSON(), nullable=False),
        sa.Column("verification_status", sa.String(length=24), nullable=False),
        sa.Column("verification_reference", sa.Text(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_by", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "verification_status IN ('verified', 'unverified', 'rejected')",
            name="ck_publisher_verifications_status",
        ),
    )
    op.create_index(
        "ix_publisher_verifications_status_updated",
        "publisher_verifications",
        ["verification_status", "updated_at"],
    )
    op.create_table(
        "publisher_verification_audit",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("organization_key", sa.String(length=253), nullable=False),
        sa.Column("previous_status", sa.String(length=24), nullable=True),
        sa.Column("new_status", sa.String(length=24), nullable=False),
        sa.Column("verification_reference", sa.Text(), nullable=True),
        sa.Column("actor_reference", sa.String(length=200), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_publisher_verification_audit_org_created",
        "publisher_verification_audit",
        ["organization_key", "created_at"],
    )


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0012 is forward-only; preserve publisher verification decisions and audit history."
    )

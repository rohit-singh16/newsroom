"""Add server-side editor session revocation.

Revision ID: 0015_editor_session_revocation
Revises: 0014_shared_rate_limits
Create Date: 2026-11-21

Additive only. Incrementing this value invalidates all existing signed editor
cookies for the profile without deleting profile or editorial records.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_editor_session_revocation"
down_revision: Union[str, None] = "0014_shared_rate_limits"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "editorial_editor_profiles",
        sa.Column("session_generation", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("editorial_editor_profiles", "session_generation")

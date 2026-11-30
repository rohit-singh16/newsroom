"""Add the shared PostgreSQL rate-limit window table.

Revision ID: 0014_shared_rate_limits
Revises: 0013_newsroom_platform
Create Date: 2026-11-18

Additive only: one new table used by the rate-limit middleware when multiple
API workers must share counters. No existing data or behavior is removed.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0014_shared_rate_limits"
down_revision: Union[str, None] = "0013_newsroom_platform"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_windows",
        sa.Column("bucket", sa.String(length=32), nullable=False),
        sa.Column("client_key", sa.String(length=200), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint("hits >= 0", name="ck_rate_limit_windows_hits"),
        sa.PrimaryKeyConstraint("bucket", "client_key", "window_start"),
    )
    op.create_index(
        "ix_rate_limit_windows_start",
        "rate_limit_windows",
        ["window_start"],
    )


def downgrade() -> None:
    op.drop_index("ix_rate_limit_windows_start", table_name="rate_limit_windows")
    op.drop_table("rate_limit_windows")

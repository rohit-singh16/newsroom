"""Persist local demo publication labels and source publication dates.

Revision ID: 0009_local_demo_publication
Revises: 0008_editor_auth
Create Date: 2026-11-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009_local_demo_publication"
down_revision: Union[str, None] = "0008_editor_auth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "published_articles",
        sa.Column("source_published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "published_articles",
        sa.Column(
            "is_local_demo",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0009 is forward-only; do not remove local demo publication metadata."
    )

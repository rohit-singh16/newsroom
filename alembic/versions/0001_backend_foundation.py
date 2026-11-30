"""Establish the Alembic version baseline; no domain tables yet.

Revision ID: 0001_backend_foundation
Revises:
Create Date: 2026-10-28
"""

from typing import Sequence, Union

revision: str = "0001_backend_foundation"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Intentionally empty. Domain schema belongs to later implementation stages.
    pass


def downgrade() -> None:
    # The initial baseline owns no application objects to remove.
    pass

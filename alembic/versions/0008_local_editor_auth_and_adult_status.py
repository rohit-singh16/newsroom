"""Fix adult status column width and add local editor password verifier.

Revision ID: 0008_editor_auth
Revises: 0007_editorial_reader_platform
Create Date: 2026-11-01
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0008_editor_auth"
down_revision: Union[str, None] = "0007_editorial_reader_platform"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # "self_declared_18_or_older" is 25 characters; 0007's VARCHAR(24)
    # caused the actual PostgreSQL signup 500. This is a forward-only repair.
    op.alter_column(
        "reader_accounts",
        "adult_eligibility_status",
        existing_type=sa.String(length=24),
        type_=sa.String(length=40),
        existing_nullable=False,
    )
    op.alter_column(
        "editorial_editor_profiles",
        "adult_eligibility_status",
        existing_type=sa.String(length=24),
        type_=sa.String(length=40),
        existing_nullable=False,
    )
    op.add_column(
        "editorial_editor_profiles",
        sa.Column("password_hash", sa.String(length=256), nullable=True),
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0008 is forward-only; do not narrow adult status columns or remove editor authentication data.")

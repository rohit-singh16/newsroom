"""Add permission-scoped article extraction attempt records.

Revision ID: 0004_article_extraction
Revises: 0003_story_identity_and_events
Create Date: 2026-10-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_article_extraction"
down_revision: Union[str, None] = "0003_story_identity_and_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "news_sources",
        sa.Column(
            "article_extraction_permission_status",
            sa.String(length=32),
            server_default="unknown",
            nullable=False,
        ),
    )
    op.add_column(
        "news_sources",
        sa.Column(
            "article_text_retention_permission_status",
            sa.String(length=32),
            server_default="unknown",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_news_sources_article_extraction_permission",
        "news_sources",
        "article_extraction_permission_status IN ('unknown', 'pending_review', 'approved', 'denied')",
    )
    op.create_check_constraint(
        "ck_news_sources_article_text_retention_permission",
        "news_sources",
        "article_text_retention_permission_status IN ('unknown', 'pending_review', 'approved', 'denied')",
    )

    op.create_table(
        "article_extraction_attempts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "article_identity_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("article_identities.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("requested_url", sa.Text(), nullable=True),
        sa.Column("final_url", sa.Text(), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("content_type", sa.String(length=250), nullable=True),
        sa.Column("extractor", sa.String(length=80), nullable=False),
        sa.Column("extractor_version", sa.String(length=80), nullable=True),
        sa.Column("extracted_text", sa.Text(), nullable=True),
        sa.Column("text_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("article_extraction_permission_status", sa.String(length=32), nullable=False),
        sa.Column("text_retention_permission_status", sa.String(length=32), nullable=False),
        sa.Column("text_retained", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("failure_code", sa.String(length=80), nullable=True),
        sa.Column("failure_detail", sa.Text(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'blocked')",
            name="ck_article_extraction_attempts_status",
        ),
        sa.CheckConstraint(
            "text_fingerprint IS NULL OR length(text_fingerprint) = 64",
            name="ck_article_extraction_attempts_fingerprint_length",
        ),
        sa.CheckConstraint(
            "article_extraction_permission_status IN ('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_article_extraction_attempts_extraction_permission",
        ),
        sa.CheckConstraint(
            "text_retention_permission_status IN ('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_article_extraction_attempts_retention_permission",
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="ck_article_extraction_attempts_duration_nonnegative",
        ),
    )
    op.create_index(
        "ix_article_extraction_attempts_rss_requested",
        "article_extraction_attempts",
        ["rss_item_id", "requested_at"],
    )
    op.create_index(
        "ix_article_extraction_attempts_identity_requested",
        "article_extraction_attempts",
        ["article_identity_id", "requested_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_article_extraction_attempts_identity_requested",
        table_name="article_extraction_attempts",
    )
    op.drop_index(
        "ix_article_extraction_attempts_rss_requested",
        table_name="article_extraction_attempts",
    )
    op.drop_table("article_extraction_attempts")
    op.drop_constraint(
        "ck_news_sources_article_text_retention_permission",
        "news_sources",
        type_="check",
    )
    op.drop_constraint(
        "ck_news_sources_article_extraction_permission",
        "news_sources",
        type_="check",
    )
    op.drop_column("news_sources", "article_text_retention_permission_status")
    op.drop_column("news_sources", "article_extraction_permission_status")

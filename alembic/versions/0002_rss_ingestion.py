"""Add source registry and durable RSS polling records.

Revision ID: 0002_rss_ingestion
Revises: 0001_backend_foundation
Create Date: 2026-10-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_rss_ingestion"
down_revision: Union[str, None] = "0001_backend_foundation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "news_sources",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=250), nullable=False),
        sa.Column("feed_url", sa.Text(), nullable=False),
        sa.Column("source_type", sa.String(length=80), nullable=False),
        sa.Column("terms_url", sa.Text(), nullable=True),
        sa.Column("permission_status", sa.String(length=80), nullable=False),
        sa.Column("permission_notes", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("environment_scope", sa.String(length=40), nullable=False),
        sa.Column("source_tags", sa.JSON(), nullable=False),
        sa.Column("language", sa.String(length=24), nullable=True),
        sa.Column("country", sa.String(length=8), nullable=True),
        sa.Column("sector", sa.String(length=120), nullable=True),
        sa.Column("category", sa.String(length=120), nullable=True),
        sa.Column("polling_interval_minutes", sa.Integer(), nullable=True),
        sa.Column("maximum_article_age_days", sa.Integer(), nullable=True),
        sa.Column("reliability_tier", sa.String(length=24), nullable=True),
        sa.Column("mapping_reference", sa.String(length=250), nullable=True),
        sa.Column("health_status", sa.String(length=24), nullable=False),
        sa.Column("last_poll_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_successful_poll_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_summary", sa.Text(), nullable=True),
        sa.Column("etag", sa.String(length=1000), nullable=True),
        sa.Column("last_modified", sa.String(length=1000), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("code", name="uq_news_sources_code"),
        sa.UniqueConstraint("feed_url", name="uq_news_sources_feed_url"),
        sa.CheckConstraint(
            "polling_interval_minutes IS NULL OR polling_interval_minutes > 0",
            name="ck_news_sources_polling_interval_positive",
        ),
        sa.CheckConstraint(
            "maximum_article_age_days IS NULL OR maximum_article_age_days >= 0",
            name="ck_news_sources_maximum_age_nonnegative",
        ),
    )
    op.create_index(
        "ix_news_sources_enabled_health", "news_sources", ["enabled", "health_status"]
    )

    op.create_table(
        "rss_poll_runs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "source_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("news_sources.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("trigger", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("feed_url", sa.Text(), nullable=False),
        sa.Column("final_url", sa.Text(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("content_type", sa.String(length=250), nullable=True),
        sa.Column("response_bytes", sa.Integer(), nullable=True),
        sa.Column("raw_feed_content", sa.LargeBinary(), nullable=True),
        sa.Column("raw_feed_sha256", sa.String(length=64), nullable=True),
        sa.Column("response_etag", sa.String(length=1000), nullable=True),
        sa.Column("response_last_modified", sa.String(length=1000), nullable=True),
        sa.Column("parsed_item_count", sa.Integer(), nullable=False),
        sa.Column("stored_item_count", sa.Integer(), nullable=False),
        sa.Column("duplicate_item_count", sa.Integer(), nullable=False),
        sa.Column("stale_item_count", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_rss_poll_runs_source_started", "rss_poll_runs", ["source_id", "started_at"]
    )
    op.create_index("ix_rss_poll_runs_status_started", "rss_poll_runs", ["status", "started_at"])

    op.create_table(
        "rss_items",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "source_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("news_sources.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "poll_run_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_poll_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("feed_url", sa.Text(), nullable=False),
        sa.Column("item_url", sa.Text(), nullable=True),
        sa.Column("guid", sa.Text(), nullable=True),
        sa.Column("headline", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_payload", sa.JSON(), nullable=False),
        sa.Column("dedupe_keys", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("normalized_text", sa.Text(), nullable=True),
        sa.Column(
            "duplicate_of_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("duplicate_reasons", sa.JSON(), nullable=False),
        sa.Column("age_policy_status", sa.String(length=40), nullable=False),
        sa.Column("processing_eligible", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_rss_items_source_fetched", "rss_items", ["source_id", "fetched_at"])
    op.create_index("ix_rss_items_source_guid", "rss_items", ["source_id", "guid"])
    op.create_index("ix_rss_items_content_hash", "rss_items", ["content_hash"])
    op.create_index("ix_rss_items_duplicate_of", "rss_items", ["duplicate_of_id"])

    op.create_table(
        "news_source_errors",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "source_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("news_sources.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "poll_run_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_poll_runs.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("error_code", sa.String(length=80), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_news_source_errors_source_occurred",
        "news_source_errors",
        ["source_id", "occurred_at"],
    )
    op.create_index("ix_news_source_errors_poll_run", "news_source_errors", ["poll_run_id"])


def downgrade() -> None:
    op.drop_index("ix_news_source_errors_poll_run", table_name="news_source_errors")
    op.drop_index("ix_news_source_errors_source_occurred", table_name="news_source_errors")
    op.drop_table("news_source_errors")
    op.drop_index("ix_rss_items_duplicate_of", table_name="rss_items")
    op.drop_index("ix_rss_items_content_hash", table_name="rss_items")
    op.drop_index("ix_rss_items_source_guid", table_name="rss_items")
    op.drop_index("ix_rss_items_source_fetched", table_name="rss_items")
    op.drop_table("rss_items")
    op.drop_index("ix_rss_poll_runs_status_started", table_name="rss_poll_runs")
    op.drop_index("ix_rss_poll_runs_source_started", table_name="rss_poll_runs")
    op.drop_table("rss_poll_runs")
    op.drop_index("ix_news_sources_enabled_health", table_name="news_sources")
    op.drop_table("news_sources")

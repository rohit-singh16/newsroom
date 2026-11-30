"""Add the sector newsroom platform: publisher organizations, durable jobs, story candidates, QA and images.

Revision ID: 0013_newsroom_platform
Revises: 0012_publisher_verification
Create Date: 2026-11-11

Additive only: no existing table, row or constraint value is removed. The one altered
constraint (ai_draft_claims.evidence_status) is widened to a strict superset.
"""

from __future__ import annotations

from typing import Sequence, Union
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision: str = "0013_newsroom_platform"
down_revision: Union[str, None] = "0012_publisher_verification"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = sa.Uuid(as_uuid=True)
TS = sa.DateTime(timezone=True)


def _normalize(url: str) -> str:
    """Self-contained copy of the feed URL normalization (scheme/www/trailing slash)."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{path}{query}"


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.String(250)),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "publisher_organizations",
        sa.Column("key", sa.String(120), primary_key=True),
        sa.Column("display_name", sa.String(250), nullable=False),
        sa.Column("org_type", sa.String(24), nullable=False, server_default="publisher"),
        sa.Column("registrable_domain", sa.String(250)),
        sa.Column("ownership_group", sa.String(120)),
        sa.Column("ownership_status", sa.String(16), nullable=False, server_default="unverified"),
        sa.Column("independence_notes", sa.Text()),
        sa.Column("verified_by", sa.String(250)),
        sa.Column("verified_reference", sa.Text()),
        sa.Column("verified_at", TS),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "org_type IN ('publisher', 'trade_press', 'government', 'regulator', 'aggregator', 'association')",
            name="ck_publisher_organizations_type",
        ),
        sa.CheckConstraint(
            "ownership_status IN ('unverified', 'likely', 'verified')",
            name="ck_publisher_organizations_ownership_status",
        ),
    )
    op.create_index("ix_publisher_organizations_group", "publisher_organizations", ["ownership_group"])

    op.add_column("sectors", sa.Column("directory_code", sa.String(16)))
    op.add_column("sectors", sa.Column("ministry", sa.Text()))
    op.add_column("sectors", sa.Column("sort_order", sa.Integer()))
    op.create_unique_constraint("uq_sectors_directory_code", "sectors", ["directory_code"])

    op.add_column("news_sources", sa.Column("publisher_key", sa.String(120)))
    op.add_column("news_sources", sa.Column("feed_url_normalized", sa.Text()))
    op.add_column("news_sources", sa.Column("source_kind", sa.String(40)))
    op.create_foreign_key(
        "fk_news_sources_publisher_key",
        "news_sources",
        "publisher_organizations",
        ["publisher_key"],
        ["key"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_news_sources_publisher_key", "news_sources", ["publisher_key"])
    op.create_index("ix_news_sources_feed_url_normalized", "news_sources", ["feed_url_normalized"])
    bind = op.get_bind()
    for source_id, feed_url in bind.execute(sa.text("SELECT id, feed_url FROM news_sources")).all():
        bind.execute(
            sa.text("UPDATE news_sources SET feed_url_normalized = :n WHERE id = :i"),
            {"n": _normalize(feed_url), "i": source_id},
        )

    op.create_table(
        "source_permission_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("source_id", UUID, sa.ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("actor", sa.String(250), nullable=False),
        sa.Column("change", sa.JSON(), nullable=False),
        sa.Column("authorization_reference", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_source_permission_events_source", "source_permission_events", ["source_id", "created_at"])

    op.create_table(
        "audit_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("occurred_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("actor", sa.String(250), nullable=False),
        sa.Column("action", sa.String(120), nullable=False),
        sa.Column("entity_type", sa.String(80), nullable=False),
        sa.Column("entity_id", sa.String(200)),
        sa.Column("detail", sa.JSON(), nullable=False),
    )
    op.create_index("ix_audit_events_time", "audit_events", ["occurred_at"])
    op.create_index("ix_audit_events_entity", "audit_events", ["entity_type", "entity_id"])

    op.create_table(
        "job_runs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("job_type", sa.String(40), nullable=False),
        sa.Column("dedupe_key", sa.String(200)),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("run_after", TS, nullable=False),
        sa.Column("locked_by", sa.String(120)),
        sa.Column("lease_expires_at", TS),
        sa.Column("started_at", TS),
        sa.Column("finished_at", TS),
        sa.Column("last_error", sa.Text()),
        sa.Column("result", sa.JSON()),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'dead', 'cancelled')",
            name="ck_job_runs_status",
        ),
    )
    op.create_index("ix_job_runs_claim", "job_runs", ["status", "run_after", "priority"])
    op.create_index(
        "uq_job_runs_active_dedupe",
        "job_runs",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.create_table(
        "story_candidates",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("sector_slug", sa.String(80), sa.ForeignKey("sectors.slug", ondelete="RESTRICT"), nullable=False),
        sa.Column("anchor_rss_item_id", UUID, sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("headline", sa.Text(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="observing"),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("organization_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("independent_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("required_count", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("breaking", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("cluster_id", UUID, sa.ForeignKey("story_clusters.id", ondelete="RESTRICT")),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('observing', 'awaiting_coverage', 'eligible', 'accepted', 'generated', 'dismissed')",
            name="ck_story_candidates_status",
        ),
        sa.UniqueConstraint("sector_slug", "anchor_rss_item_id", name="uq_story_candidates_anchor"),
    )
    op.create_index("ix_story_candidates_sector_status", "story_candidates", ["sector_slug", "status", "last_seen_at"])
    op.create_table(
        "story_candidate_items",
        sa.Column("candidate_id", UUID, sa.ForeignKey("story_candidates.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("rss_item_id", UUID, sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("publisher_key", sa.String(120)),
        sa.Column("similarity", sa.Integer()),
        sa.Column("added_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_story_candidate_items_item", "story_candidate_items", ["rss_item_id"])

    op.add_column("ai_workflow_runs", sa.Column("candidate_id", UUID))
    op.add_column("ai_workflow_runs", sa.Column("cluster_id", UUID))
    op.add_column("ai_workflow_runs", sa.Column("idempotency_key", sa.String(200)))
    op.add_column("ai_workflow_runs", sa.Column("sector_profile", sa.JSON()))
    op.create_foreign_key(
        "fk_ai_workflow_runs_cluster", "ai_workflow_runs", "story_clusters", ["cluster_id"], ["id"], ondelete="RESTRICT"
    )
    op.create_index("ix_ai_workflow_runs_candidate", "ai_workflow_runs", ["candidate_id"])
    op.create_index("ix_ai_workflow_runs_cluster", "ai_workflow_runs", ["cluster_id"])
    op.create_unique_constraint("uq_ai_workflow_runs_idempotency", "ai_workflow_runs", ["idempotency_key"])

    op.add_column("ai_draft_versions", sa.Column("qa_outcome", sa.String(24)))
    op.add_column("ai_draft_versions", sa.Column("quality_report", sa.JSON()))
    op.add_column("ai_draft_claims", sa.Column("verification_status", sa.String(24)))
    op.add_column("ai_draft_claims", sa.Column("verification_detail", sa.JSON()))
    op.drop_constraint("ck_ai_draft_claims_evidence_status", "ai_draft_claims", type_="check")
    op.create_check_constraint(
        "ck_ai_draft_claims_evidence_status",
        "ai_draft_claims",
        "evidence_status IN ('model_supported', 'unsupported', 'uncertain', 'verified', 'contradicted')",
    )

    op.create_table(
        "article_qa_checks",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("draft_version_id", UUID, sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("check_name", sa.String(80), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("blocking", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("metric", sa.JSON(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('pass', 'warn', 'fail', 'not_applicable')", name="ck_article_qa_checks_status"),
    )
    op.create_index("ix_article_qa_checks_draft", "article_qa_checks", ["draft_version_id"])

    op.create_table(
        "article_images",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("draft_version_id", UUID, sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT")),
        sa.Column("source_rss_item_id", UUID, sa.ForeignKey("rss_items.id", ondelete="RESTRICT")),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("thumbnail_url", sa.Text()),
        sa.Column("provider", sa.String(120), nullable=False),
        sa.Column("attribution", sa.Text()),
        sa.Column("source_page_url", sa.Text()),
        sa.Column("rights_status", sa.String(24), nullable=False, server_default="unknown"),
        sa.Column("rights_reference", sa.Text()),
        sa.Column("status", sa.String(16), nullable=False, server_default="candidate"),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("retrieved_at", TS, nullable=False),
        sa.Column("decided_by", sa.String(250)),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "rights_status IN ('unknown', 'publisher_permitted', 'licensed', 'original_ai', 'editor_confirmed')",
            name="ck_article_images_rights",
        ),
        sa.CheckConstraint(
            "status IN ('candidate', 'selected', 'removed', 'broken')", name="ck_article_images_status"
        ),
    )
    op.create_index("ix_article_images_draft", "article_images", ["draft_version_id"])


def downgrade() -> None:
    """Reverses only the objects created here (their rows are lost); take a backup first."""
    op.drop_table("article_images")
    op.drop_table("article_qa_checks")
    op.drop_constraint("ck_ai_draft_claims_evidence_status", "ai_draft_claims", type_="check")
    op.create_check_constraint(
        "ck_ai_draft_claims_evidence_status",
        "ai_draft_claims",
        "evidence_status IN ('model_supported', 'unsupported', 'uncertain')",
    )
    op.drop_column("ai_draft_claims", "verification_detail")
    op.drop_column("ai_draft_claims", "verification_status")
    op.drop_column("ai_draft_versions", "quality_report")
    op.drop_column("ai_draft_versions", "qa_outcome")
    op.drop_constraint("uq_ai_workflow_runs_idempotency", "ai_workflow_runs", type_="unique")
    op.drop_index("ix_ai_workflow_runs_cluster", table_name="ai_workflow_runs")
    op.drop_index("ix_ai_workflow_runs_candidate", table_name="ai_workflow_runs")
    op.drop_constraint("fk_ai_workflow_runs_cluster", "ai_workflow_runs", type_="foreignkey")
    for column in ("sector_profile", "idempotency_key", "cluster_id", "candidate_id"):
        op.drop_column("ai_workflow_runs", column)
    op.drop_table("story_candidate_items")
    op.drop_table("story_candidates")
    op.drop_table("job_runs")
    op.drop_table("audit_events")
    op.drop_table("source_permission_events")
    op.drop_index("ix_news_sources_feed_url_normalized", table_name="news_sources")
    op.drop_index("ix_news_sources_publisher_key", table_name="news_sources")
    op.drop_constraint("fk_news_sources_publisher_key", "news_sources", type_="foreignkey")
    for column in ("source_kind", "feed_url_normalized", "publisher_key"):
        op.drop_column("news_sources", column)
    op.drop_constraint("uq_sectors_directory_code", "sectors", type_="unique")
    for column in ("sort_order", "ministry", "directory_code"):
        op.drop_column("sectors", column)
    op.drop_table("publisher_organizations")
    op.drop_table("app_settings")

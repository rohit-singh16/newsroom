"""Add append-only editorial records and adult reader accounts.

Revision ID: 0007_editorial_reader_platform
Revises: 0006_rss_ai_brief_workflows
Create Date: 2026-11-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_editorial_reader_platform"
down_revision: Union[str, None] = "0006_rss_ai_brief_workflows"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "reader_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(256), nullable=False),
        sa.Column("adult_eligibility_status", sa.String(24), nullable=False),
        sa.Column("adult_declaration_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "reader_sector_preferences",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("account_id", sa.Uuid(as_uuid=True), sa.ForeignKey("reader_accounts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("sector_slug", sa.String(100), nullable=False),
        sa.Column("selected_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("account_id", "sector_slug", name="uq_reader_sector_preference"),
    )
    op.create_table(
        "editorial_editor_profiles",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("identity", sa.String(200), nullable=False, unique=True),
        sa.Column("role", sa.String(24), nullable=False),
        sa.Column("adult_eligibility_status", sa.String(24), nullable=False),
        sa.Column("adult_declaration_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "editorial_article_revisions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("markdown", sa.Text(), nullable=False),
        sa.Column("article_json", sa.JSON(), nullable=False),
        sa.Column("editor_identity", sa.String(200), nullable=False),
        sa.Column("change_note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("draft_version_id", "revision_number", name="uq_editorial_revision_number"),
    )
    op.create_table(
        "editorial_review_decisions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("revision_id", sa.Uuid(as_uuid=True), sa.ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT")),
        sa.Column("reviewer_identity", sa.String(200), nullable=False),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("decision IN ('approve', 'hold', 'reject', 'return_for_revision')", name="ck_editorial_review_decision"),
    )
    op.create_index("ix_editorial_review_draft_created", "editorial_review_decisions", ["draft_version_id", "created_at"])
    op.create_table(
        "publishing_attempts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("revision_id", sa.Uuid(as_uuid=True), sa.ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT")),
        sa.Column("destination", sa.String(120), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("result_detail", sa.Text(), nullable=False),
        sa.Column("receipt", sa.String(500)),
        sa.Column("article_url", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "published_articles",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("revision_id", sa.Uuid(as_uuid=True), sa.ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT")),
        sa.Column("slug", sa.String(240), nullable=False, unique=True),
        sa.Column("headline", sa.Text(), nullable=False),
        sa.Column("markdown", sa.Text(), nullable=False),
        sa.Column("sector_slug", sa.String(100), nullable=False),
        sa.Column("attribution", sa.JSON(), nullable=False),
        sa.Column("publisher_identity", sa.String(200), nullable=False),
        sa.Column("destination", sa.String(120), nullable=False),
        sa.Column("receipt", sa.String(500), nullable=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("publication_status", sa.String(32), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_published_articles_status_sector", "published_articles", ["publication_status", "sector_slug", "published_at"])
    op.create_table(
        "article_corrections",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("article_id", sa.Uuid(as_uuid=True), sa.ForeignKey("published_articles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("disclosure", sa.Text(), nullable=False),
        sa.Column("editor_identity", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('correction', 'retraction')", name="ck_article_correction_kind"),
    )
    op.create_index("ix_article_corrections_article_created", "article_corrections", ["article_id", "created_at"])
    op.create_table(
        "source_candidate_requests",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("publisher", sa.String(250), nullable=False),
        sa.Column("domain", sa.String(253), nullable=False),
        sa.Column("discovery_url", sa.Text(), nullable=False),
        sa.Column("feed_url", sa.Text()),
        sa.Column("category", sa.String(120), nullable=False),
        sa.Column("sector_slugs", sa.JSON(), nullable=False),
        sa.Column("country", sa.String(8)),
        sa.Column("language", sa.String(24)),
        sa.Column("technical_status", sa.String(40), nullable=False),
        sa.Column("rights_status", sa.String(40), nullable=False),
        sa.Column("extraction_permission", sa.String(24), nullable=False),
        sa.Column("retention_permission", sa.String(24), nullable=False),
        sa.Column("attribution", sa.Text()),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_source_candidate_status_created", "source_candidate_requests", ["technical_status", "created_at"])


def downgrade() -> None:
    # Additive records may contain audit history; automatic destructive downgrade is intentionally unsupported.
    raise RuntimeError("Revision 0007 is append-only and must not be downgraded automatically.")

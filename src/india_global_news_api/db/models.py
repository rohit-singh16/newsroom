from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from india_global_news_api.db.base import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Sector(Base):
    """One canonical sector in a versioned, extensible taxonomy."""

    __tablename__ = "sectors"
    __table_args__ = (Index("ix_sectors_active_display_name", "active", "display_name"),)

    slug: Mapped[str] = mapped_column(String(80), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    definition: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    directory_code: Mapped[str | None] = mapped_column(String(16), unique=True)
    ministry: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int | None] = mapped_column(Integer)
    taxonomy_version: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )

    aliases: Mapped[list[SectorAlias]] = relationship(back_populates="sector")
    source_mappings: Mapped[list[NewsSourceSector]] = relationship(back_populates="sector")


class SectorAlias(Base):
    """A legacy label that may resolve only after an explicit review."""

    __tablename__ = "sector_aliases"
    __table_args__ = (
        UniqueConstraint("normalized_alias", "sector_slug", name="uq_sector_alias_target"),
        CheckConstraint(
            "review_status IN ('reviewed', 'review_required')",
            name="ck_sector_alias_review_status",
        ),
        Index("ix_sector_aliases_normalized_status", "normalized_alias", "review_status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    normalized_alias: Mapped[str] = mapped_column(String(120), nullable=False)
    sector_slug: Mapped[str] = mapped_column(
        String(80), ForeignKey("sectors.slug", ondelete="RESTRICT"), nullable=False
    )
    review_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="review_required", server_default="review_required"
    )
    provenance: Mapped[str] = mapped_column(String(120), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(200))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    sector: Mapped[Sector] = relationship(back_populates="aliases")


class NewsSourceSector(Base):
    """A reviewed routing hint linking an RSS source to a canonical sector."""

    __tablename__ = "news_source_sectors"
    __table_args__ = (
        CheckConstraint(
            "mapping_status IN ('reviewed', 'review_required')",
            name="ck_news_source_sector_mapping_status",
        ),
        Index("ix_news_source_sectors_sector_status", "sector_slug", "mapping_status"),
    )

    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("news_sources.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    sector_slug: Mapped[str] = mapped_column(
        String(80), ForeignKey("sectors.slug", ondelete="RESTRICT"), primary_key=True
    )
    mapping_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="review_required", server_default="review_required"
    )
    provenance: Mapped[str] = mapped_column(String(120), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(200))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )

    source: Mapped[NewsSource] = relationship(back_populates="sector_mappings")
    sector: Mapped[Sector] = relationship(back_populates="source_mappings")


class NewsSource(Base):
    """A registered RSS endpoint and its permission and polling policy."""

    __tablename__ = "news_sources"
    __table_args__ = (
        Index("ix_news_sources_enabled_health", "enabled", "health_status"),
        CheckConstraint(
            "polling_interval_minutes IS NULL OR polling_interval_minutes > 0",
            name="ck_news_sources_polling_interval_positive",
        ),
        CheckConstraint(
            "maximum_article_age_days IS NULL OR maximum_article_age_days >= 0",
            name="ck_news_sources_maximum_age_nonnegative",
        ),
        CheckConstraint(
            "article_extraction_permission_status IN "
            "('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_news_sources_article_extraction_permission",
        ),
        CheckConstraint(
            "article_text_retention_permission_status IN "
            "('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_news_sources_article_text_retention_permission",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(250), nullable=False)
    feed_url: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    source_type: Mapped[str] = mapped_column(String(80), nullable=False)
    terms_url: Mapped[str | None] = mapped_column(Text)
    permission_status: Mapped[str] = mapped_column(String(80), nullable=False)
    permission_notes: Mapped[str | None] = mapped_column(Text)
    article_extraction_permission_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown", server_default="unknown"
    )
    article_text_retention_permission_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown", server_default="unknown"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    environment_scope: Mapped[str] = mapped_column(String(40), nullable=False, default="local")
    source_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    language: Mapped[str | None] = mapped_column(String(24))
    country: Mapped[str | None] = mapped_column(String(8))
    sector: Mapped[str | None] = mapped_column(String(120))
    category: Mapped[str | None] = mapped_column(String(120))
    polling_interval_minutes: Mapped[int | None] = mapped_column(Integer)
    maximum_article_age_days: Mapped[int | None] = mapped_column(Integer)
    reliability_tier: Mapped[str | None] = mapped_column(String(24))
    mapping_reference: Mapped[str | None] = mapped_column(String(250))
    health_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_successful_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publisher_key: Mapped[str | None] = mapped_column(
        String(120), ForeignKey("publisher_organizations.key", ondelete="RESTRICT"), index=True
    )
    feed_url_normalized: Mapped[str | None] = mapped_column(Text, index=True)
    source_kind: Mapped[str | None] = mapped_column(String(40))
    last_error_summary: Mapped[str | None] = mapped_column(Text)
    etag: Mapped[str | None] = mapped_column(String(1_000))
    last_modified: Mapped[str | None] = mapped_column(String(1_000))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )

    poll_runs: Mapped[list[PollRun]] = relationship(back_populates="source")
    rss_items: Mapped[list[RSSItem]] = relationship(back_populates="source")
    errors: Mapped[list[SourceError]] = relationship(back_populates="source")
    sector_mappings: Mapped[list[NewsSourceSector]] = relationship(back_populates="source")


class PollRun(Base):
    """One explicit feed-poll attempt, including its response and outcome."""

    __tablename__ = "rss_poll_runs"
    __table_args__ = (
        Index("ix_rss_poll_runs_source_started", "source_id", "started_at"),
        Index("ix_rss_poll_runs_status_started", "status", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False
    )
    trigger: Mapped[str] = mapped_column(String(40), nullable=False, default="manual_cli")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feed_url: Mapped[str] = mapped_column(Text, nullable=False)
    final_url: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(250))
    response_bytes: Mapped[int | None] = mapped_column(Integer)
    raw_feed_content: Mapped[bytes | None] = mapped_column(LargeBinary)
    raw_feed_sha256: Mapped[str | None] = mapped_column(String(64))
    response_etag: Mapped[str | None] = mapped_column(String(1_000))
    response_last_modified: Mapped[str | None] = mapped_column(String(1_000))
    parsed_item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stored_item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stale_item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error_summary: Mapped[str | None] = mapped_column(Text)

    source: Mapped[NewsSource] = relationship(back_populates="poll_runs")
    items: Mapped[list[RSSItem]] = relationship(back_populates="poll_run")
    errors: Mapped[list[SourceError]] = relationship(back_populates="poll_run")


class RSSItem(Base):
    """A retained parsed RSS item observation, including duplicate lineage."""

    __tablename__ = "rss_items"
    __table_args__ = (
        Index("ix_rss_items_source_fetched", "source_id", "fetched_at"),
        Index("ix_rss_items_source_guid", "source_id", "guid"),
        Index("ix_rss_items_content_hash", "content_hash"),
        Index("ix_rss_items_duplicate_of", "duplicate_of_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False
    )
    poll_run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_poll_runs.id", ondelete="RESTRICT"), nullable=False
    )
    feed_url: Mapped[str] = mapped_column(Text, nullable=False)
    item_url: Mapped[str | None] = mapped_column(Text)
    guid: Mapped[str | None] = mapped_column(Text)
    headline: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    dedupe_keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    normalized_text: Mapped[str | None] = mapped_column(Text)
    duplicate_of_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    duplicate_reasons: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    age_policy_status: Mapped[str] = mapped_column(String(40), nullable=False)
    processing_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    source: Mapped[NewsSource] = relationship(back_populates="rss_items")
    poll_run: Mapped[PollRun] = relationship(back_populates="items")
    duplicate_of: Mapped[RSSItem | None] = relationship(
        remote_side="RSSItem.id", back_populates="duplicate_observations"
    )
    duplicate_observations: Mapped[list[RSSItem]] = relationship(back_populates="duplicate_of")


class ArticleIdentity(Base):
    """URL-based article reference shared by RSS observations, without article text."""

    __tablename__ = "article_identities"
    __table_args__ = (
        UniqueConstraint(
            "normalized_rss_url", name="uq_article_identities_normalized_rss_url"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    normalized_rss_url: Mapped[str] = mapped_column(Text, nullable=False)
    origin_rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    observations: Mapped[list[ArticleIdentityObservation]] = relationship(
        back_populates="identity"
    )


class ArticleIdentityObservation(Base):
    """Traceable link from one retained RSS observation to its URL identity."""

    __tablename__ = "article_identity_observations"
    __table_args__ = (
        CheckConstraint(
            "(match_method = 'identity_origin' AND matched_to_rss_item_id IS NULL) OR "
            "(match_method = 'normalized_rss_url' AND matched_to_rss_item_id IS NOT NULL)",
            name="ck_article_identity_observation_match_lineage",
        ),
        UniqueConstraint("rss_item_id", name="uq_article_identity_observations_rss_item"),
        Index("ix_article_identity_observations_identity", "article_identity_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    article_identity_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("article_identities.id", ondelete="RESTRICT"),
        nullable=False,
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("rss_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    match_method: Mapped[str] = mapped_column(String(40), nullable=False)
    matched_to_rss_item_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    identity: Mapped[ArticleIdentity] = relationship(back_populates="observations")


class ArticleExtractionAttempt(Base):
    """One permission-gated, bounded article-page extraction attempt."""

    __tablename__ = "article_extraction_attempts"
    __table_args__ = (
        Index("ix_article_extraction_attempts_rss_requested", "rss_item_id", "requested_at"),
        Index(
            "ix_article_extraction_attempts_identity_requested",
            "article_identity_id",
            "requested_at",
        ),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'blocked')",
            name="ck_article_extraction_attempts_status",
        ),
        CheckConstraint(
            "text_fingerprint IS NULL OR length(text_fingerprint) = 64",
            name="ck_article_extraction_attempts_fingerprint_length",
        ),
        CheckConstraint(
            "article_extraction_permission_status IN "
            "('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_article_extraction_attempts_extraction_permission",
        ),
        CheckConstraint(
            "text_retention_permission_status IN "
            "('unknown', 'pending_review', 'approved', 'denied')",
            name="ck_article_extraction_attempts_retention_permission",
        ),
        CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="ck_article_extraction_attempts_duration_nonnegative"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    article_identity_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("article_identities.id", ondelete="RESTRICT")
    )
    requested_url: Mapped[str | None] = mapped_column(Text)
    final_url: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    http_status: Mapped[int | None] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(250))
    extractor: Mapped[str] = mapped_column(String(80), nullable=False)
    extractor_version: Mapped[str | None] = mapped_column(String(80))
    extracted_text: Mapped[str | None] = mapped_column(Text)
    text_fingerprint: Mapped[str | None] = mapped_column(String(64))
    article_extraction_permission_status: Mapped[str] = mapped_column(String(32), nullable=False)
    text_retention_permission_status: Mapped[str] = mapped_column(String(32), nullable=False)
    text_retained: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    failure_code: Mapped[str | None] = mapped_column(String(80))
    failure_detail: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class EventRelationAssessment(Base):
    """A proposed event relationship; it never merges clusters by itself."""

    __tablename__ = "event_relation_assessments"
    __table_args__ = (
        CheckConstraint("left_rss_item_id <> right_rss_item_id", name="ck_event_relation_distinct_items"),
        CheckConstraint("merge_window_days > 0", name="ck_event_relation_window_positive"),
        CheckConstraint(
            "window_status IN ('within_window', 'outside_window', 'unknown')",
            name="ck_event_relation_window_status",
        ),
        CheckConstraint(
            "proposed_relationship IN ('same_event', 'related_event', 'distinct_event', 'uncertain')",
            name="ck_event_relation_proposal",
        ),
        CheckConstraint(
            "review_status IN ('needs_review', 'accepted', 'rejected', 'superseded')",
            name="ck_event_relation_review_status",
        ),
        Index("ix_event_relation_review_created", "review_status", "created_at"),
        Index("ix_event_relation_left_right", "left_rss_item_id", "right_rss_item_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    left_rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    right_rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    proposed_relationship: Mapped[str] = mapped_column(String(24), nullable=False)
    review_status: Mapped[str] = mapped_column(String(24), nullable=False, default="needs_review")
    window_status: Mapped[str] = mapped_column(String(24), nullable=False)
    merge_window_days: Mapped[int] = mapped_column(Integer, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    method_version: Mapped[str] = mapped_column(String(80), nullable=False)
    supersedes_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("event_relation_assessments.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    evidence: Mapped[list[EventRelationEvidence]] = relationship(back_populates="assessment")


class EventRelationEvidence(Base):
    """A field-level pointer to retained RSS evidence; no excerpt is copied here."""

    __tablename__ = "event_relation_evidence"
    __table_args__ = (
        UniqueConstraint(
            "assessment_id", "rss_item_id", "field_name", name="uq_event_relation_evidence_pointer"
        ),
        CheckConstraint(
            "field_name IN ('headline', 'summary', 'published_at', 'item_url', 'guid')",
            name="ck_event_relation_evidence_field",
        ),
        Index("ix_event_relation_evidence_item", "rss_item_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assessment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("event_relation_assessments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    field_name: Mapped[str] = mapped_column(String(24), nullable=False)

    assessment: Mapped[EventRelationAssessment] = relationship(back_populates="evidence")


class StoryCluster(Base):
    """Human-confirmed event/story grouping; RSS observations remain canonical evidence."""

    __tablename__ = "story_clusters"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'merged')", name="ck_story_clusters_status"),
        CheckConstraint(
            "(status = 'active' AND merged_into_id IS NULL) OR "
            "(status = 'merged' AND merged_into_id IS NOT NULL)",
            name="ck_story_clusters_merge_target",
        ),
        CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id",
            name="ck_story_clusters_not_merged_into_self",
        ),
        Index("ix_story_clusters_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    merged_into_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )


class StoryClusterProposal(Base):
    """An explicit proposed observation-to-cluster membership awaiting a human decision."""

    __tablename__ = "story_cluster_proposals"
    __table_args__ = (
        CheckConstraint("status IN ('proposed', 'accepted', 'rejected')", name="ck_story_cluster_proposals_status"),
        CheckConstraint(
            "target_cluster_id IS NULL OR target_cluster_id = proposed_cluster_id",
            name="ck_story_cluster_proposal_target_identity",
        ),
        UniqueConstraint("idempotency_key", name="uq_story_cluster_proposals_idempotency"),
        Index("ix_story_cluster_proposals_status_created", "status", "created_at"),
        Index("ix_story_cluster_proposals_rss_created", "rss_item_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    target_cluster_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT")
    )
    proposed_cluster_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_assessment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("event_relation_assessments.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_reference: Mapped[str] = mapped_column(String(250), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StoryClusterDecision(Base):
    """Append-only audit of an explicit proposal or human membership decision."""

    __tablename__ = "story_cluster_decisions"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('membership_proposed', 'membership_accepted', "
            "'relationship_rejected', 'membership_split', 'clusters_merged')",
            name="ck_story_cluster_decisions_operation",
        ),
        UniqueConstraint("idempotency_key", name="uq_story_cluster_decisions_idempotency"),
        Index("ix_story_cluster_decisions_created", "created_at"),
        Index("ix_story_cluster_decisions_proposal", "proposal_id"),
        Index("ix_story_cluster_decisions_actor", "actor_reference", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    proposal_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_cluster_proposals.id", ondelete="RESTRICT")
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # This is an audit reference only; it is not proof of authentication or identity.
    actor_reference: Mapped[str] = mapped_column(String(250), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    rss_item_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    source_cluster_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT")
    )
    target_cluster_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StoryClusterProposalEvidence(Base):
    """A non-copying field pointer to RSS source evidence used in a proposal."""

    __tablename__ = "story_cluster_proposal_evidence"
    __table_args__ = (
        UniqueConstraint(
            "proposal_id", "rss_item_id", "field_name", name="uq_story_cluster_proposal_evidence_pointer"
        ),
        CheckConstraint(
            "field_name IN ('headline', 'summary', 'published_at', 'item_url', 'guid')",
            name="ck_story_cluster_proposal_evidence_field",
        ),
        Index("ix_story_cluster_proposal_evidence_item", "rss_item_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    proposal_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_cluster_proposals.id", ondelete="RESTRICT"), nullable=False
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    field_name: Mapped[str] = mapped_column(String(24), nullable=False)


class StoryClusterDecisionEvidence(Base):
    """A non-copying field pointer to source evidence supporting one audit event."""

    __tablename__ = "story_cluster_decision_evidence"
    __table_args__ = (
        UniqueConstraint(
            "decision_id", "rss_item_id", "field_name", name="uq_story_cluster_decision_evidence_pointer"
        ),
        CheckConstraint(
            "field_name IN ('headline', 'summary', 'published_at', 'item_url', 'guid')",
            name="ck_story_cluster_decision_evidence_field",
        ),
        Index("ix_story_cluster_decision_evidence_item", "rss_item_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    decision_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT"), nullable=False
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    field_name: Mapped[str] = mapped_column(String(24), nullable=False)


class StoryClusterMembership(Base):
    """Current or historical assignment of one retained RSS observation."""

    __tablename__ = "story_cluster_memberships"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'split', 'merged')", name="ck_story_cluster_memberships_status"),
        CheckConstraint(
            "(status = 'active' AND ended_at IS NULL AND ended_by_decision_id IS NULL) OR "
            "(status IN ('split', 'merged') AND ended_at IS NOT NULL AND ended_by_decision_id IS NOT NULL)",
            name="ck_story_cluster_memberships_end_state",
        ),
        Index(
            "uq_story_cluster_memberships_active_rss_item",
            "rss_item_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
        Index("ix_story_cluster_memberships_cluster_status", "cluster_id", "status"),
        Index("ix_story_cluster_memberships_rss_history", "rss_item_id", "joined_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    cluster_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT"), nullable=False
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_by_decision_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT"), nullable=False
    )
    ended_by_decision_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT")
    )
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PublisherVerification(Base):
    """Explicit, auditable ownership-verification state for one publisher organization."""

    __tablename__ = "publisher_verifications"
    __table_args__ = (
        CheckConstraint(
            "verification_status IN ('verified', 'unverified', 'rejected')",
            name="ck_publisher_verifications_status",
        ),
        Index("ix_publisher_verifications_status_updated", "verification_status", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_key: Mapped[str] = mapped_column(String(253), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(250), nullable=False)
    domains: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    verification_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unverified"
    )
    verification_reference: Mapped[str | None] = mapped_column(Text)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class PublisherVerificationAudit(Base):
    """Append-only audit trail for publisher verification changes."""

    __tablename__ = "publisher_verification_audit"
    __table_args__ = (
        Index(
            "ix_publisher_verification_audit_org_created",
            "organization_key",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    organization_key: Mapped[str] = mapped_column(String(253), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(24))
    new_status: Mapped[str] = mapped_column(String(24), nullable=False)
    verification_reference: Mapped[str | None] = mapped_column(Text)
    actor_reference: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class AIWorkflowRun(Base):
    """Durable record of a bounded RSS- or permissioned-source AI run."""

    __tablename__ = "ai_workflow_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('started', 'ready_for_review', 'needs_review', "
            "'insufficient_evidence', 'blocked', 'failed')",
            name="ck_ai_workflow_runs_status",
        ),
        Index("ix_ai_workflow_runs_source_started", "source_id", "started_at"),
        Index("ix_ai_workflow_runs_rss_started", "rss_item_id", "started_at"),
        Index("ix_ai_workflow_runs_status_started", "status", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT")
    )
    rss_item_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    workflow_name: Mapped[str] = mapped_column(String(100), nullable=False)
    workflow_version: Mapped[str] = mapped_column(String(40), nullable=False)
    requested_sector_slug: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="started")
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_endpoint: Mapped[str] = mapped_column(String(500), nullable=False)
    source_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    candidate_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), index=True)
    cluster_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT"), index=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    sector_profile: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AIWorkflowStep(Base):
    """Persisted state/output of one provider preflight or CrewAI Flow node."""

    __tablename__ = "ai_workflow_steps"
    __table_args__ = (
        CheckConstraint(
            "status IN ('started', 'succeeded', 'skipped', 'failed')",
            name="ck_ai_workflow_steps_status",
        ),
        UniqueConstraint("run_id", "step_name", name="uq_ai_workflow_steps_run_name"),
        Index("ix_ai_workflow_steps_run_created", "run_id", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False
    )
    step_name: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    input_reference: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AIWorkflowEvidence(Base):
    """Non-copying reference to evidence retained by RSS or a permissioned provider."""

    __tablename__ = "ai_workflow_evidence"
    __table_args__ = (
        CheckConstraint(
            "field_name IN ('headline', 'summary')", name="ck_ai_workflow_evidence_field"
        ),
        UniqueConstraint(
            "run_id", "rss_item_id", "field_name", name="uq_ai_workflow_evidence_pointer"
        ),
        Index("ix_ai_workflow_evidence_rss_item", "rss_item_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False
    )
    source_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT")
    )
    rss_item_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    field_name: Mapped[str] = mapped_column(String(24), nullable=False)
    value_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_provider: Mapped[str | None] = mapped_column(String(120))
    publisher: Mapped[str | None] = mapped_column(String(250))
    source_url: Mapped[str | None] = mapped_column(Text)
    source_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    license: Mapped[str | None] = mapped_column(String(250))
    retrieval_method: Mapped[str | None] = mapped_column(String(250))


class AIDraftVersion(Base):
    """An unapproved, source-linked AI draft; publication states do not exist here."""

    __tablename__ = "ai_draft_versions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ready_for_review', 'needs_review', 'insufficient_evidence', 'withheld')",
            name="ck_ai_draft_versions_status",
        ),
        UniqueConstraint("run_id", "version", name="uq_ai_draft_versions_run_version"),
        Index("ix_ai_draft_versions_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    markdown: Mapped[str | None] = mapped_column(Text)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    qa_outcome: Mapped[str | None] = mapped_column(String(24))
    quality_report: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AIDraftClaim(Base):
    """A factual draft claim with a server-validated outcome and attribution."""

    __tablename__ = "ai_draft_claims"
    __table_args__ = (
        CheckConstraint(
            "evidence_status IN ('model_supported', 'unsupported', 'uncertain', 'verified', 'contradicted')",
            name="ck_ai_draft_claims_evidence_status",
        ),
        UniqueConstraint("draft_version_id", "ordinal", name="uq_ai_draft_claims_draft_ordinal"),
        Index("ix_ai_draft_claims_draft", "draft_version_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    claim_text: Mapped[str] = mapped_column(Text, nullable=False)
    attribution_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    evidence_status: Mapped[str] = mapped_column(String(24), nullable=False)
    reviewer_note: Mapped[str | None] = mapped_column(Text)
    verification_status: Mapped[str | None] = mapped_column(String(24))
    verification_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AIDraftClaimEvidence(Base):
    """A validated claim-to-RSS-field evidence reference."""

    __tablename__ = "ai_draft_claim_evidence"
    __table_args__ = (
        UniqueConstraint(
            "claim_id", "evidence_id", name="uq_ai_draft_claim_evidence_pair"
        ),
        Index("ix_ai_draft_claim_evidence_evidence", "evidence_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    claim_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_claims.id", ondelete="RESTRICT"), nullable=False
    )
    evidence_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_workflow_evidence.id", ondelete="RESTRICT"), nullable=False
    )


class AIEditorialFinding(Base):
    """Machine-generated validation finding; never a reviewer decision."""

    __tablename__ = "ai_editorial_findings"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('info', 'warning', 'blocking')",
            name="ck_ai_editorial_findings_severity",
        ),
        Index("ix_ai_editorial_findings_draft", "draft_version_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False
    )
    claim_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_claims.id", ondelete="RESTRICT")
    )
    code: Mapped[str] = mapped_column(String(100), nullable=False)
    severity: Mapped[str] = mapped_column(String(24), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SourceError(Base):
    """A source or poll failure that operators can inspect and correlate."""

    __tablename__ = "news_source_errors"
    __table_args__ = (
        Index("ix_news_source_errors_source_occurred", "source_id", "occurred_at"),
        Index("ix_news_source_errors_poll_run", "poll_run_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False
    )
    poll_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_poll_runs.id", ondelete="RESTRICT")
    )
    error_code: Mapped[str] = mapped_column(String(80), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    source: Mapped[NewsSource] = relationship(back_populates="errors")
    poll_run: Mapped[PollRun | None] = relationship(back_populates="errors")


class ReaderAccount(Base):
    """Reader account with a minimal adult self-declaration and password hash."""

    __tablename__ = "reader_accounts"
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    adult_eligibility_status: Mapped[str] = mapped_column(String(40), nullable=False)
    adult_declaration_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ReaderSectorPreference(Base):
    """One provisional sector preference belonging to exactly one reader."""

    __tablename__ = "reader_sector_preferences"
    __table_args__ = (UniqueConstraint("account_id", "sector_slug", name="uq_reader_sector_preference"),)
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("reader_accounts.id", ondelete="RESTRICT"), nullable=False)
    sector_slug: Mapped[str] = mapped_column(String(100), nullable=False)
    selected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class EditorialEditorProfile(Base):
    """Configured local editor identity and explicit adult self-declaration."""

    __tablename__ = "editorial_editor_profiles"
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    identity: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="editor")
    password_hash: Mapped[str | None] = mapped_column(String(256))
    adult_eligibility_status: Mapped[str] = mapped_column(String(40), nullable=False, default="not_declared")
    adult_declaration_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    session_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class EditorialArticleRevision(Base):
    """Append-only editor revisions; source draft rows are never overwritten."""

    __tablename__ = "editorial_article_revisions"
    __table_args__ = (UniqueConstraint("draft_version_id", "revision_number", name="uq_editorial_revision_number"),)
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False)
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    markdown: Mapped[str] = mapped_column(Text, nullable=False)
    article_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    editor_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    change_note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class EditorialReviewDecision(Base):
    """Immutable review action and rationale recorded against a draft revision."""

    __tablename__ = "editorial_review_decisions"
    __table_args__ = (
        CheckConstraint("decision IN ('approve', 'hold', 'reject', 'return_for_revision')", name="ck_editorial_review_decision"),
        Index("ix_editorial_review_draft_created", "draft_version_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False)
    revision_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT"))
    reviewer_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class PublishingAttempt(Base):
    """Auditable local handoff attempt; it is not a publication receipt."""

    __tablename__ = "publishing_attempts"
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False)
    revision_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT"))
    destination: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    result_detail: Mapped[str] = mapped_column(Text, nullable=False)
    receipt: Mapped[str | None] = mapped_column(String(500))
    article_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class PublishedArticle(Base):
    """Public reader content created only after a real authorized publisher receipt."""

    __tablename__ = "published_articles"
    __table_args__ = (
        UniqueConstraint("slug", name="published_articles_slug_key"),
        Index("ix_published_articles_status_sector", "publication_status", "sector_slug", "published_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False)
    revision_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("editorial_article_revisions.id", ondelete="RESTRICT"))
    slug: Mapped[str] = mapped_column(String(240), nullable=False)
    headline: Mapped[str] = mapped_column(Text, nullable=False)
    markdown: Mapped[str] = mapped_column(Text, nullable=False)
    sector_slug: Mapped[str] = mapped_column(String(100), nullable=False)
    attribution: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    publisher_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    destination: Mapped[str] = mapped_column(String(120), nullable=False)
    receipt: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    publication_status: Mapped[str] = mapped_column(String(32), nullable=False, default="published")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_local_demo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ArticleCorrection(Base):
    """Append-only correction/retraction disclosure for an actually published item."""

    __tablename__ = "article_corrections"
    __table_args__ = (
        CheckConstraint("kind IN ('correction', 'retraction')", name="ck_article_correction_kind"),
        Index("ix_article_corrections_article_created", "article_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    article_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("published_articles.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    disclosure: Mapped[str] = mapped_column(Text, nullable=False)
    editor_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class SourceCandidateRequest(Base):
    """Discovery intake; submissions never activate or grant permissions to a feed."""

    __tablename__ = "source_candidate_requests"
    __table_args__ = (Index("ix_source_candidate_status_created", "technical_status", "created_at"),)
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    publisher: Mapped[str] = mapped_column(String(250), nullable=False)
    domain: Mapped[str] = mapped_column(String(253), nullable=False)
    discovery_url: Mapped[str] = mapped_column(Text, nullable=False)
    feed_url: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(120), nullable=False)
    sector_slugs: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    country: Mapped[str | None] = mapped_column(String(8))
    language: Mapped[str | None] = mapped_column(String(24))
    technical_status: Mapped[str] = mapped_column(String(40), nullable=False)
    rights_status: Mapped[str] = mapped_column(String(40), nullable=False, default="pending_review")
    extraction_permission: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    retention_permission: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    attribution: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class AppSetting(Base):
    """Administrator-editable runtime settings (never secrets)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(250))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )


class PublisherOrganization(Base):
    """One publisher organization; feeds and sub-domains of it share a single key."""

    __tablename__ = "publisher_organizations"
    __table_args__ = (
        CheckConstraint(
            "org_type IN ('publisher', 'trade_press', 'government', 'regulator', 'aggregator', 'association')",
            name="ck_publisher_organizations_type",
        ),
        CheckConstraint(
            "ownership_status IN ('unverified', 'likely', 'verified')",
            name="ck_publisher_organizations_ownership_status",
        ),
        Index("ix_publisher_organizations_group", "ownership_group"),
    )

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(250), nullable=False)
    org_type: Mapped[str] = mapped_column(String(24), nullable=False, default="publisher")
    registrable_domain: Mapped[str | None] = mapped_column(String(250))
    ownership_group: Mapped[str | None] = mapped_column(String(120))
    ownership_status: Mapped[str] = mapped_column(String(16), nullable=False, default="unverified")
    independence_notes: Mapped[str | None] = mapped_column(Text)
    verified_by: Mapped[str | None] = mapped_column(String(250))
    verified_reference: Mapped[str | None] = mapped_column(Text)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )


class SourcePermissionEvent(Base):
    """Append-only history of source permission, enablement and scope changes."""

    __tablename__ = "source_permission_events"
    __table_args__ = (Index("ix_source_permission_events_source", "source_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False
    )
    actor: Mapped[str] = mapped_column(String(250), nullable=False)
    change: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    authorization_reference: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AuditEvent(Base):
    """Append-only operational audit log."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_time", "occurred_at"),
        Index("ix_audit_events_entity", "entity_type", "entity_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    actor: Mapped[str] = mapped_column(String(250), nullable=False)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(200))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class JobRun(Base):
    """PostgreSQL-backed durable job with leases, retries and idempotent enqueue."""

    __tablename__ = "job_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'dead', 'cancelled')",
            name="ck_job_runs_status",
        ),
        Index("ix_job_runs_claim", "status", "run_after", "priority"),
        Index(
            "uq_job_runs_active_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
            sqlite_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    job_type: Mapped[str] = mapped_column(String(40), nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    locked_by: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )


class StoryCandidate(Base):
    """Sector newsroom queue entry: related RSS observations from several publishers."""

    __tablename__ = "story_candidates"
    __table_args__ = (
        CheckConstraint(
            "status IN ('observing', 'awaiting_coverage', 'eligible', 'accepted', "
            "'generated', 'dismissed')",
            name="ck_story_candidates_status",
        ),
        UniqueConstraint("sector_slug", "anchor_rss_item_id", name="uq_story_candidates_anchor"),
        Index("ix_story_candidates_sector_status", "sector_slug", "status", "last_seen_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    sector_slug: Mapped[str] = mapped_column(
        String(80), ForeignKey("sectors.slug", ondelete="RESTRICT"), nullable=False
    )
    anchor_rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False
    )
    headline: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="observing")
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    organization_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    independent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    required_count: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    breaking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cluster_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_clusters.id", ondelete="RESTRICT")
    )
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utc_now
    )

    items: Mapped[list["StoryCandidateItem"]] = relationship(back_populates="candidate")


class StoryCandidateItem(Base):
    __tablename__ = "story_candidate_items"
    __table_args__ = (Index("ix_story_candidate_items_item", "rss_item_id"),)

    candidate_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("story_candidates.id", ondelete="CASCADE"), primary_key=True
    )
    rss_item_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT"), primary_key=True
    )
    publisher_key: Mapped[str | None] = mapped_column(String(120))
    similarity: Mapped[int | None] = mapped_column(Integer)
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    candidate: Mapped[StoryCandidate] = relationship(back_populates="items")


class ArticleQACheck(Base):
    """One deterministic quality check result for a draft (real computed values)."""

    __tablename__ = "article_qa_checks"
    __table_args__ = (
        CheckConstraint("status IN ('pass', 'warn', 'fail', 'not_applicable')", name="ck_article_qa_checks_status"),
        Index("ix_article_qa_checks_draft", "draft_version_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False
    )
    check_name: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    blocking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metric: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ArticleImage(Base):
    """Image reference with provenance; rights are never assumed."""

    __tablename__ = "article_images"
    __table_args__ = (
        CheckConstraint(
            "rights_status IN ('unknown', 'publisher_permitted', 'licensed', 'original_ai', 'editor_confirmed')",
            name="ck_article_images_rights",
        ),
        CheckConstraint(
            "status IN ('candidate', 'selected', 'removed', 'broken')", name="ck_article_images_status"
        ),
        Index("ix_article_images_draft", "draft_version_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    draft_version_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_draft_versions.id", ondelete="RESTRICT")
    )
    source_rss_item_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("rss_items.id", ondelete="RESTRICT")
    )
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    thumbnail_url: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(120), nullable=False)
    attribution: Mapped[str | None] = mapped_column(Text)
    source_page_url: Mapped[str | None] = mapped_column(Text)
    rights_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    rights_reference: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="candidate")
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    decided_by: Mapped[str | None] = mapped_column(String(250))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RateLimitWindow(Base):
    """Shared fixed-window request counters for multi-process API deployments."""

    __tablename__ = "rate_limit_windows"
    __table_args__ = (
        CheckConstraint("hits >= 0", name="ck_rate_limit_windows_hits"),
        Index("ix_rate_limit_windows_start", "window_start"),
    )

    bucket: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")


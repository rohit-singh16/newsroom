"""Add RSS-backed article identities and reviewable event assessments.

Revision ID: 0003_story_identity_and_events
Revises: 0002_rss_ingestion
Create Date: 2026-10-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_story_identity_and_events"
down_revision: Union[str, None] = "0002_rss_ingestion"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "article_identities",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("normalized_rss_url", sa.Text(), nullable=False),
        sa.Column(
            "origin_rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("normalized_rss_url", name="uq_article_identities_normalized_rss_url"),
    )
    op.create_table(
        "article_identity_observations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "article_identity_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("article_identities.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("match_method", sa.String(length=40), nullable=False),
        sa.Column(
            "matched_to_rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("rss_item_id", name="uq_article_identity_observations_rss_item"),
        sa.CheckConstraint(
            "(match_method = 'identity_origin' AND matched_to_rss_item_id IS NULL) OR "
            "(match_method = 'normalized_rss_url' AND matched_to_rss_item_id IS NOT NULL)",
            name="ck_article_identity_observation_match_lineage",
        ),
    )
    op.create_index(
        "ix_article_identity_observations_identity",
        "article_identity_observations",
        ["article_identity_id"],
    )

    op.create_table(
        "event_relation_assessments",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "left_rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "right_rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("proposed_relationship", sa.String(length=24), nullable=False),
        sa.Column("review_status", sa.String(length=24), nullable=False),
        sa.Column("window_status", sa.String(length=24), nullable=False),
        sa.Column("merge_window_days", sa.Integer(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("reason_codes", sa.JSON(), nullable=False),
        sa.Column("method_version", sa.String(length=80), nullable=False),
        sa.Column(
            "supersedes_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("event_relation_assessments.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "left_rss_item_id <> right_rss_item_id", name="ck_event_relation_distinct_items"
        ),
        sa.CheckConstraint("merge_window_days > 0", name="ck_event_relation_window_positive"),
        sa.CheckConstraint(
            "window_status IN ('within_window', 'outside_window', 'unknown')",
            name="ck_event_relation_window_status",
        ),
        sa.CheckConstraint(
            "proposed_relationship IN ('same_event', 'related_event', 'distinct_event', 'uncertain')",
            name="ck_event_relation_proposal",
        ),
        sa.CheckConstraint(
            "review_status IN ('needs_review', 'accepted', 'rejected', 'superseded')",
            name="ck_event_relation_review_status",
        ),
    )
    op.create_index(
        "ix_event_relation_review_created",
        "event_relation_assessments",
        ["review_status", "created_at"],
    )
    op.create_index(
        "ix_event_relation_left_right",
        "event_relation_assessments",
        ["left_rss_item_id", "right_rss_item_id"],
    )

    op.create_table(
        "event_relation_evidence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "assessment_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("event_relation_assessments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "rss_item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("field_name", sa.String(length=24), nullable=False),
        sa.UniqueConstraint(
            "assessment_id", "rss_item_id", "field_name", name="uq_event_relation_evidence_pointer"
        ),
        sa.CheckConstraint(
            "field_name IN ('headline', 'summary', 'published_at', 'item_url', 'guid')",
            name="ck_event_relation_evidence_field",
        ),
    )
    op.create_index("ix_event_relation_evidence_item", "event_relation_evidence", ["rss_item_id"])


def downgrade() -> None:
    op.drop_index("ix_event_relation_evidence_item", table_name="event_relation_evidence")
    op.drop_table("event_relation_evidence")
    op.drop_index("ix_event_relation_left_right", table_name="event_relation_assessments")
    op.drop_index("ix_event_relation_review_created", table_name="event_relation_assessments")
    op.drop_table("event_relation_assessments")
    op.drop_index(
        "ix_article_identity_observations_identity", table_name="article_identity_observations"
    )
    op.drop_table("article_identity_observations")
    op.drop_table("article_identities")

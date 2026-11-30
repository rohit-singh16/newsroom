"""Add review-gated story clusters, membership history, and audit evidence.

Revision ID: 0005_reviewed_story_clusters
Revises: 0004_article_extraction
Create Date: 2026-10-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_reviewed_story_clusters"
down_revision: Union[str, None] = "0004_article_extraction"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "story_clusters",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "merged_into_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_clusters.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'merged')", name="ck_story_clusters_status"),
        sa.CheckConstraint(
            "(status = 'active' AND merged_into_id IS NULL) OR "
            "(status = 'merged' AND merged_into_id IS NOT NULL)",
            name="ck_story_clusters_merge_target",
        ),
        sa.CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id",
            name="ck_story_clusters_not_merged_into_self",
        ),
    )
    op.create_index("ix_story_clusters_status_created", "story_clusters", ["status", "created_at"])

    op.create_table(
        "story_cluster_proposals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "rss_item_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "target_cluster_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_clusters.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("proposed_cluster_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "event_assessment_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("event_relation_assessments.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_reference", sa.String(length=250), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('proposed', 'accepted', 'rejected')", name="ck_story_cluster_proposals_status"),
        sa.CheckConstraint(
            "target_cluster_id IS NULL OR target_cluster_id = proposed_cluster_id",
            name="ck_story_cluster_proposal_target_identity",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_story_cluster_proposals_idempotency"),
    )
    op.create_index(
        "ix_story_cluster_proposals_status_created", "story_cluster_proposals", ["status", "created_at"]
    )
    op.create_index(
        "ix_story_cluster_proposals_rss_created", "story_cluster_proposals", ["rss_item_id", "created_at"]
    )

    op.create_table(
        "story_cluster_decisions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "proposal_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_cluster_proposals.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_reference", sa.String(length=250), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "rss_item_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column(
            "source_cluster_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_clusters.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column(
            "target_cluster_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_clusters.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "operation IN ('membership_proposed', 'membership_accepted', "
            "'relationship_rejected', 'membership_split', 'clusters_merged')",
            name="ck_story_cluster_decisions_operation",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_story_cluster_decisions_idempotency"),
    )
    op.create_index("ix_story_cluster_decisions_created", "story_cluster_decisions", ["created_at"])
    op.create_index("ix_story_cluster_decisions_proposal", "story_cluster_decisions", ["proposal_id"])
    op.create_index(
        "ix_story_cluster_decisions_actor", "story_cluster_decisions", ["actor_reference", "created_at"]
    )

    evidence_fields = "field_name IN ('headline', 'summary', 'published_at', 'item_url', 'guid')"
    op.create_table(
        "story_cluster_proposal_evidence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "proposal_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_cluster_proposals.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "rss_item_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("field_name", sa.String(length=24), nullable=False),
        sa.UniqueConstraint(
            "proposal_id", "rss_item_id", "field_name", name="uq_story_cluster_proposal_evidence_pointer"
        ),
        sa.CheckConstraint(evidence_fields, name="ck_story_cluster_proposal_evidence_field"),
    )
    op.create_index(
        "ix_story_cluster_proposal_evidence_item", "story_cluster_proposal_evidence", ["rss_item_id"]
    )

    op.create_table(
        "story_cluster_decision_evidence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "decision_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "rss_item_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("field_name", sa.String(length=24), nullable=False),
        sa.UniqueConstraint(
            "decision_id", "rss_item_id", "field_name", name="uq_story_cluster_decision_evidence_pointer"
        ),
        sa.CheckConstraint(evidence_fields, name="ck_story_cluster_decision_evidence_field"),
    )
    op.create_index(
        "ix_story_cluster_decision_evidence_item", "story_cluster_decision_evidence", ["rss_item_id"]
    )

    op.create_table(
        "story_cluster_memberships",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "cluster_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_clusters.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "rss_item_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_by_decision_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "ended_by_decision_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("story_cluster_decisions.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('active', 'split', 'merged')", name="ck_story_cluster_memberships_status"),
        sa.CheckConstraint(
            "(status = 'active' AND ended_at IS NULL AND ended_by_decision_id IS NULL) OR "
            "(status IN ('split', 'merged') AND ended_at IS NOT NULL AND ended_by_decision_id IS NOT NULL)",
            name="ck_story_cluster_memberships_end_state",
        ),
    )
    op.create_index(
        "uq_story_cluster_memberships_active_rss_item", "story_cluster_memberships", ["rss_item_id"],
        unique=True, postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_story_cluster_memberships_cluster_status", "story_cluster_memberships", ["cluster_id", "status"]
    )
    op.create_index(
        "ix_story_cluster_memberships_rss_history", "story_cluster_memberships", ["rss_item_id", "joined_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_story_cluster_memberships_rss_history", table_name="story_cluster_memberships")
    op.drop_index("ix_story_cluster_memberships_cluster_status", table_name="story_cluster_memberships")
    op.drop_index("uq_story_cluster_memberships_active_rss_item", table_name="story_cluster_memberships")
    op.drop_table("story_cluster_memberships")
    op.drop_index("ix_story_cluster_decision_evidence_item", table_name="story_cluster_decision_evidence")
    op.drop_table("story_cluster_decision_evidence")
    op.drop_index("ix_story_cluster_proposal_evidence_item", table_name="story_cluster_proposal_evidence")
    op.drop_table("story_cluster_proposal_evidence")
    op.drop_index("ix_story_cluster_decisions_actor", table_name="story_cluster_decisions")
    op.drop_index("ix_story_cluster_decisions_proposal", table_name="story_cluster_decisions")
    op.drop_index("ix_story_cluster_decisions_created", table_name="story_cluster_decisions")
    op.drop_table("story_cluster_decisions")
    op.drop_index("ix_story_cluster_proposals_rss_created", table_name="story_cluster_proposals")
    op.drop_index("ix_story_cluster_proposals_status_created", table_name="story_cluster_proposals")
    op.drop_table("story_cluster_proposals")
    op.drop_index("ix_story_clusters_status_created", table_name="story_clusters")
    op.drop_table("story_clusters")

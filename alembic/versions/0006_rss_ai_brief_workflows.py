"""Persist bounded RSS-evidence CrewAI workflow executions and drafts.

Revision ID: 0006_rss_ai_brief_workflows
Revises: 0005_reviewed_story_clusters
Create Date: 2026-10-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_rss_ai_brief_workflows"
down_revision: Union[str, None] = "0005_reviewed_story_clusters"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_workflow_runs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), sa.ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("rss_item_id", sa.Uuid(as_uuid=True), sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("workflow_name", sa.String(length=100), nullable=False),
        sa.Column("workflow_version", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("model", sa.String(length=160), nullable=False),
        sa.Column("provider_endpoint", sa.String(length=500), nullable=False),
        sa.Column("source_snapshot", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('started', 'ready_for_review', 'needs_review', 'insufficient_evidence', 'blocked', 'failed')",
            name="ck_ai_workflow_runs_status",
        ),
    )
    op.create_index("ix_ai_workflow_runs_source_started", "ai_workflow_runs", ["source_id", "started_at"])
    op.create_index("ix_ai_workflow_runs_rss_started", "ai_workflow_runs", ["rss_item_id", "started_at"])
    op.create_index("ix_ai_workflow_runs_status_started", "ai_workflow_runs", ["status", "started_at"])

    op.create_table(
        "ai_workflow_steps",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("step_name", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("model", sa.String(length=160), nullable=False),
        sa.Column("input_reference", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('started', 'succeeded', 'skipped', 'failed')", name="ck_ai_workflow_steps_status"),
        sa.UniqueConstraint("run_id", "step_name", name="uq_ai_workflow_steps_run_name"),
    )
    op.create_index("ix_ai_workflow_steps_run_created", "ai_workflow_steps", ["run_id", "started_at"])

    op.create_table(
        "ai_workflow_evidence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), sa.ForeignKey("news_sources.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("rss_item_id", sa.Uuid(as_uuid=True), sa.ForeignKey("rss_items.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("field_name", sa.String(length=24), nullable=False),
        sa.Column("value_sha256", sa.String(length=64), nullable=False),
        sa.CheckConstraint("field_name IN ('headline', 'summary')", name="ck_ai_workflow_evidence_field"),
        sa.UniqueConstraint("run_id", "rss_item_id", "field_name", name="uq_ai_workflow_evidence_pointer"),
    )
    op.create_index("ix_ai_workflow_evidence_rss_item", "ai_workflow_evidence", ["rss_item_id"])

    op.create_table(
        "ai_draft_versions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_workflow_runs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("markdown", sa.Text(), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('ready_for_review', 'needs_review', 'insufficient_evidence', 'withheld')",
            name="ck_ai_draft_versions_status",
        ),
        sa.UniqueConstraint("run_id", "version", name="uq_ai_draft_versions_run_version"),
    )
    op.create_index("ix_ai_draft_versions_status_created", "ai_draft_versions", ["status", "created_at"])

    op.create_table(
        "ai_draft_claims",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("claim_text", sa.Text(), nullable=False),
        sa.Column("attribution_kind", sa.String(length=40), nullable=False),
        sa.Column("evidence_status", sa.String(length=24), nullable=False),
        sa.Column("reviewer_note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "evidence_status IN ('model_supported', 'unsupported', 'uncertain')",
            name="ck_ai_draft_claims_evidence_status",
        ),
        sa.UniqueConstraint("draft_version_id", "ordinal", name="uq_ai_draft_claims_draft_ordinal"),
    )
    op.create_index("ix_ai_draft_claims_draft", "ai_draft_claims", ["draft_version_id"])

    op.create_table(
        "ai_draft_claim_evidence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("claim_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_claims.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("evidence_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_workflow_evidence.id", ondelete="RESTRICT"), nullable=False),
        sa.UniqueConstraint("claim_id", "evidence_id", name="uq_ai_draft_claim_evidence_pair"),
    )
    op.create_index("ix_ai_draft_claim_evidence_evidence", "ai_draft_claim_evidence", ["evidence_id"])

    op.create_table(
        "ai_editorial_findings",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("draft_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_versions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("claim_id", sa.Uuid(as_uuid=True), sa.ForeignKey("ai_draft_claims.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("code", sa.String(length=100), nullable=False),
        sa.Column("severity", sa.String(length=24), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("severity IN ('info', 'warning', 'blocking')", name="ck_ai_editorial_findings_severity"),
    )
    op.create_index("ix_ai_editorial_findings_draft", "ai_editorial_findings", ["draft_version_id"])


def downgrade() -> None:
    op.drop_index("ix_ai_editorial_findings_draft", table_name="ai_editorial_findings")
    op.drop_table("ai_editorial_findings")
    op.drop_index("ix_ai_draft_claim_evidence_evidence", table_name="ai_draft_claim_evidence")
    op.drop_table("ai_draft_claim_evidence")
    op.drop_index("ix_ai_draft_claims_draft", table_name="ai_draft_claims")
    op.drop_table("ai_draft_claims")
    op.drop_index("ix_ai_draft_versions_status_created", table_name="ai_draft_versions")
    op.drop_table("ai_draft_versions")
    op.drop_index("ix_ai_workflow_evidence_rss_item", table_name="ai_workflow_evidence")
    op.drop_table("ai_workflow_evidence")
    op.drop_index("ix_ai_workflow_steps_run_created", table_name="ai_workflow_steps")
    op.drop_table("ai_workflow_steps")
    op.drop_index("ix_ai_workflow_runs_status_started", table_name="ai_workflow_runs")
    op.drop_index("ix_ai_workflow_runs_rss_started", table_name="ai_workflow_runs")
    op.drop_index("ix_ai_workflow_runs_source_started", table_name="ai_workflow_runs")
    op.drop_table("ai_workflow_runs")

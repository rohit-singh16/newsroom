"""Add a canonical sector taxonomy, reviewed aliases, and RSS source mappings.

Revision ID: 0010_sector_taxonomy
Revises: 0009_local_demo_publication
Create Date: 2026-11-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_sector_taxonomy"
down_revision: Union[str, None] = "0009_local_demo_publication"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_SECTORS = (
    ("finance-banking", "Finance and Banking", "Banking, financial services, monetary policy, and financial markets."),
    ("technology", "Technology", "Technology products, companies, infrastructure, and information technology, excluding stories primarily about AI."),
    ("artificial-intelligence", "Artificial Intelligence", "Artificial intelligence research, products, policy, safety, and their direct impacts."),
    ("sports", "Sports", "Competitive sports, teams, athletes, events, and sports administration."),
    ("pharmaceuticals-healthcare", "Pharmaceuticals and Healthcare", "Medicines, pharmaceutical businesses, healthcare systems, public health, and medical care."),
    ("education", "Education", "Schools, higher education, skills, research institutions, and education policy."),
    ("petroleum-energy", "Petroleum and Energy", "Petroleum, electricity, fuels, energy markets, and energy policy."),
    ("agriculture", "Agriculture", "Farming, agricultural production, rural livelihoods, and agricultural policy."),
    ("automotive", "Automotive", "Vehicles, automotive manufacturers, suppliers, and mobility markets."),
    ("international-trade", "International Trade", "Cross-border trade, trade policy, tariffs, and international commerce."),
    ("government-public-policy", "Government and Public Policy", "Government institutions, public administration, legislation, and public policy not primarily covered by another sector."),
)


def upgrade() -> None:
    op.create_table(
        "sectors",
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("display_name", sa.String(length=160), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("taxonomy_version", sa.String(length=40), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("slug", name="pk_sectors"),
    )
    op.create_index(
        "ix_sectors_active_display_name", "sectors", ["active", "display_name"]
    )
    op.create_table(
        "sector_aliases",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("normalized_alias", sa.String(length=120), nullable=False),
        sa.Column("sector_slug", sa.String(length=80), nullable=False),
        sa.Column("review_status", sa.String(length=24), server_default="review_required", nullable=False),
        sa.Column("provenance", sa.String(length=120), nullable=False),
        sa.Column("reviewed_by", sa.String(length=200), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "review_status IN ('reviewed', 'review_required')",
            name="ck_sector_alias_review_status",
        ),
        sa.ForeignKeyConstraint(
            ["sector_slug"], ["sectors.slug"], name="fk_sector_aliases_sector_slug_sectors", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sector_aliases"),
        sa.UniqueConstraint("normalized_alias", "sector_slug", name="uq_sector_alias_target"),
    )
    op.create_index(
        "ix_sector_aliases_normalized_status",
        "sector_aliases",
        ["normalized_alias", "review_status"],
    )
    op.create_table(
        "news_source_sectors",
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("sector_slug", sa.String(length=80), nullable=False),
        sa.Column("mapping_status", sa.String(length=24), server_default="review_required", nullable=False),
        sa.Column("provenance", sa.String(length=120), nullable=False),
        sa.Column("reviewed_by", sa.String(length=200), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "mapping_status IN ('reviewed', 'review_required')",
            name="ck_news_source_sector_mapping_status",
        ),
        sa.ForeignKeyConstraint(
            ["sector_slug"], ["sectors.slug"], name="fk_news_source_sectors_sector_slug_sectors", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["news_sources.id"], name="fk_news_source_sectors_source_id_news_sources", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("source_id", "sector_slug", name="pk_news_source_sectors"),
    )
    op.create_index(
        "ix_news_source_sectors_sector_status",
        "news_source_sectors",
        ["sector_slug", "mapping_status"],
    )

    sectors = sa.table(
        "sectors",
        sa.column("slug", sa.String),
        sa.column("display_name", sa.String),
        sa.column("definition", sa.Text),
        sa.column("active", sa.Boolean),
        sa.column("taxonomy_version", sa.String),
    )
    op.bulk_insert(
        sectors,
        [
            {
                "slug": slug,
                "display_name": name,
                "definition": definition,
                "active": True,
                "taxonomy_version": "v1-provisional",
            }
            for slug, name, definition in _SECTORS
        ],
    )
    op.execute(
        sa.text(
            """
            INSERT INTO news_source_sectors
                (source_id, sector_slug, mapping_status, provenance, reviewed_at)
            SELECT source.id, sectors.slug, 'reviewed',
                   'milestone_1_explicit_development_hint', CURRENT_TIMESTAMP
            FROM news_sources AS source
            JOIN sectors ON (
                (source.code = 'rbi_press_releases' AND sectors.slug = 'finance-banking')
                OR
                (source.code = 'pib_press_releases' AND sectors.slug = 'government-public-policy')
            )
            WHERE source.permission_status = 'development_testing_only'
              AND source.environment_scope = 'local'
            """
        )
    )


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0010 is forward-only; preserve taxonomy, aliases, and source mapping records."
    )

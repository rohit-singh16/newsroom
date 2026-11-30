from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from india_global_news_api.db.models import NewsSource, NewsSourceSector
from india_global_news_api.rss.sources import SOURCE_CANDIDATES_BY_CODE
from india_global_news_api.rss_cli import register_source_candidates


def _scalar_result(values):
    result = Mock()
    result.all.return_value = values
    return result


def test_registration_refreshes_existing_pib_by_code_without_adding_duplicate() -> None:
    pib_id = uuid4()
    existing_pib = SimpleNamespace(
        id=pib_id,
        code="pib_press_releases",
        name="Old PIB source metadata",
        feed_url="https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=1",
        enabled=True,
        permission_status="approved",
        environment_scope="any",
        sector="legacy-government",
    )
    mappings = [
        _scalar_result(["government-public-policy"]),
        _scalar_result([]),
        _scalar_result(["finance-banking"]),
        _scalar_result([]),
    ]
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[existing_pib, None, None, None, None]),
        scalars=AsyncMock(side_effect=mappings),
        flush=AsyncMock(),
        add=Mock(),
        commit=AsyncMock(),
    )

    added, updated = asyncio.run(register_source_candidates(session))

    assert (added, updated) == (4, 1)
    assert existing_pib.feed_url == (
        "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3"
    )
    assert existing_pib.name == "Press Information Bureau — English Press Releases"
    assert existing_pib.id is pib_id
    # Refreshes downgrade stale permissions to this local-only development scope.
    assert existing_pib.enabled is True
    assert existing_pib.permission_status == "development_testing_only"
    assert existing_pib.environment_scope == "local"
    assert existing_pib.sector == "legacy-government"
    assert existing_pib.article_extraction_permission_status == "unknown"
    assert existing_pib.article_text_retention_permission_status == "unknown"
    inserted = [call.args[0] for call in session.add.call_args_list]
    inserted_sources = [row for row in inserted if isinstance(row, NewsSource)]
    inserted_mappings = [row for row in inserted if isinstance(row, NewsSourceSector)]
    assert len(inserted_sources) == 4
    assert len(inserted_mappings) == 2
    assert all(source.code != "pib_press_releases" for source in inserted_sources)
    assert {row.sector_slug for row in inserted_mappings} == {
        "government-public-policy",
        "finance-banking",
    }
    assert all(row.mapping_status == "review_required" for row in inserted_mappings)
    assert session.commit.await_count == 1

    inserted_by_code = {source.code: source for source in inserted_sources}
    for code in ("indian_express_india", "bbc_news", "guardian_india"):
        source = inserted_by_code[code]
        candidate = SOURCE_CANDIDATES_BY_CODE[code]
        assert source.permission_status == candidate.permission_status == "pending_license_review"
        assert source.enabled is False
        assert source.environment_scope == "none"
    assert all(
        source.article_extraction_permission_status == "unknown"
        and source.article_text_retention_permission_status == "unknown"
        for source in inserted_sources
    )

    rbi = inserted_by_code["rbi_press_releases"]
    second_session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=[
                existing_pib,
                rbi,
                inserted_by_code["indian_express_india"],
                inserted_by_code["bbc_news"],
                inserted_by_code["guardian_india"],
            ]
        ),
        scalars=AsyncMock(
            side_effect=[
                _scalar_result(["government-public-policy"]),
                _scalar_result(["government-public-policy"]),
                _scalar_result(["finance-banking"]),
                _scalar_result(["finance-banking"]),
            ]
        ),
        add=Mock(),
        commit=AsyncMock(),
    )
    second_added, second_updated = asyncio.run(register_source_candidates(second_session))

    assert (second_added, second_updated) == (0, 5)
    second_session.add.assert_not_called()
    assert existing_pib.id is pib_id
    assert existing_pib.feed_url == SOURCE_CANDIDATES_BY_CODE["pib_press_releases"].feed_url

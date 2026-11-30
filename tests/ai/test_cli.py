from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api import rss_cli


def test_draft_brief_refuses_model_invocation_without_explicit_confirmation(monkeypatch) -> None:
    monkeypatch.setattr(rss_cli, "get_settings", lambda: Settings(_env_file=None))
    args = rss_cli._parser().parse_args(
        [
            "draft-brief",
            "--rss-item-id",
            str(UUID("11111111-1111-4111-8111-111111111111")),
        ]
    )

    with pytest.raises(SystemExit, match="--confirm-local-model"):
        asyncio.run(rss_cli._run(args))

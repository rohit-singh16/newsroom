from types import SimpleNamespace

import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.newsroom.__main__ import _smoke

ARGS = SimpleNamespace(candidate_id="00000000-0000-0000-0000-000000000000")


@pytest.mark.asyncio
async def test_live_smoke_requires_explicit_confirmation() -> None:
    args = SimpleNamespace(**vars(ARGS), confirm_live_model=False)
    assert await _smoke(args, Settings(_env_file=None)) == 2


@pytest.mark.asyncio
async def test_live_smoke_is_local_only() -> None:
    settings = Settings(
        _env_file=None,
        app_env="staging",
        database_url="postgresql+asyncpg://user:password@db.example/news",
        nats_url="nats://nats.example:4222",
    )
    args = SimpleNamespace(**vars(ARGS), confirm_live_model=True)
    assert await _smoke(args, settings) == 2

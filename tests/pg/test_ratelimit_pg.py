from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from india_global_news_api.core.ratelimit import PostgresRateLimiter
from india_global_news_api.db.models import RateLimitWindow


@pytest.mark.asyncio
async def test_independent_limiter_instances_share_postgresql_counters(pg_factory):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    first = PostgresRateLimiter()
    second = PostgresRateLimiter()

    assert await first.hit(pg_factory, "auth", "198.51.100.7", 2, now=now) == (None, True)
    assert await second.hit(pg_factory, "auth", "198.51.100.7", 2, now=now) == (None, True)

    retry, answered = await first.hit(pg_factory, "auth", "198.51.100.7", 2, now=now)
    assert answered is True and retry is not None and retry >= 1

    async with pg_factory() as session:
        row = (
            await session.scalars(
                select(RateLimitWindow).where(
                    RateLimitWindow.bucket == "auth",
                    RateLimitWindow.client_key == "198.51.100.7",
                )
            )
        ).one()
        assert row.hits == 3
        assert row.window_start == now


@pytest.mark.asyncio
async def test_shared_limiter_fails_over_without_failing_the_request():
    class FailingFactory:
        def __call__(self):
            raise RuntimeError("database unavailable")

    retry, answered = await PostgresRateLimiter().hit(
        FailingFactory(), "auth", "198.51.100.8", 2
    )
    assert answered is False and retry is None

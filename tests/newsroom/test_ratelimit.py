import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from india_global_news_api.core.ratelimit import RateLimitMiddleware


def _app(auth=3, write=2):
    async def ok(request):
        return PlainTextResponse("ok")
    routes = [Route("/api/v1/reader/login", ok, methods=["POST"]), Route("/api/v1/studio/newsroom/poll", ok, methods=["POST"]),
              Route("/api/v1/public/articles", ok, methods=["GET"])]
    app = Starlette(routes=routes)
    app.add_middleware(RateLimitMiddleware, auth_per_minute=auth, write_per_minute=write)
    return app


@pytest.mark.asyncio
async def test_login_attempts_are_rate_limited_with_retry_after():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://t") as client:
        codes = [(await client.post("/api/v1/reader/login")).status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429]
        blocked = await client.post("/api/v1/reader/login")
        assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) >= 1


@pytest.mark.asyncio
async def test_studio_writes_limited_reads_and_disabled_buckets_are_not():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(write=2)), base_url="http://t") as client:
        assert [(await client.post("/api/v1/studio/newsroom/poll")).status_code for _ in range(3)] == [200, 200, 429]
        assert all([(await client.get("/api/v1/public/articles")).status_code == 200 for _ in range(10)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(auth=0, write=0)), base_url="http://t") as client:
        assert all([(await client.post("/api/v1/reader/login")).status_code == 200 for _ in range(10)])

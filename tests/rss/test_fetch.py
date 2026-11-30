from __future__ import annotations

import httpx
import pytest
from unittest.mock import AsyncMock

from india_global_news_api.core.config import Settings
from india_global_news_api.rss.fetch import (
    RssHttpFetcher,
    SafeFetchError,
    _DnsPinningBackend,
    validate_url_syntax,
)


async def public_resolver(host: str, port: int) -> list[str]:
    return ["8.8.8.8"]


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, app_env="local", **overrides)


@pytest.mark.asyncio
async def test_fetch_sends_conditional_headers_and_validates_each_redirect() -> None:
    requests: list[httpx.Request] = []
    resolved: list[tuple[str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                302, headers={"location": "https://cdn.example.org/rss.xml"}, request=request
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml", "etag": '"v2"'},
            content=b"<rss version='2.0'><channel/></rss>",
            request=request,
        )

    async def resolver(host: str, port: int) -> list[str]:
        resolved.append((host, port))
        return await public_resolver(host, port)

    fetcher = RssHttpFetcher(
        settings(),
        resolver=resolver,
        transport=httpx.MockTransport(handler),
    )
    result = await fetcher.fetch(
        "https://feeds.example.org/rss.xml",
        etag='"v1"',
        last_modified="Mon, 26 Oct 2026 09:00:00 GMT",
    )

    assert result.status == "body"
    assert result.content.startswith(b"<rss")
    assert result.etag == '"v2"'
    assert requests[0].headers["if-none-match"] == '"v1"'
    assert requests[0].headers["if-modified-since"] == "Mon, 26 Oct 2026 09:00:00 GMT"
    assert requests[0].headers["accept-encoding"] == "identity"
    assert resolved == [("feeds.example.org", 443), ("cdn.example.org", 443)]


@pytest.mark.asyncio
async def test_304_is_not_misreported_as_an_empty_feed() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"v1"'
        return httpx.Response(304, request=request)

    fetcher = RssHttpFetcher(
        settings(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )

    result = await fetcher.fetch("https://feeds.example.org/rss.xml", etag='"v1"')

    assert result.status == "not_modified"
    assert result.content == b""


@pytest.mark.asyncio
async def test_204_is_recorded_as_no_content_not_as_a_parsed_empty_feed() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204, request=request)

    fetcher = RssHttpFetcher(
        settings(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )

    result = await fetcher.fetch("https://feeds.example.org/rss.xml")

    assert result.status == "no_content"
    assert result.content == b""


@pytest.mark.asyncio
async def test_redirect_to_private_dns_target_is_blocked_before_second_request() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"location": "https://private-target.example/rss"}, request=request
        )

    async def resolver(host: str, port: int) -> list[str]:
        if host == "private-target.example":
            return ["10.0.0.12"]
        return ["8.8.8.8"]

    fetcher = RssHttpFetcher(
        settings(),
        resolver=resolver,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(SafeFetchError) as error:
        await fetcher.fetch("https://feeds.example.org/rss.xml")

    assert error.value.code == "unsafe_destination"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_declared_and_streamed_response_size_limits_are_enforced() -> None:
    body = b"x" * 1_500

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, request=request)

    fetcher = RssHttpFetcher(
        settings(rss_max_response_bytes=1_024),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(SafeFetchError) as error:
        await fetcher.fetch("https://feeds.example.org/rss.xml")

    assert error.value.code == "response_too_large"


@pytest.mark.asyncio
async def test_timeout_and_http_failure_are_visible() -> None:
    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    timeout_fetcher = RssHttpFetcher(
        settings(),
        resolver=public_resolver,
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(SafeFetchError) as timeout_error:
        await timeout_fetcher.fetch("https://feeds.example.org/rss.xml")
    assert timeout_error.value.code == "fetch_timeout"
    assert timeout_error.value.retryable

    async def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    error_fetcher = RssHttpFetcher(
        settings(),
        resolver=public_resolver,
        transport=httpx.MockTransport(error_handler),
    )
    with pytest.raises(SafeFetchError) as http_error:
        await error_fetcher.fetch("https://feeds.example.org/rss.xml")
    assert http_error.value.code == "http_status_error"
    assert http_error.value.retryable


@pytest.mark.asyncio
async def test_dns_pin_connects_to_the_checked_ip_not_a_second_hostname_lookup() -> None:
    backend = _DnsPinningBackend()
    connect = AsyncMock(return_value=object())
    backend._delegate.connect_tcp = connect
    backend.set_pin("feeds.example.org", "8.8.8.8")

    await backend.connect_tcp("feeds.example.org", 443, timeout=1.0)

    assert connect.await_args.args[:2] == ("8.8.8.8", 443)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://user:pass@feeds.example.org/rss.xml",
        "http://127.0.0.1/rss.xml",
        "http://169.254.169.254/latest/meta-data",
        "https://feeds.example.org:8443/rss.xml",
        "http://feeds.example.org:443/rss.xml",
        "https://service.local/rss.xml",
        "https://feeds.example.org/" + ("a" * 8_200),
    ],
)
def test_unsafe_feed_urls_are_rejected_before_http_request(url: str) -> None:
    with pytest.raises(SafeFetchError):
        validate_url_syntax(url)

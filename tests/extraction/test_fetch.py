from __future__ import annotations

import httpx
import pytest

from india_global_news_api.core.config import Settings
from india_global_news_api.extraction.fetch import ArticlePageFetchError, ArticlePageFetcher


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, app_env="local", **overrides)


async def public_resolver(host: str, port: int) -> list[str]:
    return ["8.8.8.8"]


@pytest.mark.asyncio
async def test_fetches_html_and_validates_redirect_destination() -> None:
    requests: list[httpx.Request] = []
    resolved: list[tuple[str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "/story"}, request=request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<html><body>Test fixture text.</body></html>",
            request=request,
        )

    async def resolver(host: str, port: int) -> list[str]:
        resolved.append((host, port))
        return await public_resolver(host, port)

    fetcher = ArticlePageFetcher(
        settings(), resolver=resolver, transport=httpx.MockTransport(handler)
    )

    result = await fetcher.fetch("https://publisher.example/news")

    assert result.http_status == 200
    assert result.content == b"<html><body>Test fixture text.</body></html>"
    assert result.content_type == "text/html"
    assert result.final_url == "https://publisher.example/story"
    assert result.fetched_at.tzinfo is not None
    assert requests[0].headers["accept-encoding"] == "identity"
    assert resolved == [("publisher.example", 443), ("publisher.example", 443)]


@pytest.mark.asyncio
async def test_redirect_to_private_dns_target_is_blocked_before_requesting_target() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"location": "https://private.example/story"}, request=request
        )

    async def resolver(host: str, port: int) -> list[str]:
        return ["10.0.0.8"] if host == "private.example" else ["8.8.8.8"]

    fetcher = ArticlePageFetcher(
        settings(), resolver=resolver, transport=httpx.MockTransport(handler)
    )

    with pytest.raises(ArticlePageFetchError) as error:
        await fetcher.fetch("https://publisher.example/news")

    assert error.value.code == "unsafe_destination"
    assert error.value.http_status == 302
    assert error.value.fetched_at is not None
    assert error.value.final_url == "https://publisher.example/news"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_https_downgrade_redirect_is_blocked() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "http://publisher.example/story"}, request=request)

    fetcher = ArticlePageFetcher(
        settings(), resolver=public_resolver, transport=httpx.MockTransport(handler)
    )

    with pytest.raises(ArticlePageFetchError) as error:
        await fetcher.fetch("https://publisher.example/news")

    assert error.value.code == "redirect_downgrade"
    assert error.value.http_status == 301


@pytest.mark.asyncio
async def test_non_html_response_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"pdf", request=request)

    fetcher = ArticlePageFetcher(
        settings(), resolver=public_resolver, transport=httpx.MockTransport(handler)
    )

    with pytest.raises(ArticlePageFetchError) as error:
        await fetcher.fetch("https://publisher.example/news")

    assert error.value.code == "unexpected_content_type"
    assert error.value.fetched_at is not None


@pytest.mark.asyncio
async def test_response_size_and_timeout_are_bounded() -> None:
    async def large_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"x" * 1_500,
            request=request,
        )

    bounded = ArticlePageFetcher(
        settings(article_max_response_bytes=1_024),
        resolver=public_resolver,
        transport=httpx.MockTransport(large_handler),
    )
    with pytest.raises(ArticlePageFetchError) as large_error:
        await bounded.fetch("https://publisher.example/news")
    assert large_error.value.code == "response_too_large"
    assert large_error.value.http_status == 200

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    timed = ArticlePageFetcher(
        settings(), resolver=public_resolver, transport=httpx.MockTransport(timeout_handler)
    )
    with pytest.raises(ArticlePageFetchError) as timeout_error:
        await timed.fetch("https://publisher.example/news")
    assert timeout_error.value.code == "fetch_timeout"
    assert timeout_error.value.retryable


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/article.html",
        "https://user:pass@publisher.example/story",
        "http://127.0.0.1/story",
        "http://169.254.169.254/latest/meta-data",
        "https://publisher.example:8443/story",
        "https://publisher.example/story" + ("a" * 8_200),
    ],
)
def test_unsafe_article_urls_are_rejected_without_http(url: str) -> None:
    fetcher = ArticlePageFetcher(settings(), resolver=public_resolver)

    with pytest.raises(ArticlePageFetchError) as error:
        # Validation occurs before the transport opens a request.
        import asyncio

        asyncio.run(fetcher.fetch(url))

    assert error.value.code in {"unsafe_url", "unsafe_destination"}

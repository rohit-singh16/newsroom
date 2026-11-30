from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx

from india_global_news_api.core.config import Settings
from india_global_news_api.rss.fetch import (
    REDIRECT_CODES,
    Resolver,
    SafeFetchError,
    _DnsPinnedHTTPTransport,
    _check_global_address,
    resolve_public_addresses,
    validate_url_syntax,
)

logger = logging.getLogger("india_global_news_api.extraction.fetch")
HTML_CONTENT_TYPES = {"text/html", "application/xhtml+xml"}


@dataclass(frozen=True, slots=True)
class ArticlePageFetchResult:
    http_status: int
    content: bytes
    content_type: str
    final_url: str
    fetched_at: datetime


class ArticlePageFetchError(SafeFetchError):
    """Safe, sanitized fetch failure with any response metadata actually received."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        http_status: int | None = None,
        content_type: str | None = None,
        final_url: str | None = None,
        fetched_at: datetime | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(code, message, retryable=retryable, details=details)
        self.http_status = http_status
        self.content_type = content_type
        self.final_url = final_url
        self.fetched_at = fetched_at


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _content_type(headers: httpx.Headers) -> str | None:
    value = headers.get("content-type")
    if value is None:
        return None
    return value.split(";", 1)[0].strip().casefold() or None


class ArticlePageFetcher:
    """Fetch only bounded HTML pages, pinning each validated public DNS result."""

    def __init__(
        self,
        settings: Settings,
        *,
        resolver: Resolver = resolve_public_addresses,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.resolver = resolver
        self.transport = transport

    async def fetch(self, requested_url: str) -> ArticlePageFetchResult:
        current_url = requested_url
        headers = {
            "Accept": "text/html, application/xhtml+xml;q=0.9",
            "Accept-Encoding": "identity",
            "User-Agent": self.settings.article_user_agent,
        }
        timeout = httpx.Timeout(
            connect=self.settings.article_connect_timeout_seconds,
            read=self.settings.article_read_timeout_seconds,
            write=self.settings.article_read_timeout_seconds,
            pool=self.settings.article_connect_timeout_seconds,
        )
        transport = self.transport or _DnsPinnedHTTPTransport()
        observed_status: int | None = None
        observed_type: str | None = None
        observed_url: str | None = None
        response_seen_at: datetime | None = None
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                for redirect_count in range(self.settings.article_max_redirects + 1):
                    try:
                        host, port = validate_url_syntax(current_url)
                    except SafeFetchError as exc:
                        raise ArticlePageFetchError(
                            exc.code,
                            str(exc),
                            http_status=observed_status,
                            content_type=observed_type,
                            final_url=observed_url,
                            fetched_at=response_seen_at,
                        ) from exc
                    try:
                        addresses = await asyncio.wait_for(
                            self.resolver(host, port),
                            timeout=self.settings.article_connect_timeout_seconds,
                        )
                    except asyncio.TimeoutError as exc:
                        raise ArticlePageFetchError(
                            "dns_resolution_timeout",
                            "Article host DNS resolution timed out.",
                            retryable=True,
                            http_status=observed_status,
                            content_type=observed_type,
                            final_url=observed_url,
                            fetched_at=response_seen_at,
                        ) from exc
                    except SafeFetchError as exc:
                        raise ArticlePageFetchError(
                            exc.code,
                            str(exc),
                            retryable=exc.retryable,
                            http_status=observed_status,
                            content_type=observed_type,
                            final_url=observed_url,
                            fetched_at=response_seen_at,
                            details=exc.details,
                        ) from exc
                    if not addresses:
                        raise ArticlePageFetchError(
                            "dns_resolution_failed",
                            "Article host resolved to no addresses.",
                            retryable=True,
                            http_status=observed_status,
                            content_type=observed_type,
                            final_url=observed_url,
                            fetched_at=response_seen_at,
                        )
                    try:
                        for address in addresses:
                            _check_global_address(address)
                    except SafeFetchError as exc:
                        raise ArticlePageFetchError(
                            exc.code,
                            str(exc),
                            http_status=observed_status,
                            content_type=observed_type,
                            final_url=observed_url,
                            fetched_at=response_seen_at,
                            details=exc.details,
                        ) from exc
                    if isinstance(transport, _DnsPinnedHTTPTransport):
                        transport.pin(host, addresses[0])

                    async with client.stream("GET", current_url, headers=headers) as response:
                        response_seen_at = _now()
                        content_type = _content_type(response.headers)
                        observed_status = response.status_code
                        observed_type = content_type
                        observed_url = current_url
                        if response.status_code in REDIRECT_CODES:
                            location = response.headers.get("location")
                            if not location:
                                raise ArticlePageFetchError(
                                    "redirect_without_location",
                                    "Article endpoint returned a redirect without a location.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                )
                            if redirect_count >= self.settings.article_max_redirects:
                                raise ArticlePageFetchError(
                                    "redirect_limit_exceeded",
                                    "Article redirect limit was exceeded.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                )
                            next_url = urljoin(current_url, location)
                            if (
                                urlsplit(current_url).scheme.casefold() == "https"
                                and urlsplit(next_url).scheme.casefold() == "http"
                            ):
                                raise ArticlePageFetchError(
                                    "redirect_downgrade",
                                    "HTTPS-to-HTTP article redirects are blocked.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                )
                            current_url = next_url
                            continue

                        if response.status_code != 200:
                            raise ArticlePageFetchError(
                                "http_status_error",
                                f"Article endpoint returned HTTP {response.status_code}.",
                                retryable=response.status_code >= 500 or response.status_code == 429,
                                http_status=response.status_code,
                                content_type=content_type,
                                final_url=current_url,
                                fetched_at=response_seen_at,
                                details={"http_status": response.status_code},
                            )
                        if content_type not in HTML_CONTENT_TYPES:
                            raise ArticlePageFetchError(
                                "unexpected_content_type",
                                "Article endpoint did not return HTML or XHTML.",
                                http_status=response.status_code,
                                content_type=content_type,
                                final_url=current_url,
                                fetched_at=response_seen_at,
                            )
                        encoding = response.headers.get("content-encoding", "").strip().casefold()
                        if encoding not in {"", "identity"}:
                            raise ArticlePageFetchError(
                                "compressed_response_not_allowed",
                                "Compressed article responses are disabled to bound decompression risk.",
                                http_status=response.status_code,
                                content_type=content_type,
                                final_url=current_url,
                                fetched_at=response_seen_at,
                            )
                        length = response.headers.get("content-length")
                        if length:
                            try:
                                declared_length = int(length)
                            except ValueError as exc:
                                raise ArticlePageFetchError(
                                    "invalid_content_length",
                                    "Article response declared an invalid content length.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                ) from exc
                            if declared_length < 0 or declared_length > self.settings.article_max_response_bytes:
                                raise ArticlePageFetchError(
                                    "response_too_large",
                                    "Article response exceeds the configured size limit.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                )

                        chunks: list[bytes] = []
                        actual_size = 0
                        async for chunk in response.aiter_bytes():
                            actual_size += len(chunk)
                            if actual_size > self.settings.article_max_response_bytes:
                                raise ArticlePageFetchError(
                                    "response_too_large",
                                    "Article response exceeds the configured size limit.",
                                    http_status=response.status_code,
                                    content_type=content_type,
                                    final_url=current_url,
                                    fetched_at=response_seen_at,
                                )
                            chunks.append(chunk)
                        return ArticlePageFetchResult(
                            http_status=response.status_code,
                            content=b"".join(chunks),
                            content_type=content_type,
                            final_url=current_url,
                            fetched_at=_now(),
                        )
        except ArticlePageFetchError:
            raise
        except httpx.TimeoutException as exc:
            raise ArticlePageFetchError(
                "fetch_timeout",
                "Article request timed out.",
                retryable=True,
                http_status=observed_status,
                content_type=observed_type,
                final_url=observed_url,
                fetched_at=response_seen_at,
            ) from exc
        except httpx.RequestError as exc:
            raise ArticlePageFetchError(
                "fetch_failed",
                "Article request failed before a usable response was received.",
                retryable=True,
                http_status=observed_status,
                content_type=observed_type,
                final_url=observed_url,
                fetched_at=response_seen_at,
                details={"error_type": type(exc).__name__},
            ) from exc
        raise ArticlePageFetchError(
            "fetch_failed", "Article request ended without a response.", retryable=True
        )

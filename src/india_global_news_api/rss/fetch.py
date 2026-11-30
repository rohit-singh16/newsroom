from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
import httpcore
from httpcore._backends.auto import AutoBackend
from httpcore._backends.base import AsyncNetworkBackend, AsyncNetworkStream

from india_global_news_api.core.config import Settings

logger = logging.getLogger("india_global_news_api.rss.fetch")
REDIRECT_CODES = {301, 302, 303, 307, 308}
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home", ".lan")
SAFE_FEED_TYPES = {
    "application/atom+xml",
    "application/rdf+xml",
    "application/rss+xml",
    "application/xml",
    "text/xml",
}
MAX_URL_LENGTH = 8_192


class SafeFetchError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, object] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class FetchResult:
    status: str
    http_status: int
    content: bytes
    content_type: str | None
    etag: str | None
    last_modified: str | None
    final_url: str


Resolver = Callable[[str, int], Awaitable[list[str]]]


class _DnsPinningBackend(AsyncNetworkBackend):
    """Connect to the prevalidated IP while retaining HTTP Host and TLS SNI."""

    def __init__(self) -> None:
        self._delegate = AutoBackend()
        self._pins: dict[str, str] = {}

    def set_pin(self, host: str, address: str) -> None:
        self._pins[host.casefold()] = address

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> AsyncNetworkStream:
        address = self._pins.get(host.casefold())
        if address is None:
            raise httpcore.ConnectError("No validated address is pinned for this feed host.")
        return await self._delegate.connect_tcp(
            address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options=None
    ) -> AsyncNetworkStream:
        raise httpcore.ConnectError("Unix domain sockets are not allowed for RSS polling.")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class _DnsPinnedHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport that pins the socket destination to the checked DNS result."""

    def __init__(self) -> None:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=0)
        super().__init__(trust_env=False, limits=limits)
        self._dns_backend = _DnsPinningBackend()
        # HTTPX's supported transport interface is retained; only httpcore's
        # network backend changes the address used for the TCP connection.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=1,
            max_keepalive_connections=0,
            retries=0,
            network_backend=self._dns_backend,
        )

    def pin(self, host: str, address: str) -> None:
        self._dns_backend.set_pin(host, address)


def _check_global_address(value: str) -> None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise SafeFetchError("unsafe_destination", "URL resolved to an invalid IP address.") from exc
    if not address.is_global:
        raise SafeFetchError(
            "unsafe_destination",
            "URL resolved to a non-public or reserved IP address.",
            details={"address_family": address.version},
        )


async def resolve_public_addresses(host: str, port: int) -> list[str]:
    try:
        loop = asyncio.get_running_loop()
        results = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, asyncio.TimeoutError) as exc:
        raise SafeFetchError(
            "dns_resolution_failed", "Could not safely resolve the feed host.", retryable=True
        ) from exc
    addresses = list(dict.fromkeys(result[4][0] for result in results))
    if not addresses:
        raise SafeFetchError(
            "dns_resolution_failed", "Feed host resolved to no addresses.", retryable=True
        )
    for address in addresses:
        _check_global_address(address)
    return addresses


def validate_url_syntax(url: str) -> tuple[str, int]:
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
        raise SafeFetchError("unsafe_url", "Feed URL is missing or exceeds the configured length limit.")
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.casefold()
        host = parsed.hostname
        explicit_port = parsed.port
        port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SafeFetchError("unsafe_url", "Feed URL is malformed.") from exc
    if scheme not in {"http", "https"} or not host:
        raise SafeFetchError("unsafe_url", "Only absolute HTTP and HTTPS feed URLs are allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise SafeFetchError("unsafe_url", "URL credentials are not allowed.")
    if (scheme, port) not in {("http", 80), ("https", 443)}:
        raise SafeFetchError("unsafe_url", "Feed URL uses a non-standard web port.")
    try:
        normalized_host = host.rstrip(".").encode("idna").decode("ascii").casefold()
    except UnicodeError as exc:
        raise SafeFetchError("unsafe_url", "Feed hostname is invalid.") from exc
    if not normalized_host:
        raise SafeFetchError("unsafe_url", "Feed hostname is invalid.")
    if normalized_host in {"localhost", "metadata.google.internal"} or normalized_host.endswith(
        BLOCKED_SUFFIXES
    ):
        raise SafeFetchError("unsafe_destination", "Local and metadata hostnames are blocked.")
    try:
        literal_address = ipaddress.ip_address(normalized_host)
    except ValueError:
        pass
    else:
        _check_global_address(str(literal_address))
    return normalized_host, port


def _safe_header(headers: httpx.Headers, name: str) -> str | None:
    value = headers.get(name)
    if value is None or len(value) > 1_000 or "\r" in value or "\n" in value:
        return None
    return value


class RssHttpFetcher:
    """Bounded HTTPX client with explicit redirect and destination checks."""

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

    async def fetch(
        self,
        feed_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        current_url = feed_url
        headers = {
            "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, */*;q=0.1",
            "Accept-Encoding": "identity",
            "User-Agent": self.settings.rss_user_agent,
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        timeout = httpx.Timeout(
            connect=self.settings.rss_connect_timeout_seconds,
            read=self.settings.rss_read_timeout_seconds,
            write=self.settings.rss_read_timeout_seconds,
            pool=self.settings.rss_connect_timeout_seconds,
        )
        transport = self.transport or _DnsPinnedHTTPTransport()
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                for redirect_count in range(self.settings.rss_max_redirects + 1):
                    host, port = validate_url_syntax(current_url)
                    try:
                        addresses = await asyncio.wait_for(
                            self.resolver(host, port),
                            timeout=self.settings.rss_connect_timeout_seconds,
                        )
                    except asyncio.TimeoutError as exc:
                        raise SafeFetchError(
                            "dns_resolution_timeout",
                            "Feed host DNS resolution timed out.",
                            retryable=True,
                        ) from exc
                    if not addresses:
                        raise SafeFetchError(
                            "dns_resolution_failed", "Feed host resolved to no addresses.", retryable=True
                        )
                    for address in addresses:
                        _check_global_address(address)
                    if isinstance(transport, _DnsPinnedHTTPTransport):
                        transport.pin(host, addresses[0])
                    async with client.stream("GET", current_url, headers=headers) as response:
                        if response.status_code in REDIRECT_CODES:
                            location = response.headers.get("location")
                            if not location:
                                raise SafeFetchError(
                                    "redirect_without_location",
                                    "Feed endpoint returned a redirect without a location.",
                                )
                            if redirect_count >= self.settings.rss_max_redirects:
                                raise SafeFetchError(
                                    "redirect_limit_exceeded", "Feed redirect limit was exceeded."
                                )
                            next_url = urljoin(current_url, location)
                            if (
                                urlsplit(current_url).scheme.casefold() == "https"
                                and urlsplit(next_url).scheme.casefold() == "http"
                            ):
                                raise SafeFetchError(
                                    "redirect_downgrade", "HTTPS-to-HTTP redirects are blocked."
                                )
                            current_url = next_url
                            continue

                        if response.status_code == 304:
                            return FetchResult(
                                status="not_modified",
                                http_status=304,
                                content=b"",
                                content_type=response.headers.get("content-type"),
                                etag=_safe_header(response.headers, "etag"),
                                last_modified=_safe_header(response.headers, "last-modified"),
                                final_url=current_url,
                            )
                        if response.status_code == 204:
                            return FetchResult(
                                status="no_content",
                                http_status=204,
                                content=b"",
                                content_type=response.headers.get("content-type"),
                                etag=_safe_header(response.headers, "etag"),
                                last_modified=_safe_header(response.headers, "last-modified"),
                                final_url=current_url,
                            )
                        if response.status_code != 200:
                            raise SafeFetchError(
                                "http_status_error",
                                f"Feed endpoint returned HTTP {response.status_code}.",
                                retryable=response.status_code >= 500 or response.status_code == 429,
                                details={"http_status": response.status_code},
                            )

                        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
                        if content_type == "text/html":
                            raise SafeFetchError(
                                "unexpected_content_type",
                                "Feed endpoint returned HTML instead of an RSS or Atom response.",
                            )
                        content_encoding = response.headers.get("content-encoding", "").strip().casefold()
                        if content_encoding not in {"", "identity"}:
                            raise SafeFetchError(
                                "compressed_response_not_allowed",
                                "Compressed RSS responses are disabled to bound decompression risk.",
                            )
                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                declared_length = int(content_length)
                            except ValueError:
                                declared_length = 0
                            if declared_length > self.settings.rss_max_response_bytes:
                                raise SafeFetchError(
                                    "response_too_large", "Feed response exceeds the configured size limit."
                                )

                        chunks: list[bytes] = []
                        actual_bytes = 0
                        async for chunk in response.aiter_bytes():
                            actual_bytes += len(chunk)
                            if actual_bytes > self.settings.rss_max_response_bytes:
                                raise SafeFetchError(
                                    "response_too_large",
                                    "Feed response exceeds the configured size limit.",
                                )
                            chunks.append(chunk)
                        if content_type and content_type not in SAFE_FEED_TYPES:
                            logger.warning(
                                "rss_unusual_content_type",
                                extra={"content_type": content_type, "host": host},
                            )
                        return FetchResult(
                            status="body",
                            http_status=200,
                            content=b"".join(chunks),
                            content_type=content_type or None,
                            etag=_safe_header(response.headers, "etag"),
                            last_modified=_safe_header(response.headers, "last-modified"),
                            final_url=current_url,
                        )
        except SafeFetchError:
            raise
        except httpx.TimeoutException as exc:
            raise SafeFetchError(
                "fetch_timeout", "Feed request timed out.", retryable=True
            ) from exc
        except httpx.RequestError as exc:
            raise SafeFetchError(
                "fetch_failed",
                "Feed request failed before a usable response was received.",
                retryable=True,
                details={"error_type": type(exc).__name__},
            ) from exc
        raise SafeFetchError("fetch_failed", "Feed request ended without a response.", retryable=True)

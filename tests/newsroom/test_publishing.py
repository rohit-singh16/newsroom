from __future__ import annotations

from uuid import uuid4

import pytest

from india_global_news_api.newsroom.publishing import (
    LocalDemoPublisher,
    LocalReaderPublisher,
    PublicationPackage,
    PublisherError,
    PublisherUnavailable,
    RecordingPublisher,
    get_publisher_adapter,
    publish_with_retry,
    publisher_status,
)


class RetryableFailure(PublisherError):
    retryable = True


class FlakyPublisher(RecordingPublisher):
    def __init__(self, failures: int, *, retryable: bool = True) -> None:
        super().__init__()
        self.remaining_failures = failures
        self.error_type = RetryableFailure if retryable else PublisherError

    async def publish(self, session, package):
        if self.remaining_failures:
            self.remaining_failures -= 1
            raise self.error_type("temporary destination failure")
        return await super().publish(session, package)


def _package() -> PublicationPackage:
    return PublicationPackage(
        draft_version_id=uuid4(),
        revision_id=uuid4(),
        title="RBI holds the policy rate",
        markdown="A verified article body.",
        sector_slug="finance-banking",
        attribution=[{"publisher": "Reserve Bank of India", "url": "https://example.test/rbi"}],
        publisher_identity="local-editor",
        base_url="http://127.0.0.1:8000",
    )


@pytest.mark.asyncio
async def test_default_adapter_refuses_and_reports_local_reader_destination() -> None:
    adapter = get_publisher_adapter()
    status = adapter.status()
    assert status["available"] is False
    assert status["current_destination"] == "local_reader"
    assert "No external publisher" in status["reason"]

    with pytest.raises(PublisherUnavailable):
        await adapter.publish(None, _package())


def test_publisher_status_matches_dashboard_contract() -> None:
    status = publisher_status()
    assert set(status) == {"destination", "available", "reason", "current_destination"}
    assert status["destination"] == "unconfigured"


@pytest.mark.asyncio
async def test_recording_adapter_implements_the_boundary_without_network() -> None:
    adapter = RecordingPublisher()
    package = _package()
    receipt = await adapter.publish(None, package)

    assert adapter.calls == [package]
    assert receipt.status == "published"
    assert receipt.receipt.startswith("recording:")
    assert receipt.url == ""


@pytest.mark.asyncio
async def test_retryable_failure_is_retried_within_the_bound() -> None:
    adapter = FlakyPublisher(failures=2)
    record = await publish_with_retry(adapter, None, _package(), attempts=3)

    assert record.status == "published"
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_retry_exhaustion_raises_and_stops() -> None:
    adapter = FlakyPublisher(failures=5)
    with pytest.raises(RetryableFailure):
        await publish_with_retry(adapter, None, _package(), attempts=3)
    assert len(adapter.calls) == 0
    assert adapter.remaining_failures == 2


@pytest.mark.asyncio
async def test_non_retryable_failure_is_not_retried() -> None:
    adapter = FlakyPublisher(failures=3, retryable=False)
    with pytest.raises(PublisherError):
        await publish_with_retry(adapter, None, _package(), attempts=3)
    assert adapter.remaining_failures == 2


def test_local_adapters_report_available_and_preserve_destinations() -> None:
    reader = LocalReaderPublisher()
    demo = LocalDemoPublisher()
    assert reader.status()["available"] is True
    assert reader.destination == "reader_platform" and reader.is_local_demo is False
    assert demo.destination == "local_demo" and demo.is_local_demo is True
    assert demo.identity_override == "India Global News (local demo)"


def test_unknown_external_adapter_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown publisher adapter"):
        get_publisher_adapter("wordpress")

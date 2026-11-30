from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class SourcePolicyView(Protocol):
    enabled: bool
    permission_status: str
    environment_scope: str


class ArticleExtractionPolicyView(SourcePolicyView, Protocol):
    article_extraction_permission_status: str


@dataclass(frozen=True, slots=True)
class PollAuthorization:
    allowed: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractionAuthorization:
    allowed: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RSSAIUseAuthorization:
    allowed: bool
    reasons: tuple[str, ...] = ()


def authorize_source_poll(source: SourcePolicyView, app_env: str) -> PollAuthorization:
    """Allow only enabled, locally scoped candidates or approved sources."""

    reasons = source_poll_blockers(source, app_env)
    return PollAuthorization(not reasons, reasons[0] if reasons else None)


def source_poll_blockers(source: SourcePolicyView, app_env: str) -> tuple[str, ...]:
    """Return every current poll-policy blocker for operator-facing diagnostics."""

    reasons: list[str] = []
    if not source.enabled:
        reasons.append("source_disabled")
    if source.permission_status not in {"development_testing_only", "approved"}:
        reasons.append("source_permission_not_approved")
    if source.environment_scope not in {"local", "any"}:
        reasons.append("source_environment_not_allowed")
    if app_env != "local":
        reasons.append("live_poll_requires_local_environment")
    if source.permission_status == "development_testing_only" and source.environment_scope != "local":
        reasons.append("development_candidate_requires_local_scope")
    return tuple(dict.fromkeys(reasons))


def authorize_article_extraction(
    source: ArticleExtractionPolicyView, app_env: str
) -> ExtractionAuthorization:
    """Require explicit article-page permission in addition to feed permission."""

    if not source.enabled:
        return ExtractionAuthorization(False, "source_disabled")
    if source.permission_status not in {"development_testing_only", "approved"}:
        return ExtractionAuthorization(False, "source_permission_not_approved")
    if source.article_extraction_permission_status != "approved":
        return ExtractionAuthorization(False, "article_extraction_permission_not_approved")
    if source.permission_status == "development_testing_only":
        if app_env != "local" or source.environment_scope != "local":
            return ExtractionAuthorization(False, "development_candidate_requires_local_scope")
    elif source.environment_scope not in {"any", app_env}:
        return ExtractionAuthorization(False, "source_environment_not_allowed")
    return ExtractionAuthorization(True)


def authorize_rss_ai_use(observation: object, app_env: str) -> RSSAIUseAuthorization:
    """Apply the existing retained-RSS AI eligibility rules to one observation."""
    reasons: list[str] = []
    if app_env != "local":
        reasons.append("ai_requires_local_environment")
    if not getattr(observation, "enabled", False):
        reasons.append("source_disabled")
    if getattr(observation, "environment_scope", None) != "local":
        reasons.append("source_environment_not_local")
    if getattr(observation, "permission_status", None) not in {"approved", "development_testing_only"}:
        reasons.append("source_permission_not_approved")
    if getattr(observation, "source_type", None) not in {"official_press_release_feed", "newsroom_rss"}:
        reasons.append("source_type_not_supported")
    if getattr(observation, "duplicate_of_id", None) is not None:
        reasons.append("duplicate_observation")
    if not getattr(observation, "processing_eligible", False):
        reasons.append("rss_processing_ineligible")
    if getattr(observation, "age_policy_status", None) != "within_maximum_age":
        reasons.append("rss_age_ineligible")
    published_at = getattr(observation, "published_at", None)
    if not isinstance(published_at, datetime) or published_at.tzinfo is None or published_at.utcoffset() is None:
        reasons.append("published_at_not_timezone_aware")
    return RSSAIUseAuthorization(not reasons, tuple(reasons))

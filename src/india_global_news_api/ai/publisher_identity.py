"""Explicit publisher ownership identity and independence assessment.

The source directory records feed ownership domains, not evidence that two
publishers are independent organizations. No organization is verified by
default. A verified entry must carry a reviewer-facing verification reference
before it can count toward the three-organization generation gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Protocol
from urllib.parse import urlsplit

from india_global_news_api.rss.source_directory import SOURCE_DIRECTORY

MINIMUM_VERIFIED_ORGANIZATIONS = 3

_KNOWN_ORGANIZATION_DOMAINS = {
    "rbi.org.in": "Reserve Bank of India",
    "economictimes.indiatimes.com": "Economic Times",
    "thehindubusinessline.com": "The Hindu BusinessLine",
    "livemint.com": "Mint",
    "finextra.com": "Finextra",
    "wealthmanagement.com": "WealthManagement.com",
    "insurancejournal.com": "Insurance Journal",
    "bankingdive.com": "Banking Dive",
}
_VERIFICATION_STATUSES = frozenset({"verified", "unverified", "rejected"})


class _FeedObservation(Protocol):
    feed_url: str


@dataclass(frozen=True, slots=True)
class PublisherOrganization:
    key: str
    display_name: str
    domains: tuple[str, ...]
    verification_status: str = "unverified"
    verification_reference: str | None = None

    def __post_init__(self) -> None:
        if not self.key or not self.key.strip():
            raise ValueError("A publisher organization key is required.")
        if not self.display_name or not self.display_name.strip():
            raise ValueError("A publisher organization display name is required.")
        if not self.domains or any(not domain.strip() for domain in self.domains):
            raise ValueError("A publisher organization must have at least one domain.")
        if self.verification_status not in _VERIFICATION_STATUSES:
            raise ValueError(
                f"Unsupported publisher verification status {self.verification_status!r}."
            )
        if self.verification_status == "verified" and not (
            self.verification_reference and self.verification_reference.strip()
        ):
            raise ValueError(
                "A verified publisher organization requires an explicit verification reference."
            )


@dataclass(frozen=True, slots=True)
class PublisherIndependenceAssessment:
    status: str
    verified_organizations: tuple[PublisherOrganization, ...]
    unverified_organizations: tuple[str, ...]
    unknown_feed_urls: tuple[str, ...]
    reasons: tuple[str, ...]
    minimum_required: int = MINIMUM_VERIFIED_ORGANIZATIONS

    @property
    def passed(self) -> bool:
        return (
            self.status == "verified"
            and len(self.verified_organizations) >= self.minimum_required
            and not self.unverified_organizations
            and not self.unknown_feed_urls
        )

    @property
    def verified_organization_count(self) -> int:
        return len(self.verified_organizations)

    def snapshot(self) -> dict[str, object]:
        return {
            "status": self.status,
            "minimum_required": self.minimum_required,
            "verified_organization_count": self.verified_organization_count,
            "verified_organizations": [
                {
                    "key": organization.key,
                    "display_name": organization.display_name,
                    "verification_reference": organization.verification_reference,
                }
                for organization in self.verified_organizations
            ],
            "unverified_organizations": list(self.unverified_organizations),
            "unknown_feed_urls": list(self.unknown_feed_urls),
            "reasons": list(self.reasons),
        }


class PublisherIndependenceRegistry:
    """Resolve feed URLs to explicitly reviewed publisher organizations."""

    def __init__(self, organizations: Iterable[PublisherOrganization] = ()) -> None:
        by_domain: dict[str, PublisherOrganization] = {}
        ordered = tuple(organizations)
        for organization in ordered:
            for domain in organization.domains:
                normalized = _normalize_domain(domain)
                existing = by_domain.get(normalized)
                if existing is not None and existing.key != organization.key:
                    raise ValueError(
                        f"Publisher domain {normalized!r} is assigned to more than one organization."
                    )
                by_domain[normalized] = organization
        self._organizations = tuple(
            sorted({organization.key: organization for organization in ordered}.values(), key=lambda item: item.key)
        )
        self._by_domain = {
            domain: by_domain[domain]
            for domain in sorted(by_domain, key=lambda item: (len(item), item), reverse=True)
        }

    @property
    def organizations(self) -> tuple[PublisherOrganization, ...]:
        return self._organizations

    def organization_for_feed_url(self, feed_url: str | None) -> PublisherOrganization | None:
        host = _host_from_url(feed_url)
        if host is None:
            return None
        for domain, organization in self._by_domain.items():
            if host == domain or host.endswith(f".{domain}"):
                return organization
        return None

    def assess(self, observations: Iterable[_FeedObservation]) -> PublisherIndependenceAssessment:
        verified: dict[str, PublisherOrganization] = {}
        unverified: set[str] = set()
        unknown: set[str] = set()
        for observation in observations:
            feed_url = getattr(observation, "feed_url", None)
            organization = self.organization_for_feed_url(feed_url)
            if organization is None:
                unknown.add(_host_from_url(feed_url) or "missing_feed_url")
                continue
            if organization.verification_status == "verified":
                verified[organization.key] = organization
            else:
                unverified.add(organization.key)

        reasons: list[str] = []
        reasons.extend(f"publisher_organization_unknown:{value}" for value in sorted(unknown))
        reasons.extend(
            f"publisher_organization_not_verified:{value}" for value in sorted(unverified)
        )
        if len(verified) < MINIMUM_VERIFIED_ORGANIZATIONS:
            reasons.append(
                "verified_publisher_organizations_below_minimum:"
                f"{len(verified)}<{MINIMUM_VERIFIED_ORGANIZATIONS}"
            )

        status = (
            "verified"
            if len(verified) >= MINIMUM_VERIFIED_ORGANIZATIONS
            and not unverified
            and not unknown
            else "insufficient"
        )
        return PublisherIndependenceAssessment(
            status=status,
            verified_organizations=tuple(verified[key] for key in sorted(verified)),
            unverified_organizations=tuple(sorted(unverified)),
            unknown_feed_urls=tuple(sorted(unknown)),
            reasons=tuple(reasons),
        )


def build_default_publisher_independence_registry() -> PublisherIndependenceRegistry:
    """Build the directory-backed registry without granting any verification."""

    organizations: dict[str, PublisherOrganization] = {}
    for assignment in SOURCE_DIRECTORY.assignments:
        site = assignment.metadata.get("site")
        host = _host_from_url(site if isinstance(site, str) and site else assignment.feed_url)
        if host is None:
            continue
        domain = _canonical_organization_domain(host)
        if domain in organizations:
            continue
        display_name = _KNOWN_ORGANIZATION_DOMAINS.get(
            domain, assignment.publisher.split(" - ", 1)[0].strip()
        )
        organizations[domain] = PublisherOrganization(
            key=domain,
            display_name=display_name,
            domains=(domain,),
            verification_status="unverified",
            verification_reference=None,
        )
    return PublisherIndependenceRegistry(organizations.values())


def _canonical_organization_domain(host: str) -> str:
    for domain in sorted(_KNOWN_ORGANIZATION_DOMAINS, key=len, reverse=True):
        if host == domain or host.endswith(f".{domain}"):
            return domain
    return host


def _normalize_domain(value: str) -> str:
    host = _host_from_url(value if "://" in value else f"https://{value}")
    if host is None:
        raise ValueError(f"Invalid publisher domain {value!r}.")
    return _canonical_organization_domain(host)


def _host_from_url(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip() or any(character.isspace() for character in value):
        return None
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return None
    if not host:
        return None
    normalized = host.casefold().rstrip(".")
    return normalized[4:] if normalized.startswith("www.") else normalized


DEFAULT_PUBLISHER_INDEPENDENCE_REGISTRY = build_default_publisher_independence_registry()

"""Publisher organizations and the independence rule.

An RSS feed URL is NOT a publisher. Feeds and sub-domains of one organization share one
`publisher_key`; brands under one ownership group collapse further; unknown ownership is
never assumed independent when `require_verified_ownership` is on (the default).
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

INDEPENDENT_ORG_TYPES = frozenset({"publisher", "trade_press"})
PRIMARY_SOURCE_TYPES = frozenset({"government", "regulator", "association"})

_SECOND_LEVEL = frozenset(
    {"co.in", "gov.in", "org.in", "nic.in", "net.in", "ac.in", "res.in", "co.uk", "org.uk",
     "gov.uk", "ac.uk", "com.au", "co.nz", "co.za", "com.sg", "com.cn", "com.br"}
)
# Restrictive types win when feeds of one organization disagree.
_TYPE_PRIORITY = ("aggregator", "regulator", "government", "association", "publisher", "trade_press")
_KIND_TO_TYPE = {
    "publisher": "publisher",
    "trade-press": "trade_press",
    "government": "government",
    "regulator": "regulator",
    "association": "association",
    "aggregator": "aggregator",
}

# Candidate ownership groups from general knowledge. Status is only ever 'likely';
# an administrator must verify before an organization counts as independent.
KNOWN_GROUPS: dict[str, tuple[str, str]] = {
    "indiatimes.com": ("times-group", "Times Group (Bennett, Coleman & Co.): Economic Times, Times of India and verticals."),
    "thehindu.com": ("the-hindu-group", "The Hindu Group (Kasturi & Sons)."),
    "thehindubusinessline.com": ("the-hindu-group", "The Hindu Group (Kasturi & Sons)."),
    "hindustantimes.com": ("ht-media", "HT Media."),
    "livemint.com": ("ht-media", "HT Media (Mint)."),
    "indianexpress.com": ("express-group", "Indian Express Group."),
    "financialexpress.com": ("express-group", "Indian Express Group."),
    "moneycontrol.com": ("network18", "Network18."),
    "news18.com": ("network18", "Network18."),
    "cnbctv18.com": ("network18", "Network18."),
    "firstpost.com": ("network18", "Network18."),
    "indiatoday.in": ("india-today-group", "India Today Group."),
    "businesstoday.in": ("india-today-group", "India Today Group."),
    "zeebiz.com": ("zee-media", "Zee Media group."),
    "dnaindia.com": ("zee-media", "Zee Media group."),
}


def registrable_domain(host: str) -> str:
    host = (host or "").lower().strip(".").removeprefix("www.")
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def publisher_key_for(site_or_url: str) -> tuple[str, str]:
    """Return (publisher_key, registrable_domain). Times Group brands keep separate masthead keys."""
    host = urlsplit(site_or_url if "//" in site_or_url else f"//{site_or_url}").hostname or ""
    domain = registrable_domain(host)
    if domain == "indiatimes.com":
        labels = host.lower().removeprefix("www.").split(".")
        brand = labels[-3] if len(labels) >= 3 else "indiatimes"
        return f"{brand}.indiatimes.com", domain
    return domain, domain


@dataclass(frozen=True)
class OrgSpec:
    key: str
    display_name: str
    org_type: str
    registrable_domain: str
    ownership_group: str | None
    ownership_status: str
    notes: str | None


def org_type_for(kinds: set[str]) -> str:
    types = {_KIND_TO_TYPE.get(kind, "publisher") for kind in kinds}
    for candidate in _TYPE_PRIORITY:
        if candidate in types:
            return candidate
    return "publisher"


def build_org_spec(site: str, kinds: set[str], publisher_name: str) -> OrgSpec:
    key, domain = publisher_key_for(site)
    group, note = KNOWN_GROUPS.get(domain, (None, None))
    display = publisher_name.split(" - ")[0].strip() or key
    return OrgSpec(
        key=key,
        display_name=display[:250],
        org_type=org_type_for(kinds),
        registrable_domain=domain,
        ownership_group=group,
        ownership_status="likely" if group else "unverified",
        notes=f"Candidate group from general knowledge, not verified: {note}" if note else None,
    )


@dataclass(frozen=True)
class OrgView:
    key: str
    org_type: str
    ownership_group: str | None
    ownership_status: str
    display_name: str = ""


@dataclass(frozen=True)
class IndependenceResult:
    independent_count: int
    required: int
    qualifying_groups: tuple[str, ...]
    excluded: tuple[dict[str, str], ...]

    @property
    def meets_requirement(self) -> bool:
        return self.independent_count >= self.required


def evaluate_independence(
    orgs: list[OrgView | None], *, required: int, require_verified: bool
) -> IndependenceResult:
    """Count distinct ownership groups among qualifying organizations; report every exclusion."""
    groups: dict[str, str] = {}
    excluded: list[dict[str, str]] = []
    seen_excluded: set[tuple[str, str]] = set()

    def exclude(key: str, reason: str) -> None:
        if (key, reason) not in seen_excluded:
            seen_excluded.add((key, reason))
            excluded.append({"publisher_key": key, "reason": reason})

    for org in orgs:
        if org is None:
            exclude("unknown", "source has no publisher organization")
            continue
        if org.org_type in PRIMARY_SOURCE_TYPES:
            exclude(org.key, f"{org.org_type} feed is a primary source, not independent corroboration")
        elif org.org_type == "aggregator":
            exclude(org.key, "aggregators never count as independent publishers")
        elif require_verified and org.ownership_status != "verified":
            exclude(org.key, "ownership not verified by an administrator")
        else:
            groups.setdefault(org.ownership_group or org.key, org.key)
    return IndependenceResult(len(groups), required, tuple(sorted(groups)), tuple(excluded))

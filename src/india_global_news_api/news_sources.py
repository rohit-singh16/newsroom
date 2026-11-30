from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
from typing import Any, Protocol
from xml.etree import ElementTree
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True, slots=True)
class SourceRightsRecord:
    provider: str
    url: str
    sector_coverage: tuple[str, ...]
    access_method: str
    cost_status: str
    commercial_use_status: str
    content_retrieval_permission: str
    content_retention_permission: str
    attribution_requirements: str
    policy_url: str
    status: str
    status_reason: str


@dataclass(frozen=True, slots=True)
class DiscoveryArticle:
    title: str
    url: str
    publisher: str
    seen_at: str | None
    language: str | None
    country: str | None


@dataclass(frozen=True, slots=True)
class PermittedSourceEvidence:
    provider: str
    publisher: str
    title: str
    url: str
    published_at: str | None
    license: str
    retrieval_method: str
    text: str
    attribution: str


@dataclass(frozen=True, slots=True)
class ProviderSearchDiagnostics:
    query: str
    result_count: int
    accepted_evidence_count: int
    rejected_license_count: int = 0
    query_performed: bool = True
    license_classifications: dict[str, int] = field(default_factory=dict)


class PermissionedEvidenceAdapter(Protocol):
    async def search(
        self, query: str, *, limit: int = 5
    ) -> list[PermittedSourceEvidence]: ...


SPECIALIST_SECTORS = (
    "technology",
    "sports",
    "education",
    "pharmaceuticals-healthcare",
    "automotive",
)

SOURCE_RIGHTS_REGISTRY = (
    SourceRightsRecord(
        provider="GDELT Project DOC API",
        url="https://api.gdeltproject.org/api/v2/doc/doc",
        sector_coverage=SPECIALIST_SECTORS,
        access_method="On-demand JSON metadata search",
        cost_status="free",
        commercial_use_status="permitted with GDELT attribution",
        content_retrieval_permission="Publisher article text is not licensed by GDELT",
        content_retention_permission="Publisher article text is not licensed by GDELT",
        attribution_requirements="Attribute discovery metadata to the GDELT Project",
        policy_url="https://www.gdeltproject.org/data.html",
        status="active",
        status_reason=(
            "Metadata-only discovery. A result cannot be sent to generation unless it "
            "matches an independently retained, eligible RSS observation."
        ),
    ),
    SourceRightsRecord(
        provider="Press Information Bureau",
        url="https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3&reg=3",
        sector_coverage=("government-public-policy",),
        access_method="Existing official RSS registration",
        cost_status="free",
        commercial_use_status="pending broader rights review",
        content_retrieval_permission="RSS metadata only under existing local-test restriction",
        content_retention_permission="RSS metadata only under existing local-test restriction",
        attribution_requirements="Prominent PIB attribution; exclude third-party material",
        policy_url="https://www.pib.gov.in/ContentPage.aspx?lang=2&menuid=20&reg=48",
        status="disabled",
        status_reason="Existing candidate remains local-development-only; no schedule or permission change.",
    ),
    SourceRightsRecord(
        provider="openFDA",
        url="https://api.fda.gov/",
        sector_coverage=("pharmaceuticals-healthcare",),
        access_method="On-demand official Drug Enforcement API",
        cost_status="free",
        commercial_use_status="CC0 per supplied source policy; exceptions require review",
        content_retrieval_permission="Structured enforcement fields only; third-party text excluded",
        content_retention_permission="CC0 structured evidence may be retained by reference and hash",
        attribution_requirements="Preserve FDA and dataset attribution",
        policy_url="https://open.fda.gov/terms/",
        status="active",
        status_reason=(
            "Drug Enforcement records only; third-party narrative fields are excluded and "
            "the FDA warning that records do not track current recall lifecycle is retained."
        ),
    ),
    SourceRightsRecord(
        provider="PubMed Central Open Access",
        url="https://www.ncbi.nlm.nih.gov/pmc/tools/openftlist/",
        sector_coverage=("pharmaceuticals-healthcare",),
        access_method="E-utilities search and PMC OAI-PMH metadata/full-text APIs",
        cost_status="free",
        commercial_use_status="varies by article license",
        content_retrieval_permission="Full text retrieved only after an allowlisted per-article licence check",
        content_retention_permission="Text used transiently for generation; only metadata and hashes persisted",
        attribution_requirements="Follow the individual article license",
        policy_url="https://www.ncbi.nlm.nih.gov/pmc/tools/openftlist/",
        status="active",
        status_reason=(
            "Discovery is limited to PMC Open Access articles; full text is withheld unless "
            "the article declares a commercial-use-compatible CC BY or CC0 licence."
        ),
    ),
    SourceRightsRecord(
        provider="Open Government Data India",
        url="https://www.data.gov.in/",
        sector_coverage=SPECIALIST_SECTORS,
        access_method="Dataset-specific API or download (adapter not connected)",
        cost_status="free",
        commercial_use_status="varies by dataset license",
        content_retrieval_permission="dataset license review required",
        content_retention_permission="dataset license review required",
        attribution_requirements="Dataset-specific attribution",
        policy_url="https://www.data.gov.in/ogpl",
        status="pending",
        status_reason="No dataset-specific license or attribution validation is implemented.",
    ),
)


class GdeltDiscoveryError(RuntimeError):
    """GDELT metadata search failed or returned an invalid response."""


class GdeltDocDiscovery:
    """On-demand GDELT metadata search; never retrieves publisher article pages."""

    endpoint = "https://api.gdeltproject.org/api/v2/doc/doc"
    maximum_response_bytes = 2_000_000

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 12.0,
    ) -> None:
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def search(self, query: str, *, limit: int = 25) -> list[DiscoveryArticle]:
        clean_query = query.strip()
        if not clean_query or len(clean_query) > 200:
            raise ValueError("Search topic must contain 1 to 200 characters.")
        if not 1 <= limit <= 50:
            raise ValueError("Search result limit must be between 1 and 50.")

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds),
                trust_env=False,
                transport=self._transport,
            ) as client:
                async with client.stream(
                    "GET",
                    self.endpoint,
                    params={
                        "query": clean_query,
                        "mode": "ArtList",
                        "format": "json",
                        "maxrecords": limit,
                        "sort": "datedesc",
                    },
                ) as response:
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > self.maximum_response_bytes:
                            raise GdeltDiscoveryError(
                                "GDELT metadata response exceeded the 2 MB safety limit."
                            )
                        content.extend(chunk)
                payload: Any = json.loads(content)
        except (httpx.HTTPError, ValueError) as error:
            raise GdeltDiscoveryError(
                f"GDELT metadata search failed ({type(error).__name__})."
            ) from error

        if not isinstance(payload, dict) or not isinstance(payload.get("articles"), list):
            raise GdeltDiscoveryError("GDELT returned an unexpected metadata response.")

        results: list[DiscoveryArticle] = []
        for row in payload["articles"][:limit]:
            if not isinstance(row, dict):
                continue
            title = row.get("title")
            url = row.get("url")
            if not isinstance(title, str) or not title.strip() or len(title) > 1_000:
                continue
            if not isinstance(url, str) or not _is_public_http_url(url):
                continue
            domain = row.get("domain")
            publisher = domain.strip() if isinstance(domain, str) and domain.strip() else urlsplit(url).hostname
            if not publisher:
                continue
            results.append(
                DiscoveryArticle(
                    title=title.strip(),
                    url=url,
                    publisher=publisher,
                    seen_at=_parse_gdelt_date(row.get("seendate")),
                    language=_optional_text(row.get("language")),
                    country=_optional_text(row.get("sourcecountry")),
                )
            )
        return results


class SourceProviderError(RuntimeError):
    """A permitted source API failed or returned an invalid response."""


class OpenFDAEnforcementAdapter:
    """Fetch structured, public-domain recall facts without copying firm narratives."""

    endpoint = "https://api.fda.gov/drug/enforcement.json"
    provider = "openFDA Drug Enforcement"
    maximum_response_bytes = 1_000_000

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def search(self, query: str, *, limit: int = 5) -> list[PermittedSourceEvidence]:
        evidence, _ = await self.search_with_diagnostics(query, limit=limit)
        return evidence

    async def search_with_diagnostics(
        self, query: str, *, limit: int = 5
    ) -> tuple[list[PermittedSourceEvidence], ProviderSearchDiagnostics]:
        clean_query = query.strip()
        if not clean_query or len(clean_query) > 160 or not 1 <= limit <= 10:
            raise ValueError("openFDA search requires a topic up to 160 characters and limit 1-10.")
        product_term = _openfda_product_keyword(clean_query)
        search_query = f"product_description:{product_term}"
        try:
            payload = await _bounded_json_get(
                self.endpoint,
                {"search": search_query, "limit": limit, "sort": "report_date:desc"},
                transport=self._transport,
                timeout_seconds=self._timeout_seconds,
                maximum_response_bytes=self.maximum_response_bytes,
                allow_404=True,
            )
        except SourceProviderError:
            raise
        except Exception as error:
            raise SourceProviderError(
                f"openFDA search failed ({type(error).__name__})."
            ) from error
        records = payload.get("results")
        if not isinstance(records, list):
            return [], ProviderSearchDiagnostics(search_query, 0, 0)

        evidence: list[PermittedSourceEvidence] = []
        for record in records[:limit]:
            if not isinstance(record, dict):
                continue
            firm = _optional_text(record.get("recalling_firm"))
            product = _optional_text(record.get("product_description"))
            event_id = _optional_text(record.get("recall_number"))
            initiation_date = _optional_text(record.get("recall_initiation_date"))
            report_date = _optional_text(record.get("report_date"))
            classification = _optional_text(record.get("classification"))
            current_status = _optional_text(record.get("status"))
            if not firm or not product or not event_id:
                continue
            # Avoid narrative fields submitted by firms; use only normalized structured facts.
            title = f"FDA enforcement record {event_id}: {product[:180]}"
            parts = [
                f"FDA enforcement record {event_id}.",
                f"Recalling firm: {firm}.",
                f"Product: {product[:500]}.",
            ]
            if initiation_date:
                parts.append(f"Recall initiation date recorded by FDA: {initiation_date}.")
            if report_date:
                parts.append(f"FDA report date: {report_date}.")
            if current_status:
                parts.append(f"Current FDA record status: {current_status}.")
            if classification:
                parts.append(f"FDA recall classification: {classification}.")
            evidence.append(
                PermittedSourceEvidence(
                    provider=self.provider,
                    publisher="U.S. Food and Drug Administration",
                    title=title,
                    url=f"https://api.fda.gov/drug/enforcement.json?search=recall_number:%22{event_id}%22",
                    published_at=_parse_openfda_date(report_date),
                    license="CC0 1.0; structured Drug Enforcement fields only",
                    retrieval_method="openFDA Drug Enforcement API JSON; no publisher page",
                    text=" ".join(parts),
                    attribution="Data provided by the U.S. Food and Drug Administration (openFDA).",
                )
            )
        return evidence, ProviderSearchDiagnostics(search_query, len(records), len(evidence))


class PubMedCentralOpenAccessAdapter:
    """Search PMC OA metadata, check each licence, then retrieve only reusable full text."""

    search_endpoint = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    oai_endpoint = "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/"
    provider = "PubMed Central Open Access"
    maximum_response_bytes = 2_000_000

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 12.0,
    ) -> None:
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def search(self, query: str, *, limit: int = 3) -> list[PermittedSourceEvidence]:
        evidence, _ = await self.search_with_diagnostics(query, limit=limit)
        return evidence

    async def search_with_diagnostics(
        self, query: str, *, limit: int = 3
    ) -> tuple[list[PermittedSourceEvidence], ProviderSearchDiagnostics]:
        clean_query = query.strip()
        if not clean_query or len(clean_query) > 160 or not 1 <= limit <= 5:
            raise ValueError("PMC search requires a topic up to 160 characters and limit 1-5.")
        try:
            terms = _pmc_search_terms(clean_query)
            if not terms:
                raise ValueError("PMC search topic contains no searchable words.")
            safe_term = " OR ".join(f'"{term}"[Title/Abstract]' for term in terms)
            search_term = f"({safe_term}) AND open access[filter]"
            candidate_limit = min(max(limit * 5, 10), 25)
            search_payload = await _bounded_json_get(
                self.search_endpoint,
                {
                    "db": "pmc",
                    "term": search_term,
                    "retmode": "json",
                    "retmax": candidate_limit,
                },
                transport=self._transport,
                timeout_seconds=self._timeout_seconds,
                maximum_response_bytes=250_000,
            )
            ids = search_payload.get("esearchresult", {}).get("idlist", [])
            if not isinstance(ids, list):
                raise SourceProviderError("PMC returned an unexpected E-utilities search response.")
            results: list[PermittedSourceEvidence] = []
            rejected_license_count = 0
            license_classifications: dict[str, int] = {}
            for value in ids[:candidate_limit]:
                pmcid = _pmc_numeric_id(value)
                if pmcid is None:
                    continue
                metadata = await self._get_record(pmcid, "pmc_fm")
                license_name, license_url = _pmc_license(metadata)
                accepted = _commercial_cc_license(license_name, license_url)
                classification = _pmc_license_classification(
                    license_name,
                    license_url,
                    accepted,
                )
                license_classifications[classification] = (
                    license_classifications.get(classification, 0) + 1
                )
                if accepted is None:
                    rejected_license_count += 1
                    continue
                article_xml = await self._get_record(pmcid, "pmc")
                parsed = _parse_pmc_article(article_xml)
                if parsed is None:
                    continue
                title, publisher, published_at, text = parsed
                if len(text) < 200:
                    continue
                results.append(
                    PermittedSourceEvidence(
                        provider=self.provider,
                        publisher=publisher or "PubMed Central Open Access",
                        title=title,
                        url=f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid}/",
                        published_at=published_at,
                        license=accepted,
                        retrieval_method="NCBI E-utilities search then PMC OAI-PMH full-text XML after licence validation",
                        text=text[:12_000],
                        attribution=f"{title}; retrieved from PubMed Central Open Access under {accepted}.",
                    )
                )
                if len(results) >= limit:
                    break
            return results, ProviderSearchDiagnostics(
                search_term,
                len(ids),
                len(results),
                rejected_license_count,
                license_classifications=license_classifications,
            )
        except SourceProviderError:
            raise
        except (httpx.HTTPError, ValueError, ElementTree.ParseError) as error:
            raise SourceProviderError(
                f"PubMed Central search failed ({type(error).__name__})."
            ) from error

    async def _get_record(self, pmcid: str, metadata_prefix: str) -> ElementTree.Element:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds),
                trust_env=False,
                transport=self._transport,
                headers={"User-Agent": "IndiaGlobalNews/0.1 (on-demand source research)"},
            ) as client:
                async with client.stream(
                    "GET",
                    self.oai_endpoint,
                    params={
                        "verb": "GetRecord",
                        "identifier": f"oai:pubmedcentral.nih.gov:{pmcid}",
                        "metadataPrefix": metadata_prefix,
                    },
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > self.maximum_response_bytes:
                            raise SourceProviderError("PMC record exceeded the 2 MB response safety limit.")
                        body.extend(chunk)
            root = ElementTree.fromstring(body)
        except SourceProviderError:
            raise
        except (httpx.HTTPError, ElementTree.ParseError) as error:
            raise SourceProviderError(
                f"PMC record retrieval failed ({type(error).__name__})."
            ) from error
        if root.find(".//{*}error") is not None or root.find(".//{*}record") is None:
            raise SourceProviderError("PMC returned no record for the requested identifier.")
        return root


class OpenGovernmentDataIndiaAdapter:
    """Dataset-scoped API client; inert unless a reviewed licence and key are supplied."""

    endpoint = "https://api.data.gov.in/resource"
    provider = "Open Government Data India"
    permitted_licence = "Open Government Data License - India"

    def __init__(
        self,
        *,
        resource_id: str | None,
        api_key: str | None,
        licence: str | None,
        attribution: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._resource_id = resource_id
        self._api_key = api_key
        self._licence = licence
        self._attribution = attribution
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def search(self, query: str, *, limit: int = 5) -> list[PermittedSourceEvidence]:
        evidence, _ = await self.search_with_diagnostics(query, limit=limit)
        return evidence

    async def search_with_diagnostics(
        self, query: str, *, limit: int = 5
    ) -> tuple[list[PermittedSourceEvidence], ProviderSearchDiagnostics]:
        if (
            not self._resource_id
            or not self._api_key
            or self._licence != self.permitted_licence
            or not self._attribution
        ):
            return [], ProviderSearchDiagnostics(
                "Not configured: reviewed resource, licence, attribution, and API key required",
                0,
                0,
                query_performed=False,
            )
        if not query.strip() or not 1 <= limit <= 10:
            raise ValueError("OGD India search requires a topic and limit 1-10.")
        # A registered resource ID plus its reviewed licence are required; the
        # dataset catalogue does not provide a uniform machine-verifiable licence field.
        try:
            payload = await _bounded_json_get(
                f"{self.endpoint}/{self._resource_id}",
                {
                    "api-key": self._api_key,
                    "format": "json",
                    "limit": limit,
                },
                transport=self._transport,
                timeout_seconds=self._timeout_seconds,
                maximum_response_bytes=1_000_000,
            )
        except SourceProviderError:
            raise
        except Exception as error:
            raise SourceProviderError(
                f"Open Government Data India API failed ({type(error).__name__})."
            ) from error
        records = payload.get("records")
        if not isinstance(records, list):
            raise SourceProviderError("Open Government Data India returned no records array.")
        output: list[PermittedSourceEvidence] = []
        for index, row in enumerate(records[:limit]):
            if not isinstance(row, dict):
                continue
            fields = [
                f"{key}: {value}"
                for key, value in row.items()
                if isinstance(key, str)
                and isinstance(value, (str, int, float))
                and str(value).strip()
            ]
            if not fields:
                continue
            output.append(
                PermittedSourceEvidence(
                    provider=self.provider,
                    publisher="Open Government Data India",
                    title=f"Open Government Data India dataset record {index + 1}",
                    url=f"https://data.gov.in/resource/{self._resource_id}",
                    published_at=None,
                    license=self.permitted_licence,
                    retrieval_method="Dataset-specific data.gov.in API; reviewed resource licence required",
                    text="; ".join(fields)[:4_000],
                    attribution=self._attribution,
                )
            )
        return output, ProviderSearchDiagnostics(
            query.strip(),
            len(records),
            len(output),
        )


async def _bounded_json_get(
    url: str,
    params: dict[str, object],
    *,
    transport: httpx.AsyncBaseTransport | None,
    timeout_seconds: float,
    maximum_response_bytes: int,
    allow_404: bool = False,
) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            trust_env=False,
            transport=transport,
            headers={"User-Agent": "IndiaGlobalNews/0.1 (on-demand source research)"},
        ) as client:
            async with client.stream("GET", url, params=params) as response:
                if allow_404 and response.status_code == 404:
                    return {}
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > maximum_response_bytes:
                        raise SourceProviderError("Provider response exceeded the configured safety limit.")
                    content.extend(chunk)
        payload = json.loads(content)
    except SourceProviderError:
        raise
    except (httpx.HTTPError, ValueError) as error:
        raise SourceProviderError(
            f"Provider request failed ({type(error).__name__})."
        ) from error
    if not isinstance(payload, dict):
        raise SourceProviderError("Provider returned an unexpected JSON response.")
    return payload


def _parse_openfda_date(value: str | None) -> str | None:
    if value is None or re.fullmatch(r"\d{8}", value) is None:
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


_OPENFDA_NON_PRODUCT_TERMS = {
    "about", "action", "actions", "and", "are", "can", "concern", "concerns",
    "could", "current", "drug", "drugs", "enforcement", "fda", "find", "for", "from",
    "have", "health", "how", "information", "in", "latest", "looking", "me",
    "need", "news", "of", "on", "pharmaceutical", "pharmaceuticals", "please",
    "product", "products", "recent", "recall", "recalls", "safety", "the",
    "their", "today", "what", "with", "you",
}


def _openfda_product_keyword(query: str) -> str:
    terms = re.findall(r"[A-Za-z][A-Za-z0-9-]{1,39}", query)
    product_terms = [
        term.casefold()
        for term in terms
        if term.casefold() not in _OPENFDA_NON_PRODUCT_TERMS
    ]
    return product_terms[0] if product_terms else "drug"


_PMC_STOPWORDS = {
    "about", "action", "actions", "after", "among", "and", "article", "articles",
    "based", "care", "current", "during", "enforcement", "fda", "from", "health",
    "into", "news", "recall", "recalls", "safety", "study", "studies", "that",
    "the", "their", "this", "through", "using", "with",
}
_PMC_SYNONYMS = {
    "aspirin": ("aspirin", "acetylsalicylic"),
    "acetaminophen": ("acetaminophen", "paracetamol"),
    "paracetamol": ("paracetamol", "acetaminophen"),
    "cancer": ("cancer", "neoplasm"),
    "diabetes": ("diabetes", "diabetic"),
    "pharmaceutical": ("pharmaceutical", "drug"),
    "pharmaceuticals": ("pharmaceutical", "drug"),
    "medicine": ("medicine", "drug"),
    "medication": ("medication", "drug"),
    "medications": ("medication", "drug"),
    "drug": ("drug", "medication"),
    "drugs": ("drug", "medication"),
}


def _pmc_search_terms(query: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{1,39}", query.casefold())
    terms: list[str] = []
    for token in tokens:
        if token in _PMC_STOPWORDS:
            continue
        for term in _PMC_SYNONYMS.get(token, (token,)):
            if term not in terms:
                terms.append(term)
            if len(terms) >= 8:
                return terms
    if not terms:
        return ["drug", "pharmaceutical"]
    return terms


def _pmc_numeric_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:PMC)?(\d+)", value.strip(), flags=re.IGNORECASE)
    return match.group(1) if match else None


def _pmc_license(root: ElementTree.Element) -> tuple[str | None, str | None]:
    license_element = (
        root
        if root.tag.rsplit("}", 1)[-1].lower() == "license"
        else root.find(".//{*}license")
    )
    if license_element is None:
        return None, None
    url = next(
        (
            value
            for key, value in license_element.attrib.items()
            if key.rsplit("}", 1)[-1].lower() in {"href", "license"}
        ),
        None,
    )
    text_value = " ".join(
        value.strip() for value in license_element.itertext() if value.strip()
    )
    if url is None:
        match = re.search(
            r"https?://(?:www\.)?creativecommons\.org/"
            r"(?:licenses/(?:by|by-nc|by-nd|by-nc-nd)/[0-9.]+|publicdomain/zero/[0-9.]+)"
            r"(?:/)?",
            text_value,
            flags=re.IGNORECASE,
        )
        url = match.group(0) if match else None
    return text_value or None, url


def _commercial_cc_license(name: str | None, url: str | None) -> str | None:
    values = " ".join(value for value in (url, name) if value).strip().lower()
    normalized = values.replace("http://", "https://")
    if re.search(
        r"(?:creativecommons\.org/publicdomain/zero/1\.0(?:/|$)|\bcc0(?:\s+1\.0)?\b)",
        normalized,
    ):
        return "CC0 1.0"
    match = re.search(
        r"creativecommons\.org/licenses/by/(2\.0|2\.1|3\.0|4\.0)(?:/|$)",
        normalized,
    )
    if match and match.group(1) in {"2.0", "2.1", "3.0", "4.0"}:
        return f"CC BY {match.group(1)}"
    if re.search(r"\bcc\s+by\s+(2\.0|2\.1|3\.0|4\.0)\b", normalized):
        version = re.search(r"\bcc\s+by\s+(2\.0|2\.1|3\.0|4\.0)\b", normalized)
        return f"CC BY {version.group(1)}" if version else None
    return None


def _pmc_license_classification(
    name: str | None,
    url: str | None,
    accepted: str | None,
) -> str:
    if accepted is not None:
        return accepted
    normalized = " ".join(value for value in (url, name) if value).lower()
    if re.search(r"creativecommons\.org/publicdomain/zero/1\.0", normalized) or re.search(
        r"\bcc0(?:\s+1\.0)?\b", normalized
    ):
        return "CC0 1.0 (unrecognized form)"
    match = re.search(
        r"creativecommons\.org/licenses/(by-nc-nd|by-nc|by-nd)/([0-9.]+)",
        normalized,
    )
    if match:
        kind = match.group(1).upper().replace("-", "-")
        return f"CC {kind} {match.group(2)}"
    if "license" not in normalized and "licence" not in normalized and not normalized.strip():
        return "unknown"
    return "unapproved or unknown"


def _parse_pmc_article(
    root: ElementTree.Element,
) -> tuple[str, str | None, str | None, str] | None:
    article = root.find(".//{*}article")
    if article is None:
        return None
    title = " ".join(
        value.strip()
        for value in article.findall(".//{*}article-title")[0].itertext()
        if value.strip()
    ) if article.findall(".//{*}article-title") else ""
    if not title:
        return None
    journal = article.find(".//{*}journal-title")
    publisher = " ".join(journal.itertext()).strip() if journal is not None else None
    date_parts = {
        child.tag.rsplit("}", 1)[-1]: (child.text or "").strip()
        for child in article.findall(".//{*}pub-date")[0]
    } if article.findall(".//{*}pub-date") else {}
    date_value = None
    year, month, day = date_parts.get("year"), date_parts.get("month", "01"), date_parts.get("day", "01")
    if re.fullmatch(r"\d{4}", year) and re.fullmatch(r"\d{1,2}", month) and re.fullmatch(r"\d{1,2}", day):
        try:
            date_value = datetime(int(year), int(month), int(day), tzinfo=timezone.utc).isoformat()
        except ValueError:
            date_value = None
    sections = article.findall(".//{*}abstract") + article.findall(".//{*}body")
    text = " ".join(
        re.sub(r"\s+", " ", value).strip()
        for section in sections
        for value in section.itertext()
        if value.strip()
    )
    return title[:500], publisher[:250] if publisher else None, date_value, text


def _is_public_http_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        return (
            parts.scheme.lower() in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
        )
    except ValueError:
        return False


def _optional_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_gdelt_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").isoformat() + "+00:00"
    except ValueError:
        return None

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_serializer


@dataclass(frozen=True)
class RSSFieldEvidence:
    id: UUID
    field_name: str
    value: str
    value_sha256: str
    source_provider: str | None = None
    publisher: str | None = None
    source_url: str | None = None
    source_published_at: datetime | None = None
    license: str | None = None
    retrieval_method: str | None = None
    # Appended to preserve the original positional constructor argument order.
    source_id: UUID | None = None
    rss_item_id: UUID | None = None


@dataclass(frozen=True)
class RSSBriefContext:
    rss_item_id: UUID
    source_id: UUID
    source_name: str
    source_type: str
    feed_url: str
    terms_url: str | None
    permission_status: str
    environment_scope: str
    enabled: bool
    source_tags: tuple[str, ...]
    language: str | None
    country: str | None
    sector: str | None
    category: str | None
    reliability_tier: str | None
    polling_interval_minutes: int | None
    maximum_article_age_days: int | None
    mapping_reference: str | None
    health_status: str
    headline: str | None
    summary: str | None
    item_url: str | None
    guid: str | None
    duplicate_of_id: UUID | None
    age_policy_status: str
    processing_eligible: bool
    published_at: datetime | None
    fetched_at: datetime
    evidence: tuple[RSSFieldEvidence, ...]

    @classmethod
    def build(cls, **values) -> RSSBriefContext:
        import hashlib

        values.setdefault("feed_url", "")
        values.setdefault("terms_url", None)
        values.setdefault("reliability_tier", None)
        values.setdefault("polling_interval_minutes", None)
        values.setdefault("maximum_article_age_days", None)
        values.setdefault("mapping_reference", None)
        values.setdefault("health_status", "unknown")
        values.setdefault("duplicate_of_id", None)
        values.setdefault("age_policy_status", "unknown")
        values.setdefault("processing_eligible", False)
        evidence: list[RSSFieldEvidence] = []
        for field_name in ("headline", "summary"):
            value = values.get(field_name)
            if isinstance(value, str) and value.strip():
                evidence.append(
                    RSSFieldEvidence(
                        id=uuid4(),
                        field_name=field_name,
                        value=value,
                        value_sha256=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                        source_id=values["source_id"],
                        rss_item_id=values["rss_item_id"],
                        publisher=values["source_name"],
                        source_url=values.get("item_url"),
                        source_published_at=values.get("published_at"),
                    )
                )
        values["evidence"] = tuple(evidence)
        values["source_tags"] = tuple(values.get("source_tags") or ())
        return cls(**values)

    def source_snapshot(self) -> dict[str, object]:
        return {
            "rss_item_id": str(self.rss_item_id),
            "source_id": str(self.source_id),
            "source_name": self.source_name,
            "source_type": self.source_type,
            "feed_url": self.feed_url,
            "terms_url": self.terms_url,
            "permission_status": self.permission_status,
            "environment_scope": self.environment_scope,
            "enabled": self.enabled,
            "source_tags": list(self.source_tags),
            "language": self.language,
            "country": self.country,
            "sector": self.sector,
            "category": self.category,
            "reliability_tier": self.reliability_tier,
            "polling_interval_minutes": self.polling_interval_minutes,
            "maximum_article_age_days": self.maximum_article_age_days,
            "mapping_reference": self.mapping_reference,
            "health_status": self.health_status,
            "duplicate_of_id": str(self.duplicate_of_id) if self.duplicate_of_id else None,
            "age_policy_status": self.age_policy_status,
            "processing_eligible": self.processing_eligible,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "fetched_at": self.fetched_at.isoformat(),
            "evidence": [
                {
                    "id": str(item.id),
                    "field_name": item.field_name,
                    "value_sha256": item.value_sha256,
                }
                for item in self.evidence
            ],
        }

    def model_evidence(self, maximum_characters: int) -> dict[str, str]:
        remaining = maximum_characters
        selected: dict[str, str] = {}
        # Headline is prioritized; summary is truncated only at the configured cap.
        for evidence in self.evidence:
            if remaining <= 0:
                break
            excerpt = evidence.value[:remaining]
            if excerpt:
                selected[evidence.field_name] = excerpt
                remaining -= len(excerpt)
        return selected


@dataclass(frozen=True)
class MultiSourceRSSContext:
    """Data contract for several retained RSS observations; construction is not authorization.

    Repository and workflow policy must authorize every selected observation before this
    context is sent to a model. Evidence remains a flat sequence so repeated field names
    from different observations cannot overwrite one another.
    """

    context_id: UUID
    observations: tuple[RSSBriefContext, ...]
    story_cluster_id: UUID | None = None
    anchor_rss_item_id: UUID | None = None
    membership_references: tuple[MultiSourceMembershipReference, ...] = ()
    excluded_observations: tuple[MultiSourceExcludedObservation, ...] = ()

    def __post_init__(self) -> None:
        import hashlib

        if not isinstance(self.context_id, UUID):
            raise ValueError("A multi-source RSS context requires a UUID context ID.")
        if not isinstance(self.observations, (tuple, list)):
            raise ValueError("Multi-source observations must be supplied as a tuple or list.")
        try:
            observations = tuple(
                _snapshot_rss_observation(observation)
                for observation in self.observations
            )
        except TypeError as error:
            raise ValueError("Multi-source observations must be an iterable of RSS observations.") from error
        object.__setattr__(self, "observations", observations)
        if not isinstance(self.membership_references, (tuple, list)):
            raise ValueError("Multi-source membership references must be a tuple or list.")
        if not isinstance(self.excluded_observations, (tuple, list)):
            raise ValueError("Multi-source exclusions must be a tuple or list.")
        memberships = tuple(self.membership_references)
        excluded = tuple(self.excluded_observations)
        if any(type(item) is not MultiSourceMembershipReference for item in memberships):
            raise ValueError("Multi-source membership references are malformed.")
        if any(type(item) is not MultiSourceExcludedObservation for item in excluded):
            raise ValueError("Multi-source exclusion records are malformed.")
        object.__setattr__(self, "membership_references", memberships)
        object.__setattr__(self, "excluded_observations", excluded)
        if len(observations) < 2:
            raise ValueError("A multi-source RSS context requires at least two observations.")
        item_ids = tuple(observation.rss_item_id for observation in observations)
        if len(set(item_ids)) != len(item_ids):
            raise ValueError("A multi-source RSS context cannot repeat an RSS item.")
        if self.story_cluster_id is not None and not isinstance(self.story_cluster_id, UUID):
            raise ValueError("The story cluster ID must be a UUID or null.")
        if self.anchor_rss_item_id is not None:
            if not isinstance(self.anchor_rss_item_id, UUID) or self.anchor_rss_item_id not in item_ids:
                raise ValueError("The anchor RSS item must be one of the selected observations.")
        if memberships:
            membership_item_ids = tuple(item.rss_item_id for item in memberships)
            if len(set(membership_item_ids)) != len(membership_item_ids) or set(membership_item_ids) != set(item_ids):
                raise ValueError("Membership references must identify every selected observation exactly once.")
        excluded_ids = tuple(item.rss_item_id for item in excluded)
        if len(set(excluded_ids)) != len(excluded_ids) or set(excluded_ids) & set(item_ids):
            raise ValueError("Excluded observations must be unique and outside the selected context.")

        evidence = tuple(item for observation in observations for item in observation.evidence)
        evidence_ids = tuple(item.id for item in evidence)
        if len(set(evidence_ids)) != len(evidence_ids):
            raise ValueError("Evidence IDs must be unique within a multi-source context.")
        if not evidence:
            raise ValueError("A multi-source RSS context requires retained field evidence.")

        for observation in observations:
            if not isinstance(observation.source_name, str) or not observation.source_name.strip():
                raise ValueError("Each selected observation must retain its publisher name.")
            if not isinstance(observation.headline, str) or not observation.headline.strip():
                raise ValueError("Each selected observation must retain a non-empty headline.")
            if not isinstance(observation.summary, str) or not observation.summary.strip():
                raise ValueError("Each selected observation must retain a non-empty summary.")
            observation_fields = tuple(item.field_name for item in observation.evidence)
            if sorted(observation_fields) != ["headline", "summary"]:
                raise ValueError(
                    "Each selected observation must retain exactly one headline and one summary evidence record."
                )
            for item in observation.evidence:
                if item.value != getattr(observation, item.field_name):
                    raise ValueError("RSS evidence value must match its retained observation field.")
                if item.source_id != observation.source_id or item.rss_item_id != observation.rss_item_id:
                    raise ValueError("Evidence source and RSS item ownership must match its observation.")
                if item.publisher != observation.source_name:
                    raise ValueError("Evidence publisher must match its selected observation.")
                if item.source_url != observation.item_url:
                    raise ValueError("Evidence URL must match its selected RSS item.")
                if item.source_published_at != observation.published_at:
                    raise ValueError("Evidence publication date must match its selected observation.")
                expected_hash = hashlib.sha256(item.value.encode("utf-8")).hexdigest()
                if item.value_sha256 != expected_hash:
                    raise ValueError("Evidence hash must match its retained field value.")

    @property
    def evidence(self) -> tuple[RSSFieldEvidence, ...]:
        return tuple(item for observation in self.observations for item in observation.evidence)

    def selection_manifest(self) -> dict[str, object]:
        """Return deterministic server-side provenance for this immutable selection."""
        return {
            "context_id": str(self.context_id),
            "story_cluster_id": str(self.story_cluster_id) if self.story_cluster_id else None,
            "anchor_rss_item_id": str(self.anchor_rss_item_id) if self.anchor_rss_item_id else None,
            "observations": [item.source_snapshot() for item in self.observations],
            "memberships": [
                {
                    "membership_id": str(item.membership_id),
                    "rss_item_id": str(item.rss_item_id),
                    "accepted_decision_id": str(item.accepted_decision_id),
                    "joined_at": item.joined_at.isoformat(),
                }
                for item in sorted(self.membership_references, key=lambda ref: str(ref.rss_item_id))
            ],
            "excluded_observations": [
                {
                    "source_id": str(item.source_id),
                    "rss_item_id": str(item.rss_item_id),
                    "reasons": list(item.reasons),
                }
                for item in sorted(self.excluded_observations, key=lambda ref: str(ref.rss_item_id))
            ],
        }

    def selection_manifest_sha256(self) -> str:
        import hashlib
        import json

        encoded = json.dumps(
            self.selection_manifest(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def model_evidence_records(
        self,
        maximum_characters: int,
    ) -> tuple[RSSModelEvidenceRecord, ...]:
        """Return every record with explicit truncation state; never silently omit evidence."""

        records = self.evidence
        if not records:
            return ()
        if not isinstance(maximum_characters, int) or isinstance(maximum_characters, bool):
            raise ValueError("The evidence character limit must be an integer.")
        if maximum_characters < len(records):
            raise ValueError(
                "The evidence character limit is too small to represent every required evidence record."
            )
        remaining = maximum_characters
        selected: list[RSSModelEvidenceRecord] = []
        for index, item in enumerate(records):
            records_left = len(records) - index
            allowance = max(1, remaining // records_left)
            excerpt = item.value[:allowance]
            if not excerpt:
                raise ValueError("Required RSS evidence cannot be represented by an empty excerpt.")
            selected.append(
                RSSModelEvidenceRecord(
                    evidence=item,
                    value=excerpt,
                    truncated=len(excerpt) < len(item.value),
                    original_value_sha256=item.value_sha256,
                )
            )
            remaining -= len(excerpt)
        return tuple(selected)


@dataclass(frozen=True)
class RSSModelEvidenceRecord:
    evidence: RSSFieldEvidence
    value: str
    truncated: bool
    original_value_sha256: str


@dataclass(frozen=True)
class MultiSourceMembershipReference:
    membership_id: UUID
    rss_item_id: UUID
    accepted_decision_id: UUID
    joined_at: datetime

    def __post_init__(self) -> None:
        if not all(isinstance(item, UUID) for item in (self.membership_id, self.rss_item_id, self.accepted_decision_id)):
            raise ValueError("Cluster membership provenance requires UUID references.")
        if not isinstance(self.joined_at, datetime):
            raise ValueError("Cluster membership provenance requires a joined-at timestamp.")


@dataclass(frozen=True)
class MultiSourceExcludedObservation:
    source_id: UUID
    rss_item_id: UUID
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, UUID) or not isinstance(self.rss_item_id, UUID):
            raise ValueError("Excluded observation references require UUIDs.")
        reasons = tuple(self.reasons)
        if not reasons or any(not isinstance(reason, str) or not reason for reason in reasons):
            raise ValueError("Excluded observations require explicit reasons.")
        object.__setattr__(self, "reasons", tuple(sorted(set(reasons))))


def _snapshot_rss_observation(observation: RSSBriefContext) -> RSSBriefContext:
    """Copy and validate mutable collections at the multi-source trust boundary."""

    if type(observation) is not RSSBriefContext:
        raise ValueError("Multi-source context members must be RSSBriefContext observations.")
    if not isinstance(observation.source_tags, (tuple, list)) or any(
        not isinstance(tag, str) for tag in observation.source_tags
    ):
        raise ValueError("RSS observation source tags must be a collection of strings.")
    if not isinstance(observation.evidence, (tuple, list)):
        raise ValueError("RSS observation evidence must be a collection of RSSFieldEvidence records.")
    for field in fields(RSSBriefContext):
        if field.name in {"source_tags", "evidence"}:
            continue
        if not _is_immutable_contract_value(getattr(observation, field.name)):
            raise ValueError(f"RSS observation {field.name} must be immutable scalar data.")
    evidence: list[RSSFieldEvidence] = []
    for item in observation.evidence:
        if type(item) is not RSSFieldEvidence:
            raise ValueError("RSS observation evidence must contain RSSFieldEvidence records.")
        if (
            not isinstance(item.id, UUID)
            or not isinstance(item.field_name, str)
            or not isinstance(item.value, str)
            or not isinstance(item.value_sha256, str)
        ):
            raise ValueError("RSS evidence identity, field name, value and hash are malformed.")
        for name in ("source_provider", "publisher", "source_url", "license", "retrieval_method"):
            value = getattr(item, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"RSS evidence {name} must be text or null.")
        for name in ("source_id", "rss_item_id"):
            value = getattr(item, name)
            if value is not None and not isinstance(value, UUID):
                raise ValueError(f"RSS evidence {name} must be a UUID or null.")
        if item.source_published_at is not None and not isinstance(item.source_published_at, datetime):
            raise ValueError("RSS evidence publication date must be a datetime or null.")
        evidence.append(replace(item))

    if not isinstance(observation.source_name, str):
        raise ValueError("RSS observation publisher must be text.")
    if not isinstance(observation.rss_item_id, UUID) or not isinstance(observation.source_id, UUID):
        raise ValueError("RSS observation source and item IDs must be UUIDs.")
    if observation.headline is not None and not isinstance(observation.headline, str):
        raise ValueError("RSS observation headline must be text or null.")
    if observation.summary is not None and not isinstance(observation.summary, str):
        raise ValueError("RSS observation summary must be text or null.")
    if observation.item_url is not None and not isinstance(observation.item_url, str):
        raise ValueError("RSS observation URL must be text or null.")
    if observation.published_at is not None and not isinstance(observation.published_at, datetime):
        raise ValueError("RSS observation publication date must be a datetime or null.")
    return replace(
        observation,
        source_tags=tuple(observation.source_tags),
        evidence=tuple(evidence),
    )


def _is_immutable_contract_value(value: object) -> bool:
    if value is None or isinstance(value, (str, int, float, bool, UUID, datetime)):
        return True
    if isinstance(value, tuple):
        return all(_is_immutable_contract_value(item) for item in value)
    return False


def snapshot_multi_source_rss_context(context: MultiSourceRSSContext) -> MultiSourceRSSContext:
    """Build one detached, validated snapshot for authorization and provider use."""

    if type(context) is not MultiSourceRSSContext:
        raise ValueError("Expected a MultiSourceRSSContext.")
    return MultiSourceRSSContext(
        context_id=context.context_id,
        observations=context.observations,
        story_cluster_id=context.story_cluster_id,
        anchor_rss_item_id=context.anchor_rss_item_id,
        membership_references=context.membership_references,
        excluded_observations=context.excluded_observations,
    )


@dataclass(frozen=True)
class PermissionedSourceContext:
    """Transient, licence-checked provider material for an explicit on-demand run."""

    context_id: UUID
    topic: str
    evidence: tuple[RSSFieldEvidence, ...]
    source_name: str = "Permissioned provider evidence"
    source_type: str = "permissioned_provider_bundle"
    language: str | None = None
    country: str | None = None
    published_at: datetime | None = None
    rss_item_id: UUID | None = None

    def model_evidence(self, maximum_characters: int) -> dict[str, str]:
        remaining = maximum_characters
        selected: dict[str, str] = {}
        for field_name in ("headline", "summary"):
            lines: list[str] = []
            for item in self.evidence:
                if item.field_name != field_name or remaining <= 0:
                    continue
                label = (
                    f"[{item.source_provider or 'Source'}; {item.publisher or 'publisher unknown'}; "
                    f"date {item.source_published_at.isoformat() if item.source_published_at else 'unknown'}; "
                    f"licence {item.license or 'unknown'}]"
                )
                value = f"{label}\n{item.value}"
                excerpt = value[:remaining]
                if excerpt:
                    lines.append(excerpt)
                    remaining -= len(excerpt)
            if lines:
                selected[field_name] = "\n\n".join(lines)
        return selected


class ProposedClaim(BaseModel):
    text: str = Field(min_length=8, max_length=700)
    evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    evidence_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=12)
    attribution_kind: Literal[
        "official_statement", "newsroom_reporting", "attributed_statement", "inference"
    ]

    @model_serializer(mode="wrap")
    def serialize_without_absent_evidence_ids(self, handler):
        value = handler(self)
        if self.evidence_ids is None:
            value.pop("evidence_ids", None)
        return value


class EvidenceAnalysis(BaseModel):
    useful_for_brief: bool
    rationale: str = Field(min_length=1, max_length=1_000)
    claims: list[ProposedClaim] = Field(default_factory=list, max_length=8)
    limitations: list[str] = Field(default_factory=list, max_length=8)


class DraftWriting(BaseModel):
    claims: list[ProposedClaim] = Field(default_factory=list, max_length=8)


class ClaimCheck(BaseModel):
    claim_index: int = Field(ge=0, le=7)
    status: Literal["supported", "unsupported", "uncertain"]
    rationale: str = Field(min_length=1, max_length=1_000)


class EvidenceEditorialCheck(BaseModel):
    checks: list[ClaimCheck] = Field(default_factory=list, max_length=8)
    sensitive_content: bool = False
    unresolved_conflict: bool = False
    overall_rationale: str = Field(min_length=1, max_length=1_000)


class ArticleSection(BaseModel):
    heading: str = Field(min_length=3, max_length=120)
    text: str = Field(min_length=20, max_length=2_000)
    evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)


class ArticleClaim(BaseModel):
    text: str = Field(min_length=8, max_length=700)
    evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    attribution_kind: Literal[
        "official_statement", "newsroom_reporting", "attributed_statement", "inference"
    ]
    confidence: float = Field(ge=0.0, le=1.0)


class EvidenceReferencedArticleClaim(ArticleClaim):
    """Multi-source claim with exact evidence IDs and non-authoritative attribution."""

    evidence_ids: list[UUID] = Field(min_length=1, max_length=12)
    attribution_kind: Literal["inference"] = "inference"


class ArticleManufacturingOutput(BaseModel):
    """One bounded Qwen response; citations and source URLs are attached by the server."""

    headline: str = Field(min_length=10, max_length=240)
    headline_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    standfirst: str = Field(min_length=20, max_length=500)
    standfirst_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    opening: str = Field(min_length=30, max_length=1_200)
    opening_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    sections: list[ArticleSection] = Field(min_length=1, max_length=6)
    key_developments: list[ArticleClaim] = Field(default_factory=list, max_length=8)
    sector_impact: str = Field(min_length=20, max_length=1_200)
    sector_impact_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    analysis: str = Field(min_length=20, max_length=1_600)
    analysis_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    primary_sector: str = Field(min_length=2, max_length=80)
    secondary_sectors: list[str] = Field(default_factory=list, max_length=3)
    sector_confidence: float = Field(ge=0.0, le=1.0)
    sector_rationale: str = Field(min_length=10, max_length=800)
    sector_rationale_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)
    country_tags: list[str] = Field(default_factory=list, max_length=8)
    industry_tags: list[str] = Field(default_factory=list, max_length=12)
    claims: list[ArticleClaim] = Field(min_length=1, max_length=12)
    missing_information: list[str] = Field(default_factory=list, max_length=12)
    uncertainties: list[str] = Field(default_factory=list, max_length=12)
    risk_level: Literal["low", "moderate", "high", "critical"]
    seo_title: str = Field(min_length=10, max_length=90)
    meta_description: str = Field(min_length=40, max_length=220)
    seo_evidence_fields: list[Literal["headline", "summary"]] = Field(min_length=1, max_length=2)


class MultiSourceArticleManufacturingOutput(ArticleManufacturingOutput):
    """Structured output for multi-source runs with mandatory claim evidence IDs."""

    key_developments: list[EvidenceReferencedArticleClaim] = Field(
        default_factory=list,
        max_length=8,
    )
    claims: list[EvidenceReferencedArticleClaim] = Field(min_length=1, max_length=12)


class ResearchFinding(BaseModel):
    """One evidence-linked fact extracted by the Research Analyst agent."""

    text: str = Field(min_length=8, max_length=700)
    evidence_ids: list[UUID] = Field(min_length=1, max_length=12)
    confidence: float = Field(ge=0.0, le=1.0)


class ResearchAnalysisOutput(BaseModel):
    """Research notes for the Staff Writer; never a publication decision."""

    overview: str = Field(min_length=20, max_length=1_200)
    key_findings: list[ResearchFinding] = Field(min_length=1, max_length=12)
    source_disagreements: list[str] = Field(default_factory=list, max_length=8)
    missing_information: list[str] = Field(default_factory=list, max_length=12)
    evidence_limitations: list[str] = Field(default_factory=list, max_length=8)


class FactCheckIssue(BaseModel):
    """One issue raised by the Fact-Checking Copy Editor agent."""

    code: Literal[
        "unsupported_claim",
        "incorrect_figure",
        "incorrect_date",
        "entity_mismatch",
        "duplicate_content",
        "weak_evidence",
        "misleading_headline",
        "other",
    ]
    severity: Literal["info", "warning", "blocking"]
    detail: str = Field(min_length=8, max_length=1_000)
    claim_index: int | None = Field(default=None, ge=0, le=23)


class FactCheckOutput(BaseModel):
    """Fact-check report plus an optional evidence-linked corrected article."""

    verdict: Literal["pass", "needs_revision", "fail"]
    issues: list[FactCheckIssue] = Field(default_factory=list, max_length=20)
    copy_edit_notes: list[str] = Field(default_factory=list, max_length=12)
    corrected_article: MultiSourceArticleManufacturingOutput | None = None


@dataclass(frozen=True)
class FlowOutput:
    analysis: EvidenceAnalysis
    writing: DraftWriting | None
    editorial_check: EvidenceEditorialCheck | None
    article: ArticleManufacturingOutput | None = None
    fact_check: FactCheckOutput | None = None


@dataclass(frozen=True)
class WorkflowResult:
    run_id: UUID
    status: str

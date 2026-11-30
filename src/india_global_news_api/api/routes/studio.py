from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict
import hashlib
import hmac
import json
import logging
import re
import secrets
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.ai.local_demo import (
    RBI_DEMO_RSS_ITEM_ID,
    RBI_DEMO_WORKFLOW_NAME,
    LocalRbiDemoWorkflow,
    local_demo_settings,
)
from india_global_news_api.ai.sector_agents import (
    SECTOR_AGENT_PROFILES,
    SectorAgentProfile,
    UnknownSectorAgentProfile,
    get_sector_agent_profile,
    resolve_sector_agent_profile,
)
from india_global_news_api.ai.persistence import (
    MultiSourceSelectionError,
    SQLAlchemyAIWorkflowRepository,
    SQLAlchemyMultiSourceEligibilityAuthorizer,
)
from india_global_news_api.db.models import (
    AppSetting,
    ArticleCorrection,
    AIDraftClaim,
    AIDraftClaimEvidence,
    AIDraftVersion,
    AIEditorialFinding,
    AIWorkflowEvidence,
    AIWorkflowRun,
    AIWorkflowStep,
    ArticleIdentityObservation,
    ArticleQACheck,
    EditorialArticleRevision,
    EditorialEditorProfile,
    EditorialReviewDecision,
    NewsSource,
    NewsSourceSector,
    PollRun,
    PublishedArticle,
    PublishingAttempt,
    RSSItem,
    ReaderSectorPreference,
    ReaderAccount,
    SourceCandidateRequest,
    SourceError,
    Sector,
    StoryCluster,
    StoryClusterMembership,
    StoryClusterProposal,
    StoryCandidate,
)
from india_global_news_api.rss.fetch import RssHttpFetcher
from india_global_news_api.rss.discovery import SOURCE_DISCOVERY_CATALOGUE
from india_global_news_api.rss.source_directory import get_sector_rss_feed_assignments
from india_global_news_api.rss.directory_registry import (
    authorize_directory_source_collection,
    directory_blocker_messages,
    source_directory_onboarding_report,
)
from india_global_news_api.rss.service import (
    DirectoryCollectionBlockedError,
    poll_registered_source,
)
from india_global_news_api.stories.clustering import EvidenceReference
from india_global_news_api.stories.clusters import (
    ClusterCommandResult,
    ClusterDecisionConflict,
    ClusterDecisionError,
    SQLAlchemyStoryClusterStore,
    StoryClusterService,
)
from india_global_news_api.rss.dedupe import normalize_url
from india_global_news_api.newsroom.workflow_identity import CURRENT_WORKFLOW_NAME, is_local_demo_run, is_multisource_run
from india_global_news_api.newsroom.profiles import PROFILES as NEWSROOM_PROFILES
from india_global_news_api.newsroom.relevance import assess_sector_relevance
from india_global_news_api.newsroom.publishing import (
    LocalDemoPublisher,
    LocalReaderPublisher,
    PublicationPackage,
    publisher_status,
)
from india_global_news_api.news_sources import (
    GdeltDiscoveryError,
    GdeltDocDiscovery,
    SOURCE_RIGHTS_REGISTRY,
)
from india_global_news_api.taxonomy import (
    list_active_sectors,
    validate_sector_slugs,
)

api_router = APIRouter(prefix="/api/v1/studio", tags=["editorial-studio"])
logger = logging.getLogger("india_global_news_api.studio")
EDITOR_SESSION_COOKIE = "igen_editor_session"
EDITOR_CSRF_COOKIE = "igen_editor_csrf"
_APPROVAL_HASH_MARKER = re.compile(r"\n\[igen-approval-content-sha256-v1:([0-9a-f]{64})\]\Z")
_APPROVAL_HASH_MARKER_TEXT = "igen-approval-content-sha256-v1:"


def _editor_secret(request: Request) -> bytes:
    configured = request.app.state.settings.editorial_session_secret
    value = configured.get_secret_value() if configured else ""
    if len(value) < 32:
        raise HTTPException(status_code=503, detail="Local editor session secret is not configured")
    return value.encode("utf-8")


def _editor_password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return "pbkdf2_sha256$310000$" + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(digest).decode()


def _editor_password_matches(password: str, stored: str | None) -> bool:
    try:
        algorithm, rounds, salt64, expected64 = (stored or "").split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt64.encode())
        expected = base64.urlsafe_b64decode(expected64.encode())
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _editor_sign(payload: bytes, secret: bytes) -> bytes:
    return hmac.new(secret, payload, hashlib.sha256).digest()


def _ensure_local_editor_auth(request: Request) -> None:
    if request.app.state.settings.app_env != "local":
        raise HTTPException(status_code=404, detail="Not found")


def _encode_editor_session(payload: dict[str, Any], secret: bytes) -> str:
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=")
    signature = base64.urlsafe_b64encode(_editor_sign(body, secret)).rstrip(b"=")
    return (body + b"." + signature).decode()


def _editor_session_cookie(profile: EditorialEditorProfile, secret: bytes, settings: Any) -> tuple[str, str, int]:
    csrf = secrets.token_urlsafe(24)
    issued_at = int(datetime.now(timezone.utc).timestamp())
    max_age = int(settings.editorial_session_max_hours) * 3600
    payload = {
        "sub": str(profile.id), "iat": issued_at, "exp": issued_at + max_age,
        "last": issued_at, "sv": int(profile.session_generation or 0), "csrf": csrf,
    }
    return _encode_editor_session(payload, secret), csrf, max_age


def _editor_cookie_secure(request: Request) -> bool:
    return request.url.scheme == "https"


async def _editor_profile_from_session(request: Request) -> tuple[EditorialEditorProfile | None, str | None]:
    token = request.cookies.get(EDITOR_SESSION_COOKIE, "")
    try:
        body64, signature64 = token.split(".", 1)
        body = body64.encode()
        expected = base64.urlsafe_b64encode(_editor_sign(body, _editor_secret(request))).rstrip(b"=")
        if not hmac.compare_digest(expected, signature64.encode()):
            return None, None
        payload = json.loads(base64.urlsafe_b64decode(body + b"=" * (-len(body) % 4)))
        now = int(datetime.now(timezone.utc).timestamp())
        max_lifetime = int(request.app.state.settings.editorial_session_max_hours) * 3600
        idle_limit = int(request.app.state.settings.editorial_session_idle_minutes) * 60
        expires_at = int(payload["exp"])
        legacy_token = "iat" not in payload
        issued_at = int(payload.get("iat", expires_at - max_lifetime))
        last_activity = int(payload.get("last", now if legacy_token else issued_at))
        if (
            expires_at < now
            or issued_at > now + 60
            or expires_at - issued_at > max_lifetime
            or last_activity > now + 60
            or now - last_activity > idle_limit
        ):
            return None, None
        profile_id = UUID(payload["sub"])
        csrf = str(payload["csrf"])
        session_generation = int(payload.get("sv", 0))
    except (HTTPException, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None, None
    async with _session(request) as session:
        profile = await session.get(EditorialEditorProfile, profile_id)
        if (
            profile is None
            or profile.role != "editor"
            or profile.identity != request.app.state.settings.editorial_editor_identity
            or int(profile.session_generation or 0) != session_generation
        ):
            return None, None
        if legacy_token or now - last_activity >= 300:
            refreshed_payload = {
                "sub": str(profile.id), "iat": issued_at, "exp": expires_at, "last": now,
                "sv": int(profile.session_generation or 0), "csrf": csrf,
            }
            request.state.editor_session_cookie_refresh = {
                "token": _encode_editor_session(refreshed_payload, _editor_secret(request)),
                "csrf": csrf,
                "max_age": max(1, expires_at - now),
            }
        return profile, csrf


def _require_editor_csrf(request: Request, signed_csrf: str) -> None:
    cookie = request.cookies.get(EDITOR_CSRF_COOKIE, "")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not cookie or not supplied or not hmac.compare_digest(cookie, supplied) or not hmac.compare_digest(cookie, signed_csrf):
        raise HTTPException(status_code=403, detail="Editor CSRF token is missing or invalid")


async def _require_editor_session(request: Request, *, require_adult: bool) -> EditorialEditorProfile:
    profile, csrf = await _editor_profile_from_session(request)
    if profile is None or csrf is None:
        raise HTTPException(status_code=401, detail="Sign in with the configured local editor account")
    if require_adult and (profile.adult_eligibility_status != "self_declared_18_or_older" or profile.adult_declaration_at is None):
        raise HTTPException(status_code=403, detail="Complete the explicit editor 18+ self-declaration before opening records")
    request.state.editorial_identity = profile.identity
    request.state.editorial_csrf = csrf
    return profile


async def require_local_studio_access(
    request: Request,
    x_studio_token: str | None = Header(default=None, alias="X-Studio-Token"),
) -> None:
    settings = request.app.state.settings
    if settings.app_env != "local":
        raise HTTPException(status_code=404, detail="Not found")
    expected = (
        settings.editorial_read_token.get_secret_value()
        if settings.editorial_read_token is not None
        else ""
    )
    profile, _csrf = await _editor_profile_from_session(request)
    if profile is not None:
        if profile.adult_eligibility_status != "self_declared_18_or_older" or profile.adult_declaration_at is None:
            raise HTTPException(status_code=403, detail="Complete the explicit editor 18+ self-declaration before opening records")
        request.state.editorial_identity = profile.identity
        return
    if expected and x_studio_token and hmac.compare_digest(x_studio_token, expected):
        return
    raise HTTPException(status_code=401, detail="Sign in with the configured local editor account")


async def require_local_studio_write_token(
    request: Request,
    x_studio_token: str | None = Header(default=None, alias="X-Studio-Token"),
    x_studio_write_token: str | None = Header(default=None, alias="X-Studio-Write-Token"),
) -> None:
    await require_local_studio_access(request, x_studio_token)
    settings = request.app.state.settings
    expected = settings.editorial_write_token.get_secret_value() if settings.editorial_write_token else ""
    if not expected or not settings.editorial_editor_identity:
        raise HTTPException(status_code=503, detail="Local editor write access is not configured")
    if not x_studio_write_token or not hmac.compare_digest(x_studio_write_token, expected):
        raise HTTPException(status_code=401, detail="Invalid Editorial Studio write token")


async def require_local_studio_write(request: Request) -> None:
    profile, csrf = await _editor_profile_from_session(request)
    if profile is not None and csrf is not None:
        if profile.adult_eligibility_status != "self_declared_18_or_older" or profile.adult_declaration_at is None:
            raise HTTPException(status_code=403, detail="Complete the explicit editor 18+ self-declaration before editorial actions")
        _require_editor_csrf(request, csrf)
        request.state.editorial_identity = profile.identity
        return
    await require_local_studio_write_token(
        request,
        request.headers.get("X-Studio-Token"),
        request.headers.get("X-Studio-Write-Token"),
    )
    async with _session(request) as session:
        identity = request.app.state.settings.editorial_editor_identity
        profile = await session.scalar(select(EditorialEditorProfile).where(EditorialEditorProfile.identity == identity))
        if profile is None or profile.adult_eligibility_status != "self_declared_18_or_older" or profile.adult_declaration_at is None or profile.role != "editor":
            raise HTTPException(status_code=403, detail="Configured editor must complete the 18+ declaration before editorial actions")


async def require_local_demo_editor_write(request: Request) -> None:
    _ensure_local_editor_auth(request)
    if not request.app.state.settings.local_demo_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    profile = await _require_editor_session(request, require_adult=True)
    _require_editor_csrf(request, request.state.editorial_csrf)
    request.state.editorial_identity = profile.identity


async def require_authenticated_editor_write(request: Request) -> None:
    _ensure_local_editor_auth(request)
    profile = await _require_editor_session(request, require_adult=True)
    _require_editor_csrf(request, request.state.editorial_csrf)
    request.state.editorial_identity = profile.identity


class ArticleEdit(BaseModel):
    title: str = Field(min_length=5, max_length=300)
    markdown: str = Field(min_length=50, max_length=50_000)
    change_note: str = Field(min_length=3, max_length=500)


class ReviewBody(BaseModel):
    decision: str = Field(pattern="^(approve|hold|reject|return_for_revision)$")
    rationale: str = Field(min_length=5, max_length=2_000)


class SectorGenerationBody(BaseModel):
    sector_slug: str = Field(min_length=1, max_length=100)


class GenerateNewsNowBody(BaseModel):
    sector_slug: str = Field(min_length=1, max_length=100)
    topic: str | None = Field(default=None, max_length=200)
    rss_item_id: UUID | None = None


class FinanceMultiSourceGenerationBody(BaseModel):
    sector_slug: Literal["finance-banking"]


class ClusterEvidenceReferenceBody(BaseModel):
    rss_item_id: UUID
    field_name: Literal["headline", "summary", "published_at", "item_url", "guid"]


class ClusterProposalBody(BaseModel):
    rss_item_id: UUID
    reason: str = Field(min_length=3, max_length=2_000)
    target_cluster_id: UUID | None = None
    event_assessment_id: UUID | None = None
    evidence: list[ClusterEvidenceReferenceBody] = Field(min_length=1, max_length=20)


class ClusterDecisionBody(BaseModel):
    reason: str = Field(min_length=3, max_length=2_000)


class CandidateBody(BaseModel):
    publisher: str = Field(min_length=2, max_length=250)
    domain: str = Field(min_length=3, max_length=253)
    discovery_url: str = Field(min_length=8, max_length=2_000)
    feed_url: str | None = Field(default=None, max_length=2_000)
    category: str = Field(min_length=2, max_length=120)
    sector_slugs: list[str] = Field(default_factory=list, max_length=20)
    country: str | None = Field(default=None, max_length=8)
    language: str | None = Field(default=None, max_length=24)
    attribution: str | None = Field(default=None, max_length=500)


class SourceSectorMappingBody(BaseModel):
    sector_slugs: list[str] = Field(max_length=50)

class CandidateSectorReviewBody(BaseModel):
    sector_slug: str = Field(min_length=1, max_length=80)    


class CorrectionBody(BaseModel):
    kind: str = Field(pattern="^(correction|retraction)$")
    disclosure: str = Field(min_length=10, max_length=2_000)


class EditorDeclarationBody(BaseModel):
    adult_declaration: bool


class EditorLoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=200)


async def _count(session: AsyncSession, model, *criteria) -> int:
    statement = select(func.count()).select_from(model)
    if criteria:
        statement = statement.where(*criteria)
    return int(await session.scalar(statement) or 0)


def _session(request: Request) -> AsyncSession:
    return request.app.state.session_factory()


@api_router.get("/auth/status")
async def editor_auth_status(request: Request) -> dict[str, Any]:
    _ensure_local_editor_auth(request)
    identity = request.app.state.settings.editorial_editor_identity
    profile, csrf = await _editor_profile_from_session(request)
    if profile is None:
        async with _session(request) as session:
            provisioned = bool(identity and await session.scalar(select(EditorialEditorProfile.id).where(EditorialEditorProfile.identity == identity, EditorialEditorProfile.password_hash.is_not(None))))
        return {"configured": bool(identity), "provisioned": provisioned, "authenticated": False, "declared": False}
    declared = profile.adult_eligibility_status == "self_declared_18_or_older" and profile.adult_declaration_at is not None
    return {"configured": True, "provisioned": True, "authenticated": True, "declared": declared, "csrf_token": csrf}


@api_router.post("/auth/login")
async def editor_login(body: EditorLoginBody, request: Request, response: Response) -> dict[str, Any]:
    _ensure_local_editor_auth(request)
    identity = request.app.state.settings.editorial_editor_identity
    if not identity:
        raise HTTPException(status_code=503, detail="Configure EDITORIAL_EDITOR_IDENTITY and run the local editor bootstrap command")
    async with _session(request) as session:
        profile = await session.scalar(select(EditorialEditorProfile).where(EditorialEditorProfile.identity == identity, EditorialEditorProfile.role == "editor"))
        if profile is None:
            raise HTTPException(status_code=503, detail="Local editor sign-in is not provisioned. Run scripts/bootstrap_local_editor.py")
        if not _editor_password_matches(body.password, profile.password_hash):
            raise HTTPException(status_code=401, detail="Editor password is incorrect")
        await session.refresh(profile)
    token, csrf, max_age = _editor_session_cookie(profile, _editor_secret(request), request.app.state.settings)
    secure = _editor_cookie_secure(request)
    response.set_cookie(EDITOR_SESSION_COOKIE, token, httponly=True, secure=secure, samesite="lax", max_age=max_age, path="/")
    response.set_cookie(EDITOR_CSRF_COOKIE, csrf, httponly=False, secure=secure, samesite="lax", max_age=max_age, path="/")
    return {"declared": profile.adult_eligibility_status == "self_declared_18_or_older" and profile.adult_declaration_at is not None, "csrf_token": csrf}


@api_router.post("/auth/logout")
async def editor_logout(request: Request, response: Response) -> dict[str, bool]:
    _ensure_local_editor_auth(request)
    profile = await _require_editor_session(request, require_adult=False)
    _require_editor_csrf(request, request.state.editorial_csrf)
    async with _session(request) as session:
        current_profile = await session.get(EditorialEditorProfile, profile.id, with_for_update=True)
        if current_profile is not None:
            current_profile.session_generation = int(current_profile.session_generation or 0) + 1
            await session.commit()
    secure = _editor_cookie_secure(request)
    response.delete_cookie(EDITOR_SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
    response.delete_cookie(EDITOR_CSRF_COOKIE, path="/", secure=secure, httponly=False, samesite="lax")
    return {"signed_out": True}


@api_router.get("/editor/declaration", dependencies=[Depends(require_local_studio_access)])
async def editor_declaration_status(request: Request) -> dict[str, Any]:
    identity = request.app.state.settings.editorial_editor_identity
    if not identity:
        return {"configured": False, "declared": False}
    async with _session(request) as session:
        profile = await session.scalar(select(EditorialEditorProfile).where(EditorialEditorProfile.identity == identity))
    return {"configured": True, "declared": bool(profile and profile.adult_eligibility_status == "self_declared_18_or_older" and profile.adult_declaration_at), "adult_eligibility_status": profile.adult_eligibility_status if profile else None, "declared_at": profile.adult_declaration_at.isoformat() if profile and profile.adult_declaration_at else None}


@api_router.post("/editor/declaration")
async def declare_editor_adult_eligibility(request: Request, body: EditorDeclarationBody) -> dict[str, Any]:
    _ensure_local_editor_auth(request)
    if body.adult_declaration is not True:
        raise HTTPException(status_code=422, detail="You must declare that you are 18 or older to use editorial records")
    profile, csrf = await _editor_profile_from_session(request)
    if profile is not None and csrf is not None:
        _require_editor_csrf(request, csrf)
        identity = profile.identity
    else:
        await require_local_studio_write_token(request, request.headers.get("X-Studio-Token"), request.headers.get("X-Studio-Write-Token"))
        identity = request.app.state.settings.editorial_editor_identity
        if not identity:
            raise HTTPException(status_code=503, detail="Configured editor identity is missing")
    async with _session(request) as session:
        profile = await session.scalar(select(EditorialEditorProfile).where(EditorialEditorProfile.identity == identity))
        declared_at = datetime.now(timezone.utc)
        if profile is None:
            profile = EditorialEditorProfile(identity=identity, role="editor", adult_eligibility_status="self_declared_18_or_older", adult_declaration_at=declared_at, created_at=declared_at)
            session.add(profile)
        else:
            profile.adult_eligibility_status = "self_declared_18_or_older"
            profile.adult_declaration_at = declared_at
        await session.commit()
    return {"role": "editor", "adult_eligibility_status": "self_declared_18_or_older", "adult_declaration_at": declared_at.isoformat(), "identity_verified": False}


@api_router.get("/dashboard", dependencies=[Depends(require_local_studio_access)])
async def dashboard(request: Request) -> dict[str, Any]:
    async with _session(request) as session:
        blocking_draft_ids = await session.scalar(
            select(func.count(func.distinct(AIEditorialFinding.draft_version_id))).where(
                AIEditorialFinding.severity == "blocking"
            )
        )
        reviewed_ids = select(EditorialReviewDecision.draft_version_id).distinct()
        review_rows = list(
            (
                await session.scalars(
                    select(EditorialReviewDecision).order_by(
                        EditorialReviewDecision.created_at, EditorialReviewDecision.id
                    )
                )
            ).all()
        )
        revision_rows = list(
            (
                await session.scalars(
                    select(EditorialArticleRevision).order_by(
                        EditorialArticleRevision.revision_number
                    )
                )
            ).all()
        )
        draft_rows = list((await session.scalars(select(AIDraftVersion))).all())
        latest_review_by_draft: dict[UUID, EditorialReviewDecision] = {}
        latest_revision_by_draft: dict[UUID, EditorialArticleRevision] = {}
        draft_by_id = {draft.id: draft for draft in draft_rows}
        for review in review_rows:
            latest_review_by_draft[review.draft_version_id] = review
        for revision in revision_rows:
            latest_revision_by_draft[revision.draft_version_id] = revision
        current_approval_count = 0
        for draft_id, review in latest_review_by_draft.items():
            draft = draft_by_id.get(draft_id)
            revision = latest_revision_by_draft.get(draft_id)
            if draft is None or review.decision != "approve":
                continue
            title = revision.title if revision else draft.title or ""
            markdown = revision.markdown if revision else draft.markdown or ""
            saved_hash = _approval_content_hash(review.rationale)
            if (
                review.revision_id == (revision.id if revision else None)
                and saved_hash is not None
                and hmac.compare_digest(saved_hash, _article_content_sha256(title, markdown))
            ):
                current_approval_count += 1
        return {
            "sources": {
                "total": await _count(session, NewsSource),
                "enabled": await _count(session, NewsSource, NewsSource.enabled.is_(True)),
                "errors": await _count(session, SourceError),
            },
            "rss": {
                "observations": await _count(session, RSSItem),
                "canonical_items": await _count(session, RSSItem, RSSItem.duplicate_of_id.is_(None)),
                "duplicates": await _count(session, RSSItem, RSSItem.duplicate_of_id.is_not(None)),
            },
            "events": {"clusters": await _count(session, StoryCluster)},
            "ai": {
                "runs": await _count(session, AIWorkflowRun),
                "successful_runs": await _count(
                    session,
                    AIWorkflowRun,
                    AIWorkflowRun.status.in_(("ready_for_review", "needs_review")),
                ),
                "failed_runs": await _count(session, AIWorkflowRun, AIWorkflowRun.status == "failed"),
                "drafts": await _count(session, AIDraftVersion),
                "qa_holds": int(blocking_draft_ids or 0),
            },
            "editorial_review": {
                "review_queue": await session.scalar(
                    select(func.count(AIDraftVersion.id))
                    .join(AIWorkflowRun, AIWorkflowRun.id == AIDraftVersion.run_id)
                    .where(AIWorkflowRun.status.in_(("ready_for_review", "needs_review")), ~AIDraftVersion.id.in_(reviewed_ids))
                ) or 0,
                "approved": current_approval_count,
                "decisions": await _count(session, EditorialReviewDecision),
                "available": True,
            },
            "publishing": {
                "published": await _count(session, PublishedArticle, PublishedArticle.publication_status == "published"),
                "attempts": await _count(session, PublishingAttempt),
                **{k: v for k, v in publisher_status().items() if k in {"available", "reason"}},
            },
        }


def _story_profile(item: RSSItem, requested_sector_slug: str | None = None):
    evidence = {
        "headline": item.headline or "",
        "summary": item.summary or "",
    }
    return resolve_sector_agent_profile(
        evidence,
        requested_sector_slug=requested_sector_slug,
    )


def _legacy_current_profile(profile_slug: str):
    return NEWSROOM_PROFILES.get(profile_slug)


def _legacy_relevance(item: RSSItem, profile_slug: str):
    """Return the current-profile relevance assessment, or None for provisional sectors."""
    profile = _legacy_current_profile(profile_slug)
    if profile is None:
        return None
    return assess_sector_relevance(item.headline or "", item.summary or "", "", profile)


def _legacy_relevance_matches(item: RSSItem, profile_slug: str) -> bool:
    assessment = _legacy_relevance(item, profile_slug)
    return assessment is None or assessment.matched


async def _find_retained_story_match(
    request: Request,
    profile: SectorAgentProfile,
    query: str,
) -> RSSItem | None:
    query_text = query.casefold().strip()
    stopwords = {
        "about", "after", "and", "from", "into", "latest", "news", "report",
        "story", "the", "this", "with",
    }
    terms = {
        token
        for token in re.findall(r"[a-z0-9]{3,}", query_text)
        if token not in stopwords
    }
    if not terms:
        return None

    async with _session(request) as session:
        pairs = list(
            (
                await session.execute(
                    select(RSSItem, NewsSource)
                    .join(NewsSource, NewsSource.id == RSSItem.source_id)
                    .order_by(RSSItem.fetched_at.desc())
                    .limit(500)
                )
            ).all()
        )
        item_ids = [item.id for item, _ in pairs]
        runs = (
            list(
                (
                    await session.scalars(
                        select(AIWorkflowRun)
                        .where(AIWorkflowRun.rss_item_id.in_(item_ids))
                        .order_by(AIWorkflowRun.started_at.desc())
                    )
                ).all()
            )
            if item_ids
            else []
        )
        latest_run: dict[UUID, AIWorkflowRun] = {}
        for run in runs:
            if run.rss_item_id is not None:
                latest_run.setdefault(run.rss_item_id, run)

        candidates: list[tuple[int, datetime, RSSItem]] = []
        for item, source in pairs:
            if _generation_blockers(
                item,
                source,
                request.app.state.settings,
                latest_run.get(item.id),
            ):
                continue
            if _story_profile(item, profile.sector_slug).status != "matched":
                continue
            if not _legacy_relevance_matches(item, profile.sector_slug):
                continue
            searchable = " ".join((item.headline or "", item.summary or "")).casefold()
            story_terms = set(re.findall(r"[a-z0-9]{3,}", searchable))
            overlap = len(terms & story_terms)
            if query_text not in searchable and overlap < max(1, (len(terms) + 3) // 4):
                continue
            relevance = overlap + (len(terms) if query_text in searchable else 0)
            candidates.append((relevance, item.fetched_at, item))

    if not candidates:
        return None
    candidates.sort(key=lambda result: (result[0], result[1]), reverse=True)
    return candidates[0][2]


async def _sector_room_data(
    session: AsyncSession,
    profile_slug: str,
    settings,
    *,
    include_detail: bool,
) -> dict[str, Any]:
    profile = get_sector_agent_profile(profile_slug)
    pairs = list(
        (
            await session.execute(
                select(RSSItem, NewsSource)
                .join(NewsSource, NewsSource.id == RSSItem.source_id)
                .where(RSSItem.duplicate_of_id.is_(None))
                .order_by(RSSItem.fetched_at.desc())
                .limit(600)
            )
        ).all()
    )
    observations_by_id = {item.id: item for item, _source in pairs}
    sources_by_id = {source.id: source for _item, source in pairs}
    latest_run_by_item: dict[UUID, AIWorkflowRun] = {}
    item_ids = list(observations_by_id)
    run_filter = [AIWorkflowRun.requested_sector_slug == profile_slug]
    if item_ids:
        run_filter.append(AIWorkflowRun.rss_item_id.in_(item_ids))
    runs = list(
        (
            await session.scalars(
                select(AIWorkflowRun)
                .where(or_(*run_filter))
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(100)
            )
        ).all()
    )
    for run in runs:
        if run.rss_item_id is not None:
            latest_run_by_item.setdefault(run.rss_item_id, run)

    room_observations: list[tuple[RSSItem, NewsSource, list[str]]] = []
    for item, source in pairs:
        resolution = _story_profile(item, profile_slug)
        if resolution.status != "matched":
            continue
        if not _legacy_relevance_matches(item, profile_slug):
            continue
        blockers = _generation_blockers(
            item,
            source,
            settings,
            latest_run_by_item.get(item.id),
        )
        room_observations.append((item, source, blockers))

    run_ids = [run.id for run in runs]
    runs_by_id = {run.id: run for run in runs}
    steps = list(
        (
            await session.scalars(
                select(AIWorkflowStep)
                .where(AIWorkflowStep.run_id.in_(run_ids))
                .order_by(AIWorkflowStep.started_at, AIWorkflowStep.step_name)
            )
        ).all()
    ) if run_ids else []
    steps_by_run: dict[UUID, list[AIWorkflowStep]] = {}
    for step in steps:
        steps_by_run.setdefault(step.run_id, []).append(step)

    def run_matches_room(run: AIWorkflowRun) -> bool:
        item = observations_by_id.get(run.rss_item_id)
        if item is not None and not _legacy_relevance_matches(item, profile_slug):
            return False
        if run.requested_sector_slug == profile_slug:
            return True
        run_steps = steps_by_run.get(run.id, [])
        classification = next(
            (step.result for step in run_steps if step.step_name == "taxonomy_classification" and step.result),
            None,
        )
        if classification is not None:
            return classification.get("sector_slug") == profile_slug
        if item is None:
            return False
        resolution = _story_profile(item, profile_slug)
        article_step = next(
            (step.result for step in run_steps if step.step_name == "article_manufacturing" and step.result),
            None,
        )
        return (
            resolution.status == "matched"
            and article_step is not None
            and article_step.get("primary_sector") == profile_slug
        )

    room_runs = [run for run in runs if run_matches_room(run)]
    room_run_ids = {run.id for run in room_runs}
    drafts = list(
        (
            await session.scalars(
                select(AIDraftVersion)
                .where(AIDraftVersion.run_id.in_(room_run_ids))
                .order_by(AIDraftVersion.created_at.desc())
                .limit(100)
            )
        ).all()
    ) if room_run_ids else []
    draft_ids = [draft.id for draft in drafts]
    revisions = list(
        (
            await session.scalars(
                select(EditorialArticleRevision)
                .where(EditorialArticleRevision.draft_version_id.in_(draft_ids))
                .order_by(EditorialArticleRevision.revision_number)
            )
        ).all()
    ) if draft_ids else []
    decisions = list(
        (
            await session.scalars(
                select(EditorialReviewDecision)
                .where(EditorialReviewDecision.draft_version_id.in_(draft_ids))
                .order_by(EditorialReviewDecision.created_at, EditorialReviewDecision.id)
            )
        ).all()
    ) if draft_ids else []
    findings = list(
        (
            await session.scalars(
                select(AIEditorialFinding)
                .where(AIEditorialFinding.draft_version_id.in_(draft_ids))
                .order_by(AIEditorialFinding.created_at)
            )
        ).all()
    ) if draft_ids else []
    evidence = list(
        (
            await session.scalars(
                select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id.in_(room_run_ids))
            )
        ).all()
    ) if room_run_ids else []
    publications = list(
        (
            await session.scalars(
                select(PublishedArticle)
                .where(
                    PublishedArticle.sector_slug == profile_slug,
                    PublishedArticle.publication_status == "published",
                )
                .order_by(PublishedArticle.published_at.desc())
                .limit(100)
            )
        ).all()
    )

    revisions_by_draft: dict[UUID, list[EditorialArticleRevision]] = {}
    decisions_by_draft: dict[UUID, list[EditorialReviewDecision]] = {}
    findings_by_draft: dict[UUID, list[AIEditorialFinding]] = {}
    for revision in revisions:
        revisions_by_draft.setdefault(revision.draft_version_id, []).append(revision)
    for decision in decisions:
        decisions_by_draft.setdefault(decision.draft_version_id, []).append(decision)
    for finding in findings:
        findings_by_draft.setdefault(finding.draft_version_id, []).append(finding)
    draft_by_run: dict[UUID, AIDraftVersion] = {}
    for draft in drafts:
        draft_by_run.setdefault(draft.run_id, draft)

    approved_draft_ids: set[UUID] = set()
    draft_rows = []
    for draft in drafts:
        run = runs_by_id.get(draft.run_id)
        observation = observations_by_id.get(run.rss_item_id) if run is not None else None
        source = sources_by_id.get(observation.source_id) if observation is not None else None
        source_snapshot = run.source_snapshot if run is not None else {}
        provider_sources = source_snapshot.get("sources", []) if isinstance(source_snapshot, dict) else []
        if not isinstance(provider_sources, list):
            provider_sources = []
        publishers = (
            [
                {
                    "name": item.get("publisher") or item.get("provider") or "Source",
                    "url": item.get("url"),
                    "provider": item.get("provider"),
                    "published_at": item.get("published_at"),
                    "license": item.get("license"),
                }
                for item in provider_sources
                if isinstance(item, dict)
            ]
            if provider_sources
            else (
                [{"name": source.name, "url": observation.item_url}]
                if source is not None and observation is not None and observation.item_url
                else []
            )
        )
        draft_revisions = revisions_by_draft.get(draft.id, [])
        draft_decisions = decisions_by_draft.get(draft.id, [])
        latest_revision = draft_revisions[-1] if draft_revisions else None
        latest_decision = draft_decisions[-1] if draft_decisions else None
        current_title = latest_revision.title if latest_revision else draft.title or ""
        current_markdown = latest_revision.markdown if latest_revision else draft.markdown or ""
        current_content_hash = _article_content_sha256(current_title, current_markdown)
        recorded_content_hash = (
            _approval_content_hash(latest_decision.rationale)
            if latest_decision is not None and latest_decision.decision == "approve"
            else None
        )
        currently_approved = (
            latest_decision is not None
            and latest_decision.decision == "approve"
            and latest_decision.revision_id == (latest_revision.id if latest_revision else None)
            and recorded_content_hash is not None
            and hmac.compare_digest(recorded_content_hash, current_content_hash)
        )
        if currently_approved:
            approved_draft_ids.add(draft.id)
        draft_rows.append(
            {
                "id": str(draft.id),
                "run_id": str(draft.run_id),
                "title": latest_revision.title if latest_revision else draft.title,
                "summary": (
                    observation.summary
                    if observation is not None
                    else source_snapshot.get("topic") if isinstance(source_snapshot, dict) else None
                ),
                "source_count": len(publishers),
                "publishers": publishers,
                "discovered_at": (
                    observation.fetched_at.isoformat()
                    if observation is not None
                    else run.started_at.isoformat() if run is not None else None
                ),
                "status": draft.status,
                "created_at": draft.created_at.isoformat(),
                "revision_count": len(draft_revisions),
                "current_revision": latest_revision.revision_number if latest_revision else None,
                "review_status": (
                    latest_decision.decision if currently_approved else
                    "revision_changed_after_review" if latest_decision and latest_decision.revision_id != (latest_revision.id if latest_revision else None) else
                    "content_changed_after_review" if latest_decision and latest_decision.decision == "approve" else
                    latest_decision.decision if latest_decision else "unreviewed"
                ),
                "approved": currently_approved,
                "revisions": [
                    {
                        "id": str(revision.id),
                        "revision_number": revision.revision_number,
                        "title": revision.title,
                        "editor_identity": revision.editor_identity,
                        "change_note": revision.change_note,
                        "created_at": revision.created_at.isoformat(),
                    }
                    for revision in draft_revisions
                ],
                "review_history": [
                    {
                        "id": str(decision.id),
                        "decision": decision.decision,
                        "reviewer_identity": decision.reviewer_identity,
                        "revision_id": str(decision.revision_id) if decision.revision_id else None,
                        "created_at": decision.created_at.isoformat(),
                    }
                    for decision in draft_decisions
                ],
                "findings": [
                    {"code": finding.code, "severity": finding.severity, "detail": finding.detail}
                    for finding in findings_by_draft.get(draft.id, [])
                ],
            }
        )

    room_sources = {
        source.id: source
        for item, source, _blockers in room_observations
    }
    source_health: dict[str, int] = {}
    for source in room_sources.values():
        source_health[source.health_status] = source_health.get(source.health_status, 0) + 1

    room_observation_rows = [
        {
            "id": str(item.id),
            "headline": item.headline,
            "item_url": item.item_url,
            "summary": item.summary,
            "publisher": source.name,
            "evidence_sector_slugs": [
                slug
                for slug in SECTOR_AGENT_PROFILES
                if _story_profile(item, slug).status == "matched"
            ],
            "published_at": item.published_at.isoformat() if item.published_at else None,
            "fetched_at": item.fetched_at.isoformat(),
            "summary_available": bool(item.summary and item.summary.strip()),
            "duplicate": item.duplicate_of_id is not None,
            "processing_eligible": item.processing_eligible,
            "age_policy_status": item.age_policy_status,
            "ai_run_status": latest_run_by_item[item.id].status if item.id in latest_run_by_item else None,
            "generation_eligible": not blockers,
            "generation_blockers": blockers,
            "matched_evidence_fields": list(
                _story_profile(item, profile_slug).matched_evidence_fields
            ),
        }
        for item, source, blockers in room_observations
    ]

    room_run_rows = [
        {
            "run_id": str(run.id),
            "rss_item_id": str(run.rss_item_id) if run.rss_item_id else None,
            "draft_id": str(draft_by_run[run.id].id) if run.id in draft_by_run else None,
            "status": run.status,
            "model": run.model,
            "provider": run.provider,
            "started_at": run.started_at.isoformat(),
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "error_code": run.error_code,
            "error_summary": run.error_detail,
            "source_count": (
                int((run.source_snapshot or {}).get("source_count", 0))
                if isinstance(run.source_snapshot, dict)
                else 0
            ),
            "steps": [
                {"name": step.step_name, "status": step.status}
                for step in steps_by_run.get(run.id, [])
            ],
        }
        for run in room_runs
    ]
    evidence_rows = []
    for row in evidence:
        if row.rss_item_id is None:
            evidence_rows.append(
                {
                    "run_id": str(row.run_id),
                    "id": str(row.id),
                    "field": row.field_name,
                    "value": "Source content was used transiently and was not retained.",
                    "value_sha256": row.value_sha256,
                    "source_provider": row.source_provider,
                    "publisher": row.publisher,
                    "source_url": row.source_url,
                    "source_published_at": (
                        row.source_published_at.isoformat()
                        if row.source_published_at
                        else None
                    ),
                    "license": row.license,
                    "retrieval_method": row.retrieval_method,
                    "content_retained": False,
                }
            )
            continue
        item = observations_by_id.get(row.rss_item_id)
        if item is None:
            continue
        value = item.headline if row.field_name == "headline" else item.summary
        evidence_rows.append(
            {
                "run_id": str(row.run_id),
                "id": str(row.id),
                "field": row.field_name,
                "value": value,
                "value_sha256": row.value_sha256,
                "source_provider": row.source_provider,
                "publisher": row.publisher,
                "source_url": row.source_url,
                "source_published_at": (
                    row.source_published_at.isoformat()
                    if row.source_published_at
                    else None
                ),
                "license": row.license,
                "retrieval_method": row.retrieval_method,
                "content_retained": True,
            }
        )

    result = {
        "sector": {
            "slug": profile.sector_slug,
            "name": profile.sector_name,
            "profile_id": profile.profile_id,
            "profile_version": profile.version,
        },
        "counts": {
            "incoming_observations": len(room_observations),
            "eligible_stories": sum(not blockers for _, _, blockers in room_observations),
            "ai_generated_drafts": len(drafts),
            "needs_review_drafts": sum(draft.status == "needs_review" for draft in drafts),
            "approved_articles": len(approved_draft_ids),
            "published_articles": len(publications),
        },
        "source_health": source_health,
        "observations": room_observation_rows,
        "runs": room_run_rows,
        "drafts": draft_rows,
        "evidence": evidence_rows,
        "published_history": [
            {
                "id": str(article.id),
                "draft_version_id": str(article.draft_version_id),
                "headline": article.headline,
                "sector_slug": article.sector_slug,
                "attribution": article.attribution,
                "slug": article.slug,
                "destination": article.destination,
                "published_at": article.published_at.isoformat(),
                "url": article.canonical_url,
            }
            for article in publications
        ],
    }
    if not include_detail:
        return {
            "sector": result["sector"],
            "counts": result["counts"],
            "source_health": result["source_health"],
        }
    return result


@api_router.get("/newsroom/dashboard", dependencies=[Depends(require_local_studio_access)])
async def newsroom_dashboard(request: Request) -> dict[str, Any]:
    async with _session(request) as session:
        observations = await _count(session, RSSItem)
        generated_drafts = await _count(session, AIDraftVersion)
        needs_review_drafts = await _count(
            session, AIDraftVersion, AIDraftVersion.status == "needs_review"
        )
        published_articles = await _count(
            session,
            PublishedArticle,
            PublishedArticle.publication_status == "published",
        )
        source_errors = await _count(session, SourceError)
        last_collection = await session.scalar(
            select(func.max(PollRun.completed_at)).where(PollRun.completed_at.is_not(None))
        )
        source_health = dict((await session.execute(
            select(NewsSource.health_status, func.count()).group_by(NewsSource.health_status)
        )).all())
        canonical_by_sector = dict((await session.execute(
            select(NewsSourceSector.sector_slug, func.count(func.distinct(RSSItem.id)))
            .join(RSSItem, RSSItem.source_id == NewsSourceSector.source_id)
            .where(NewsSourceSector.mapping_status == "reviewed", RSSItem.duplicate_of_id.is_(None))
            .group_by(NewsSourceSector.sector_slug)
        )).all())
        eligible_by_sector = dict((await session.execute(
            select(StoryCandidate.sector_slug, func.count())
            .where(StoryCandidate.status == "eligible")
            .group_by(StoryCandidate.sector_slug)
        )).all())
        draft_counts = (await session.execute(
            select(
                AIWorkflowRun.requested_sector_slug,
                func.count(AIDraftVersion.id),
                func.count(AIDraftVersion.id).filter(AIDraftVersion.status == "needs_review"),
            )
            .join(AIDraftVersion, AIDraftVersion.run_id == AIWorkflowRun.id)
            .group_by(AIWorkflowRun.requested_sector_slug)
        )).all()
        drafts_by_sector = {slug: (total, needs_review) for slug, total, needs_review in draft_counts}
        sector_rows = (await session.scalars(
            select(Sector)
            .where(Sector.active.is_(True), Sector.slug.in_(SECTOR_AGENT_PROFILES.keys()))
            .order_by(Sector.sort_order.nulls_last(), Sector.display_name)
        )).all()

        draft_ids = list((await session.scalars(select(AIDraftVersion.id))).all())
        decisions = list(
            (
                await session.scalars(
                    select(EditorialReviewDecision)
                    .where(EditorialReviewDecision.draft_version_id.in_(draft_ids))
                    .order_by(EditorialReviewDecision.created_at, EditorialReviewDecision.id)
                )
            ).all()
        ) if draft_ids else []
        latest_decisions: dict[UUID, EditorialReviewDecision] = {}
        for decision in decisions:
            latest_decisions[decision.draft_version_id] = decision
        revisions = list(
            (
                await session.scalars(
                    select(EditorialArticleRevision)
                    .where(EditorialArticleRevision.draft_version_id.in_(draft_ids))
                    .order_by(EditorialArticleRevision.revision_number)
                )
            ).all()
        ) if draft_ids else []
        latest_revision_by_draft: dict[UUID, EditorialArticleRevision] = {}
        for revision in revisions:
            latest_revision_by_draft[revision.draft_version_id] = revision
        approved = sum(
            decision.decision == "approve"
            and decision.revision_id
            == (
                latest_revision_by_draft.get(draft_id).id
                if draft_id in latest_revision_by_draft
                else None
            )
            for draft_id, decision in latest_decisions.items()
        )
        rooms = [
            {
                "sector": {"slug": sector.slug, "name": sector.display_name},
                "counts": {
                    "incoming_observations": canonical_by_sector.get(sector.slug, 0),
                    "eligible_stories": eligible_by_sector.get(sector.slug, 0),
                    "ai_generated_drafts": drafts_by_sector.get(sector.slug, (0, 0))[0],
                    "needs_review_drafts": drafts_by_sector.get(sector.slug, (0, 0))[1],
                },
            }
            for sector in sector_rows
        ]
        beats = list((await session.scalars(
            select(AppSetting).where(AppSetting.key.like("heartbeat:%"))
        )).all())
        now = datetime.now(timezone.utc)

        def heartbeat_age(row: AppSetting | None) -> float | None:
            if row is None or not row.value.get("at"):
                return None
            at = datetime.fromisoformat(row.value["at"])
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            return max(0.0, (now - at).total_seconds())

        scheduler = next((row for row in beats if row.key == "heartbeat:scheduler"), None)
        scheduler_age = heartbeat_age(scheduler)
        scheduler_running = scheduler_age is not None and scheduler_age < 300
        worker_running = any(
            row.key.startswith("heartbeat:worker:")
            and (heartbeat_age(row) or float("inf")) < 120
            for row in beats
        )
        return {
            "counts": {
                "incoming_observations": observations,
                "eligible_stories": sum(eligible_by_sector.values()),
                "ai_generated_drafts": generated_drafts,
                "needs_review_drafts": needs_review_drafts,
                "approved_articles": approved,
                "published_articles": published_articles,
            },
            "source_health": source_health,
            "automatic_news": {
                "enabled": scheduler_running,
                "worker_status": "running" if worker_running else "not running",
                "last_collection_at": last_collection.isoformat() if last_collection else None,
                "next_collection_at": None,
                "source_errors": source_errors,
                "reason": "The persisted scheduler heartbeat is current." if scheduler_running else
                    "The scheduler heartbeat is missing or older than five minutes.",
            },
            "rooms": rooms,
        }


@api_router.get("/source-rights", dependencies=[Depends(require_local_studio_access)])
async def source_rights() -> list[dict[str, Any]]:
    return [asdict(record) for record in SOURCE_RIGHTS_REGISTRY]


@api_router.get("/discovery/search", dependencies=[Depends(require_local_studio_access)])
async def search_discovery_metadata(
    request: Request,
    query: str = Query(min_length=1, max_length=200),
    sector_slug: str = Query(min_length=1, max_length=100),
) -> dict[str, Any]:
    try:
        profile = get_sector_agent_profile(sector_slug)
    except UnknownSectorAgentProfile:
        raise HTTPException(status_code=422, detail="No specialist profile exists for the requested sector.") from None
    discovery = getattr(request.app.state, "gdelt_discovery", None) or GdeltDocDiscovery()
    try:
        candidates = await discovery.search(query)
    except GdeltDiscoveryError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    async with _session(request) as session:
        pairs = list(
            (
                await session.execute(
                    select(RSSItem, NewsSource).join(NewsSource, NewsSource.id == RSSItem.source_id)
                )
            ).all()
        )
        observation_by_url = {
            normalized: (item, source)
            for item, source in pairs
            if (normalized := normalize_url(item.item_url)) is not None
        }
        run_rows = list(
            (
                await session.scalars(
                    select(AIWorkflowRun).order_by(AIWorkflowRun.started_at.desc())
                )
            ).all()
        )
        latest_run_by_item: dict[UUID, AIWorkflowRun] = {}
        for run in run_rows:
            latest_run_by_item.setdefault(run.rss_item_id, run)

        result_rows: list[dict[str, Any]] = []
        for candidate in candidates:
            pair = observation_by_url.get(normalize_url(candidate.url))
            observation = None
            eligible = False
            blockers = [
                "GDELT supplies discovery metadata only; the publisher's article text is not licensed by GDELT."
            ]
            if pair is not None:
                item, source = pair
                observation = str(item.id)
                sector_match = _story_profile(item, profile.sector_slug).status == "matched"
                if sector_match:
                    blockers = _generation_blockers(
                        item,
                        source,
                        request.app.state.settings,
                        latest_run_by_item.get(item.id),
                    )
                    eligible = not blockers
                else:
                    blockers = [
                        "Retained RSS evidence does not support the selected sector."
                    ]
            result_rows.append(
                {
                    "title": candidate.title,
                    "url": candidate.url,
                    "publisher": candidate.publisher,
                    "gdelt_seen_at": candidate.seen_at,
                    "language": candidate.language,
                    "country": candidate.country,
                    "observation_id": observation,
                    "generation_eligible": eligible,
                    "generation_blockers": blockers,
                }
            )
    return {
        "provider": "GDELT Project DOC API",
        "sector_slug": profile.sector_slug,
        "query": query.strip(),
        "article_text_retrieved": False,
        "results": result_rows,
        "message": (
            "Discovery metadata only. Generation is allowed only from a matching, retained RSS "
            "observation that independently passes source and sector checks."
        ),
    }


@api_router.post(
    "/generate-now",
    status_code=202,
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def generate_news_now(request: Request, body: GenerateNewsNowBody) -> JSONResponse:
    raise HTTPException(
        status_code=410,
        detail="This legacy generation action is retired. Use the sector room's durable Generate Now workflow.",
    )
    try:
        profile = get_sector_agent_profile(body.sector_slug)
    except UnknownSectorAgentProfile:
        raise HTTPException(
            status_code=422,
            detail="No specialist profile exists for the requested sector.",
        ) from None

    observation: RSSItem | None = None
    query = (body.topic or "").strip()
    if body.rss_item_id is not None:
        async with _session(request) as session:
            pair = (
                await session.execute(
                    select(RSSItem, NewsSource)
                    .join(NewsSource, NewsSource.id == RSSItem.source_id)
                    .where(RSSItem.id == body.rss_item_id)
                )
            ).one_or_none()
            if pair is None:
                raise HTTPException(status_code=404, detail="Selected RSS observation was not found.")
            observation, source = pair
            resolution = resolve_sector_agent_profile(
                {"headline": observation.headline or "", "summary": observation.summary or ""},
                requested_sector_slug=profile.sector_slug,
            )
            if resolution.status != "matched":
                raise HTTPException(
                    status_code=409,
                    detail="Stored story evidence does not support the selected sector.",
                )
            relevance = _legacy_relevance(observation, profile.sector_slug)
            if relevance is not None and not relevance.matched:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "Stored story evidence is not relevant to the selected sector.",
                        "sector_slug": profile.sector_slug,
                        "relevance": relevance.metric(),
                    },
                )
            previous_run = await session.scalar(
                select(AIWorkflowRun)
                .where(AIWorkflowRun.rss_item_id == observation.id)
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(1)
            )
            blockers = _generation_blockers(
                observation, source, request.app.state.settings, previous_run
            )
            if blockers:
                raise HTTPException(
                    status_code=409,
                    detail={"message": "Selected observation is not generation-eligible.", "blockers": blockers},
                )
        if not query:
            query = (observation.headline or "").strip()
    if not query:
        raise HTTPException(
            status_code=422,
            detail="Provide a topic or select a discovered story.",
        )

    if observation is None:
        observation = await _find_retained_story_match(
            request,
            profile,
            query,
        )

    if observation is None and profile.sector_slug != "pharmaceuticals-healthcare":
        discovery = getattr(request.app.state, "gdelt_discovery", None) or GdeltDocDiscovery()
        try:
            candidates = await discovery.search(query, limit=25)
        except GdeltDiscoveryError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        candidate_urls = {
            normalized
            for candidate in candidates
            if (normalized := normalize_url(candidate.url)) is not None
        }
        async with _session(request) as session:
            pairs = list(
                (
                    await session.execute(
                        select(RSSItem, NewsSource).join(
                            NewsSource, NewsSource.id == RSSItem.source_id
                        )
                    )
                ).all()
            )
            chosen = next(
                (
                    (item, source)
                    for item, source in pairs
                    if normalize_url(item.item_url) in candidate_urls
                    and _story_profile(item, profile.sector_slug).status == "matched"
                    and _legacy_relevance_matches(item, profile.sector_slug)
                    and not _generation_blockers(
                        item,
                        source,
                        request.app.state.settings,
                        None,
                    )
                ),
                None,
            )
            if chosen is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "No eligible retained RSS observation matches this GDELT search. "
                        "GDELT metadata cannot be used as article evidence, and no publisher page was fetched."
                    ),
                )
            observation = chosen[0]

    if observation is not None:
        result = await generate_observation_draft(
            request,
            observation.id,
            SectorGenerationBody(sector_slug=profile.sector_slug),
        )
        if isinstance(result, JSONResponse):
            return result
        return JSONResponse(status_code=202, content=result)

    # Pharmaceuticals & Healthcare may use the separately permission-checked
    # provider adapters when no eligible retained RSS observation matches.
    lock_key = uuid5(NAMESPACE_URL, f"igen-on-demand:{profile.sector_slug}:{query.casefold()}")
    lock = request.app.state.ai_generation_locks.setdefault(lock_key, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="This sector/topic generation is already running.")
    await lock.acquire()
    run_id = uuid4()
    task: asyncio.Task | None = None
    try:
        from india_global_news_api.ai.on_demand import OnDemandSourceGeneration
        from india_global_news_api.ai.provider import CrewAIQwenFlowRunner

        settings = request.app.state.settings
        service = OnDemandSourceGeneration(
            request.app.state.session_factory,
            CrewAIQwenFlowRunner(settings),
            settings,
            openfda=getattr(request.app.state, "openfda_discovery", None),
            pmc=getattr(request.app.state, "pmc_discovery", None),
            ogd=getattr(request.app.state, "ogd_discovery", None),
            gdelt=getattr(request.app.state, "gdelt_discovery", None),
        )
        await service.create_run(run_id, query, profile)

        async def run_and_release() -> None:
            try:
                await service.run(run_id, query, profile)
            finally:
                lock.release()

        task = asyncio.create_task(run_and_release(), name=f"igen-on-demand-{run_id}")
        request.app.state.ai_generation_tasks.add(task)
        task.add_done_callback(
            lambda done: request.app.state.ai_generation_tasks.discard(done)
        )
    except Exception as error:
        if task is None and lock.locked():
            lock.release()
        logger.exception(
            "Could not start an on-demand permissioned source run",
            extra={"ai_run_id": str(run_id), "error_type": type(error).__name__},
        )
        raise HTTPException(
            status_code=503,
            detail=f"On-demand generation could not start ({type(error).__name__}).",
        ) from None
    return JSONResponse(
        status_code=202,
        content={
            "run_id": str(run_id),
            "sector_slug": profile.sector_slug,
            "profile_id": profile.profile_id,
            "status": "searching_sources",
            "provider": "ollama_native_chat",
            "model": request.app.state.settings.ai_model,
            "message": (
                "The run is persisted. Licensed provider evidence will be checked before any "
                "source text is sent to local Qwen; the AI cannot publish."
            ),
        },
    )


@api_router.get(
    "/sector-rooms/{sector_slug}",
    dependencies=[Depends(require_local_studio_access)],
)
async def sector_room(request: Request, sector_slug: str) -> dict[str, Any]:
    try:
        profile = get_sector_agent_profile(sector_slug)
    except UnknownSectorAgentProfile:
        raise HTTPException(status_code=404, detail="Sector newsroom room not found") from None
    async with _session(request) as session:
        return await _sector_room_data(
            session,
            profile.sector_slug,
            request.app.state.settings,
            include_detail=True,
        )


@api_router.get("/sources", dependencies=[Depends(require_local_studio_access)])
async def sources(request: Request) -> list[dict[str, Any]]:
    async with _session(request) as session:
        records = list((await session.scalars(select(NewsSource).order_by(NewsSource.name))).all())
        directory_report = await source_directory_onboarding_report(
            session, app_env=request.app.state.settings.app_env
        )
        directory_by_source: dict[str, list[dict[str, str]]] = {}
        directory_blockers_by_source: dict[str, list[str]] = {}
        for assignment in directory_report["assignments"]:
            source_id = assignment["registered_source_id"]
            if not source_id:
                continue
            if assignment["collection_eligible"]:
                directory_by_source.setdefault(source_id, []).append(
                    {"slug": assignment["sector_slug"], "name": assignment["sector_name"]}
                )
            else:
                messages = [blocker["message"] for blocker in assignment["blockers"]]
                directory_blockers_by_source.setdefault(source_id, []).extend(messages)
        counts = await session.execute(
            select(SourceError.source_id, func.count(SourceError.id))
            .group_by(SourceError.source_id)
        )
        errors_by_source = {str(source_id): int(count) for source_id, count in counts.all()}
        mapping_rows = (
            await session.execute(
                select(
                    NewsSourceSector.source_id,
                    Sector.slug,
                    Sector.display_name,
                    NewsSourceSector.mapping_status,
                    NewsSourceSector.provenance,
                )
                .join(Sector, Sector.slug == NewsSourceSector.sector_slug)
                .order_by(Sector.display_name, Sector.slug)
            )
        ).all()
        mappings_by_source: dict[str, list[dict[str, str]]] = {}
        for source_id, slug, display_name, status, provenance in mapping_rows:
            mappings_by_source.setdefault(str(source_id), []).append(
                {
                    "slug": slug,
                    "name": display_name,
                    "status": status,
                    "provenance": provenance,
                }
            )
        return [
            {
                "id": str(source.id),
                "code": source.code,
                "publisher": source.name,
                "category": source.category,
                "feed_url": source.feed_url,
                "source_type": source.source_type,
                "permission_status": source.permission_status,
                "environment_scope": source.environment_scope,
                "enabled": source.enabled,
                "status": "ACTIVE" if source.enabled else "DISABLED",
                "status_scope": "local development only" if source.permission_status == "development_testing_only" else source.environment_scope,
                "extraction_permission": source.article_extraction_permission_status,
                "retention_permission": source.article_text_retention_permission_status,
                "health": source.health_status,
                "errors": errors_by_source.get(str(source.id), 0),
                "last_successful_poll_at": source.last_successful_poll_at.isoformat()
                if source.last_successful_poll_at
                else None,
                "sectors": [source.sector] if source.sector else [],
                "legacy_sector": source.sector,
                "sector_mappings": mappings_by_source.get(str(source.id), []),
                "directory_poll_sectors": directory_by_source.get(str(source.id), []),
                "directory_poll_blockers": list(
                    dict.fromkeys(directory_blockers_by_source.get(str(source.id), []))
                ),
            }
            for source in records
        ]


@api_router.get("/source-directory", dependencies=[Depends(require_local_studio_access)])
async def source_directory_status(request: Request) -> dict[str, Any]:
    async with _session(request) as session:
        return await source_directory_onboarding_report(
            session, app_env=request.app.state.settings.app_env
        )


@api_router.get("/sectors", dependencies=[Depends(require_local_studio_access)])
async def studio_sectors(request: Request) -> dict[str, Any]:
    async with _session(request) as session:
        rows = await list_active_sectors(session)
    return {
        "taxonomy_status": "provisional",
        "sectors": [
            {
                "slug": sector.slug,
                "name": sector.display_name,
                "definition": sector.definition,
                "taxonomy_version": sector.taxonomy_version,
            }
            for sector in rows
        ],
    }


@api_router.put(
    "/sources/{source_id}/sectors",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def update_source_sector_mappings(
    request: Request,
    source_id: UUID,
    body: SourceSectorMappingBody,
) -> dict[str, Any]:
    if len(set(body.sector_slugs)) != len(body.sector_slugs):
        raise HTTPException(status_code=422, detail="Choose unique canonical sectors.")
    async with _session(request) as session:
        source = await session.get(NewsSource, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Registered source not found")
        try:
            await validate_sector_slugs(session, body.sector_slugs)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        await session.execute(
            NewsSourceSector.__table__.delete().where(
                NewsSourceSector.source_id == source_id
            )
        )
        reviewed_at = datetime.now(timezone.utc)
        session.add_all(
            [
                NewsSourceSector(
                    source_id=source_id,
                    sector_slug=slug,
                    mapping_status="reviewed",
                    provenance="editorial_studio",
                    reviewed_by=request.state.editorial_identity,
                    reviewed_at=reviewed_at,
                    created_at=reviewed_at,
                    updated_at=reviewed_at,
                )
                for slug in body.sector_slugs
            ]
        )
        await session.commit()
        mappings = [
            {
                "slug": sector.slug,
                "name": sector.display_name,
                "status": "reviewed",
                "provenance": "editorial_studio",
            }
            for sector in await list_active_sectors(session)
            if sector.slug in body.sector_slugs
        ]
    return {"source_id": str(source_id), "sector_mappings": mappings}

# Your existing endpoint above...

@api_router.post(
    "/source-candidates/{candidate_id}/review-sector",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def review_candidate_sector(
    request: Request,
    candidate_id: UUID,
    body: CandidateSectorReviewBody,
) -> dict[str, Any]:
    # Paste the complete endpoint code here
    raise NotImplementedError


def _generation_blockers(item: RSSItem, source: NewsSource, settings, previous_run: AIWorkflowRun | None) -> list[str]:
    reasons: list[str] = []
    if settings.app_env != "local":
        reasons.append("The interactive local CrewAI workflow is disabled outside APP_ENV=local.")
    if not source.enabled:
        reasons.append("The registered source is disabled.")
    if source.environment_scope != "local":
        reasons.append("Only sources explicitly scoped to local development can run in this workflow.")
    if source.permission_status not in {"approved", "development_testing_only"}:
        reasons.append(f"Source feed permission is {source.permission_status}; an approved or locally authorized development-test source is required.")
    if source.source_type not in {"official_press_release_feed", "newsroom_rss"}:
        reasons.append("This source type is not supported by the RSS-only article workflow.")
    if item.duplicate_of_id is not None:
        reasons.append("This observation is a duplicate and cannot start another article workflow.")
    if not item.processing_eligible:
        reasons.append("The persisted RSS observation is not processing-eligible.")
    if item.age_policy_status != "within_maximum_age":
        reasons.append(f"Publication age policy is {item.age_policy_status}; an observation explicitly within the configured age window is required.")
    if item.published_at is None or item.published_at.tzinfo is None or item.published_at.utcoffset() is None:
        reasons.append("The RSS item has no timezone-aware publication timestamp; the date will not be inferred.")
    evidence_size = len((item.headline or "").strip()) + len((item.summary or "").strip())
    if evidence_size < settings.ai_min_evidence_characters:
        reasons.append(f"Stored RSS headline and summary provide {evidence_size} characters; at least {settings.ai_min_evidence_characters} are required.")
    if previous_run is not None:
        reasons.append(f"An AI run already exists for this observation ({previous_run.status}); inspect its persisted result instead of submitting another model request.")
    return reasons


def _local_demo_blockers(
    item: RSSItem,
    source: NewsSource,
    settings,
    previous_run: AIWorkflowRun | None,
) -> list[str]:
    reasons: list[str] = []
    if settings.app_env != "local" or not settings.local_demo_enabled:
        reasons.append("Enable the local RBI demo explicitly with APP_ENV=local and LOCAL_DEMO_ENABLED=true.")
    if item.id != RBI_DEMO_RSS_ITEM_ID:
        reasons.append("Only the designated RBI RSS observation is allowed in this demo.")
    if not source.enabled:
        reasons.append("The designated RBI development source is disabled.")
    if source.permission_status != "development_testing_only" or source.environment_scope != "local":
        reasons.append("The designated source is no longer restricted to local development testing.")
    if source.source_type != "official_press_release_feed":
        reasons.append("The designated RSS source is not an official press release feed.")
    if not (item.headline or "").strip() or not (item.summary or "").strip() or not item.item_url:
        reasons.append("Stored RSS headline, summary, and source URL are required.")
    if previous_run is not None and previous_run.status != "failed":
        reasons.append(f"A local RBI demo run already exists ({previous_run.status}); inspect its persisted result.")
    return reasons


@api_router.get("/queue", dependencies=[Depends(require_local_studio_access)])
async def queue(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    include_duplicates: bool = False,
) -> list[dict[str, Any]]:
    async with _session(request) as session:
        queue_query = select(RSSItem, NewsSource).join(NewsSource, NewsSource.id == RSSItem.source_id)
        if not include_duplicates:
            queue_query = queue_query.where(RSSItem.duplicate_of_id.is_(None))
        pairs = list((await session.execute(
            queue_query.order_by(RSSItem.fetched_at.desc()).limit(limit).offset(offset)
        )).all())
        if not any(item.id == RBI_DEMO_RSS_ITEM_ID for item, _source in pairs):
            demo_pair = (
                await session.execute(
                    select(RSSItem, NewsSource)
                    .join(NewsSource, NewsSource.id == RSSItem.source_id)
                    .where(RSSItem.id == RBI_DEMO_RSS_ITEM_ID)
                )
            ).one_or_none()
            if demo_pair is not None:
                pairs.append(demo_pair)
        item_ids = [item.id for item, _ in pairs]
        source_ids = list({source.id for _item, source in pairs})
        source_sector_rows = (
            await session.execute(
                select(
                    NewsSourceSector.source_id,
                    Sector.slug,
                    Sector.display_name,
                    NewsSourceSector.mapping_status,
                )
                .join(Sector, Sector.slug == NewsSourceSector.sector_slug)
                .where(NewsSourceSector.source_id.in_(source_ids))
                .order_by(Sector.display_name, Sector.slug)
            )
        ).all() if source_ids else []
        source_hints: dict[UUID, list[dict[str, str]]] = {}
        for source_id, slug, display_name, mapping_status in source_sector_rows:
            source_hints.setdefault(source_id, []).append(
                {"slug": slug, "name": display_name, "status": mapping_status}
            )
        run_rows = (
            await session.execute(
                select(AIWorkflowRun)
                .where(AIWorkflowRun.rss_item_id.in_(item_ids))
                .order_by(AIWorkflowRun.started_at.desc())
            )
        ).scalars().all() if item_ids else []
        latest_run: dict[UUID, AIWorkflowRun] = {}
        for run in run_rows:
            latest_run.setdefault(run.rss_item_id, run)
        local_demo_rows = (
            await session.execute(
                select(AIWorkflowRun, AIDraftVersion)
                .outerjoin(AIDraftVersion, AIDraftVersion.run_id == AIWorkflowRun.id)
                .where(
                    AIWorkflowRun.rss_item_id.in_(item_ids),
                    AIWorkflowRun.workflow_name == RBI_DEMO_WORKFLOW_NAME,
                )
                .order_by(AIWorkflowRun.started_at.desc())
            )
        ).all() if item_ids else []
        latest_local_demo: dict[UUID, tuple[AIWorkflowRun, AIDraftVersion | None]] = {}
        for run, draft in local_demo_rows:
            latest_local_demo.setdefault(run.rss_item_id, (run, draft))
        item_ids = [item.id for item, _ in pairs]
        identities = {item_id: identity_id for item_id, identity_id in (await session.execute(select(ArticleIdentityObservation.rss_item_id, ArticleIdentityObservation.article_identity_id).where(ArticleIdentityObservation.rss_item_id.in_(item_ids)))).all()} if item_ids else {}
        memberships = {item_id: cluster_id for item_id, cluster_id in (await session.execute(select(StoryClusterMembership.rss_item_id, StoryClusterMembership.cluster_id).where(StoryClusterMembership.rss_item_id.in_(item_ids), StoryClusterMembership.status == "active"))).all()} if item_ids else {}
        rows: list[dict[str, Any]] = []
        for item, source in pairs:
            local_demo = latest_local_demo.get(item.id)
            local_demo_run = local_demo[0] if local_demo else None
            local_demo_draft = local_demo[1] if local_demo else None
            local_demo_blockers = _local_demo_blockers(
                item,
                source,
                request.app.state.settings,
                local_demo_run,
            ) if item.id == RBI_DEMO_RSS_ITEM_ID else []
            rows.append({
                "id": str(item.id),
                "headline": item.headline,
                "item_url": item.item_url,
                "summary": item.summary,
                "publisher": source.name,
                "evidence_sector_slugs": [
                    slug
                    for slug in SECTOR_AGENT_PROFILES
                    if _story_profile(item, slug).status == "matched"
                ],
                "source_status": "enabled" if source.enabled else "disabled",
                "source_type": source.source_type,
                "source_environment_scope": source.environment_scope,
                "sector": source.sector,
                "legacy_source_sector_hint": source.sector,
                "source_sector_hints": source_hints.get(source.id, []),
                "published_at": item.published_at.isoformat() if item.published_at else None,
                "published_at_unknown": item.published_at is None,
                "fetched_at": item.fetched_at.isoformat(),
                "summary_available": bool(item.summary and item.summary.strip()),
                "duplicate": item.duplicate_of_id is not None,
                "duplicate_of_id": str(item.duplicate_of_id) if item.duplicate_of_id else None,
                "age_policy_status": item.age_policy_status,
                "processing_eligible": item.processing_eligible,
                "source_permission": source.permission_status,
                "source_extraction_permission": source.article_extraction_permission_status,
                "source_retention_permission": source.article_text_retention_permission_status,
                "article_identity_id": str(identities[item.id]) if item.id in identities else None,
                "event_identity": str(memberships[item.id]) if item.id in memberships else None,
                "ai_run_id": str(latest_run[item.id].id) if item.id in latest_run else None,
                "ai_run_status": latest_run[item.id].status if item.id in latest_run else None,
                "generation_eligible": not _generation_blockers(item, source, request.app.state.settings, latest_run.get(item.id)),
                "generation_blockers": _generation_blockers(item, source, request.app.state.settings, latest_run.get(item.id)),
                "local_demo_target": item.id == RBI_DEMO_RSS_ITEM_ID,
                "local_demo_enabled": (
                    request.app.state.settings.app_env == "local"
                    and request.app.state.settings.local_demo_enabled
                ),
                "local_demo_run_id": str(local_demo_run.id) if local_demo_run else None,
                "local_demo_status": local_demo_run.status if local_demo_run else None,
                "local_demo_draft_id": str(local_demo_draft.id) if local_demo_draft else None,
                "local_demo_eligible": item.id == RBI_DEMO_RSS_ITEM_ID and not local_demo_blockers,
                "local_demo_blockers": local_demo_blockers,
                "hold_reasons": (["duplicate observation"] if item.duplicate_of_id else [])
                + (["publication age unknown"] if item.age_policy_status == "unknown" else [])
                + (["outside freshness policy"] if item.age_policy_status not in {"within_maximum_age", "maximum_age_not_configured", "unknown"} else [])
                + (["processing not eligible"] if not item.processing_eligible else [])
                + (["source disabled"] if not source.enabled else [])
                + (["development-only permission"] if source.permission_status == "development_testing_only" else [])
                + (["AI workflow failed"] if item.id in latest_run and latest_run[item.id].status == "failed" else []),
            })
        return rows


@api_router.get("/ai-runs", dependencies=[Depends(require_local_studio_access)])
async def ai_runs(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    if not 1 <= limit <= 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    async with _session(request) as session:
        pairs = (
            await session.execute(
                select(AIWorkflowRun, AIDraftVersion)
                .outerjoin(AIDraftVersion, AIDraftVersion.run_id == AIWorkflowRun.id)
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(limit)
            )
        ).all()
        run_ids = [run.id for run, _ in pairs]
        step_rows = (
            await session.execute(
                select(AIWorkflowStep).where(AIWorkflowStep.run_id.in_(run_ids))
            )
        ).scalars().all() if run_ids else []
        evidence_counts = await session.execute(
            select(AIWorkflowEvidence.run_id, func.count(AIWorkflowEvidence.id))
            .where(AIWorkflowEvidence.run_id.in_(run_ids))
            .group_by(AIWorkflowEvidence.run_id)
        ) if run_ids else None
        counts_by_run = {
            str(run_id): int(count)
            for run_id, count in (evidence_counts.all() if evidence_counts is not None else [])
        }
        steps_by_run: dict[str, list[dict[str, Any]]] = {}
        for step in step_rows:
            steps_by_run.setdefault(str(step.run_id), []).append(
                {
                    "name": step.step_name,
                    "status": step.status,
                    "model": step.model,
                    "started_at": step.started_at.isoformat(),
                    "completed_at": step.completed_at.isoformat() if step.completed_at else None,
                    "error_code": step.error_code,
                }
            )
        return [
            {
                "run_id": str(run.id),
                "rss_item_id": str(run.rss_item_id) if run.rss_item_id else None,
                "workflow": run.workflow_name,
                "workflow_version": run.workflow_version,
                "sector_slug": run.requested_sector_slug,
                "topic": (
                    run.source_snapshot.get("topic")
                    if isinstance(run.source_snapshot, dict)
                    else None
                ),
                "model": run.model,
                "status": run.status,
                "started_at": run.started_at.isoformat(),
                "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                "error_code": run.error_code,
                "error_summary": run.error_detail,
                "evidence_count": counts_by_run.get(str(run.id), 0),
                "draft": {
                    "id": str(draft.id),
                    "title": draft.title,
                    "status": draft.status,
                } if draft else None,
                "steps": steps_by_run.get(str(run.id), []),
            }
            for run, draft in pairs
        ]


def _require_cluster_idempotency_key(value: str | None) -> str:
    clean = (value or "").strip()
    if not clean:
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header is required for cluster proposals and decisions.",
        )
    return clean


def _cluster_proposal_payload(proposal: StoryClusterProposal) -> dict[str, Any]:
    return {
        "proposal_id": str(proposal.id),
        "status": proposal.status,
        "rss_item_id": str(proposal.rss_item_id),
        "target_cluster_id": str(proposal.target_cluster_id) if proposal.target_cluster_id else None,
        "proposed_cluster_id": str(proposal.proposed_cluster_id),
        "event_assessment_id": str(proposal.event_assessment_id) if proposal.event_assessment_id else None,
        "reason": proposal.reason,
        "actor_reference": proposal.actor_reference,
        "created_at": proposal.created_at.isoformat(),
        "decided_at": proposal.decided_at.isoformat() if proposal.decided_at else None,
    }


def _cluster_command_payload(result: ClusterCommandResult) -> dict[str, Any]:
    return {
        "operation": result.operation,
        "proposal_id": str(result.proposal_id) if result.proposal_id else None,
        "decision_id": str(result.decision_id),
        "cluster_id": str(result.cluster_id) if result.cluster_id else None,
    }


@api_router.get("/clusters", dependencies=[Depends(require_local_studio_access)])
async def list_story_clusters(request: Request, limit: int = Query(50, ge=1, le=200)) -> list[dict[str, Any]]:
    """List active human-confirmed clusters and their retained RSS memberships."""
    async with _session(request) as session:
        clusters = list(
            (
                await session.scalars(
                    select(StoryCluster)
                    .where(StoryCluster.status == "active")
                    .order_by(StoryCluster.created_at.desc())
                    .limit(limit)
                )
            ).all()
        )
        cluster_ids = [cluster.id for cluster in clusters]
        members_by_cluster: dict[UUID, list[dict[str, Any]]] = {}
        if cluster_ids:
            rows = (
                await session.execute(
                    select(StoryClusterMembership, RSSItem, NewsSource)
                    .join(RSSItem, RSSItem.id == StoryClusterMembership.rss_item_id)
                    .join(NewsSource, NewsSource.id == RSSItem.source_id)
                    .where(
                        StoryClusterMembership.cluster_id.in_(cluster_ids),
                        StoryClusterMembership.status == "active",
                    )
                )
            ).all()
            for membership, item, source in rows:
                members_by_cluster.setdefault(membership.cluster_id, []).append(
                    {
                        "membership_id": str(membership.id),
                        "rss_item_id": str(item.id),
                        "publisher": source.name,
                        "headline": item.headline,
                        "summary_available": bool(item.summary and item.summary.strip()),
                        "url": item.item_url,
                        "joined_at": membership.joined_at.isoformat(),
                    }
                )
        return [
            {
                "cluster_id": str(cluster.id),
                "status": cluster.status,
                "created_at": cluster.created_at.isoformat(),
                "updated_at": cluster.updated_at.isoformat(),
                "members": members_by_cluster.get(cluster.id, []),
            }
            for cluster in clusters
        ]


@api_router.get("/clusters/proposals", dependencies=[Depends(require_local_studio_access)])
async def list_cluster_proposals(
    request: Request,
    status: Literal["proposed", "accepted", "rejected"] | None = Query(default=None),
    limit: int = Query(50, ge=1, le=200),
) -> list[dict[str, Any]]:
    """List review-gated cluster proposals; no membership is created by listing."""
    async with _session(request) as session:
        statement = (
            select(StoryClusterProposal, RSSItem.headline)
            .join(RSSItem, RSSItem.id == StoryClusterProposal.rss_item_id)
            .order_by(StoryClusterProposal.created_at.desc())
            .limit(limit)
        )
        if status is not None:
            statement = statement.where(StoryClusterProposal.status == status)
        rows = (await session.execute(statement)).all()
        return [
            {**_cluster_proposal_payload(proposal), "headline": headline}
            for proposal, headline in rows
        ]


@api_router.post(
    "/clusters/proposals",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def propose_cluster_membership(
    request: Request,
    body: ClusterProposalBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """Record an explicit membership proposal; a separate accept decision is required."""
    key = _require_cluster_idempotency_key(idempotency_key)
    actor = request.state.editorial_identity
    async with _session(request) as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        try:
            proposal = await service.propose_membership(
                body.rss_item_id,
                actor_reference=actor,
                reason=body.reason,
                idempotency_key=key,
                evidence=tuple(
                    EvidenceReference(ref.rss_item_id, ref.field_name)
                    for ref in body.evidence
                ),
                target_cluster_id=body.target_cluster_id,
                event_assessment_id=body.event_assessment_id,
            )
        except ClusterDecisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except ClusterDecisionError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        payload = _cluster_proposal_payload(proposal)
    return payload


@api_router.post(
    "/clusters/proposals/{proposal_id}/accept",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def accept_cluster_proposal(
    request: Request,
    proposal_id: UUID,
    body: ClusterDecisionBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """Accept one proposal and create its membership under a separate human decision."""
    key = _require_cluster_idempotency_key(idempotency_key)
    actor = request.state.editorial_identity
    async with _session(request) as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        try:
            result = await service.accept_membership(
                proposal_id,
                actor_reference=actor,
                reason=body.reason,
                idempotency_key=key,
            )
        except ClusterDecisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except ClusterDecisionError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        payload = _cluster_command_payload(result)
    return payload


@api_router.post(
    "/clusters/proposals/{proposal_id}/reject",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def reject_cluster_proposal(
    request: Request,
    proposal_id: UUID,
    body: ClusterDecisionBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """Reject one proposal without creating or changing any membership."""
    key = _require_cluster_idempotency_key(idempotency_key)
    actor = request.state.editorial_identity
    async with _session(request) as session:
        service = StoryClusterService(SQLAlchemyStoryClusterStore(session))
        try:
            result = await service.reject_relationship(
                proposal_id,
                actor_reference=actor,
                reason=body.reason,
                idempotency_key=key,
            )
        except ClusterDecisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except ClusterDecisionError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        payload = _cluster_command_payload(result)
    return payload


def _publisher_independence_status(source_snapshot: Any) -> str:
    if not isinstance(source_snapshot, dict):
        return "unknown"
    value = source_snapshot.get("publisher_independence")
    if isinstance(value, dict):
        status = value.get("status")
        return status if isinstance(status, str) and status else "unknown"
    if isinstance(value, str) and value:
        return value
    return "unknown"


@api_router.post(
    "/observations/{rss_item_id}/finance-multi-source/generate",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def generate_finance_multi_source_draft(
    request: Request,
    rss_item_id: UUID,
    body: FinanceMultiSourceGenerationBody,
) -> dict[str, Any]:
    """Generate an unapproved Finance draft from an explicitly confirmed cluster."""
    if body.sector_slug != "finance-banking":
        raise HTTPException(status_code=422, detail="This action is restricted to Finance and Banking.")
    raise HTTPException(
        status_code=410,
        detail="The synchronous Finance-only workflow is retired. Use the sector room's durable multi-source pipeline.",
    )
    lock = request.app.state.ai_generation_locks.setdefault(rss_item_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="A generation request for this anchor observation is already running.")
    await lock.acquire()
    try:
        from india_global_news_api.ai.provider import compose_application_ai_runner
        from india_global_news_api.ai.workflow import MultiSourceFinanceWorkflowService

        settings = request.app.state.settings
        repository = SQLAlchemyAIWorkflowRepository(
            request.app.state.session_factory,
            publisher_registry=getattr(
                request.app.state, "publisher_independence_registry", None
            ),
        )
        authorizer = SQLAlchemyMultiSourceEligibilityAuthorizer(repository, settings)
        runner = compose_application_ai_runner(settings, multi_source_authorizer=authorizer)
        service = MultiSourceFinanceWorkflowService(repository, runner, settings, authorizer)
        try:
            result = await service.run(rss_item_id, sector_slug=body.sector_slug)
        except MultiSourceSelectionError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        if result.status != "needs_review":
            async with _session(request) as session:
                run = await session.get(AIWorkflowRun, result.run_id)
                code = run.error_code if run is not None else None
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Finance multi-source generation failed; no draft was approved or published.",
                    "run_id": str(result.run_id),
                    "error_code": code,
                },
            )
        async with _session(request) as session:
            draft_id = await session.scalar(
                select(AIDraftVersion.id).where(AIDraftVersion.run_id == result.run_id)
            )
            run = await session.get(AIWorkflowRun, result.run_id)
        if draft_id is None:
            raise HTTPException(status_code=500, detail="The completed Finance run has no persisted draft.")
        detail = await article_detail(request, draft_id)
        detail["generation"] = {
            "sector_slug": "finance-banking",
            "workflow": CURRENT_WORKFLOW_NAME,
            "publisher_independence": _publisher_independence_status(
                run.source_snapshot if run is not None else None
            ),
            "editorial_status": "unapproved",
            "publication_readiness": "HOLD",
        }
        return detail
    finally:
        lock.release()


@api_router.post("/observations/{rss_item_id}/generate", status_code=202, dependencies=[Depends(require_local_studio_write)])
async def generate_observation_draft(
    request: Request,
    rss_item_id: UUID,
    body: SectorGenerationBody,
) -> JSONResponse:
    raise HTTPException(
        status_code=410,
        detail="Single-observation generation is retired. Use a sector story candidate that meets the verified publisher gate.",
    )
    requested_sector_slug = body.sector_slug
    requested_profile = None
    if requested_sector_slug is not None:
        try:
            requested_profile = get_sector_agent_profile(requested_sector_slug)
        except UnknownSectorAgentProfile:
            raise HTTPException(status_code=422, detail="No specialist profile exists for the requested sector.") from None
    lock = request.app.state.ai_generation_locks.setdefault(rss_item_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="A generation request for this observation is already running.")
    await lock.acquire()
    task: asyncio.Task | None = None
    try:
        async with _session(request) as session:
            pair = (await session.execute(
                select(RSSItem, NewsSource)
                .join(NewsSource, NewsSource.id == RSSItem.source_id)
                .where(RSSItem.id == rss_item_id)
            )).one_or_none()
            if pair is None:
                raise HTTPException(status_code=404, detail="RSS observation not found")
            item, source = pair
            if requested_profile is not None:
                resolution = resolve_sector_agent_profile(
                    {
                        "headline": item.headline or "",
                        "summary": item.summary or "",
                    },
                    requested_sector_slug=requested_profile.sector_slug,
                )
                if resolution.status != "matched":
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "Stored story evidence does not support the selected sector room.",
                            "sector_slug": requested_profile.sector_slug,
                            "classification_status": resolution.status,
                        },
                    )
                relevance = _legacy_relevance(item, requested_profile.sector_slug)
                if relevance is not None and not relevance.matched:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "Stored story evidence is not relevant to the selected sector room.",
                            "sector_slug": requested_profile.sector_slug,
                            "classification_status": resolution.status,
                            "relevance": relevance.metric(),
                        },
                    )
                mapping_status = await session.scalar(
                    select(NewsSourceSector.mapping_status).where(
                        NewsSourceSector.source_id == source.id,
                        NewsSourceSector.sector_slug == requested_profile.sector_slug,
                    )
                )
                if mapping_status != "reviewed":
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "The source has no reviewed mapping to the selected sector room.",
                            "sector_slug": requested_profile.sector_slug,
                            "mapping_status": mapping_status or "missing",
                        },
                    )
            previous_run = await session.scalar(
                select(AIWorkflowRun)
                .where(AIWorkflowRun.rss_item_id == rss_item_id)
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(1)
            )
            blockers = _generation_blockers(item, source, request.app.state.settings, previous_run)
            if blockers:
                raise HTTPException(status_code=409, detail={"message": "Draft generation is disabled for this RSS observation.", "blockers": blockers})

        from india_global_news_api.ai.persistence import SQLAlchemyAIWorkflowRepository
        from india_global_news_api.ai.provider import CrewAIQwenFlowRunner
        from india_global_news_api.ai.workflow import AIWorkflowService

        settings = request.app.state.settings
        service = AIWorkflowService(
            SQLAlchemyAIWorkflowRepository(request.app.state.session_factory),
            CrewAIQwenFlowRunner(settings),
            settings,
        )
        loop = asyncio.get_running_loop()
        started: asyncio.Future[UUID] = loop.create_future()

        async def acknowledge_started(run_id: UUID) -> None:
            if not started.done():
                started.set_result(run_id)

        async def run_and_release() -> None:
            try:
                await service.run(
                    rss_item_id,
                    requested_sector_slug=requested_sector_slug,
                    on_run_started=acknowledge_started,
                )
            finally:
                lock.release()

        task = asyncio.create_task(run_and_release(), name=f"igen-ai-{rss_item_id}")
        request.app.state.ai_generation_tasks.add(task)

        def completed(done: asyncio.Task) -> None:
            request.app.state.ai_generation_tasks.discard(done)
            if not started.done():
                if done.cancelled():
                    started.set_exception(RuntimeError("Workflow stopped before its run was persisted"))
                else:
                    error = done.exception()
                    started.set_exception(error or RuntimeError("Workflow finished before its run was persisted"))

        task.add_done_callback(completed)
        try:
            run_id = await asyncio.wait_for(asyncio.shield(started), timeout=20)
        except asyncio.TimeoutError:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            raise HTTPException(status_code=503, detail="Workflow startup did not persist a run within 20 seconds; no model request was started.") from None
        except Exception as error:
            logger.exception("Could not persist the start of an explicitly requested AI workflow", extra={"rss_item_id": str(rss_item_id)})
            raise HTTPException(status_code=503, detail=f"Workflow could not start ({type(error).__name__}); inspect the API log for the request failure.") from None
        return JSONResponse(status_code=202, content={"run_id": str(run_id), "rss_item_id": str(rss_item_id), "sector_slug": requested_profile.sector_slug if requested_profile else None, "profile_id": requested_profile.profile_id if requested_profile else None, "status": "started", "model": settings.ai_model, "provider": "ollama_native_chat", "message": "Run persisted. CrewAI is processing the stored RSS headline and summary; no article page will be fetched."})
    except Exception:
        if task is None and lock.locked():
            lock.release()
        raise


@api_router.post(
    "/observations/{rss_item_id}/local-demo/generate",
    status_code=202,
    dependencies=[Depends(require_local_demo_editor_write)],
)
async def generate_local_rbi_demo_article(request: Request, rss_item_id: UUID) -> JSONResponse:
    if rss_item_id != RBI_DEMO_RSS_ITEM_ID:
        raise HTTPException(status_code=404, detail="Not found")

    lock = request.app.state.ai_generation_locks.setdefault(rss_item_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="A generation request for this observation is already running.")
    await lock.acquire()
    task: asyncio.Task | None = None
    try:
        async with _session(request) as session:
            previous_run = await session.scalar(
                select(AIWorkflowRun)
                .where(
                    AIWorkflowRun.rss_item_id == rss_item_id,
                    AIWorkflowRun.workflow_name == RBI_DEMO_WORKFLOW_NAME,
                    AIWorkflowRun.status != "failed",
                )
                .order_by(AIWorkflowRun.started_at.desc())
                .limit(1)
            )
            if previous_run is not None:
                raise HTTPException(
                    status_code=409,
                    detail="A local RBI demo run already exists; inspect its persisted result instead of generating another article.",
                )

        from india_global_news_api.ai.provider import NativeOllamaProvider

        settings = request.app.state.settings
        workflow = LocalRbiDemoWorkflow(
            request.app.state.session_factory,
            settings,
            NativeOllamaProvider(local_demo_settings(settings)),
        )
        try:
            prepared = await workflow.prepare()
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        async def run_and_release() -> None:
            try:
                await workflow.execute(prepared)
            finally:
                lock.release()

        task = asyncio.create_task(
            run_and_release(),
            name=f"igen-local-rbi-demo-{rss_item_id}",
        )
        request.app.state.ai_generation_tasks.add(task)

        def completed(done: asyncio.Task) -> None:
            request.app.state.ai_generation_tasks.discard(done)
            if done.cancelled():
                logger.error(
                    "Local RBI demo generation task was cancelled",
                    extra={"run_id": str(prepared.run_id), "rss_item_id": str(rss_item_id)},
                )
                return
            error = done.exception()
            if error is not None:
                logger.error(
                    "Local RBI demo generation task failed",
                    extra={
                        "run_id": str(prepared.run_id),
                        "rss_item_id": str(rss_item_id),
                        "error_type": type(error).__name__,
                    },
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(completed)
        return JSONResponse(
            status_code=202,
            content={
                "run_id": str(prepared.run_id),
                "rss_item_id": str(rss_item_id),
                "status": "started",
                "model": "qwen3:4b-instruct",
                "provider": "ollama_native_chat",
                "message": "Local RBI demo run persisted. One native Ollama request will use only the stored RSS headline and summary.",
            },
        )
    except Exception:
        if task is None and lock.locked():
            lock.release()
        raise


@api_router.get("/source-candidates", dependencies=[Depends(require_local_studio_access)])
async def source_candidates(request: Request) -> list[dict[str, Any]]:
    async with _session(request) as session:
        rows = list((await session.scalars(select(SourceCandidateRequest).order_by(SourceCandidateRequest.created_at.desc()).limit(200))).all())
    catalogue = [{"id": f"catalogue:{candidate.code}", "publisher": candidate.publisher, "domain": (candidate.discovery_reference or "").split("/")[2] if candidate.discovery_reference and "://" in candidate.discovery_reference else "Not selected", "discovery_url": candidate.discovery_reference, "feed_url": candidate.direct_feed_url, "category": candidate.category, "sector_slugs": [], "technical_status": candidate.state, "rights_status": candidate.rights_state, "note": candidate.note, "catalogue_entry": True} for candidate in SOURCE_DISCOVERY_CATALOGUE]
    submitted = [{"id": str(row.id), "publisher": row.publisher, "domain": row.domain, "discovery_url": row.discovery_url, "feed_url": row.feed_url, "category": row.category, "sector_slugs": row.sector_slugs, "technical_status": row.technical_status, "rights_status": row.rights_status, "extraction_permission": row.extraction_permission, "retention_permission": row.retention_permission, "created_at": row.created_at.isoformat(), "catalogue_entry": False} for row in rows]
    return catalogue + submitted



@api_router.post(
    "/source-candidates",
    status_code=201,
    dependencies=[Depends(require_local_studio_write)],
)
async def submit_source_candidate(
    body: CandidateBody,
    request: Request,
) -> dict[str, Any]:
    from urllib.parse import urlsplit

    for value in [body.discovery_url, *([body.feed_url] if body.feed_url else [])]:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise HTTPException(
                status_code=422,
                detail="Discovery and feed URLs must be absolute HTTPS URLs",
            )

    domain = body.domain.lower().strip().removeprefix("www.")
    parsed_domain = urlsplit("https://" + domain)

    if parsed_domain.hostname != domain or "." not in domain:
        raise HTTPException(
            status_code=422,
            detail="Enter a hostname without path or credentials",
        )

    for candidate_url in [
        body.discovery_url,
        *([body.feed_url] if body.feed_url else []),
    ]:
        candidate_host = urlsplit(candidate_url).hostname or ""
        if candidate_host != domain and not candidate_host.endswith("." + domain):
            raise HTTPException(
                status_code=422,
                detail="Discovery and feed URLs must belong to the submitted publisher domain",
            )

    if any(
        re.fullmatch(r"[a-z0-9-]{1,100}", slug) is None
        for slug in body.sector_slugs
    ):
        raise HTTPException(
            status_code=422,
            detail="Sector mappings must use lowercase provisional slugs",
        )

    async with _session(request) as session:
        # Only canonical sectors may be linked to a registered source.
        if body.sector_slugs:
            existing_slugs = set(
                (
                    await session.scalars(
                        select(Sector.slug).where(
                            Sector.slug.in_(body.sector_slugs)
                        )
                    )
                ).all()
            )
            unknown_slugs = sorted(set(body.sector_slugs) - existing_slugs)
            if unknown_slugs:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "message": "Unknown sector slugs",
                        "unknown_sector_slugs": unknown_slugs,
                    },
                )

        row = SourceCandidateRequest(
            publisher=body.publisher.strip(),
            domain=domain,
            discovery_url=body.discovery_url,
            feed_url=body.feed_url,
            category=body.category.strip(),
            sector_slugs=body.sector_slugs,
            country=body.country,
            language=body.language,
            technical_status=(
                "PENDING_TECHNICAL_VALIDATION"
                if body.feed_url
                else "DISCOVERY_ONLY"
            ),
            rights_status="PENDING_LICENSE_REVIEW",
            extraction_permission="unknown",
            retention_permission="unknown",
            attribution=body.attribution,
            created_by=request.app.state.settings.editorial_editor_identity,
        )
        session.add(row)
        await session.flush()

        registered_source = None

        if body.feed_url:
            registered_source = await session.scalar(
                select(NewsSource).where(
                    NewsSource.feed_url == body.feed_url
                )
            )

            if registered_source is None:
                source_code = (
                    "candidate-"
                    + hashlib.sha256(
                        body.feed_url.encode("utf-8")
                    ).hexdigest()[:24]
                )

                registered_source = NewsSource(
                    code=source_code,
                    name=body.publisher.strip(),
                    feed_url=body.feed_url,
                    source_type="unclassified_rss",
                    permission_status="unknown",
                    article_extraction_permission_status="unknown",
                    article_text_retention_permission_status="unknown",
                    enabled=False,
                    environment_scope="none",
                    source_tags=[],
                    language=body.language,
                    country=body.country,
                    category=body.category.strip(),
                    health_status="unknown",
                )
                session.add(registered_source)
                await session.flush()

                for sector_slug in body.sector_slugs:
                    session.add(
                        NewsSourceSector(
                            source_id=registered_source.id,
                            sector_slug=sector_slug,
                            mapping_status="review_required",
                            provenance="source_candidate_submission",
                            reviewed_by=None,
                            reviewed_at=None,
                        )
                    )

        await session.commit()
        await session.refresh(row)

        return {
            "id": str(row.id),
            "status": row.technical_status,
            "rights_status": row.rights_status,
            "source_id": (
                str(registered_source.id)
                if registered_source is not None
                else None
            ),
            "source_enabled": (
                registered_source.enabled
                if registered_source is not None
                else False
            ),
            "active": False,
        }

@api_router.post("/sources/{source_id}/poll", dependencies=[Depends(require_local_studio_write)])
async def manual_poll(
    request: Request,
    source_id: UUID,
    sector_slug: str = Query(min_length=1, max_length=80),
) -> dict[str, Any]:
    async with _session(request) as session:
        authorization = await authorize_directory_source_collection(
            session,
            source_id=source_id,
            sector_slug=sector_slug,
            app_env=request.app.state.settings.app_env,
        )
        if not authorization.allowed:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "This feed is not eligible for collection in the requested directory sector.",
                    "blockers": directory_blocker_messages(authorization.reasons),
                },
            )
        try:
            summary = await poll_registered_source(
                session, source_id=source_id, sector_slug=sector_slug,
                settings=request.app.state.settings,
                fetcher=RssHttpFetcher(request.app.state.settings),
            )
        except DirectoryCollectionBlockedError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Directory collection eligibility changed before polling.",
                    "blockers": exc.blockers,
                },
            ) from None
        except LookupError:
            raise HTTPException(status_code=404, detail="Registered source not found") from None
    return {"poll_run_id": str(summary.poll_run_id), "source_id": str(summary.source_id), "status": summary.status, "http_status": summary.http_status, "stored_observation_count": summary.stored_observation_count, "error_summary": summary.error_summary}


@api_router.get("/articles/{draft_version_id}", dependencies=[Depends(require_local_studio_access)])
async def article_detail(request: Request, draft_version_id: UUID) -> dict[str, Any]:
    """Return one persisted, private AI draft with its RSS evidence and audit trail."""

    async with _session(request) as session:
        draft = await session.get(AIDraftVersion, draft_version_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        run = await session.get(AIWorkflowRun, draft.run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Draft workflow run not found")
        source = await session.get(NewsSource, run.source_id) if run.source_id else None
        item = await session.get(RSSItem, run.rss_item_id) if run.rss_item_id else None
        source_snapshot = run.source_snapshot if isinstance(run.source_snapshot, dict) else {}
        provider_sources = source_snapshot.get("sources", [])
        if not isinstance(provider_sources, list):
            provider_sources = []
        if (source is None or item is None) and not provider_sources:
            raise HTTPException(status_code=404, detail="Draft source record not found")

        evidence_rows = (
            await session.execute(
                select(AIWorkflowEvidence, RSSItem)
                .outerjoin(RSSItem, RSSItem.id == AIWorkflowEvidence.rss_item_id)
                .where(AIWorkflowEvidence.run_id == run.id)
                .order_by(AIWorkflowEvidence.rss_item_id, AIWorkflowEvidence.field_name)
            )
        ).all()
        is_multi_source_run = is_multisource_run(run)
        multi_sources: list[dict[str, Any]] = []
        if is_multi_source_run:
            source_ids = {evidence.source_id for evidence, _observation in evidence_rows if evidence.source_id}
            source_records = (
                await session.scalars(select(NewsSource).where(NewsSource.id.in_(source_ids)))
            ).all() if source_ids else []
            sources_by_id = {record.id: record for record in source_records}
            seen_observations: set[tuple[UUID | None, UUID | None]] = set()
            for evidence, observation in evidence_rows:
                key = (evidence.source_id, evidence.rss_item_id)
                if key in seen_observations:
                    continue
                seen_observations.add(key)
                linked_source = sources_by_id.get(evidence.source_id)
                multi_sources.append(
                    {
                        "source_id": str(evidence.source_id) if evidence.source_id else None,
                        "rss_item_id": str(evidence.rss_item_id) if evidence.rss_item_id else None,
                        "provider": evidence.publisher or (linked_source.name if linked_source else "Stored RSS publisher"),
                        "publisher": evidence.publisher or (linked_source.name if linked_source else "Publisher unavailable"),
                        "url": evidence.source_url,
                        "published_at": evidence.source_published_at.isoformat() if evidence.source_published_at else None,
                        "license": linked_source.permission_status if linked_source else "unknown",
                        "source_type": linked_source.source_type if linked_source else "retained_rss_observation",
                    }
                )
        evidence_by_id = {evidence.id: (evidence, observation) for evidence, observation in evidence_rows}
        claims = list(
            (
                await session.scalars(
                    select(AIDraftClaim)
                    .where(AIDraftClaim.draft_version_id == draft.id)
                    .order_by(AIDraftClaim.ordinal)
                )
            ).all()
        )
        claim_ids = [claim.id for claim in claims]
        mappings = (
            await session.execute(
                select(AIDraftClaimEvidence.claim_id, AIDraftClaimEvidence.evidence_id)
                .where(AIDraftClaimEvidence.claim_id.in_(claim_ids))
            )
        ).all() if claim_ids else []
        evidence_ids_by_claim: dict[UUID, list[UUID]] = {}
        for claim_id, evidence_id in mappings:
            evidence_ids_by_claim.setdefault(claim_id, []).append(evidence_id)

        steps = list(
            (
                await session.scalars(
                    select(AIWorkflowStep)
                    .where(AIWorkflowStep.run_id == run.id)
                    .order_by(AIWorkflowStep.started_at, AIWorkflowStep.step_name)
                )
            ).all()
        )
        findings = list(
            (
                await session.scalars(
                    select(AIEditorialFinding)
                    .where(AIEditorialFinding.draft_version_id == draft.id)
                    .order_by(AIEditorialFinding.created_at, AIEditorialFinding.code)
                )
            ).all()
        )
        article_step = next(
            (step for step in steps if step.step_name == "article_manufacturing" and step.result),
            None,
        )
        duration_seconds = (
            max(0.0, (run.completed_at - run.started_at).total_seconds())
            if run.completed_at is not None
            else None
        )
        blocking_reasons = [finding.detail for finding in findings if finding.severity == "blocking"]
        revisions = list((await session.scalars(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number))).all())
        reviews = list((await session.scalars(select(EditorialReviewDecision).where(EditorialReviewDecision.draft_version_id == draft.id).order_by(EditorialReviewDecision.created_at, EditorialReviewDecision.id))).all())
        attempts = list((await session.scalars(select(PublishingAttempt).where(PublishingAttempt.draft_version_id == draft.id).order_by(PublishingAttempt.created_at.desc()))).all())
        published_rows = list((await session.scalars(select(PublishedArticle).where(PublishedArticle.draft_version_id == draft.id).order_by(PublishedArticle.published_at.desc()))).all())
        published_ids = [row.id for row in published_rows]
        corrections = list((await session.scalars(select(ArticleCorrection).where(ArticleCorrection.article_id.in_(published_ids)).order_by(ArticleCorrection.created_at))).all()) if published_ids else []
        latest_revision = revisions[-1] if revisions else None
        latest_review = reviews[-1] if reviews else None
        article_json = (latest_revision.article_json if latest_revision else None) or (article_step.result if article_step is not None else None)
        current_title = latest_revision.title if latest_revision else draft.title
        current_markdown = latest_revision.markdown if latest_revision else draft.markdown
        approval = await _current_human_approval(
            session,
            draft=draft,
            revision=latest_revision,
            title=current_title or "",
            markdown=current_markdown or "",
        )
        review_revision_is_current = (
            latest_review is not None
            and latest_review.revision_id == (latest_revision.id if latest_revision else None)
        )
        review_is_current = bool(approval["approved"])
        reader_blockers, *_ = await _reader_publication_context(
            session, draft, request.app.state.settings, local_demo=is_local_demo_run(run)
        )
        source_response = (
            {
                "id": str(source.id) if source else None,
                "publisher": "Multiple retained RSS publishers",
                "source_type": "confirmed_cluster_multi_source_rss",
                "permission_status": "per-observation eligibility checked",
                "environment_scope": request.app.state.settings.app_env,
                "extraction_permission": "not used",
                "retention_permission": "not used by generation; retained RSS fields only",
                "headline": item.headline if item else None,
                "url": item.item_url if item else None,
                "published_at": item.published_at.isoformat() if item and item.published_at else None,
                "publication_date_label": "See each retained RSS observation below",
                "age_policy_status": item.age_policy_status if item else "unknown",
                "processing_eligible": bool(item and item.processing_eligible),
                "rss_observation_id": str(item.id) if item else None,
                "source_count": len(multi_sources),
                "observation_count": len(multi_sources),
                "publisher_count": len(
                    {source_row["publisher"].strip().casefold() for source_row in multi_sources}
                ),
                "publisher_independence": _publisher_independence_status(
                    run.source_snapshot
                ),
                "sources": multi_sources,
            }
            if is_multi_source_run
            else
            {
                "id": str(source.id),
                "publisher": source.name,
                "source_type": source.source_type,
                "permission_status": source.permission_status,
                "environment_scope": source.environment_scope,
                "extraction_permission": source.article_extraction_permission_status,
                "retention_permission": source.article_text_retention_permission_status,
                "headline": item.headline,
                "url": item.item_url,
                "published_at": item.published_at.isoformat() if item.published_at else None,
                "publication_date_label": item.published_at.isoformat() if item.published_at else "Date unavailable",
                "age_policy_status": item.age_policy_status,
                "processing_eligible": item.processing_eligible,
                "rss_observation_id": str(item.id),
                "source_count": 1,
                "sources": [
                    {
                        "provider": source.name,
                        "publisher": source.name,
                        "url": item.item_url,
                        "published_at": item.published_at.isoformat() if item.published_at else None,
                        "license": source.permission_status,
                    }
                ],
            }
            if source is not None and item is not None
            else {
                "id": None,
                "publisher": (
                    provider_sources[0].get("publisher")
                    if provider_sources and isinstance(provider_sources[0], dict)
                    else "Permissioned source bundle"
                ),
                "source_type": "permissioned_provider_bundle",
                "permission_status": "approved",
                "environment_scope": request.app.state.settings.app_env,
                "extraction_permission": "not_applicable",
                "retention_permission": "transient_generation_only",
                "headline": source_snapshot.get("topic"),
                "url": provider_sources[0].get("url") if provider_sources and isinstance(provider_sources[0], dict) else None,
                "published_at": provider_sources[0].get("published_at") if provider_sources and isinstance(provider_sources[0], dict) else None,
                "publication_date_label": "See source dates below",
                "age_policy_status": "provider_source_dates",
                "processing_eligible": True,
                "rss_observation_id": None,
                "source_count": len(provider_sources),
                "sources": provider_sources,
            }
        )
        return {
            "draft": {
                "id": str(draft.id),
                "run_id": str(run.id),
                "version": draft.version,
                "status": draft.status,
                "title": current_title,
                "markdown": current_markdown,
                "created_at": draft.created_at.isoformat(),
                "editorial_state": (
                    latest_review.decision.upper()
                    if review_revision_is_current
                    and (latest_review.decision != "approve" or review_is_current)
                    else "UNAPPROVED"
                ),
                "development_only": bool(source and source.permission_status == "development_testing_only"),
                "public_visibility": any(row.publication_status == "published" for row in published_rows),
                "approval_is_current": review_is_current,
                "reader_publication_ready": not reader_blockers and not any(row.publication_status == "published" for row in published_rows),
                "reader_publication_blockers": reader_blockers,
            },
            "article": article_json,
            "revisions": [{"id": str(rev.id), "revision_number": rev.revision_number, "title": rev.title, "markdown": rev.markdown, "editor_identity": rev.editor_identity, "change_note": rev.change_note, "created_at": rev.created_at.isoformat()} for rev in revisions],
            "review_history": [{"id": str(decision.id), "reviewer_identity": decision.reviewer_identity, "decision": decision.decision, "rationale": _approval_rationale_for_display(decision.rationale), "revision_id": str(decision.revision_id) if decision.revision_id else None, "created_at": decision.created_at.isoformat()} for decision in reviews],
            "publishing_attempts": [{"id": str(attempt.id), "destination": attempt.destination, "status": attempt.status, "result_detail": attempt.result_detail, "receipt": attempt.receipt, "article_url": attempt.article_url, "created_at": attempt.created_at.isoformat()} for attempt in attempts],
            "publications": [{"id": str(row.id), "slug": row.slug, "headline": row.headline, "destination": row.destination, "readiness": "PUBLISHED" if row.publication_status == "published" else row.publication_status.upper(), "receipt": row.receipt, "url": row.canonical_url, "published_at": row.published_at.isoformat(), "corrections": [{"kind": correction.kind, "disclosure": correction.disclosure, "editor_identity": correction.editor_identity, "created_at": correction.created_at.isoformat()} for correction in corrections if correction.article_id == row.id]} for row in published_rows],
            "current_revision_id": str(latest_revision.id) if latest_revision else None,
            "sector_recommendation": {
                "primary": (article_json or {}).get("primary_sector") if article_json else None,
                "secondary": (article_json or {}).get("secondary_sectors", []) if article_json else [],
                "taxonomy_status": "provisional",
            },
            "source": source_response,
            "evidence": [
                {
                    "id": str(evidence.id),
                    "field": evidence.field_name,
                    "value": (
                        observation.headline
                        if evidence.field_name == "headline"
                        else observation.summary
                    )
                    if observation is not None
                    else "Source content was used transiently and was not retained.",
                    "value_sha256": evidence.value_sha256,
                    "source_id": str(evidence.source_id) if evidence.source_id else None,
                    "rss_item_id": str(evidence.rss_item_id) if evidence.rss_item_id else None,
                    "source_url": evidence.source_url or (observation.item_url if observation else None),
                    "source_provider": evidence.source_provider,
                    "publisher": evidence.publisher,
                    "published_at": evidence.source_published_at.isoformat() if evidence.source_published_at else None,
                    "license": evidence.license,
                    "retrieval_method": evidence.retrieval_method,
                    "content_retained": observation is not None,
                }
                for evidence, observation in evidence_rows
            ],
            "claims": [
                {
                    "text": claim.claim_text,
                    "attribution_kind": claim.attribution_kind,
                    "evidence_status": claim.evidence_status,
                    "reviewer_note": claim.reviewer_note,
                    "evidence_ids": [str(value) for value in evidence_ids_by_claim.get(claim.id, [])],
                    "evidence_fields": [
                        evidence_by_id[value][0].field_name
                        for value in evidence_ids_by_claim.get(claim.id, [])
                        if value in evidence_by_id
                    ],
                }
                for claim in claims
            ],
            "workflow": {
                "status": run.status,
                "model": run.model,
                "provider": run.provider,
                "duration_seconds": duration_seconds,
                "started_at": run.started_at.isoformat(),
                "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                "error_code": run.error_code,
                "steps": [
                    {
                        "name": step.step_name,
                        "status": step.status,
                        "model": step.model,
                        "started_at": step.started_at.isoformat(),
                        "completed_at": step.completed_at.isoformat() if step.completed_at else None,
                        "duration_seconds": (
                            max(0.0, (step.completed_at - step.started_at).total_seconds())
                            if step.completed_at is not None
                            else None
                        ),
                        "error_code": step.error_code,
                        "result": step.result if step.step_name == "source_search" else None,
                    }
                    for step in steps
                ],
            },
            "qa_findings": [
                {
                    "code": finding.code,
                    "severity": finding.severity,
                    "detail": finding.detail,
                    "created_at": finding.created_at.isoformat(),
                }
                for finding in findings
            ],
            "publication": {
                "readiness": "HOLD",
                "age_status": item.age_policy_status if item is not None else "provider_source_dates",
                "public_visibility": any(row.publication_status == "published" for row in published_rows),
                "local_demo_enabled": (
                    request.app.state.settings.app_env == "local"
                    and request.app.state.settings.local_demo_enabled
                ),
                "hold_reasons": blocking_reasons,
            },
        }


async def _multi_source_publication_records(
    session: AsyncSession,
    run: AIWorkflowRun,
    settings,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Revalidate persisted RSS pointers and build trusted reader attribution."""

    reasons: list[str] = []
    sector_slug = run.requested_sector_slug
    assignments = get_sector_rss_feed_assignments(sector_slug or "")
    if not assignments:
        return ["The multi-source run has no enabled sector-feed assignment."], []
    assigned_urls = {assignment.feed_url for assignment in assignments}
    evidence_rows = list(
        (
            await session.scalars(
                select(AIWorkflowEvidence)
                .where(AIWorkflowEvidence.run_id == run.id)
                .order_by(
                    AIWorkflowEvidence.source_id,
                    AIWorkflowEvidence.rss_item_id,
                    AIWorkflowEvidence.field_name,
                )
            )
        ).all()
    )
    grouped: dict[tuple[UUID, UUID], list[AIWorkflowEvidence]] = {}
    for evidence in evidence_rows:
        if evidence.source_id is None or evidence.rss_item_id is None:
            reasons.append("A multi-source evidence pointer is missing its source or RSS item ID.")
            continue
        grouped.setdefault((evidence.source_id, evidence.rss_item_id), []).append(evidence)
    if len(grouped) < 2:
        reasons.append("Multi-source publication requires at least two distinct RSS observations.")

    attribution: list[dict[str, Any]] = []
    for (source_id, rss_item_id), records in sorted(
        grouped.items(), key=lambda pair: (str(pair[0][0]), str(pair[0][1]))
    ):
        source = await session.get(NewsSource, source_id)
        item = await session.get(RSSItem, rss_item_id)
        if source is None or item is None or item.source_id != source_id:
            reasons.append("A persisted source attribution pointer no longer resolves to its retained RSS observation.")
            continue
        if source.feed_url not in assigned_urls:
            reasons.append("A selected feed URL is outside the source-directory assignments for this sector.")
        mapping_status = await session.scalar(
            select(NewsSourceSector.mapping_status).where(
                NewsSourceSector.source_id == source_id,
                NewsSourceSector.sector_slug == sector_slug,
            )
        )
        if mapping_status != "reviewed":
            reasons.append("A source no longer has a reviewed sector mapping for this sector.")
        if not source.enabled or source.permission_status != "approved":
            reasons.append("Every multi-source publisher must be enabled and explicitly approved for publication.")
        if source.environment_scope not in {settings.app_env, "any"}:
            reasons.append("A multi-source publisher is outside the current application environment scope.")
        if (
            item.age_policy_status != "within_maximum_age"
            or not item.processing_eligible
            or item.duplicate_of_id is not None
        ):
            reasons.append("A multi-source RSS observation is stale, duplicate, or ineligible for publication.")
        if not isinstance(item.headline, str) or not item.headline.strip():
            reasons.append("A multi-source RSS observation has no retained headline.")
        if not isinstance(item.summary, str) or not item.summary.strip():
            reasons.append("A multi-source RSS observation has no retained summary.")
        if not _is_attributed_http_url(item.item_url):
            reasons.append("A multi-source RSS observation has no valid attributed HTTP(S) URL.")
        fields_by_name = {record.field_name: record for record in records}
        if not {"headline", "summary"}.issubset(fields_by_name):
            reasons.append("Each multi-source observation must retain both headline and summary evidence pointers.")
        for field_name, evidence in fields_by_name.items():
            value = item.headline if field_name == "headline" else item.summary if field_name == "summary" else None
            if value is None or evidence.publisher != source.name or evidence.source_url != item.item_url:
                reasons.append("Persisted evidence attribution no longer matches its trusted source record.")
                continue
            if evidence.value_sha256 != hashlib.sha256(value.encode("utf-8")).hexdigest():
                reasons.append("Persisted evidence hash no longer matches its retained RSS value.")
            if evidence.source_published_at != item.published_at:
                reasons.append("Persisted evidence publication date no longer matches the RSS observation.")
        attribution.append(
            {
                "source_id": str(source.id),
                "rss_item_id": str(item.id),
                "publisher": source.name,
                "headline": item.headline,
                "url": item.item_url,
                "provider": "retained_rss_observation",
                "source_type": source.source_type,
                "license": source.permission_status,
                "published_at": item.published_at.isoformat() if item.published_at else None,
            }
        )
    return sorted(set(reasons)), attribution


def _is_attributed_http_url(value: str | None) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in {"http", "https"}
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not any(character.isspace() for character in value)
    )


async def _publication_gate(session: AsyncSession, draft: AIDraftVersion, settings) -> list[str]:
    reasons: list[str] = []
    run = await session.get(AIWorkflowRun, draft.run_id)
    multi_source_run = is_multisource_run(run)
    source = await session.get(NewsSource, run.source_id) if run and run.source_id else None
    item = await session.get(RSSItem, run.rss_item_id) if run and run.rss_item_id else None
    if run is None or run.status not in {"ready_for_review", "needs_review"}:
        reasons.append("AI workflow has not reached a reviewable terminal status.")
    if run and run.error_code:
        reasons.append("AI workflow contains a persisted terminal error.")
    if multi_source_run and run is not None:
        multi_source_reasons, _ = await _multi_source_publication_records(session, run, settings)
        reasons.extend(multi_source_reasons)
    else:
        if source is None or not source.enabled or source.permission_status != "approved" or source.environment_scope != "production":
            reasons.append("Source is not an enabled, production-approved source.")
        if item is None or item.age_policy_status != "within_maximum_age":
            reasons.append("RSS publication age is unknown or outside the allowed age window.")
        if item is None or not item.processing_eligible:
            reasons.append("RSS observation is not eligible for processing.")
    findings = list((await session.scalars(select(AIEditorialFinding).where(AIEditorialFinding.draft_version_id == draft.id, AIEditorialFinding.severity.in_(("blocking", "warning"))))).all())
    expected_review_disclosures = {
        "multi_source_human_review_required",
        "publisher_independence_unknown",
        "publisher_independence_verified",
        "model_reported_uncertainty",
        "model_reported_missing_information",
    }
    reasons.extend(
        f"Unresolved QA: {finding.code}"
        for finding in findings
        if not (multi_source_run and finding.code in expected_review_disclosures)
    )
    from india_global_news_api.newsroom.requalify import latest_revision_claims

    claims = latest_revision_claims(list((await session.scalars(select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id))).all()))
    if not claims:
        reasons.append("No persisted claims are available for evidence review.")
    for claim in claims:
        count = await session.scalar(
            select(func.count(AIDraftClaimEvidence.id))
            .join(AIWorkflowEvidence, AIWorkflowEvidence.id == AIDraftClaimEvidence.evidence_id)
            .where(AIDraftClaimEvidence.claim_id == claim.id, AIWorkflowEvidence.run_id == draft.run_id)
        )
        if (not multi_source_run and claim.evidence_status != "model_supported") or not count:
            reasons.append("At least one claim is unsupported, uncertain, or lacks evidence.")
            break
    step = await session.scalar(select(AIWorkflowStep).where(AIWorkflowStep.run_id == draft.run_id, AIWorkflowStep.step_name == "article_manufacturing", AIWorkflowStep.status == "succeeded"))
    if step is None or not step.result:
        reasons.append("A structured article was not successfully generated.")
    latest_revision = await session.scalar(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number.desc()).limit(1))
    title = latest_revision.title if latest_revision else draft.title
    markdown = latest_revision.markdown if latest_revision else draft.markdown
    if not title or not markdown or len(markdown.strip()) < 100:
        reasons.append("Current article revision is missing a complete headline or article body.")
    if not multi_source_run and source and source.permission_status == "development_testing_only":
        reasons.append("Development-only source records cannot be published.")
    return reasons


def _latest_qa_checks(checks: list[ArticleQACheck]) -> list[ArticleQACheck]:
    newest: dict[str, ArticleQACheck] = {}
    for check in checks:
        current = newest.get(check.check_name)
        if current is None or check.created_at > current.created_at:
            newest[check.check_name] = check
    return list(newest.values())


async def _reader_publication_context(
    session: AsyncSession,
    draft: AIDraftVersion,
    settings,
    *,
    require_approval: bool = True,
    local_demo: bool = False,
) -> tuple[list[str], str | None, NewsSource | None, RSSItem | None, EditorialArticleRevision | None, dict[str, Any]]:
    reasons: list[str] = []
    run = await session.get(AIWorkflowRun, draft.run_id)
    source = await session.get(NewsSource, run.source_id) if run and run.source_id else None
    item = await session.get(RSSItem, run.rss_item_id) if run and run.rss_item_id else None
    multi_source_run = is_multisource_run(run)
    local_demo_run = bool(local_demo and is_local_demo_run(run))
    external_run = bool(
        run is not None
        and run.workflow_name == "on_demand_permissioned_source_article"
        and run.source_id is None
        and run.rss_item_id is None
    )
    if run is None or run.status not in {"ready_for_review", "needs_review"} or run.error_code:
        reasons.append("The AI run is not in a successful draft state.")
    if local_demo_run:
        if not settings.local_demo_enabled or settings.app_env != "local":
            reasons.append("Local demo publication is not enabled.")
        if source is None or item is None:
            reasons.append("The local-demo source observation is unavailable.")
        else:
            if (
                not source.enabled
                or source.permission_status not in {"approved", "development_testing_only"}
                or source.environment_scope != "local"
            ):
                reasons.append("The local-demo source must be enabled and explicitly restricted to local development.")
            if source.source_type not in {"official_press_release_feed", "newsroom_rss"}:
                reasons.append("The local-demo source type is not supported by the RSS evidence workflow.")
            mapping_status = await session.scalar(
                select(NewsSourceSector.mapping_status).where(
                    NewsSourceSector.source_id == source.id,
                    NewsSourceSector.sector_slug == run.requested_sector_slug,
                )
            )
            if mapping_status != "reviewed":
                reasons.append("The local-demo source has no reviewed mapping for this sector.")
        if run is not None:
            qa_checks = list((await session.scalars(
                select(ArticleQACheck)
                .where(ArticleQACheck.draft_version_id == draft.id)
                .order_by(ArticleQACheck.created_at.desc())
            )).all())
            qa_failures = [
                check for check in _latest_qa_checks(qa_checks)
                if check.blocking and check.status == "fail"
            ]
            if qa_failures:
                reasons.append(
                    "Local demo has failing blocking QA checks: "
                    + ", ".join(sorted({check.check_name for check in qa_failures}))
                    + "."
                )
    elif multi_source_run and run is not None:
        multi_source_reasons, _ = await _multi_source_publication_records(session, run, settings)
        reasons.extend(multi_source_reasons)
        if source is None or item is None:
            reasons.append("The multi-source run's selected anchor is unavailable.")
    elif not external_run:
        if source is None or item is None:
            reasons.append("The retained source record is unavailable.")
        elif (
            not source.enabled
            or source.permission_status != "approved"
            or source.environment_scope not in {settings.app_env, "any"}
        ):
            reasons.append("The source is not enabled and approved for this application environment.")
    else:
        snapshot = run.source_snapshot if isinstance(run.source_snapshot, dict) else {}
        external_sources = snapshot.get("sources", [])
        if not isinstance(external_sources, list) or not external_sources:
            reasons.append("No permitted provider source attribution is retained.")
            external_sources = []
        if run.requested_sector_slug not in SECTOR_AGENT_PROFILES:
            reasons.append("The on-demand run has no canonical specialist sector.")
        for record in external_sources:
            if not isinstance(record, dict) or not _permissioned_provider_record_is_publishable(record):
                reasons.append("At least one provider source lacks verifiable commercial-use rights or attribution.")
                break
    if item is not None:
        if item.age_policy_status != "within_maximum_age":
            reasons.append("The source publication age is unknown or outside the allowed window.")
        if not item.processing_eligible:
            reasons.append("The RSS observation is not processing-eligible.")
        if not item.item_url:
            reasons.append("The original source URL is missing.")
        else:
            try:
                parsed = urlsplit(item.item_url)
            except ValueError:
                parsed = None
            if (
                parsed is None
                or parsed.scheme.lower() not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
            ):
                reasons.append("The original source URL is not a valid attributed HTTP(S) link.")

    latest_revision = await session.scalar(
        select(EditorialArticleRevision)
        .where(EditorialArticleRevision.draft_version_id == draft.id)
        .order_by(EditorialArticleRevision.revision_number.desc())
        .limit(1)
    )
    article_step = await session.scalar(
        select(AIWorkflowStep).where(
            AIWorkflowStep.run_id == draft.run_id,
            AIWorkflowStep.step_name == "article_manufacturing",
            AIWorkflowStep.status == "succeeded",
        )
    )
    classification_step = await session.scalar(
        select(AIWorkflowStep).where(
            AIWorkflowStep.run_id == draft.run_id,
            AIWorkflowStep.step_name == "taxonomy_classification",
            AIWorkflowStep.status == "succeeded",
        )
    )
    article_json = dict(
        (latest_revision.article_json if latest_revision else None)
        or (article_step.result if article_step and article_step.result else {})
    )
    sector_slug = (
        run.requested_sector_slug
        if multi_source_run and run is not None
        else classification_step.result.get("sector_slug")
        if classification_step and classification_step.result
        else None
    )
    try:
        profile = get_sector_agent_profile(sector_slug)
    except UnknownSectorAgentProfile:
        profile = None
    if multi_source_run:
        from india_global_news_api.newsroom.profiles import PROFILES as NEWSROOM_PROFILES

        profile = NEWSROOM_PROFILES.get(sector_slug or "")
    if profile is None or article_json.get("primary_sector") != sector_slug:
        reasons.append("The article sector is missing or does not match persisted story classification.")
    elif item is not None and not multi_source_run and _story_profile(item, profile.sector_slug).status != "matched":
        reasons.append("Retained headline and summary evidence do not support the classified sector.")
    elif (external_run or multi_source_run) and run.requested_sector_slug != sector_slug:
        reasons.append("The evidence-resolved sector differs from the requested on-demand sector.")

    title = latest_revision.title if latest_revision else draft.title
    markdown = latest_revision.markdown if latest_revision else draft.markdown
    if not title or not markdown or len(markdown.strip()) < 100:
        reasons.append("The current draft headline or article text is missing or incomplete.")
    if article_step is None or not article_step.result:
        reasons.append("A successfully generated article body is not persisted.")
    if require_approval:
        approval = await _current_human_approval(
            session,
            draft=draft,
            revision=latest_revision,
            title=title or "",
            markdown=markdown or "",
        )
        if not approval["approved"]:
            reasons.append(approval["reason"])

    findings = list(
        (
            await session.scalars(
                select(AIEditorialFinding).where(
                    AIEditorialFinding.draft_version_id == draft.id,
                    AIEditorialFinding.severity == "blocking",
                )
            )
        ).all()
    )
    if findings:
        reasons.extend(
            f"Blocking editorial finding remains: {finding.code}."
            for finding in findings
            if not (multi_source_run and finding.code == "multi_source_human_review_required")
        )

    evidence = list(
        (
            await session.scalars(
                select(AIWorkflowEvidence).where(AIWorkflowEvidence.run_id == draft.run_id)
            )
        ).all()
    )
    if not external_run and not multi_source_run and (
        source is None
        or item is None
        or not any(
            row.source_id == source.id
            and row.rss_item_id == item.id
            and row.field_name in {"headline", "summary"}
            for row in evidence
        )
    ):
        reasons.append("No retained RSS headline or summary evidence is linked to this draft.")
    if external_run and not any(
        row.source_provider and row.source_url and row.license and row.value_sha256
        for row in evidence
    ):
        reasons.append("No permissioned provider evidence reference is linked to this draft.")
    from india_global_news_api.newsroom.requalify import latest_revision_claims

    claims = latest_revision_claims(
        list(
            (
                await session.scalars(
                    select(AIDraftClaim).where(AIDraftClaim.draft_version_id == draft.id)
                )
            ).all()
        )
    )
    if not claims:
        reasons.append("The draft has no persisted evidence-linked claims.")
    for claim in claims:
        link_query = (
            select(func.count(AIDraftClaimEvidence.id))
            .join(AIWorkflowEvidence, AIWorkflowEvidence.id == AIDraftClaimEvidence.evidence_id)
            .where(
                AIDraftClaimEvidence.claim_id == claim.id,
                AIWorkflowEvidence.run_id == draft.run_id,
            )
        )
        if not multi_source_run and not local_demo_run:
            if external_run:
                link_query = link_query.where(
                    AIWorkflowEvidence.rss_item_id.is_(None),
                    AIWorkflowEvidence.source_id.is_(None),
                )
            elif item is not None and source is not None:
                link_query = link_query.where(
                    AIWorkflowEvidence.rss_item_id == item.id,
                    AIWorkflowEvidence.source_id == source.id,
                )
        link_count = await session.scalar(link_query)
        if (
            (not external_run and not multi_source_run and claim.evidence_status != "model_supported")
            or not link_count
        ):
            reasons.append("At least one material claim is unsupported or lacks retained evidence.")
            break
    return reasons, sector_slug if profile else None, source, item, latest_revision, article_json


def _article_content_sha256(title: str, markdown: str) -> str:
    canonical = json.dumps(
        {"title": title, "markdown": markdown},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _approval_content_hash(rationale: str) -> str | None:
    match = _APPROVAL_HASH_MARKER.search(rationale)
    return match.group(1) if match else None


def _approval_rationale_for_display(rationale: str) -> str:
    match = _APPROVAL_HASH_MARKER.search(rationale)
    if match:
        return rationale[: match.start()].rstrip()
    return re.sub(r"\n?\[igen-approval-content-sha256-v1:[^\]]*\]\s*\Z", "", rationale)


async def _current_human_approval(
    session: AsyncSession,
    *,
    draft: AIDraftVersion,
    revision: EditorialArticleRevision | None,
    title: str,
    markdown: str,
) -> dict[str, Any]:
    latest = await session.scalar(
        select(EditorialReviewDecision)
        .where(EditorialReviewDecision.draft_version_id == draft.id)
        .order_by(EditorialReviewDecision.created_at.desc(), EditorialReviewDecision.id.desc())
        .limit(1)
    )
    if latest is None:
        return {"approved": False, "reason": "No explicit human approval is recorded for the current draft revision."}
    if latest.decision != "approve":
        return {
            "approved": False,
            "reason": f"The latest human review decision is {latest.decision!r}; approval is missing or revoked.",
        }
    if latest.revision_id != (revision.id if revision else None):
        return {"approved": False, "reason": "The latest approval applies to a stale draft revision."}
    current_hash = _article_content_sha256(title, markdown)
    saved_hash = _approval_content_hash(latest.rationale)
    if saved_hash is None or not hmac.compare_digest(saved_hash, current_hash):
        return {"approved": False, "reason": "The current draft content does not match the content hash approved by the editor."}
    return {
        "approved": True,
        "reason": None,
        "decision_id": latest.id,
        "reviewer_identity": latest.reviewer_identity,
        "revision_id": latest.revision_id,
        "content_sha256": current_hash,
    }


def _permissioned_provider_record_is_publishable(record: dict[str, Any]) -> bool:
    provider = record.get("provider")
    license_name = record.get("license")
    url = record.get("url")
    publisher = record.get("publisher")
    if not all(isinstance(value, str) and value.strip() for value in (provider, license_name, url, publisher)):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    if provider == "openFDA Drug Enforcement":
        return parsed.hostname == "api.fda.gov" and license_name.startswith(
            "CC0 1.0; structured Drug Enforcement"
        )
    if provider == "PubMed Central Open Access":
        return parsed.hostname == "pmc.ncbi.nlm.nih.gov" and license_name in {
            "CC0 1.0",
            "CC BY 2.0",
            "CC BY 2.1",
            "CC BY 3.0",
            "CC BY 4.0",
        }
    if provider == "Open Government Data India":
        return parsed.hostname == "data.gov.in" and license_name == "Open Government Data License - India"
    return False


def _permissioned_article_sources(article_json: dict[str, Any]) -> list[dict[str, Any]]:
    records = article_json.get("sources", [])
    if not isinstance(records, list):
        return []
    return [
        record
        for record in records
        if isinstance(record, dict) and _permissioned_provider_record_is_publishable(record)
    ]


def _first_source_date(attribution: list[dict[str, Any]]) -> datetime | None:
    for source in attribution:
        value = source.get("published_at")
        if not isinstance(value, str):
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


@api_router.put("/articles/{draft_version_id}", dependencies=[Depends(require_local_studio_write)])
async def save_article_revision(request: Request, draft_version_id: UUID, body: ArticleEdit) -> dict[str, Any]:
    identity = request.app.state.settings.editorial_editor_identity
    async with _session(request) as session:
        draft = await session.scalar(
            select(AIDraftVersion)
            .where(AIDraftVersion.id == draft_version_id)
            .with_for_update()
        )
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        run = await session.get(AIWorkflowRun, draft.run_id)
        article_step = await session.scalar(select(AIWorkflowStep).where(AIWorkflowStep.run_id == draft.run_id, AIWorkflowStep.step_name == "article_manufacturing"))
        revisions = list((await session.scalars(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number))).all())
        article_json = dict(revisions[-1].article_json if revisions else (article_step.result if article_step and article_step.result else {}))
        article_json["headline"] = body.title
        article_json["body_markdown"] = body.markdown
        revision = EditorialArticleRevision(
            draft_version_id=draft.id, revision_number=(revisions[-1].revision_number + 1 if revisions else 1),
            title=body.title, markdown=body.markdown, article_json=article_json,
            editor_identity=identity, change_note=body.change_note.strip(), created_at=datetime.now(timezone.utc),
        )
        session.add(revision)
        await session.flush()
        from india_global_news_api.newsroom.requalify import requalify_draft

        await requalify_draft(session, draft, actor=identity or "editor", reason="article revised")
        await session.commit()
        await session.refresh(revision)
    return {"revision_id": str(revision.id), "revision_number": revision.revision_number, "editor_identity": revision.editor_identity, "created_at": revision.created_at.isoformat()}


@api_router.post("/articles/{draft_version_id}/review", dependencies=[Depends(require_local_studio_write)])
async def record_review(request: Request, draft_version_id: UUID, body: ReviewBody) -> dict[str, Any]:
    identity = request.app.state.settings.editorial_editor_identity
    if _APPROVAL_HASH_MARKER_TEXT in body.rationale.casefold():
        raise HTTPException(status_code=422, detail="Review rationale contains a reserved approval metadata marker")
    async with _session(request) as session:
        draft = await session.scalar(
            select(AIDraftVersion)
            .where(AIDraftVersion.id == draft_version_id)
            .with_for_update()
        )
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        revisions = list((await session.scalars(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number.desc()).limit(1))).all())
        revision = revisions[0] if revisions else None
        if body.decision == "approve":
            run = await session.get(AIWorkflowRun, draft.run_id)
            blockers, *_ = await _reader_publication_context(
                session,
                draft,
                request.app.state.settings,
                require_approval=False,
                local_demo=is_local_demo_run(run),
            )
            if blockers:
                raise HTTPException(status_code=409, detail={"message": "Approval gates did not pass", "blockers": blockers})
        title = revision.title if revision else draft.title or ""
        markdown = revision.markdown if revision else draft.markdown or ""
        content_sha256 = _article_content_sha256(title, markdown)
        rationale = body.rationale.strip()
        if body.decision == "approve":
            rationale += f"\n[igen-approval-content-sha256-v1:{content_sha256}]"
        decision = EditorialReviewDecision(
            draft_version_id=draft.id, revision_id=revision.id if revision else None,
            reviewer_identity=identity, decision=body.decision, rationale=rationale,
            created_at=datetime.now(timezone.utc),
        )
        session.add(decision)
        await session.commit()
        await session.refresh(decision)
    return {"decision_id": str(decision.id), "decision": decision.decision, "reviewer_identity": decision.reviewer_identity, "revision_id": str(decision.revision_id) if decision.revision_id else None, "content_sha256": content_sha256 if decision.decision == "approve" else None, "created_at": decision.created_at.isoformat()}


@api_router.post("/articles/{draft_version_id}/publish", dependencies=[Depends(require_local_studio_write)])
async def prepare_local_handoff(request: Request, draft_version_id: UUID) -> dict[str, Any]:
    async with _session(request) as session:
        draft = await session.get(AIDraftVersion, draft_version_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        revisions = list((await session.scalars(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number.desc()).limit(1))).all())
        revision = revisions[0] if revisions else None
        blockers = await _publication_gate(session, draft, request.app.state.settings)
        title = revision.title if revision else draft.title or ""
        markdown = revision.markdown if revision else draft.markdown or ""
        approval = await _current_human_approval(
            session,
            draft=draft,
            revision=revision,
            title=title,
            markdown=markdown,
        )
        if not approval["approved"]:
            blockers.append(approval["reason"])
        blockers.append("No publishing destination adapter is configured; no external or public handoff was attempted.")
        attempt = PublishingAttempt(
            draft_version_id=draft.id, revision_id=revision.id if revision else None,
            destination="unconfigured", status="blocked", result_detail=" ".join(blockers),
            receipt=None, article_url=None, created_at=datetime.now(timezone.utc),
        )
        session.add(attempt)
        await session.commit()
        await session.refresh(attempt)
    return {"attempt_id": str(attempt.id), "destination": attempt.destination, "readiness": "HOLD", "status": attempt.status, "result_detail": attempt.result_detail, "receipt": None, "url": None}


@api_router.post(
    "/articles/{draft_version_id}/publish-reader",
    dependencies=[Depends(require_authenticated_editor_write)],
)
async def publish_to_reader_platform(request: Request, draft_version_id: UUID) -> dict[str, Any]:
    lock = request.app.state.reader_publish_locks.setdefault(draft_version_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="A publication action for this draft is already running.")
    await lock.acquire()
    try:
        async with _session(request) as session:
            draft = await session.scalar(
                select(AIDraftVersion)
                .where(AIDraftVersion.id == draft_version_id)
                .with_for_update()
            )
            if draft is None:
                raise HTTPException(status_code=404, detail="Draft not found")
            existing = await session.scalar(
                select(PublishedArticle).where(PublishedArticle.draft_version_id == draft.id)
            )
            if existing is not None:
                return {
                    "publication_id": str(existing.id),
                    "status": "already_published",
                    "sector_slug": existing.sector_slug,
                    "url": existing.canonical_url,
                    "published_at": existing.published_at.isoformat(),
                    "publisher_identity": existing.publisher_identity,
                }

            reasons, sector_slug, source, item, revision, _article_json = (
                await _reader_publication_context(
                    session,
                    draft,
                    request.app.state.settings,
                )
            )
            if reasons:
                raise HTTPException(
                    status_code=409,
                    detail={"message": "This draft is not eligible for reader publication.", "blockers": reasons},
                )
            run = await session.get(AIWorkflowRun, draft.run_id)
            multi_source_run = is_multisource_run(run)
            if sector_slug is None or (
                source is None and not _permissioned_article_sources(_article_json)
                and not multi_source_run
            ):
                raise HTTPException(status_code=409, detail="Publication context is incomplete.")

            editor_identity = request.state.editorial_identity
            title = revision.title if revision else draft.title or ""
            markdown = revision.markdown if revision else draft.markdown or ""
            if multi_source_run and run is not None:
                _attribution_reasons, attribution = await _multi_source_publication_records(
                    session, run, request.app.state.settings
                )
            else:
                if source is not None and item is not None:
                    attribution = [
                    {
                        "publisher": source.name,
                        "headline": item.headline,
                        "url": item.item_url,
                    }
                    ]
                else:
                    attribution = [
                    {
                        "publisher": record["publisher"],
                        "headline": record.get("title"),
                        "url": record["url"],
                        "provider": record["provider"],
                        "license": record["license"],
                        "published_at": record.get("published_at"),
                        "attribution": record.get("attribution"),
                    }
                    for record in _permissioned_article_sources(_article_json)
                    ]
            source_published_at = (
                _first_source_date(attribution)
                if multi_source_run or item is None
                else item.published_at
            )
            record = await LocalReaderPublisher().publish(
                session,
                PublicationPackage(
                    draft_version_id=draft.id,
                    revision_id=revision.id if revision else None,
                    title=title,
                    markdown=markdown,
                    sector_slug=sector_slug,
                    attribution=attribution,
                    publisher_identity=editor_identity,
                    base_url=str(request.base_url),
                    source_published_at=source_published_at,
                ),
            )
            await session.commit()
        return {
            "publication_id": str(record.publication_id),
            "status": record.status,
            "sector_slug": record.sector_slug,
            "url": record.url,
            "published_at": record.published_at.isoformat(),
            "publisher_identity": record.publisher_identity,
        }
    finally:
        lock.release()


@api_router.get("/articles/{draft_version_id}/preview", response_class=HTMLResponse, dependencies=[Depends(require_local_studio_access)])
async def private_article_preview(request: Request, draft_version_id: UUID) -> HTMLResponse:
    from html import escape

    async with _session(request) as session:
        draft = await session.get(AIDraftVersion, draft_version_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        revision = await session.scalar(select(EditorialArticleRevision).where(EditorialArticleRevision.draft_version_id == draft.id).order_by(EditorialArticleRevision.revision_number.desc()).limit(1))
        title = revision.title if revision else (draft.title or "Untitled draft")
        markdown = revision.markdown if revision else (draft.markdown or "")
    body = f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='robots' content='noindex,nofollow,noarchive'><meta name='viewport' content='width=device-width'><title>Private preview · {escape(title)}</title></head><body><p>INTERNAL EDITORIAL PREVIEW · NOT APPROVED · NOT PUBLIC</p><h1>{escape(title)}</h1><pre>{escape(markdown)}</pre></body></html>"
    return HTMLResponse(body, headers={"X-Robots-Tag": "noindex, nofollow, noarchive", "Cache-Control": "no-store"})


@api_router.post(
    "/articles/{draft_version_id}/publish-newsroom-demo",
    dependencies=[Depends(require_local_studio_write)],
)
async def publish_newsroom_demo_article(request: Request, draft_version_id: UUID) -> dict[str, Any]:
    """Publish a reviewed newsroom local-demo draft to the local reader, clearly labelled."""
    settings = request.app.state.settings
    if settings.app_env != "local" or not settings.local_demo_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    lock = request.app.state.local_demo_publish_locks.setdefault(draft_version_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="A local demo publication is already being recorded.")
    await lock.acquire()
    try:
        async with _session(request) as session:
            existing = await session.scalar(
                select(PublishedArticle).where(
                    PublishedArticle.draft_version_id == draft_version_id,
                    PublishedArticle.destination == "local_demo",
                    PublishedArticle.is_local_demo.is_(True),
                )
            )
            if existing is not None:
                return {
                    "publication_id": str(existing.id), "status": "already_published",
                    "receipt": existing.receipt, "url": existing.canonical_url,
                    "published_at": existing.published_at.isoformat(),
                    "sector_slug": existing.sector_slug, "local_demo": True,
                }
            any_published = await session.scalar(
                select(PublishedArticle.id).where(PublishedArticle.draft_version_id == draft_version_id)
            )
            if any_published is not None:
                raise HTTPException(status_code=409, detail="This draft already has a publication record.")

            draft = await session.scalar(
                select(AIDraftVersion).where(AIDraftVersion.id == draft_version_id).with_for_update()
            )
            if draft is None:
                raise HTTPException(status_code=404, detail="Draft not found")
            run = await session.get(AIWorkflowRun, draft.run_id)
            if not is_local_demo_run(run):
                raise HTTPException(
                    status_code=409,
                    detail="Only a newsroom local-demo run can use this publication action.",
                )
            reasons, sector_slug, source, item, revision, _article_json = await _reader_publication_context(
                session, draft, settings, local_demo=True,
            )
            if reasons:
                raise HTTPException(
                    status_code=409,
                    detail={"message": "This local-demo draft is not eligible for publication.", "blockers": reasons},
                )
            assert run is not None and revision is not None and sector_slug is not None and source is not None and item is not None
            evidence_rows = list((await session.scalars(
                select(AIWorkflowEvidence).where(
                    AIWorkflowEvidence.run_id == run.id,
                    AIWorkflowEvidence.rss_item_id.is_not(None),
                )
            )).all())
            attribution: list[dict[str, Any]] = []
            seen_items: set[UUID] = set()
            for row in evidence_rows:
                if row.rss_item_id is None or row.rss_item_id in seen_items:
                    continue
                evidence_item = await session.get(RSSItem, row.rss_item_id)
                if evidence_item is None or not evidence_item.item_url:
                    continue
                evidence_source = await session.get(NewsSource, evidence_item.source_id)
                seen_items.add(row.rss_item_id)
                attribution.append({
                    "publisher": evidence_source.name if evidence_source is not None else evidence_item.source_id,
                    "headline": evidence_item.headline,
                    "url": evidence_item.item_url,
                })
            if not attribution:
                attribution = [{"publisher": source.name, "headline": item.headline, "url": item.item_url}]

            record = await LocalDemoPublisher().publish(
                session,
                PublicationPackage(
                    draft_version_id=draft.id,
                    revision_id=revision.id,
                    title=revision.title,
                    markdown=revision.markdown,
                    sector_slug=sector_slug,
                    attribution=attribution,
                    publisher_identity="India Global News (local demo)",
                    base_url=str(request.base_url),
                    source_published_at=item.published_at,
                ),
            )
            await session.commit()
            return {
                "publication_id": str(record.publication_id), "status": record.status,
                "receipt": record.receipt, "url": record.url,
                "published_at": record.published_at.isoformat(),
                "sector_slug": sector_slug, "local_demo": True,
            }
    finally:
        lock.release()


@api_router.post(
    "/articles/{draft_version_id}/publish-local-demo",
    dependencies=[Depends(require_local_demo_editor_write)],
)
async def publish_local_demo_article(request: Request, draft_version_id: UUID) -> dict[str, Any]:
    lock = request.app.state.local_demo_publish_locks.setdefault(
        draft_version_id, asyncio.Lock()
    )
    if lock.locked():
        raise HTTPException(status_code=409, detail="A local demo publication is already being recorded.")
    await lock.acquire()
    try:
        async with _session(request) as session:
            existing = await session.scalar(
                select(PublishedArticle).where(
                    PublishedArticle.draft_version_id == draft_version_id,
                    PublishedArticle.destination == "local_demo",
                    PublishedArticle.is_local_demo.is_(True),
                )
            )
            if existing is not None:
                return {
                    "publication_id": str(existing.id),
                    "status": "already_published",
                    "receipt": existing.receipt,
                    "url": existing.canonical_url,
                    "published_at": existing.published_at.isoformat(),
                    "source_published_at": (
                        existing.source_published_at.isoformat()
                        if existing.source_published_at
                        else None
                    ),
                    "source_publication_date_label": (
                        existing.source_published_at.isoformat()
                        if existing.source_published_at
                        else "Date unavailable"
                    ),
                }

            draft = await session.scalar(
                select(AIDraftVersion)
                .where(AIDraftVersion.id == draft_version_id)
                .with_for_update()
            )
            if draft is None:
                raise HTTPException(status_code=404, detail="Draft not found")
            run = await session.get(AIWorkflowRun, draft.run_id)
            if (
                run is None
                or run.workflow_name != RBI_DEMO_WORKFLOW_NAME
                or run.rss_item_id != RBI_DEMO_RSS_ITEM_ID
                or run.status != "needs_review"
                or run.error_code is not None
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Only a successfully generated article from the designated local RBI demo can use this destination.",
                )
            source = await session.get(NewsSource, run.source_id)
            item = await session.get(RSSItem, run.rss_item_id)
            if (
                source is None
                or item is None
                or not source.enabled
                or source.permission_status != "development_testing_only"
                or source.environment_scope != "local"
                or source.source_type != "official_press_release_feed"
                or not item.item_url
            ):
                raise HTTPException(
                    status_code=409,
                    detail="The designated local RBI source boundary is no longer satisfied.",
                )
            revision = await session.scalar(
                select(EditorialArticleRevision)
                .where(EditorialArticleRevision.draft_version_id == draft.id)
                .order_by(EditorialArticleRevision.revision_number.desc())
                .limit(1)
            )
            article_json = (
                revision.article_json
                if revision is not None
                else {}
            )
            if (
                revision is None
                or not article_json.get("local_demo_article")
                or not revision.title.strip()
                or not revision.markdown.strip()
            ):
                raise HTTPException(
                    status_code=409,
                    detail="The generated local demo article or its current editorial revision is missing.",
                )

            record = await LocalDemoPublisher().publish(
                session,
                PublicationPackage(
                    draft_version_id=draft.id,
                    revision_id=revision.id,
                    title=revision.title,
                    markdown=revision.markdown,
                    sector_slug="finance-banking",
                    attribution=[
                        {
                            "publisher": source.name,
                            "headline": item.headline,
                            "url": item.item_url,
                        }
                    ],
                    publisher_identity="India Global News (local demo)",
                    base_url=str(request.base_url),
                    source_published_at=item.published_at,
                ),
            )
            await session.commit()
            return {
                "publication_id": str(record.publication_id),
                "status": record.status,
                "receipt": record.receipt,
                "url": record.url,
                "published_at": record.published_at.isoformat(),
                "source_published_at": (
                    record.source_published_at.isoformat()
                    if record.source_published_at
                    else None
                ),
                "source_publication_date_label": (
                    record.source_published_at.isoformat()
                    if record.source_published_at
                    else "Date unavailable"
                ),
            }
    finally:
        lock.release()


@api_router.get("/publications", dependencies=[Depends(require_local_studio_access)])
async def publications(request: Request) -> list[dict[str, Any]]:
    async with _session(request) as session:
        rows = list((await session.scalars(select(PublishedArticle).order_by(PublishedArticle.published_at.desc()).limit(200))).all())
        ids = [row.id for row in rows]
        corrections = list((await session.scalars(select(ArticleCorrection).where(ArticleCorrection.article_id.in_(ids)).order_by(ArticleCorrection.created_at))).all()) if ids else []
    return [{"id": str(row.id), "draft_version_id": str(row.draft_version_id), "slug": row.slug, "headline": row.headline, "sector_slug": row.sector_slug, "attribution": row.attribution, "publisher_identity": row.publisher_identity, "destination": row.destination, "status": row.publication_status, "receipt": row.receipt, "url": row.canonical_url, "published_at": row.published_at.isoformat(), "corrections": [{"kind": item.kind, "disclosure": item.disclosure, "editor_identity": item.editor_identity, "created_at": item.created_at.isoformat()} for item in corrections if item.article_id == row.id]} for row in rows]


@api_router.post("/publications/{article_id}/corrections", status_code=201, dependencies=[Depends(require_local_studio_write)])
async def add_correction(request: Request, article_id: UUID, body: CorrectionBody) -> dict[str, Any]:
    async with _session(request) as session:
        article = await session.get(PublishedArticle, article_id)
        if article is None:
            raise HTTPException(status_code=404, detail="Published article not found")
        correction = ArticleCorrection(article_id=article.id, kind=body.kind, disclosure=body.disclosure.strip(), editor_identity=request.app.state.settings.editorial_editor_identity, created_at=datetime.now(timezone.utc))
        session.add(correction)
        if body.kind == "retraction":
            article.publication_status = "retracted"
            article.updated_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(correction)
    return {"correction_id": str(correction.id), "article_id": str(article_id), "kind": correction.kind, "editor_identity": correction.editor_identity, "created_at": correction.created_at.isoformat()}

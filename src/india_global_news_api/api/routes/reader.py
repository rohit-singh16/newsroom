from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import (
    ArticleCorrection,
    ArticleImage,
    PublishedArticle,
    ReaderAccount,
    ReaderSectorPreference,
    Sector,
)
from india_global_news_api.taxonomy import (
    identify_unresolved_sector_values,
    list_active_sectors,
    validate_sector_slugs,
)

router = APIRouter(tags=["public-reader"])
api = APIRouter(prefix="/api/v1", tags=["reader-api"])
COOKIE_NAME = "igen_reader_session"
CSRF_COOKIE = "igen_reader_csrf"
SESSION_HOURS = 8

class SignupBody(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=200)
    adult_declaration: bool


class LoginBody(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)


class PreferencesBody(BaseModel):
    sector_slugs: list[str] = Field(max_length=20)


def _valid_email(value: str) -> str:
    value = value.strip().lower()
    if not re.fullmatch(r"[^\s@]{1,128}@[^\s@.]+(?:\.[^\s@.]+)+", value):
        raise HTTPException(status_code=422, detail="Enter a valid email address")
    return value


def _secret(request: Request) -> bytes:
    configured = request.app.state.settings.reader_session_secret
    value = configured.get_secret_value() if configured else ""
    if len(value) < 32:
        raise HTTPException(status_code=503, detail="Reader session signing secret is not configured")
    return value.encode("utf-8")


def _password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return "pbkdf2_sha256$310000$" + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(derived).decode()


def _password_matches(password: str, stored: str) -> bool:
    try:
        algorithm, rounds, salt64, expected64 = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt64.encode())
        expected = base64.urlsafe_b64decode(expected64.encode())
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _sign(payload: bytes, secret: bytes) -> bytes:
    return hmac.new(secret, payload, hashlib.sha256).digest()


def _issue_session(account: ReaderAccount, secret: bytes) -> tuple[str, str]:
    csrf = secrets.token_urlsafe(24)
    payload = json.dumps({"sub": str(account.id), "exp": int((datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)).timestamp()), "csrf": csrf}, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(payload).rstrip(b"=")
    signature = base64.urlsafe_b64encode(_sign(body, secret)).rstrip(b"=")
    return (body + b"." + signature).decode(), csrf


async def current_account(request: Request) -> ReaderAccount:
    secret = _secret(request)
    token = request.cookies.get(COOKIE_NAME, "")
    try:
        body64, signature64 = token.split(".", 1)
        body = body64.encode()
        expected = base64.urlsafe_b64encode(_sign(body, secret)).rstrip(b"=")
        if not hmac.compare_digest(expected, signature64.encode()):
            raise ValueError("signature")
        payload = json.loads(base64.urlsafe_b64decode(body + b"=" * (-len(body) % 4)))
        if int(payload["exp"]) < int(datetime.now(timezone.utc).timestamp()):
            raise ValueError("expired")
        account_id = UUID(payload["sub"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Sign in to continue") from None
    async with request.app.state.session_factory() as session:
        account = await session.get(ReaderAccount, account_id)
        if account is None or account.adult_eligibility_status != "self_declared_18_or_older" or account.adult_declaration_at is None:
            raise HTTPException(status_code=403, detail="Adult eligibility declaration is required")
        # Detached ORM values are safe because the session factory uses expire_on_commit=False.
        return account


def require_csrf(request: Request) -> None:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    supplied = request.headers.get("X-CSRF-Token", "")
    token = request.cookies.get(COOKIE_NAME, "")
    try:
        body64, signature64 = token.split(".", 1)
        body = body64.encode()
        expected_signature = base64.urlsafe_b64encode(_sign(body, _secret(request))).rstrip(b"=")
        payload = json.loads(base64.urlsafe_b64decode(body + b"=" * (-len(body) % 4)))
        signed_csrf = str(payload["csrf"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=403, detail="CSRF session is missing or invalid") from None
    if (
        not cookie or not supplied
        or not hmac.compare_digest(expected_signature, signature64.encode())
        or not hmac.compare_digest(cookie, supplied)
        or not hmac.compare_digest(signed_csrf, cookie)
    ):
        raise HTTPException(status_code=403, detail="CSRF token is missing or invalid")


def _set_session_cookies(request: Request, response: Response, account: ReaderAccount) -> dict[str, Any]:
    token, csrf = _issue_session(account, _secret(request))
    secure = request.app.state.settings.app_env not in {"local", "test"}
    response.set_cookie(COOKIE_NAME, token, httponly=True, secure=secure, samesite="lax", max_age=SESSION_HOURS * 3600, path="/")
    response.set_cookie(CSRF_COOKIE, csrf, httponly=False, secure=secure, samesite="lax", max_age=SESSION_HOURS * 3600, path="/")
    return {"id": str(account.id), "email": account.email, "adult_eligibility_status": account.adult_eligibility_status, "adult_declaration_at": account.adult_declaration_at.isoformat(), "csrf_token": csrf}


@api.get("/reader/sectors")
async def sectors(request: Request) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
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


@api.post("/reader/signup", status_code=201)
async def signup(body: SignupBody, request: Request, response: Response) -> dict[str, Any]:
    _secret(request)
    if body.adult_declaration is not True:
        raise HTTPException(status_code=422, detail="You must declare that you are 18 or older to create an account")
    email = _valid_email(body.email)
    account = ReaderAccount(email=email, password_hash=_password_hash(body.password), adult_eligibility_status="self_declared_18_or_older", adult_declaration_at=datetime.now(timezone.utc))
    async with request.app.state.session_factory() as session:
        session.add(account)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    return _set_session_cookies(request, response, account)


@api.post("/reader/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    _secret(request)
    async with request.app.state.session_factory() as session:
        account = await session.scalar(select(ReaderAccount).where(ReaderAccount.email == _valid_email(body.email)))
        if account is None or not _password_matches(body.password, account.password_hash):
            raise HTTPException(status_code=401, detail="Email or password is incorrect")
        if account.adult_eligibility_status != "self_declared_18_or_older" or account.adult_declaration_at is None:
            raise HTTPException(status_code=403, detail="Adult eligibility declaration is required")
        await session.refresh(account)
        return _set_session_cookies(request, response, account)


@api.post("/reader/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    require_csrf(request)
    response.delete_cookie(COOKIE_NAME, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"signed_out": True}


@api.get("/reader/me")
async def me(request: Request, account: ReaderAccount = Depends(current_account)) -> dict[str, Any]:
    token = request.cookies.get(COOKIE_NAME, "")
    try:
        body64 = token.split(".", 1)[0]
        payload = json.loads(base64.urlsafe_b64decode(body64.encode() + b"=" * (-len(body64) % 4)))
        csrf = str(payload["csrf"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Sign in to continue") from None
    return {"id": str(account.id), "email": account.email, "adult_eligibility_status": account.adult_eligibility_status, "csrf_token": csrf}


@api.get("/reader/preferences")
async def get_preferences(request: Request, account: ReaderAccount = Depends(current_account)) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
        slugs = list((await session.scalars(select(ReaderSectorPreference.sector_slug).where(ReaderSectorPreference.account_id == account.id).order_by(ReaderSectorPreference.sector_slug))).all())
        unresolved = await identify_unresolved_sector_values(session, slugs)
    return {
        "sector_slugs": slugs,
        "taxonomy_status": "provisional",
        "unresolved_sectors": [
            {
                "slug": slug,
                "status": resolution.status,
                "candidate_slugs": list(resolution.candidate_slugs),
            }
            for slug, resolution in unresolved.items()
        ],
    }


@api.put("/reader/preferences")
async def set_preferences(body: PreferencesBody, request: Request, account: ReaderAccount = Depends(current_account), _: None = Depends(require_csrf)) -> dict[str, Any]:
    if len(set(body.sector_slugs)) != len(body.sector_slugs):
        raise HTTPException(status_code=422, detail="Choose unique canonical sectors from the provisional list")
    async with request.app.state.session_factory() as session:
        if body.sector_slugs:
            try:
                await validate_sector_slugs(session, body.sector_slugs)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        await session.execute(ReaderSectorPreference.__table__.delete().where(ReaderSectorPreference.account_id == account.id))
        session.add_all([ReaderSectorPreference(account_id=account.id, sector_slug=slug) for slug in body.sector_slugs])
        await session.commit()
    return {"sector_slugs": body.sector_slugs, "taxonomy_status": "provisional"}


@api.get("/reader/feed")
async def feed(request: Request, account: ReaderAccount = Depends(current_account)) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
        slugs = list((await session.scalars(select(ReaderSectorPreference.sector_slug).where(ReaderSectorPreference.account_id == account.id))).all())
        statement = select(PublishedArticle).where(
            PublishedArticle.publication_status == "published",
            PublishedArticle.sector_slug.in_(slugs),
        )
        if request.app.state.settings.app_env != "local":
            statement = statement.where(PublishedArticle.is_local_demo.is_(False))
        rows = list((await session.scalars(statement.order_by(PublishedArticle.published_at.desc()).limit(50))).all()) if slugs else []
        images = await _selected_images(session, [row.draft_version_id for row in rows])
    return {"sector_slugs": slugs, "articles": [_article_card(row, images.get(row.draft_version_id)) for row in rows]}


async def _selected_images(
    session: AsyncSession, draft_version_ids: list[UUID]
) -> dict[UUID, ArticleImage]:
    if not draft_version_ids:
        return {}
    rows = (
        await session.scalars(
            select(ArticleImage).where(
                ArticleImage.draft_version_id.in_(draft_version_ids),
                ArticleImage.status == "selected",
            )
        )
    ).all()
    return {image.draft_version_id: image for image in rows}


def _card_summary(markdown: str) -> str:
    for paragraph in re.split(r"\n\s*\n", markdown.strip()):
        text = re.sub(r"^\s*#{1,6}\s+", "", paragraph.strip())
        text = re.sub(r"^\*\*(?:Coverage note|Local demo):\*\*.*$", "", text, flags=re.IGNORECASE).strip()
        if text:
            return re.sub(r"[#*`_>]+", "", text).strip()[:400]
    return ""


def _image_card(image: ArticleImage | None) -> dict[str, Any] | None:
    if image is None:
        return None
    return {
        "url": image.image_url,
        "thumbnail_url": image.thumbnail_url,
        "attribution": image.attribution,
        "provider": image.provider,
        "rights_status": image.rights_status,
    }


def _article_card(row: PublishedArticle, image: ArticleImage | None = None) -> dict[str, Any]:
    return {
        "slug": row.slug,
        "headline": row.headline,
        "summary": _card_summary(row.markdown),
        "sector_slug": row.sector_slug,
        "canonical_url": row.canonical_url,
        "published_at": row.published_at.isoformat(),
        "source_published_at": row.source_published_at.isoformat() if row.source_published_at else None,
        "source_publication_date_label": (
            row.source_published_at.isoformat() if row.source_published_at else "Date unavailable"
        ) if row.is_local_demo else None,
        "is_local_demo": row.is_local_demo,
        "publisher_identity": row.publisher_identity,
        "ai_assisted": True,
        "image": _image_card(image),
    }


def _published_articles(request: Request):
    statement = select(PublishedArticle).where(
        PublishedArticle.publication_status == "published"
    )
    if request.app.state.settings.app_env != "local":
        statement = statement.where(PublishedArticle.is_local_demo.is_(False))
    return statement


@api.get("/public/coverage")
async def public_coverage(request: Request) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
        published_match = (
            (PublishedArticle.sector_slug == Sector.slug)
            & (PublishedArticle.publication_status == "published")
        )
        if request.app.state.settings.app_env != "local":
            published_match = published_match & PublishedArticle.is_local_demo.is_(False)
        rows = (
            await session.execute(
                select(Sector.slug, Sector.display_name, func.count(PublishedArticle.id))
                .outerjoin(PublishedArticle, published_match)
                .where(Sector.active.is_(True))
                .group_by(Sector.slug, Sector.display_name)
                .order_by(func.count(PublishedArticle.id).desc(), Sector.display_name)
            )
        ).all()
    return {
        "sectors": [
            {"slug": slug, "name": name, "published_count": int(count)}
            for slug, name, count in rows
        ],
        "basis": "persisted_published_articles",
    }


@api.get("/public/articles")
async def public_articles(
    request: Request,
    sector: str | None = None,
    q: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=12, ge=1, le=50),
) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
        statement = _published_articles(request)
        if sector:
            statement = statement.where(PublishedArticle.sector_slug == sector)
        if q and q.strip():
            statement = statement.where(PublishedArticle.headline.ilike("%" + q.strip()[:120] + "%"))
        total = await session.scalar(select(func.count()).select_from(statement.subquery()))
        rows = list(
            (
                await session.scalars(
                    statement.order_by(
                        PublishedArticle.published_at.desc(),
                        PublishedArticle.id.desc(),
                    )
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        )
        images = await _selected_images(session, [row.draft_version_id for row in rows])
    return {
        "articles": [_article_card(row, images.get(row.draft_version_id)) for row in rows],
        "total": int(total or 0),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(rows) < int(total or 0),
    }


@api.get("/public/articles/{slug}")
async def public_article(slug: str, request: Request) -> dict[str, Any]:
    async with request.app.state.session_factory() as session:
        row = await session.scalar(
            _published_articles(request).where(PublishedArticle.slug == slug)
        )
        corrections = list((await session.scalars(select(ArticleCorrection).where(ArticleCorrection.article_id == row.id).order_by(ArticleCorrection.created_at))).all()) if row else []
        images = await _selected_images(session, [row.draft_version_id]) if row else {}
    if row is None:
        raise HTTPException(status_code=404, detail="Published article not found")
    return {**_article_card(row, images.get(row.draft_version_id)), "markdown": row.markdown, "attribution": row.attribution, "updated_at": row.updated_at.isoformat(), "receipt": row.receipt, "corrections": [{"kind": item.kind, "disclosure": item.disclosure, "created_at": item.created_at.isoformat()} for item in corrections]}


def _md_html(markdown: str) -> str:
    blocks = []
    for paragraph in re.split(r"\n\s*\n", markdown.strip()):
        lines = paragraph.splitlines()
        if lines and all(re.match(r"^\s*(?:[-*]|\d+\.)\s+", line) for line in lines):
            items = "".join(
                "<li>" + html.escape(re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", line)) + "</li>"
                for line in lines
            )
            blocks.append("<ul>" + items + "</ul>")
            continue
        escaped = html.escape(paragraph)
        if escaped.startswith("### "):
            blocks.append("<h3>" + escaped[4:] + "</h3>")
        elif escaped.startswith("## "):
            blocks.append("<h2>" + escaped[3:] + "</h2>")
        elif escaped.startswith("# "):
            blocks.append("<h2>" + escaped[2:] + "</h2>")
        else:
            blocks.append("<p>" + escaped.replace("\n", "<br>") + "</p>")
    return "\n".join(blocks)


@router.get("/articles/{slug}", response_class=HTMLResponse, include_in_schema=False)
async def article_page(slug: str, request: Request) -> HTMLResponse:
    async with request.app.state.session_factory() as session:
        visibility = [PublishedArticle.publication_status.in_(("published", "retracted"))]
        if request.app.state.settings.app_env != "local":
            visibility.append(PublishedArticle.is_local_demo.is_(False))
        row = await session.scalar(
            select(PublishedArticle).where(PublishedArticle.slug == slug, *visibility)
        )
        related_statement = (
            select(PublishedArticle).where(
                PublishedArticle.publication_status == "published",
                PublishedArticle.sector_slug == row.sector_slug,
                PublishedArticle.id != row.id,
            )
            if row and row.publication_status == "published"
            else None
        )
        if related_statement is not None and request.app.state.settings.app_env != "local":
            related_statement = related_statement.where(PublishedArticle.is_local_demo.is_(False))
        related = list((await session.scalars(related_statement.order_by(PublishedArticle.published_at.desc()).limit(3))).all()) if related_statement is not None else []
        corrections = list((await session.scalars(select(ArticleCorrection).where(ArticleCorrection.article_id == row.id).order_by(ArticleCorrection.created_at))).all()) if row else []
        sector = await session.get(Sector, row.sector_slug) if row else None
        image = await session.scalar(select(ArticleImage).where(ArticleImage.draft_version_id == row.draft_version_id, ArticleImage.status == "selected")) if row else None
    if row is None:
        raise HTTPException(status_code=404, detail="Published article not found")
    retracted = row.publication_status == "retracted"
    description = "This article has been retracted." if retracted else re.sub(r"[#*`_>]+", "", row.markdown).strip()[:160]
    title = html.escape(row.headline)
    canonical = html.escape(row.canonical_url, quote=True)
    desc = html.escape(description, quote=True)
    schema = {"@context": "https://schema.org", "@type": "NewsArticle", "headline": row.headline, "datePublished": row.published_at.isoformat(), "dateModified": row.updated_at.isoformat(), "author": {"@type": "Organization", "name": row.publisher_identity}, "articleSection": row.sector_slug, "mainEntityOfPage": row.canonical_url}
    schema_json = json.dumps(schema, ensure_ascii=False).replace("<", "\\u003c")
    source_item_html = []
    for attribution in row.attribution:
        publisher = html.escape(str(attribution.get("publisher", "Source")))
        source_headline = (
            f" · {html.escape(str(attribution['headline']))}"
            if attribution.get("headline")
            else ""
        )
        source_url_value = str(attribution.get("url", ""))
        source_url = html.escape(source_url_value, quote=True)
        scheme = urlparse(source_url_value).scheme.casefold()
        source_link = (
            f'<a rel="nofollow noopener noreferrer" href="{source_url}">View source</a>'
            if scheme in {"http", "https"}
            else "Source link unavailable"
        )
        source_item_html.append(
            f'<li><strong>{publisher}</strong>{source_headline} · Source attribution: {source_link}</li>'
        )
    source_items = "".join(source_item_html) or "<li>No source attribution is recorded for this publication.</li>"
    related_html = "".join(
        f'<li><a href="/articles/{html.escape(item.slug, quote=True)}">{html.escape(item.headline)}</a></li>'
        for item in related
    ) or "<li>No related published coverage is available.</li>"
    corrections_html = "".join(
        f'<li><strong>{html.escape(item.kind.title())}</strong> · '
        f'<time datetime="{html.escape(item.created_at.isoformat(), quote=True)}">'
        f'{html.escape(item.created_at.isoformat())}</time>: '
        f'{html.escape(item.disclosure)}</li>'
        for item in corrections
    ) or "<li>No correction notices are recorded.</li>"
    published_body = (
        "<div class='reader-notice reader-notice-warning'>This article has been retracted. "
        "The editorial notice is shown for transparency.</div>"
        if retracted
        else f"<article class='article-copy'>{_md_html(row.markdown)}</article>"
    )
    robots = "noindex,nofollow" if retracted else "index,follow"
    schema_tag = "" if retracted else f"<script type='application/ld+json'>{schema_json}</script>"
    demo_label = (
        "<aside class='reader-notice reader-notice-demo'><strong>LOCAL DEMO ARTICLE</strong>"
        "<span>This is a private local demonstration record, not a production editorial publication.</span>"
        f"<span>Source date: {html.escape(row.source_published_at.isoformat() if row.source_published_at else 'Date unavailable')}</span></aside>"
        if row.is_local_demo else ""
    )
    ai_notice = (
        "<aside class='reader-notice reader-notice-ai'><strong>AI-ASSISTED ARTICLE</strong>"
        "<span>Drafted with AI assistance and reviewed and approved by a human editor before publication.</span></aside>"
    )
    image_html = (
        f"<figure class='article-image'><img src=\"{html.escape(image.image_url, quote=True)}\" "
        f"alt=\"{html.escape(image.attribution, quote=True)}\"><figcaption>Image: "
        f"{html.escape(image.attribution)}</figcaption></figure>"
        if image is not None else ""
    )
    sector_name = sector.display_name if sector else row.sector_slug
    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} | India Global News</title><link rel="canonical" href="{canonical}"><meta name="description" content="{desc}"><meta name="robots" content="{robots}">{schema_tag}<link rel="stylesheet" href="/reader/assets/reader.css"></head><body><header class="reader-header"><a class="reader-brand" href="/"><span class="brand-mark">IG</span><span>INDIA GLOBAL NEWS<small>BUSINESS · POLICY · WORLD</small></span></a><nav aria-label="Reader navigation"><a href="/">Home</a><a href="/sectors">Sectors</a><a href="/feed">My feed</a><a class="nav-cta" href="/signup">Join IGEN</a></nav></header><main class="article-page"><a class="article-back" href="/sectors/{html.escape(row.sector_slug, quote=True)}">← {html.escape(sector_name)} coverage</a>{demo_label}{ai_notice}<header class="article-heading"><p class="eyebrow">{html.escape(sector_name)}</p><h1>{title}</h1><p class="article-summary">No separate summary is retained for this publication.</p><div class="article-meta"><span>Published by {html.escape(row.publisher_identity)}</span><span>Published <time datetime="{html.escape(row.published_at.isoformat(), quote=True)}">{html.escape(row.published_at.isoformat())}</time></span><span>Updated <time datetime="{html.escape(row.updated_at.isoformat(), quote=True)}">{html.escape(row.updated_at.isoformat())}</time></span></div></header>{image_html}{published_body}<div class="article-supporting"><section><h2>Sources and attribution</h2><ul>{source_items}</ul></section><section><h2>Corrections and retractions</h2><ul>{corrections_html}</ul></section><section><h2>Related published coverage</h2><ul>{related_html}</ul></section></div></main><footer class="reader-footer"><div><strong>India Global News</strong><p>Reporting with source attribution and visible editorial accountability.</p></div><div><a href="/sectors">Sectors</a><a href="/signup">Reader account</a><a href="/studio">Editorial Studio</a></div><small>18+ platform · Reader eligibility uses self-declaration and is not identity verification.</small></footer></body></html>"""
    return HTMLResponse(body, headers={"X-Robots-Tag": robots.replace(",", ", "), "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin"})


@router.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    return "User-agent: *\nAllow: /\nDisallow: /studio\nDisallow: /api/\nDisallow: /signup\nDisallow: /login\nDisallow: /feed\nDisallow: /profile/\nSitemap: " + base + "/sitemap.xml\n"


@router.get("/sitemap.xml", response_class=PlainTextResponse, include_in_schema=False)
async def sitemap(request: Request) -> PlainTextResponse:
    base = str(request.base_url).rstrip("/")
    async with request.app.state.session_factory() as session:
        rows = list((await session.scalars(_published_articles(request).order_by(PublishedArticle.published_at.desc()))).all())
    locations = [base + "/", base + "/sectors"] + [row.canonical_url for row in rows]
    body = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join("<url><loc>" + html.escape(location) + "</loc></url>" for location in locations) + "</urlset>"
    return PlainTextResponse(body, media_type="application/xml", headers={"X-Robots-Tag": "noindex"})

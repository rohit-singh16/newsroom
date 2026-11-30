from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from india_global_news_api.api.routes.studio import _editor_password_hash
from india_global_news_api.core.config import Settings
from india_global_news_api.db.base import Base
from india_global_news_api.db.models import (
    EditorialEditorProfile,
    NewsSource,
    PollRun,
    RSSItem,
)
from india_global_news_api.main import create_app

EDITOR_IDENTITY = "cluster-routes-editor"
EDITOR_PASSWORD = "cluster-routes-password"


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


@pytest.mark.asyncio
async def test_cluster_routes_require_editor_session_csrf_and_idempotency() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_id, poll_id, item_id = uuid4(), uuid4(), uuid4()
    async with factory() as session:
        session.add(
            EditorialEditorProfile(
                identity=EDITOR_IDENTITY,
                role="editor",
                password_hash=_editor_password_hash(EDITOR_PASSWORD),
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=now,
            )
        )
        session.add(
            NewsSource(
                id=source_id,
                code="cluster_route_source",
                name="Cluster Route Publisher",
                feed_url="https://cluster.example.test/feed.xml",
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        session.add(
            PollRun(
                id=poll_id,
                source_id=source_id,
                feed_url="https://cluster.example.test/feed.xml",
                status="succeeded",
                started_at=now,
            )
        )
        session.add(
            RSSItem(
                id=item_id,
                source_id=source_id,
                poll_run_id=poll_id,
                feed_url="https://cluster.example.test/feed.xml",
                item_url="https://cluster.example.test/story",
                guid="cluster-route-story",
                headline="Publisher reports a banking policy update",
                summary="Retained RSS summary describes the banking policy update.",
                published_at=now,
                fetched_at=now,
                raw_payload={},
                dedupe_keys=[],
                duplicate_reasons=[],
                age_policy_status="within_maximum_age",
                processing_eligible=True,
            )
        )
        await session.commit()

    app = create_app(
        Settings(
            _env_file=None,
            editorial_editor_identity=EDITOR_IDENTITY,
            editorial_session_secret="cluster-routes-editor-session-secret-32b",
        )
    )
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)
    body = {
        "rss_item_id": str(item_id),
        "reason": "Both retained observations describe the same banking announcement.",
        "evidence": [
            {"rss_item_id": str(item_id), "field_name": "headline"},
            {"rss_item_id": str(item_id), "field_name": "summary"},
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        unauthenticated = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers={"Idempotency-Key": "unauth-proposal"},
            json=body,
        )
        assert unauthenticated.status_code == 401

        assert (await client.get("/api/v1/studio/clusters")).status_code == 401

        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"identity": EDITOR_IDENTITY, "password": EDITOR_PASSWORD},
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]

        missing_csrf = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers={"Idempotency-Key": "missing-csrf"},
            json=body,
        )
        assert missing_csrf.status_code == 403

        missing_key = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers={"X-CSRF-Token": csrf},
            json=body,
        )
        assert missing_key.status_code == 400

        invalid_evidence = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "invalid-evidence"),
            json={
                **body,
                "evidence": [{"rss_item_id": str(item_id), "field_name": "body"}],
            },
        )
        assert invalid_evidence.status_code == 422

        missing_item = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "missing-item"),
            json={**body, "rss_item_id": str(uuid4())},
        )
        assert missing_item.status_code == 422

    await engine.dispose()


@pytest.mark.asyncio
async def test_cluster_routes_confirm_membership_only_through_separate_decision() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_ids = [uuid4(), uuid4()]
    poll_ids = [uuid4(), uuid4()]
    item_ids = [uuid4(), uuid4(), uuid4()]
    async with factory() as session:
        session.add(
            EditorialEditorProfile(
                identity=EDITOR_IDENTITY,
                role="editor",
                password_hash=_editor_password_hash(EDITOR_PASSWORD),
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=now,
            )
        )
        for index in range(2):
            session.add(
                NewsSource(
                    id=source_ids[index],
                    code=f"cluster_decision_source_{index}",
                    name=f"Cluster Decision Publisher {index}",
                    feed_url=f"https://cluster{index}.example.test/feed.xml",
                    source_type="newsroom_rss",
                    permission_status="development_testing_only",
                    environment_scope="local",
                    enabled=True,
                    health_status="healthy",
                )
            )
            session.add(
                PollRun(
                    id=poll_ids[index],
                    source_id=source_ids[index],
                    feed_url=f"https://cluster{index}.example.test/feed.xml",
                    status="succeeded",
                    started_at=now,
                )
            )
        for index in range(3):
            source_index = 0 if index < 2 else 1
            session.add(
                RSSItem(
                    id=item_ids[index],
                    source_id=source_ids[source_index],
                    poll_run_id=poll_ids[source_index],
                    feed_url=f"https://cluster{source_index}.example.test/feed.xml",
                    item_url=f"https://cluster{source_index}.example.test/story-{index}",
                    guid=f"cluster-decision-story-{index}",
                    headline=f"Publisher {source_index} reports banking update {index}",
                    summary=f"Retained RSS summary describes banking update {index}.",
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
            )
        await session.commit()

    app = create_app(
        Settings(
            _env_file=None,
            editorial_editor_identity=EDITOR_IDENTITY,
            editorial_session_secret="cluster-routes-editor-session-secret-32b",
        )
    )
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)

    def proposal_body(item_index: int, *, target_cluster_id: str | None = None) -> dict:
        evidence = [
            {"rss_item_id": str(item_ids[item_index]), "field_name": "headline"},
            {"rss_item_id": str(item_ids[item_index]), "field_name": "summary"},
        ]
        if target_cluster_id is not None:
            evidence.extend(
                [
                    {"rss_item_id": str(item_ids[0]), "field_name": "headline"},
                    {"rss_item_id": str(item_ids[0]), "field_name": "summary"},
                ]
            )
        return {
            "rss_item_id": str(item_ids[item_index]),
            "reason": "Retained RSS evidence supports the same confirmed story.",
            "target_cluster_id": target_cluster_id,
            "evidence": evidence,
        }

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"identity": EDITOR_IDENTITY, "password": EDITOR_PASSWORD},
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]

        first = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "proposal-first"),
            json=proposal_body(0),
        )
        assert first.status_code == 200, first.text
        first_payload = first.json()
        assert first_payload["status"] == "proposed"
        assert first_payload["target_cluster_id"] is None
        first_proposal_id = first_payload["proposal_id"]

        clusters_before = await client.get("/api/v1/studio/clusters")
        assert clusters_before.status_code == 200
        assert clusters_before.json() == []

        accepted_first = await client.post(
            f"/api/v1/studio/clusters/proposals/{first_proposal_id}/accept",
            headers=_headers(csrf, "accept-first"),
            json={"reason": "Editor confirms the first observation starts this story cluster."},
        )
        assert accepted_first.status_code == 200, accepted_first.text
        accepted_first_payload = accepted_first.json()
        assert accepted_first_payload["operation"] == "membership_accepted"
        cluster_id = accepted_first_payload["cluster_id"]
        assert cluster_id

        clusters_after_first = await client.get("/api/v1/studio/clusters")
        assert clusters_after_first.status_code == 200
        assert len(clusters_after_first.json()) == 1
        first_members = clusters_after_first.json()[0]["members"]
        assert len(first_members) == 1
        assert first_members[0]["summary_available"] is True

        second = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "proposal-second"),
            json=proposal_body(1, target_cluster_id=cluster_id),
        )
        assert second.status_code == 200, second.text
        assert second.json()["target_cluster_id"] == cluster_id
        second_proposal_id = second.json()["proposal_id"]

        accepted_second = await client.post(
            f"/api/v1/studio/clusters/proposals/{second_proposal_id}/accept",
            headers=_headers(csrf, "accept-second"),
            json={"reason": "Editor confirms the second observation belongs to the story."},
        )
        assert accepted_second.status_code == 200, accepted_second.text
        assert accepted_second.json()["cluster_id"] == cluster_id

        clusters_after_second = await client.get("/api/v1/studio/clusters")
        assert clusters_after_second.status_code == 200
        members = clusters_after_second.json()[0]["members"]
        assert {member["rss_item_id"] for member in members} == {
            str(item_ids[0]),
            str(item_ids[1]),
        }
        assert all(member["summary_available"] is True for member in members)

        accepted_proposals = await client.get(
            "/api/v1/studio/clusters/proposals", params={"status": "accepted"}
        )
        assert accepted_proposals.status_code == 200
        assert len(accepted_proposals.json()) == 2

        conflicting_reuse = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "proposal-first"),
            json={**proposal_body(0), "reason": "A different reason under a reused key."},
        )
        assert conflicting_reuse.status_code == 409

        already_decided = await client.post(
            f"/api/v1/studio/clusters/proposals/{first_proposal_id}/accept",
            headers=_headers(csrf, "accept-first-again"),
            json={"reason": "Attempting to decide the same proposal twice."},
        )
        assert already_decided.status_code == 409

        rejected = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "proposal-rejected"),
            json=proposal_body(2),
        )
        assert rejected.status_code == 200, rejected.text
        rejected_id = rejected.json()["proposal_id"]

        rejected_decision = await client.post(
            f"/api/v1/studio/clusters/proposals/{rejected_id}/reject",
            headers=_headers(csrf, "reject-third"),
            json={"reason": "Editor rejects the relationship; no membership is created."},
        )
        assert rejected_decision.status_code == 200, rejected_decision.text
        assert rejected_decision.json()["operation"] == "relationship_rejected"
        assert rejected_decision.json()["cluster_id"] is None

        rejected_proposals = await client.get(
            "/api/v1/studio/clusters/proposals", params={"status": "rejected"}
        )
        assert rejected_proposals.status_code == 200
        assert len(rejected_proposals.json()) == 1

        clusters_after_reject = await client.get("/api/v1/studio/clusters")
        assert len(clusters_after_reject.json()) == 1
        assert len(clusters_after_reject.json()[0]["members"]) == 2

    await engine.dispose()


@pytest.mark.asyncio
async def test_cluster_routes_existing_cluster_evidence_covers_all_members_and_missing_summary() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    source_id, poll_id = uuid4(), uuid4()
    item_ids = [uuid4(), uuid4(), uuid4(), uuid4()]
    summaries = [
        "Retained summary for the first Finance observation.",
        "Retained summary for the second Finance observation.",
        None,
        "Retained summary for the rejected Finance observation.",
    ]
    async with factory() as session:
        session.add(
            EditorialEditorProfile(
                identity=EDITOR_IDENTITY,
                role="editor",
                password_hash=_editor_password_hash(EDITOR_PASSWORD),
                adult_eligibility_status="self_declared_18_or_older",
                adult_declaration_at=now,
            )
        )
        session.add(
            NewsSource(
                id=source_id,
                code="cluster_multi_member_source",
                name="Cluster Multi Member Publisher",
                feed_url="https://cluster-multi.example.test/feed.xml",
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                health_status="healthy",
            )
        )
        session.add(
            PollRun(
                id=poll_id,
                source_id=source_id,
                feed_url="https://cluster-multi.example.test/feed.xml",
                status="succeeded",
                started_at=now,
            )
        )
        for index, item_id in enumerate(item_ids):
            session.add(
                RSSItem(
                    id=item_id,
                    source_id=source_id,
                    poll_run_id=poll_id,
                    feed_url="https://cluster-multi.example.test/feed.xml",
                    item_url=f"https://cluster-multi.example.test/story-{index}",
                    guid=f"cluster-multi-story-{index}",
                    headline=f"Retained Finance headline {index}",
                    summary=summaries[index],
                    published_at=now,
                    fetched_at=now,
                    raw_payload={},
                    dedupe_keys=[],
                    duplicate_reasons=[],
                    age_policy_status="within_maximum_age",
                    processing_eligible=True,
                )
            )
        await session.commit()

    app = create_app(
        Settings(
            _env_file=None,
            editorial_editor_identity=EDITOR_IDENTITY,
            editorial_session_secret="cluster-routes-editor-session-secret-32b",
        )
    )
    app.state.session_factory = factory
    transport = httpx.ASGITransport(app=app)

    def evidence_for(item_index: int, member_indices: tuple[int, ...] = ()) -> list[dict[str, str]]:
        evidence = [{"rss_item_id": str(item_ids[item_index]), "field_name": "headline"}]
        if summaries[item_index] is not None:
            evidence.append({"rss_item_id": str(item_ids[item_index]), "field_name": "summary"})
        for member_index in member_indices:
            evidence.append({"rss_item_id": str(item_ids[member_index]), "field_name": "headline"})
            if summaries[member_index] is not None:
                evidence.append({"rss_item_id": str(item_ids[member_index]), "field_name": "summary"})
        return evidence

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        login = await client.post(
            "/api/v1/studio/auth/login",
            json={"identity": EDITOR_IDENTITY, "password": EDITOR_PASSWORD},
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]

        first = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "multi-proposal-first"),
            json={
                "rss_item_id": str(item_ids[0]),
                "reason": "The first retained observation starts the Finance cluster.",
                "evidence": evidence_for(0),
            },
        )
        assert first.status_code == 200, first.text
        accepted_first = await client.post(
            f"/api/v1/studio/clusters/proposals/{first.json()['proposal_id']}/accept",
            headers=_headers(csrf, "multi-accept-first"),
            json={"reason": "Editor confirms the first observation starts the cluster."},
        )
        assert accepted_first.status_code == 200, accepted_first.text
        cluster_id = accepted_first.json()["cluster_id"]

        second = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "multi-proposal-second"),
            json={
                "rss_item_id": str(item_ids[1]),
                "reason": "The second retained observation belongs to the existing Finance cluster.",
                "target_cluster_id": cluster_id,
                "evidence": evidence_for(1, (0,)),
            },
        )
        assert second.status_code == 200, second.text
        accepted_second = await client.post(
            f"/api/v1/studio/clusters/proposals/{second.json()['proposal_id']}/accept",
            headers=_headers(csrf, "multi-accept-second"),
            json={"reason": "Editor confirms the second observation belongs to the cluster."},
        )
        assert accepted_second.status_code == 200, accepted_second.text

        clusters_after_second = await client.get("/api/v1/studio/clusters")
        assert clusters_after_second.status_code == 200
        members_after_second = clusters_after_second.json()[0]["members"]
        assert {member["rss_item_id"] for member in members_after_second} == {
            str(item_ids[0]),
            str(item_ids[1]),
        }
        assert all(member["summary_available"] is True for member in members_after_second)

        third = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "multi-proposal-third"),
            json={
                "rss_item_id": str(item_ids[2]),
                "reason": "A third retained observation belongs to the cluster even without a summary.",
                "target_cluster_id": cluster_id,
                "evidence": evidence_for(2, (0, 1)),
            },
        )
        assert third.status_code == 200, third.text
        accepted_third = await client.post(
            f"/api/v1/studio/clusters/proposals/{third.json()['proposal_id']}/accept",
            headers=_headers(csrf, "multi-accept-third"),
            json={"reason": "Editor confirms the third observation belongs to the cluster."},
        )
        assert accepted_third.status_code == 200, accepted_third.text

        clusters_after_third = await client.get("/api/v1/studio/clusters")
        assert clusters_after_third.status_code == 200
        members_after_third = clusters_after_third.json()[0]["members"]
        assert len(members_after_third) == 3
        members_by_id = {member["rss_item_id"]: member for member in members_after_third}
        assert members_by_id[str(item_ids[2])]["summary_available"] is False
        assert members_by_id[str(item_ids[0])]["summary_available"] is True
        assert members_by_id[str(item_ids[1])]["summary_available"] is True

        insufficient = await client.post(
            "/api/v1/studio/clusters/proposals",
            headers=_headers(csrf, "multi-proposal-insufficient"),
            json={
                "rss_item_id": str(item_ids[3]),
                "reason": "This attempt omits evidence for every existing cluster member.",
                "target_cluster_id": cluster_id,
                "evidence": evidence_for(3),
            },
        )
        assert insufficient.status_code == 422
        assert "cover each affected cluster or membership" in insufficient.json()["detail"]

        proposals = await client.get("/api/v1/studio/clusters/proposals")
        assert proposals.status_code == 200
        assert all(proposal["rss_item_id"] != str(item_ids[3]) for proposal in proposals.json())
        clusters_after_rejection = await client.get("/api/v1/studio/clusters")
        assert len(clusters_after_rejection.json()[0]["members"]) == 3

    await engine.dispose()

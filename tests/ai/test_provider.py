from __future__ import annotations

import importlib.machinery
import asyncio
import json as json_module
import os
import httpx
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel

from india_global_news_api.ai.provider import (
    AIProviderError,
    CrewAIQwenFlowRunner,
    MultiSourceAuthorizationGrant,
    TrustedMultiSourceEligibilityAuthorizer,
    NativeOllamaProvider,
    _load_crewai_runtime,
    _run_on_daemon_thread,
    _validate_multisource_claim_references,
    compose_application_ai_runner,
)
from india_global_news_api.ai.contracts import (
    ArticleManufacturingOutput,
    FactCheckOutput,
    MultiSourceRSSContext,
    MultiSourceArticleManufacturingOutput,
    ResearchAnalysisOutput,
    RSSBriefContext,
)

from india_global_news_api.ai.sector_agents import get_sector_agent_profile
from india_global_news_api.core.config import Settings


def test_blocking_runtime_helper_runs_on_a_daemon_thread() -> None:
    result = _run_on_daemon_thread(lambda: ("completed", True))

    assert result.result(timeout=1) == ("completed", True)
    assert result.done()


def test_crewai_runtime_executes_flow_without_profile_or_telemetry_side_effects() -> None:
    original_environment = dict(os.environ)
    Flow, start, restore = _load_crewai_runtime()

    class ProbeState(BaseModel):
        result: str = ""

    class ProbeFlow(Flow[ProbeState]):
        @start()
        def execute(self):
            self.state.result = "started"
            return self.state.result

    try:
        flow = ProbeFlow()
        flow.kickoff()
        assert flow.state.result == "started"
        assert os.environ["CREWAI_DISABLE_TELEMETRY"] == "true"
        assert os.environ["CREWAI_TRACING_ENABLED"] == "false"
        assert os.environ["CREWAI_DISABLE_VERSION_CHECK"] == "true"
        assert os.environ["CREWAI_STORAGE_DIR"] == "."
        assert os.environ["PYTHON_DOTENV_DISABLED"] == "true"
    finally:
        restore()

    assert dict(os.environ) == original_environment


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _FlowHooks:
    def __init__(self) -> None:
        self.started_steps: list[tuple[str, dict[str, Any]]] = []
        self.completed_steps: list[tuple[str, dict[str, Any]]] = []

    async def started(self, name: str, input_reference: dict[str, Any]) -> None:
        self.started_steps.append((name, input_reference))

    async def succeeded(self, name: str, result: dict[str, Any]) -> None:
        self.completed_steps.append((name, result))

    async def skipped(self, name: str, reason: str) -> None:
        raise AssertionError(f"Unexpected skipped step: {name} ({reason})")

    async def failed(self, name: str, code: str, detail: str) -> None:
        raise AssertionError(f"Unexpected failed step: {name} ({code}: {detail})")


@pytest.mark.asyncio
async def test_mocked_local_model_preflight_only_checks_installed_models(monkeypatch) -> None:
    urls: list[str] = []

    class _Client:
        def __init__(self, **kwargs) -> None:
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str) -> _Response:
            urls.append(url)
            return _Response({"models": [{"name": "qwen3:4b-instruct"}]})

    monkeypatch.setattr("india_global_news_api.ai.provider.importlib.util.find_spec", lambda _: importlib.machinery.ModuleSpec("crewai", None))
    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    runner = CrewAIQwenFlowRunner(Settings(_env_file=None))

    result = await runner.preflight()

    assert result["installed"] is True
    assert result["cloud_fallback"] is False
    assert result["model_download_attempted"] is False
    assert result["endpoint"] == "http://127.0.0.1:11434/api/chat"
    assert urls == ["http://127.0.0.1:11434/api/tags"]


@pytest.mark.asyncio
async def test_mocked_local_model_preflight_refuses_missing_model_without_download(monkeypatch) -> None:
    urls: list[str] = []

    class _Client:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str) -> _Response:
            urls.append(url)
            return _Response({"models": [{"name": "other-installed-model"}]})

    monkeypatch.setattr("india_global_news_api.ai.provider.importlib.util.find_spec", lambda _: importlib.machinery.ModuleSpec("crewai", None))
    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    runner = CrewAIQwenFlowRunner(Settings(_env_file=None))

    with pytest.raises(AIProviderError, match="not already present") as raised:
        await runner.preflight()

    assert raised.value.code == "ollama_model_not_installed"
    assert urls == ["http://127.0.0.1:11434/api/tags"]


@pytest.mark.asyncio
async def test_native_ollama_request_disables_thinking_and_validates_json_schema(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    article = {
        "headline": "RBI holds its benchmark rate steady",
        "headline_evidence_fields": ["headline"],
        "standfirst": "The official announcement reports no change to the benchmark rate.",
        "standfirst_evidence_fields": ["summary"],
        "opening": "The Reserve Bank of India said the benchmark rate would remain unchanged.",
        "opening_evidence_fields": ["summary"],
        "sections": [{"heading": "Policy decision", "text": "The summary says the rate is unchanged.", "evidence_fields": ["summary"]}],
        "key_developments": [],
        "sector_impact": "The decision is relevant to banking and finance readers.",
        "sector_impact_evidence_fields": ["summary"],
        "analysis": "This is a limited reading of one official announcement.",
        "analysis_evidence_fields": ["summary"],
        "primary_sector": "banking-and-finance",
        "secondary_sectors": [],
        "sector_confidence": 0.81,
        "sector_rationale": "The source describes an RBI rate decision.",
        "sector_rationale_evidence_fields": ["summary"],
        "country_tags": ["IN"],
        "industry_tags": [],
        "claims": [{"text": "The rate is unchanged.", "evidence_fields": ["summary"], "attribution_kind": "official_statement", "confidence": 0.9}],
        "missing_information": ["The supplied summary does not include the effective date."],
        "uncertainties": ["No independent reporting is present."],
        "risk_level": "low",
        "seo_title": "RBI rate decision: benchmark remains unchanged",
        "meta_description": "The RBI's official RSS summary says its benchmark rate will remain unchanged.",
        "seo_evidence_fields": ["summary"],
    }

    class _Client:
        def __init__(self, **kwargs) -> None:
            captured["client"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict[str, Any]) -> _Response:
            captured["url"] = url
            captured["request"] = json
            return _Response({"message": {"content": json_module.dumps(article)}})

    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    settings = Settings(_env_file=None, ai_model_timeout_seconds=420)
    result = await NativeOllamaProvider(settings).generate_structured(
        system="Use only stored evidence.",
        user="Generate the article.",
        schema=ArticleManufacturingOutput,
    )

    assert isinstance(result, ArticleManufacturingOutput)
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    request = captured["request"]
    assert request["model"] == "qwen3:4b-instruct"
    assert request["think"] is False
    assert request["stream"] is False
    assert "tools" not in request
    assert request["format"] == ArticleManufacturingOutput.model_json_schema()
    assert request["options"] == {
        "num_ctx": 4096,
        "num_predict": settings.ai_article_max_tokens,
        "temperature": 0.2,
    }
    assert captured["client"]["trust_env"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "done_reason", "eval_count", "diagnostic"),
    [
        ('{"value":', "length", 768, "completion_reason=length"),
        ("not-json", "stop", 21, "JSONDecodeError"),
    ],
)
async def test_native_ollama_malformed_or_truncated_json_has_safe_diagnostics(
    monkeypatch, content: str, done_reason: str, eval_count: int, diagnostic: str
) -> None:
    class ExampleOutput(BaseModel):
        value: int

    class _Client:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict[str, Any]) -> _Response:
            return _Response(
                {
                    "message": {"content": content},
                    "done_reason": done_reason,
                    "eval_count": eval_count,
                }
            )

    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    with pytest.raises(AIProviderError) as raised:
        await NativeOllamaProvider(Settings(_env_file=None)).generate_structured(
            system="system",
            user="user",
            schema=ExampleOutput,
        )

    assert raised.value.code == "invalid_structured_output"
    assert diagnostic in str(raised.value)
    assert f"eval_count={eval_count}" in str(raised.value)
    assert f"response_chars={len(content)}" in str(raised.value)
    assert content not in str(raised.value)


@pytest.mark.asyncio
async def test_native_ollama_reports_pydantic_failure_without_echoing_model_content(monkeypatch) -> None:
    class ExampleOutput(BaseModel):
        value: int

    secret_like_content = '{"value":"private source text"}'

    class _Client:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict[str, Any]) -> _Response:
            return _Response(
                {
                    "message": {"content": secret_like_content},
                    "done_reason": "stop",
                    "eval_count": 10,
                }
            )

    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    with pytest.raises(AIProviderError) as raised:
        await NativeOllamaProvider(Settings(_env_file=None)).generate_structured(
            system="system",
            user="user",
            schema=ExampleOutput,
        )

    assert raised.value.code == "invalid_structured_output"
    assert "Pydantic validation failed for fields: value" in str(raised.value)
    assert "completion_reason=stop" in str(raised.value)
    assert "eval_count=10" in str(raised.value)
    assert secret_like_content not in str(raised.value)
    assert "private source text" not in str(raised.value)


@pytest.mark.asyncio
async def test_native_ollama_preserves_sanitized_server_error_detail(monkeypatch) -> None:
    class ExampleOutput(BaseModel):
        value: int

    class _Client:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict[str, Any]) -> _Response:
            request = httpx.Request("POST", url)
            response = httpx.Response(
                500,
                json={"error": "runner failed: memory allocation; token=do-not-log"},
                request=request,
            )
            raise httpx.HTTPStatusError("Server error '500 Internal Server Error'", request=request, response=response)

    monkeypatch.setattr("india_global_news_api.ai.provider.httpx.AsyncClient", _Client)
    with pytest.raises(AIProviderError) as raised:
        await NativeOllamaProvider(Settings(_env_file=None)).generate_structured(
            system="system",
            user="user",
            schema=ExampleOutput,
        )

    assert raised.value.code == "ollama_server_error"
    assert "runner failed: memory allocation" in str(raised.value)
    assert "do-not-log" not in str(raised.value)


@pytest.mark.asyncio
async def test_sector_profile_configures_shared_flow_without_source_sector_metadata(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class FakeFlow:
        @classmethod
        def __class_getitem__(cls, state_type):
            return type("TypedFakeFlow", (cls,), {"state_type": state_type})

        def __init__(self) -> None:
            self.state = self.state_type()

        def kickoff(self) -> None:
            self.manufacture_article()

    def fake_start():
        return lambda function: function

    monkeypatch.setattr(
        "india_global_news_api.ai.provider._load_crewai_runtime",
        lambda: (FakeFlow, fake_start, lambda: None),
    )
    settings = Settings(_env_file=None)
    runner = CrewAIQwenFlowRunner(settings)
    profile = get_sector_agent_profile("technology")
    article = ArticleManufacturingOutput(
        headline="Technology company announces a software update",
        headline_evidence_fields=["headline"],
        standfirst="The source describes a software platform update for users.",
        standfirst_evidence_fields=["summary"],
        opening="The technology company said its software platform will add a new security feature.",
        opening_evidence_fields=["summary"],
        sections=[
            {
                "heading": "Reported software update",
                "text": "The stored RSS summary describes a new software security feature.",
                "evidence_fields": ["summary"],
            }
        ],
        sector_impact="The announcement concerns the software platform and its security feature.",
        sector_impact_evidence_fields=["summary"],
        analysis="This interpretation is limited to one retained RSS observation.",
        analysis_evidence_fields=["summary"],
        primary_sector="technology",
        secondary_sectors=[],
        sector_confidence=0.8,
        sector_rationale="The headline and summary describe a software security update.",
        sector_rationale_evidence_fields=["summary"],
        claims=[
            {
                "text": "The software platform will add a security feature.",
                "evidence_fields": ["summary"],
                "attribution_kind": "newsroom_reporting",
                "confidence": 0.8,
            }
        ],
        risk_level="low",
        seo_title="Technology company announces software update",
        meta_description="The source reports a software platform update and security feature.",
        seo_evidence_fields=["summary"],
    )

    async def generate_structured(*, system, user, schema, options):
        captured.update(system=system, user=user, schema=schema, options=options)
        return article

    monkeypatch.setattr(runner._provider, "generate_structured", generate_structured)
    context = RSSBriefContext.build(
        rss_item_id=uuid4(),
        source_id=uuid4(),
        source_name="Test Publisher",
        source_type="newsroom_rss",
        permission_status="development_testing_only",
        environment_scope="local",
        enabled=True,
        source_tags=("test",),
        language="en",
        country="IN",
        sector="sports",
        category="Sports",
        headline="Technology company announces a software update",
        summary=(
            "The technology company said its software platform will add a new security feature "
            "in a product update described in its retained RSS summary."
        ),
        item_url="https://news.example.test/item/1",
        guid="fixture-1",
        age_policy_status="within_maximum_age",
        processing_eligible=True,
        published_at=None,
        fetched_at=datetime.now(timezone.utc),
    )
    hooks = _FlowHooks()

    output = await runner.run_flow(context, hooks, profile)

    assert output.article is not None
    assert "evidence_ids" not in output.article.model_dump()["claims"][0]
    assert "evidence_ids" not in output.analysis.claims[0].model_dump()
    assert captured["schema"] is ArticleManufacturingOutput
    assert "technology-specialist" in captured["user"]
    assert "technology" in captured["user"]
    assert "Keep every field concise" in captured["user"]
    assert "source_sector" not in captured["user"]
    assert "source_category" not in captured["user"]
    assert captured["options"] == {
        "num_predict": min(profile.generation.max_output_tokens, settings.ai_article_max_tokens),
        "temperature": profile.generation.temperature,
    }


def _multisource_context() -> MultiSourceRSSContext:
    now = datetime.now(timezone.utc)
    observations = []
    for publisher, suffix in (("Publisher North", "north"), ("Publisher South", "south")):
        observations.append(
            RSSBriefContext.build(
                rss_item_id=uuid4(),
                source_id=uuid4(),
                source_name=publisher,
                source_type="newsroom_rss",
                permission_status="development_testing_only",
                environment_scope="local",
                enabled=True,
                source_tags=("test",),
                language="en",
                country="IN",
                sector="finance-banking",
                category="Finance and Banking",
                headline=f"{publisher} reports an RBI policy update",
                summary=(
                    f"{publisher} reports that the RBI announced a policy update. "
                    "The retained summary contains the details available for this observation."
                ),
                item_url=f"https://{suffix}.example.test/rbi-policy",
                guid=f"fixture-{suffix}",
                age_policy_status="within_maximum_age",
                processing_eligible=True,
                published_at=now,
                fetched_at=now,
            )
        )
    return MultiSourceRSSContext(uuid4(), tuple(observations))


def _multisource_article(context: MultiSourceRSSContext) -> MultiSourceArticleManufacturingOutput:
    summary_ids = [item.id for item in context.evidence if item.field_name == "summary"]
    return MultiSourceArticleManufacturingOutput(
        headline="RBI announces a policy update, reports say",
        headline_evidence_fields=["headline"],
        standfirst="The retained RSS observations describe an RBI policy update.",
        standfirst_evidence_fields=["summary"],
        opening="The supplied RSS summaries report that the RBI announced a policy update.",
        opening_evidence_fields=["summary"],
        sections=[
            {
                "heading": "Reported policy update",
                "text": "The retained summaries describe an RBI policy update and its available details.",
                "evidence_fields": ["summary"],
            }
        ],
        sector_impact="The reported development concerns the banking and finance sector.",
        sector_impact_evidence_fields=["summary"],
        analysis="The supplied records do not establish the wider effects of this policy update.",
        analysis_evidence_fields=["summary"],
        primary_sector="finance-banking",
        secondary_sectors=[],
        sector_confidence=0.8,
        sector_rationale="The retained RSS text concerns an RBI policy update.",
        sector_rationale_evidence_fields=["headline", "summary"],
        claims=[
            {
                "text": "The RBI announced a policy update.",
                "evidence_fields": ["summary"],
                "evidence_ids": summary_ids,
                "attribution_kind": "inference",
                "confidence": 0.8,
            }
        ],
        missing_information=[],
        uncertainties=["Publisher independence is unknown."],
        risk_level="low",
        seo_title="RBI announces policy update, reports say",
        meta_description="The retained RSS observations report an RBI policy update and its available details.",
        seo_evidence_fields=["summary"],
    )


@pytest.mark.asyncio
async def test_multisource_context_requires_separate_repository_policy_authorization() -> None:
    context = _multisource_context()
    runner = CrewAIQwenFlowRunner(Settings(_env_file=None))

    with pytest.raises(AIProviderError) as raised:
        await runner.run_flow(
            context,
            _FlowHooks(),
            get_sector_agent_profile("finance-banking"),
        )

    assert raised.value.code == "multi_source_authorization_required"

    class PartialAuthorization(TrustedMultiSourceEligibilityAuthorizer):
        def authorize(self, context):
            observation = context.observations[0]
            return MultiSourceAuthorizationGrant(
                ((observation.source_id, observation.rss_item_id),),
                context.selection_manifest_sha256(),
            )

    denying_runner = compose_application_ai_runner(
        Settings(_env_file=None),
        multi_source_authorizer=PartialAuthorization(),
    )
    with pytest.raises(AIProviderError) as denied:
        await denying_runner.run_flow(
            context,
            _FlowHooks(),
            get_sector_agent_profile("finance-banking"),
        )
    assert denied.value.code == "multi_source_not_eligible"

    with pytest.raises(TypeError, match="trusted repository/policy"):
        compose_application_ai_runner(
            Settings(_env_file=None),
            multi_source_authorizer=lambda context: True,
        )


@pytest.mark.asyncio
async def test_multisource_authorization_rejects_invalid_grants_and_authorizer_errors() -> None:
    context = _multisource_context()
    profile = get_sector_agent_profile("finance-banking")

    class InvalidGrant(TrustedMultiSourceEligibilityAuthorizer):
        def authorize(self, context):
            return True

    invalid_runner = compose_application_ai_runner(
        Settings(_env_file=None),
        multi_source_authorizer=InvalidGrant(),
    )
    with pytest.raises(AIProviderError) as invalid:
        await invalid_runner.run_flow(context, _FlowHooks(), profile)
    assert invalid.value.code == "multi_source_authorization_invalid"

    class FailingAuthorizer(TrustedMultiSourceEligibilityAuthorizer):
        async def authorize(self, context):
            raise RuntimeError("repository authorization unavailable")

    failing_runner = compose_application_ai_runner(
        Settings(_env_file=None),
        multi_source_authorizer=FailingAuthorizer(),
    )
    with pytest.raises(AIProviderError) as failed:
        await failing_runner.run_flow(context, _FlowHooks(), profile)
    assert failed.value.code == "multi_source_authorization_failed"

    class StaleManifestAuthorizer(TrustedMultiSourceEligibilityAuthorizer):
        def authorize(self, context):
            return MultiSourceAuthorizationGrant(
                tuple((item.source_id, item.rss_item_id) for item in context.observations),
                "0" * 64,
            )

    stale_runner = compose_application_ai_runner(
        Settings(_env_file=None),
        multi_source_authorizer=StaleManifestAuthorizer(),
    )
    with pytest.raises(AIProviderError) as stale:
        await stale_runner.run_flow(context, _FlowHooks(), profile)
    assert stale.value.code == "multi_source_not_eligible"


@pytest.mark.asyncio
async def test_multisource_provider_receives_distinct_records_and_validates_claim_ids(monkeypatch) -> None:
    base_context = _multisource_context()
    first_observation = replace(
        base_context.observations[0],
        evidence=list(base_context.observations[0].evidence),
        source_tags=["test"],
    )
    caller_evidence = first_observation.evidence
    caller_tags = first_observation.source_tags
    caller_observations = [first_observation, base_context.observations[1]]
    context = MultiSourceRSSContext(uuid4(), caller_observations)
    original_headline = context.observations[0].evidence[0].value
    # Mutation immediately after construction must not change the retained snapshot.
    caller_evidence[0] = replace(caller_evidence[0], value="mutated after construction")
    caller_tags.append("mutated")
    caller_observations.clear()
    article = _multisource_article(context)
    captured: dict[str, Any] = {}

    class FakeFlow:
        @classmethod
        def __class_getitem__(cls, state_type):
            return type("TypedFakeFlow", (cls,), {"state_type": state_type})

        def __init__(self) -> None:
            self.state = self.state_type()

        def kickoff(self) -> None:
            self.manufacture_article()

    def fake_start():
        return lambda function: function

    def fake_runtime_load():
        # This runs asynchronously after authorization, immediately before prompt assembly.
        caller_evidence[1] = replace(caller_evidence[1], value="mutated during runtime loading")
        caller_tags.append("mutated during runtime loading")
        return FakeFlow, fake_start, lambda: None

    monkeypatch.setattr(
        "india_global_news_api.ai.provider._load_crewai_runtime",
        fake_runtime_load,
    )
    authorizer_inputs = []
    validated_contexts = []

    class Authorizer(TrustedMultiSourceEligibilityAuthorizer):
        async def authorize(self, context):
            authorizer_inputs.append(context)
            await asyncio.sleep(0)
            return MultiSourceAuthorizationGrant(
                tuple((item.source_id, item.rss_item_id) for item in context.observations),
                context.selection_manifest_sha256(),
            )

    runner = compose_application_ai_runner(
        Settings(_env_file=None, ai_max_evidence_characters=100),
        multi_source_authorizer=Authorizer(),
    )

    original_validate = _validate_multisource_claim_references

    def capture_validation(article, snapshot, model_evidence_ids):
        validated_contexts.append(snapshot)
        return original_validate(article, snapshot, model_evidence_ids)

    monkeypatch.setattr(
        "india_global_news_api.ai.provider._validate_multisource_claim_references",
        capture_validation,
    )

    async def generate_structured(*, system, user, schema, options):
        if schema is ResearchAnalysisOutput:
            return ResearchAnalysisOutput(
                overview="The retained RSS evidence describes an RBI policy update.",
                key_findings=[
                    {
                        "text": "The supplied RSS evidence reports an RBI policy update.",
                        "evidence_ids": [context.evidence[0].id],
                        "confidence": 0.9,
                    }
                ],
            )

        if schema is MultiSourceArticleManufacturingOutput:
            captured.update(system=system, user=user, schema=schema, options=options)
            return article

        if schema is FactCheckOutput:
            return FactCheckOutput(verdict="pass")

        raise AssertionError(f"Unexpected structured output schema: {schema}")
    monkeypatch.setattr(runner._provider, "generate_structured", generate_structured)
    profile = get_sector_agent_profile("finance-banking")
    output = await runner.run_flow(context, _FlowHooks(), profile)

    evidence_label = "Repository and policy-authorized multi-source RSS evidence:\n"
    payload = json_module.loads(captured["user"].split(evidence_label, 1)[1])
    records = payload["evidence_records"]
    assert len(authorizer_inputs) == 1
    assert authorizer_inputs[0].observations == context.observations
    assert validated_contexts[0].observations is authorizer_inputs[0].observations
    assert records[0]["value"] == original_headline[: len(records[0]["value"])]
    assert "mutated" not in records[0]["value"]
    assert all(record["truncated"] for record in records)
    assert all(record["original_value_sha256"] for record in records)
    assert captured["schema"] is MultiSourceArticleManufacturingOutput
    assert {record["publisher"] for record in records} == {
        "Publisher North", "Publisher South"
    }
    assert [record["field_name"] for record in records].count("summary") == 2
    assert len({record["evidence_id"] for record in records}) == 4
    assert not {"url", "source_url", "rss_item_id", "source_id"} & set(records[0])
    assert "no browsing or external retrieval capability" in captured["system"]
    assert "publisher independence is unknown" in captured["system"]
    assert "three-publisher corroboration" in captured["system"]
    assert "https://north.example.test/rbi-policy" not in captured["user"]
    assert "source_url" not in captured["user"]
    assert set(captured) == {"system", "user", "schema", "options"}
    assert len(output.analysis.claims[0].evidence_ids or []) == 2
    assert output.article is not None
    assert output.article.claims[0].evidence_ids == article.claims[0].evidence_ids
    assert output.article.claims[0].attribution_kind == "inference"
    assert "source independence or factual verification" in (
        output.editorial_check.checks[0].rationale
    )

    unknown_reference_article = article.model_copy(
        update={
            "claims": [
                article.claims[0].model_copy(update={"evidence_ids": [uuid4()]})
            ]
        }
    )
    with pytest.raises(AIProviderError, match="unknown evidence ID") as raised:
        _validate_multisource_claim_references(
            unknown_reference_article,
            context,
            {item.id for item in context.evidence},
        )
    assert raised.value.code == "invalid_evidence_reference"

    empty_reference_article = article.model_copy(
        update={
            "claims": [article.claims[0].model_copy(update={"evidence_ids": None})]
        }
    )
    with pytest.raises(AIProviderError, match="no exact evidence ID"):
        _validate_multisource_claim_references(
            empty_reference_article,
            context,
            {item.id for item in context.evidence},
        )

    duplicated_reference_article = article.model_copy(
        update={
            "claims": [
                article.claims[0].model_copy(
                    update={"evidence_ids": [article.claims[0].evidence_ids[0]] * 2}
                )
            ]
        }
    )
    with pytest.raises(AIProviderError, match="repeats an evidence ID"):
        _validate_multisource_claim_references(
            duplicated_reference_article,
            context,
            {item.id for item in context.evidence},
        )

    not_supplied_id = next(
        item.id
        for item in context.evidence
        if item.id not in article.claims[0].evidence_ids
    )
    with pytest.raises(AIProviderError, match="not supplied to the model"):
        _validate_multisource_claim_references(
            article.model_copy(
                update={
                    "claims": [
                        article.claims[0].model_copy(update={"evidence_ids": [not_supplied_id]})
                    ]
                }
            ),
            context,
            set(article.claims[0].evidence_ids),
        )

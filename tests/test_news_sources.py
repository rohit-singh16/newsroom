from xml.etree import ElementTree

import httpx
import pytest

from india_global_news_api.news_sources import (
    GdeltDiscoveryError,
    GdeltDocDiscovery,
    OpenFDAEnforcementAdapter,
    OpenGovernmentDataIndiaAdapter,
    PubMedCentralOpenAccessAdapter,
    SourceProviderError,
    SOURCE_RIGHTS_REGISTRY,
    _commercial_cc_license,
    _pmc_license,
)


@pytest.mark.asyncio
async def test_gdelt_search_returns_metadata_only_and_rejects_non_http_links() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.gdeltproject.org"
        assert request.url.params["mode"] == "ArtList"
        assert request.url.params["format"] == "json"
        assert request.url.params["query"] == "electric vehicle"
        return httpx.Response(
            200,
            json={
                "articles": [
                    {
                        "title": "Vehicle report",
                        "url": "https://publisher.example/news/vehicle",
                        "domain": "publisher.example",
                        "seendate": "20261102T010203Z",
                        "language": "English",
                        "sourcecountry": "India",
                    },
                    {"title": "Unsafe link", "url": "javascript:alert(1)"},
                    {"url": "https://publisher.example/other"},
                ]
            },
        )

    discovery = GdeltDocDiscovery(transport=httpx.MockTransport(handler))
    results = await discovery.search("electric vehicle")

    assert len(results) == 1
    assert results[0].title == "Vehicle report"
    assert results[0].url == "https://publisher.example/news/vehicle"
    assert results[0].publisher == "publisher.example"
    assert results[0].seen_at == "2026-11-02T01:02:03+00:00"
    assert not hasattr(results[0], "article_text")


@pytest.mark.asyncio
async def test_gdelt_search_reports_bad_responses_and_validates_query() -> None:
    discovery = GdeltDocDiscovery(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"unexpected": []})
        )
    )
    with pytest.raises(ValueError):
        await discovery.search(" ")
    with pytest.raises(GdeltDiscoveryError, match="unexpected metadata response"):
        await discovery.search("health")


def test_source_rights_registry_is_explicit_and_unapproved_sources_remain_pending() -> None:
    by_name = {record.provider: record for record in SOURCE_RIGHTS_REGISTRY}
    gdelt = by_name["GDELT Project DOC API"]
    assert gdelt.status == "active"
    assert gdelt.content_retrieval_permission == "Publisher article text is not licensed by GDELT"
    assert gdelt.content_retention_permission == "Publisher article text is not licensed by GDELT"
    assert "metadata-only" in gdelt.status_reason.lower()

    pib = by_name["Press Information Bureau"]
    assert pib.status == "disabled"
    assert "local-development-only" in pib.status_reason
    assert by_name["openFDA"].status == "active"
    assert by_name["PubMed Central Open Access"].status == "active"
    assert by_name["Open Government Data India"].status == "pending"


@pytest.mark.asyncio
async def test_openfda_parses_structured_recall_evidence_without_copying_narrative_fields() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.fda.gov"
        assert request.url.params["limit"] == "5"
        assert request.url.params["search"] == "product_description:example"
        assert request.url.params["sort"] == "report_date:desc"
        return httpx.Response(
            200,
            json={
                "meta": {"disclaimer": "This dataset does not establish causation."},
                "results": [
                    {
                        "recall_number": "F-1234-2026",
                        "recalling_firm": "Example Pharma",
                        "product_description": "Example medicine, 20 mg tablets",
                        "classification": "Class II",
                        "status": "Ongoing",
                        "recall_initiation_date": "20261015",
                        "report_date": "20261101",
                        "reason_for_recall": "This firm-authored narrative must not be copied.",
                    }
                ],
            },
        )

    adapter = OpenFDAEnforcementAdapter(transport=httpx.MockTransport(handler))
    result = await adapter.search(
        "Could you find current FDA drug recalls and pharmaceutical safety enforcement actions for Example medicine"
    )
    assert len(result) == 1
    assert result[0].publisher == "U.S. Food and Drug Administration"
    assert result[0].published_at == "2026-11-01T00:00:00+00:00"
    assert "Class II" in result[0].text
    assert "Ongoing" in result[0].text
    assert "Recall initiation date recorded by FDA: 20261015" in result[0].text
    assert "FDA report date: 20261101" in result[0].text
    assert "firm-authored narrative" not in result[0].text
    assert result[0].license.startswith("CC0")


@pytest.mark.asyncio
async def test_openfda_broad_topic_uses_safe_drug_query_and_records_diagnostics() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"results": []})

    adapter = OpenFDAEnforcementAdapter(transport=httpx.MockTransport(handler))
    evidence, diagnostics = await adapter.search_with_diagnostics(
        "FDA drug recalls and pharmaceutical safety enforcement actions"
    )
    assert evidence == []
    assert seen[0].url.params["search"] == "product_description:drug"
    assert seen[0].url.params["sort"] == "report_date:desc"
    assert diagnostics.query == "product_description:drug"
    assert diagnostics.result_count == 0
    assert diagnostics.accepted_evidence_count == 0


@pytest.mark.asyncio
async def test_openfda_no_results_and_timeout_are_reported_without_fallback() -> None:
    no_results = OpenFDAEnforcementAdapter(
        transport=httpx.MockTransport(lambda _request: httpx.Response(404, json={"error": {}}))
    )
    assert await no_results.search("no such medication") == []

    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("provider timed out")

    failed = OpenFDAEnforcementAdapter(transport=httpx.MockTransport(timeout))
    with pytest.raises(SourceProviderError, match="ReadTimeout"):
        await failed.search("medicine")


@pytest.mark.asyncio
async def test_pmc_checks_article_licence_before_requesting_full_text() -> None:
    calls: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.url.params.get("metadataPrefix")))
        if request.url.host == "eutils.ncbi.nlm.nih.gov":
            return httpx.Response(200, json={"esearchresult": {"idlist": ["111", "222"]}})
        prefix = request.url.params["metadataPrefix"]
        identifier = request.url.params["identifier"]
        if prefix == "pmc_fm" and identifier.endswith("111"):
            licence = "http://creativecommons.org/licenses/by/4.0/"
        elif prefix == "pmc_fm":
            licence = "http://creativecommons.org/licenses/by-nc/4.0/"
        else:
            licence = "http://creativecommons.org/licenses/by/4.0/"
        if prefix == "pmc_fm":
            body = f"""<OAI-PMH><GetRecord><record><metadata><article xmlns:xlink="http://www.w3.org/1999/xlink">
              <front><article-meta><permissions><license xlink:href="{licence}"><license-p>Creative Commons</license-p></license></permissions>
              <title-group><article-title>Drug treatment study reports a healthcare outcome</article-title></title-group>
              <pub-date><year>2026</year><month>10</month><day>12</day></pub-date></article-meta>
              <journal-meta><journal-title>Medical Journal</journal-title></journal-meta></front></article></metadata></record></GetRecord></OAI-PMH>"""
        else:
            body = """<OAI-PMH><GetRecord><record><metadata><article>
              <front><article-meta><title-group><article-title>Drug treatment study reports a healthcare outcome</article-title></title-group>
              <pub-date><year>2026</year><month>10</month><day>12</day></pub-date></article-meta>
              <journal-meta><journal-title>Medical Journal</journal-title></journal-meta></front>
              <abstract><p>A licensed full text abstract with sufficient factual description about the research outcome, study design, participants, reported measures, and observed limitations.</p></abstract>
              <body><sec><p>This licensed article text describes a pharmaceutical intervention and its reported outcome, summarizes the study context, and states that further research may be required to interpret the result.</p></sec></body>
              </article></metadata></record></GetRecord></OAI-PMH>"""
        return httpx.Response(200, content=body.encode())

    adapter = PubMedCentralOpenAccessAdapter(transport=httpx.MockTransport(handler))
    evidence = await adapter.search("drug treatment", limit=2)
    assert len(evidence) == 1
    assert evidence[0].license == "CC BY 4.0"
    assert evidence[0].publisher == "Medical Journal"
    assert evidence[0].url == "https://pmc.ncbi.nlm.nih.gov/articles/PMC111/"
    assert evidence[0].published_at == "2026-10-12T00:00:00+00:00"
    assert len([item for item in calls if item[1] == "pmc"]) == 1


@pytest.mark.asyncio
async def test_pmc_bounded_or_search_skips_noncommercial_then_accepts_by_and_cc0() -> None:
    calls: list[tuple[str, str | None, str | None]] = []
    licenses = {
        "13722737": (
            '<license><license-p>https://creativecommons.org/licenses/by-nc-nd/4.0/</license-p></license>',
            "",
        ),
        "13721626": (
            '<license xlink:href="https://creativecommons.org/licenses/by/4.0/"><license-p>CC BY</license-p></license>',
            ' xmlns:xlink="http://www.w3.org/1999/xlink"',
        ),
        "13719651": (
            "<license><license-p>https://creativecommons.org/publicdomain/zero/1.0/</license-p></license>",
            "",
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "eutils.ncbi.nlm.nih.gov":
            term = request.url.params["term"]
            assert " OR " in term
            assert " AND " in term
            assert "open access[filter]" in term
            assert "aspirin" in term
            assert len(term) < 500
            assert int(request.url.params["retmax"]) == 10
            calls.append(("search", None, None))
            return httpx.Response(
                200,
                json={"esearchresult": {"idlist": ["13722737", "13721626", "13719651"]}},
            )
        prefix = request.url.params["metadataPrefix"]
        pmcid = request.url.params["identifier"].rsplit(":", 1)[-1]
        calls.append((pmcid, prefix, None))
        if prefix == "pmc_fm":
            license_xml, namespaces = licenses[pmcid]
            body = f"""<OAI-PMH><GetRecord><record><metadata><article{namespaces}>
              <front><article-meta><permissions>{license_xml}</permissions>
              <title-group><article-title>Aspirin treatment and reported pharmaceutical safety findings</article-title></title-group>
              <pub-date><year>2026</year><month>10</month><day>12</day></pub-date>
              </article-meta><journal-meta><journal-title>Medical Journal</journal-title></journal-meta>
              </front></article></metadata></record></GetRecord></OAI-PMH>"""
        else:
            body = """<OAI-PMH><GetRecord><record><metadata><article>
              <front><article-meta><title-group><article-title>Aspirin treatment and reported pharmaceutical safety findings</article-title></title-group>
              <pub-date><year>2026</year><month>10</month><day>12</day></pub-date></article-meta>
              <journal-meta><journal-title>Medical Journal</journal-title></journal-meta></front>
              <abstract><p>A licensed full text abstract with sufficient factual description about the research outcome, study design, participants, reported measures, and observed limitations.</p></abstract>
              <body><sec><p>This licensed article text describes a pharmaceutical intervention and its reported outcome, summarizes the study context, and states that further research may be required to interpret the result.</p></sec></body>
              </article></metadata></record></GetRecord></OAI-PMH>"""
        return httpx.Response(200, content=body.encode())

    adapter = PubMedCentralOpenAccessAdapter(transport=httpx.MockTransport(handler))
    evidence, diagnostics = await adapter.search_with_diagnostics(
        "aspirin FDA drug recalls and pharmaceutical safety enforcement actions", limit=2
    )
    assert [item.license for item in evidence] == ["CC BY 4.0", "CC0 1.0"]
    assert diagnostics.result_count == 3
    assert diagnostics.accepted_evidence_count == 2
    assert diagnostics.rejected_license_count == 1
    assert diagnostics.license_classifications == {
        "CC BY-NC-ND 4.0": 1,
        "CC BY 4.0": 1,
        "CC0 1.0": 1,
    }
    assert diagnostics.query_performed is True
    assert ("13722737", "pmc", None) not in calls
    assert [call[:2] for call in calls if call[1] == "pmc"] == [
        ("13721626", "pmc"),
        ("13719651", "pmc"),
    ]


def test_pmc_extracts_license_urls_from_xml_text_and_attributes_and_allowlists_exact_terms() -> None:
    text_xml = httpx.Response(
        200,
        content=b"""<license><license-p>Terms: https://creativecommons.org/licenses/by/4.0/</license-p></license>""",
    )
    attribute_xml = httpx.Response(
        200,
        content=b"""<license xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="https://creativecommons.org/licenses/by/3.0/"/>""",
    )
    text_name, text_url = _pmc_license(ElementTree.fromstring(text_xml.content))
    attr_name, attr_url = _pmc_license(ElementTree.fromstring(attribute_xml.content))
    assert text_name and text_url == "https://creativecommons.org/licenses/by/4.0/"
    assert attr_name is None and attr_url == "https://creativecommons.org/licenses/by/3.0/"
    assert _commercial_cc_license(text_name, text_url) == "CC BY 4.0"
    assert _commercial_cc_license(attr_name, attr_url) == "CC BY 3.0"
    assert _commercial_cc_license(None, "https://creativecommons.org/publicdomain/zero/1.0/") == "CC0 1.0"
    assert _commercial_cc_license(
        "https://creativecommons.org/licenses/by-nc-nd/4.0/", None
    ) is None
    assert _commercial_cc_license("CC BY-NC", None) is None
    assert _commercial_cc_license("CC BY-ND", None) is None
    assert _commercial_cc_license("unknown", None) is None


@pytest.mark.asyncio
async def test_pmc_rejects_unknown_licence_and_timeout() -> None:
    async def not_licensed(request: httpx.Request) -> httpx.Response:
        if request.url.host == "eutils.ncbi.nlm.nih.gov":
            return httpx.Response(200, json={"esearchresult": {"idlist": ["555"]}})
        return httpx.Response(
            200,
            content=b"""<OAI-PMH><GetRecord><record><metadata><article xmlns:xlink="http://www.w3.org/1999/xlink">
            <permissions><license xlink:href="https://creativecommons.org/licenses/by-nc/4.0/"><license-p>NC</license-p></license></permissions>
            </article></metadata></record></GetRecord></OAI-PMH>""",
        )

    adapter = PubMedCentralOpenAccessAdapter(transport=httpx.MockTransport(not_licensed))
    assert await adapter.search("drug") == []

    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("PMC timeout")

    failed = PubMedCentralOpenAccessAdapter(transport=httpx.MockTransport(timeout))
    with pytest.raises(SourceProviderError):
        await failed.search("medicine")


@pytest.mark.asyncio
async def test_ogd_adapter_fails_closed_without_a_reviewed_resource_rights_record() -> None:
    def unexpected(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("unconfigured OGD must not make a network request")

    disabled = OpenGovernmentDataIndiaAdapter(
        resource_id="resource",
        api_key="placeholder",
        licence=None,
        attribution=None,
        transport=httpx.MockTransport(unexpected),
    )
    assert await disabled.search("health") == []

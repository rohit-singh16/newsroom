# Source readiness assessment: 20 November 2026

This assessment uses the workspace runtime source directory and configured local database. Database checks ran inside a PostgreSQL read-only transaction. The current database recheck was taken at `2026-11-20 17:33:13 UTC`; sector matrix observation counts and the CSV's per-feed timestamps retain the `15:50 UTC` assessment snapshot. This report did not initiate RSS polling, candidate refresh, generation jobs, AI inference, permission updates, ownership verification, migrations, or service restarts. Database timestamps are UTC.

## Inventory and readiness

- Source directory JSON generated 03 November 2026: **60 canonical sectors, 853 sector/feed assignments, 566 URL strings**. Nine near-duplicate URLs are normalized together into **557 registered sources**. The database contains 557 sources and 853 sector mappings.

- Database schema revision `0014_shared_rate_limits`. The database has 68 sector rows: 60 canonical directory sectors and 8 active legacy/provisional rows; 380 publisher organizations; 3,220 RSS observations as of the 17:33 UTC recheck.

- Source records: **3 enabled, 0 approved**. 3 are enabled with local `development_testing_only` permission; 554 remain disabled with permission `unknown` and scope `none`. Article extraction and full-text retention are not separately approved for this inventory.

- Publisher records: 380 organizations; **0 verified independent publisher groups**. Status distribution: likely publisher: 10; unverified aggregator: 1; unverified association: 9; unverified government: 6; unverified publisher: 50; unverified regulator: 4; unverified trade_press: 300. Candidate ownership groups marked `likely` are not verified and do not count.

- Runtime config: `local`, `LOCAL_DEMO_ENABLED=false`, Ollama at loopback, model `qwen3:4b-instruct`. A read-only `/api/tags` check found `qwen3:4b-instruct` installed. No inference was sent during this assessment. The database already contains six persisted Qwen workflow runs; four are local-demo runs. One local-demo draft passed deterministic QA and was approved by a human for the local reader; three other local-demo drafts need revision.

- Latest stored RSS poll completion: `2026-11-20 17:23:45.860894+00:00`; latest stored observation: `2026-11-20 17:23:45.647652+00:00`. The three enabled test feeds are healthy, with successful HTTP 200 polls and no current error summary. DNS errors at `15:19 UTC` were followed by successful polls at `15:49–15:50 UTC` and later successful polls through `17:23 UTC`.

## Sector-by-sector status

`Approved` is the production permission state. Development-only feeds are shown separately and do not satisfy production readiness. Verified independence collapses shared ownership groups and counts only verified publisher/trade-press organizations. `Eligible candidates` is the persisted candidate status after the three-publisher gate.

The matrix below retains the sector and candidate counts from the `15:50 UTC` snapshot. The 17:33 UTC read-only check confirmed that approved feeds, verified independent groups, eligible production candidates, and awaiting-coverage candidate totals are unchanged; RSS observation totals have since risen with later stored polls.

| Code | Sector | Feeds | Enabled | Approved | Local test | Reviewed mappings | Verified independent groups | Processable observations | Eligible candidates | Awaiting coverage | Blocker |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| IGS-01 | Aerospace (`aerospace`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-02 | Agriculture & Dairy (`agriculture-dairy`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-03 | AI & Cyber Security (`ai-cyber-security`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-04 | Animal Husbandry, Dairying & Fisheries (`animal-husbandry-dairying-fisheries`) | 14 | 0 | 0 | 0 | 14 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-05 | Atomic Energy (`atomic-energy`) | 11 | 0 | 0 | 0 | 11 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-06 | Automotive & Electric Vehicles (`automotive-electric-vehicles`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-07 | Ayush & Ayurveda & Herbal Medicine (`ayush-ayurveda-herbal-medicine`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-08 | Finance and Banking (`finance-banking`) | 15 | 3 | 0 | 3 | 15 | 0 | 282 | 0 | 86 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-09 | Biotechnology (`biotechnology`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-10 | Chemicals & Fertilizers & Minerals (`chemicals-fertilizers-minerals`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-11 | Civil Aviation (`civil-aviation`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-12 | Coal (`coal`) | 14 | 0 | 0 | 0 | 14 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-13 | Communications (`communications`) | 10 | 0 | 0 | 0 | 10 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-14 | Consumer Brands (`consumer-brands`) | 13 | 0 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-15 | Data Centres & Cloud Infrastructure (`data-centres-cloud-infrastructure`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-16 | Defence (`defence`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-17 | Diamond, Gems & Jewellery (`diamond-gems-jewellery`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-18 | Drinking Water & Sanitation Engineering (`drinking-water-sanitation-engineering`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-19 | E-Commerce (`e-commerce`) | 14 | 0 | 0 | 0 | 14 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-20 | Earth Sciences (`earth-sciences`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-21 | Education (`education`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-22 | Electronics & IT & Components (`electronics-it-components`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-23 | Energy & Sustainability (`energy-sustainability`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-24 | Environment, Forest and Climate Change (`environment-forest-and-climate-change`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-25 | Fertilizers (`fertilizers`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-26 | Film Making (`film-making`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-27 | FinTech & Digital Payments (`fintech-digital-payments`) | 12 | 1 | 0 | 1 | 12 | 0 | 92 | 0 | 7 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-28 | Fisheries, Animal Husbandry (`fisheries-animal-husbandry`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-29 | FMCG (`fmcg`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-30 | Food Processing Industries (`food-processing-industries`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-31 | Gaming (`gaming`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-32 | Global Trade (`global-trade`) | 13 | 0 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-33 | Health and Family Welfare (`health-and-family-welfare`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-34 | Heavy Industries (`heavy-industries`) | 13 | 0 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-35 | Information and Broadcasting (`information-and-broadcasting`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-36 | Infrastructure & Construction (`infrastructure-construction`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-37 | Logistics & Supply Chain (`logistics-supply-chain`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-38 | Manufacturing (`manufacturing`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-39 | Media & Entertainment (`media-entertainment`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-40 | Medical Devices & Healthtech (`medical-devices-healthtech`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-41 | Mines (`mines`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-42 | New and Renewable Energy (`new-and-renewable-energy`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-43 | Petrochemicals (`petrochemicals`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-44 | Petroleum and Natural Gas (`petroleum-and-natural-gas`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-45 | Pharmaceutical (`pharmaceutical`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-46 | Ports, Shipping and Waterways (`ports-shipping-and-waterways`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-47 | Power (`power`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-48 | Railways & Metro (`railways-metro`) | 13 | 0 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-49 | Retail (`retail`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-50 | Semiconductors (`semiconductors`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-51 | Services (`services`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-52 | Shipbuilding (`shipbuilding`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-53 | Space (`space`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-54 | Startups & Innovation (`startups-innovation`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-55 | Steel (`steel`) | 11 | 0 | 0 | 0 | 11 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-56 | Technology (`technology`) | 12 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-57 | Textiles (`textiles`) | 13 | 0 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-58 | Tourism (`tourism`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-59 | Waste Management & Circular Economy (`waste-management-circular-economy`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| IGS-60 | Water Resources & Management (`water-resources-management`) | 15 | 0 | 0 | 0 | 15 | 0 | 0 | 0 | 0 | no approved feeds; 0 of 3 verified publishers; no eligible candidate |
| legacy | Agriculture (`agriculture`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Artificial Intelligence (`artificial-intelligence`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Automotive (`automotive`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Government and Public Policy (`government-public-policy`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | International Trade (`international-trade`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Petroleum and Energy (`petroleum-energy`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Pharmaceuticals and Healthcare (`pharmaceuticals-healthcare`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |
| legacy | Sports (`sports`) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | no current profile; no source assignments; 0 of 3 verified publishers; no eligible candidate |

## Production demonstration decision

**No sector qualifies as the first production end-to-end demonstration target.** All 60 directory sectors have zero approved feeds, zero verified independent publisher groups, and zero eligible candidates. The matrix's 15:50 snapshot showed Finance and Banking with 15 assigned feeds, 3 enabled local test feeds, 282 processable observations, and 86 awaiting-coverage candidates (76 marked local-demo); FinTech & Digital Payments had 12 assigned feeds, 1 enabled local test feed, 92 processable observations, and 7 awaiting-coverage candidates. At 17:33 UTC, those candidate totals remained unchanged, and neither sector had an eligible production candidate. Finance has one previously generated local-demo candidate; it does not count as production coverage. Both sectors still have 0 of 3 verified independent publishers.

The three enabled feeds are ET BFSI, Hindu BusinessLine Money & Banking, and Mint Money. Their publisher groups are marked `likely` (Times Group, The Hindu Group, HT Media), not verified. The database error log contains earlier DNS-resolution failures, but those were superseded by successful HTTP 200 polls; the current source records are healthy. The CSV records the exact IDs and the 15:50 per-feed state.

The existing human-review path has already been used for a local-only example: a Qwen-generated Finance demo draft with QA `PASS` received a human `approve` decision and was published to the `local_demo` reader destination on 18 November. This is not a production publication. The database has one local-demo publication record; no external publishing adapter is configured.

The other 58 directory sectors have no enabled feeds; their mappings exist and are reviewed, but mappings do not authorize use. Eight active legacy sectors have no directory feed mappings or current newsroom profiles.

## Human review required

1. Review each feed's RSS metadata permissions and record an authorization reference. Set production `approved` only when there is an explicit rights basis. Do not enable unknown feeds.

2. Separately verify publisher identity and ownership with documentary references; collapse related publishers into the same ownership group. Do not count `likely` or `unverified` records.

3. The three test feeds recovered from DNS failures and are currently healthy in the 17:33 UTC snapshot. Continue monitoring availability; do not treat the 15:19 failures as a current blocker. A permission decision does not prove feed availability.

4. Reassess a sector only after at least three independently verified, authorized publisher organizations provide recent, relevant RSS observations. Keep the threshold at three.

## Code findings and remediation

- `newsroom.generation` v2 is the current cluster-based workflow, executed by PostgreSQL-backed durable jobs with three CrewAI agents and deterministic QA.

- The sector room now always exposes a production `Generate Now` action for profiled sectors. It refreshes the current stored candidate set, applies the full verified-publisher gate (at least three), accepts only an eligible current candidate, then queues the durable generation job. Local demo generation has a separate button and endpoint and remains local-only.

- `LOCAL_DEMO_ENABLED` is currently false, so the local-demo generation control is intentionally unavailable until that local runtime setting is explicitly enabled. The stored Qwen runs and human-reviewed local publication above predate this assessment; this assessment did not create them.

- The legacy topic/GDELT, single-observation, and synchronous Finance generation API actions return HTTP 410 and direct editors to the durable sector-room workflow. The retired topic/GDELT form and its client call have been removed. Finance source rows now link directly to the Finance sector room; the historical Finance desk and review records remain available.

- Worker RSS and generation failures now fail or requeue their durable jobs according to retryability. AI retries use a new generation revision, avoiding reuse of a failed idempotency key.

- The configurable production publisher minimum cannot be lowered below three, and both candidate refresh and generation preflight retain the full production threshold. Local demo remains separately gated at one observation.

- Human revision/approval and reader publishing gates exist. External publishing has no configured adapter. The database contains one human-approved local-demo reader publication and no production publication records.

## Feed review list

[`source-directory/SOURCE_REVIEW_REQUIRED.csv`](source-directory/SOURCE_REVIEW_REQUIRED.csv) lists all 557 current feeds with exact IDs, permissions, scope, extraction/retention status, publisher ownership, sector mappings, health and next review actions. It is a review aid only; it changes no database record and grants no rights.

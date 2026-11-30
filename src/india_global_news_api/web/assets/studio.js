(() => {
  const apiBase = "/api/v1/studio";
  const accessPanel = document.querySelector("#studio-access");
  const studioShell = document.querySelector("#studio-shell");
  const notice = document.querySelector("#notice");
  const connectionLabel = document.querySelector("#connection-label");
  const statusDot = document.querySelector(".status-dot");
  let activeIdentity = "";
  let editorReady = false;
  let selectedDraftId = "";
  let selectedPublicationId = "";
  let activeSectorRoom = null;
  const csrf = () => sessionStorage.getItem("igen-editor-csrf") || decodeURIComponent((document.cookie.match(/(?:^|; )igen_editor_csrf=([^;]*)/) || [])[1] || "");
  const AUTH_STORAGE_KEY = "igen-editor-auth-event";
  const authChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel("igen-editor-auth") : null;
  const broadcastEditorAuth = (type) => {
    if (authChannel) {
      try { authChannel.postMessage({ type }); } catch (_error) { /* Channel may be closed during navigation. */ }
      return;
    }
    try { localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify({ type, nonce: crypto.randomUUID?.() || String(Date.now()) })); } catch (_error) { /* Private browsing may disable storage events. */ }
  };
  const clearEditorSessionView = (message) => {
    sessionStorage.removeItem("igen-editor-csrf");
    activeIdentity = "";
    editorReady = false;
    showLogin(message);
  };
  const handleEditorAuthEvent = (type) => {
    if (type === "signed-out") clearEditorSessionView("Your editor session was signed out in another tab.");
    else if (type === "signed-in" && !editorReady) void checkAuth();
  };
  authChannel?.addEventListener("message", (event) => handleEditorAuthEvent(event.data?.type));
  window.addEventListener("storage", (event) => {
    if (event.key !== AUTH_STORAGE_KEY || !event.newValue) return;
    try { handleEditorAuthEvent(JSON.parse(event.newValue).type); } catch (_error) { /* Ignore malformed notices. */ }
  });

  const setNotice = (message, kind = "") => {
    notice.textContent = message;
    notice.className = `notice ${kind}`.trim();
  };
  const idempotencyKey = (prefix) => `${prefix}:${typeof crypto.randomUUID === "function" ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
  const get = async (path) => {
    const response = await fetch(`${apiBase}${path}`, {
      cache: "no-store",
      credentials: "same-origin",
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      if (response.status === 401 && editorReady) {
        clearEditorSessionView("Your editor session expired or was signed out in another tab.");
        broadcastEditorAuth("signed-out");
      }
      throw new Error(errorDetail(body.detail, response.status));
    }
    return response.json();
  };
  const errorDetail = (detail, status) => {
    if (Array.isArray(detail)) return detail.map((issue) => issue.msg || issue.type || "Invalid value").join("; ");
    if (typeof detail === "string") return detail;
    if (detail && Array.isArray(detail.blockers)) return `${detail.message || "Request blocked"} ${detail.blockers.join(" ")}`;
    if (detail && typeof detail.message === "string") return detail.message;
    return `Request failed (${status})`;
  };
  const write = async (method, path, body, extraHeaders = {}) => {
    const headers = { "Content-Type": "application/json", "X-CSRF-Token": csrf(), ...extraHeaders };
    const response = await fetch(`${apiBase}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body), cache: "no-store", credentials: "same-origin",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      if (response.status === 401 && editorReady) {
        clearEditorSessionView("Your editor session expired or was signed out in another tab.");
        broadcastEditorAuth("signed-out");
      }
      throw new Error(errorDetail(data.detail, response.status));
    }
    return data;
  };
  const addCell = (row, value, className = "") => {
    const cell = document.createElement("td");
    if (className) cell.className = className;
    cell.textContent = value == null || value === "" ? "—" : String(value);
    row.appendChild(cell);
  };
  const pill = (value) => {
    const text = value || "unknown";
    const node = document.createElement("span");
    node.className = "pill";
    if (["approved", "succeeded", "healthy"].includes(String(text).toLowerCase())) node.classList.add("green");
    if (["unknown", "pending_review", "development_testing_only", "needs_review"].includes(String(text).toLowerCase())) node.classList.add("amber");
    if (["failed", "denied", "blocked"].includes(String(text).toLowerCase())) node.classList.add("red");
    node.textContent = text;
    return node;
  };
  const addPillCell = (row, value) => {
    const cell = document.createElement("td");
    cell.appendChild(pill(value));
    row.appendChild(cell);
  };
  const formatDate = (value) => {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? "—" : date.toLocaleString();
  };
  const safeHttpUrl = (value) => {
    try {
      const parsed = new URL(value, window.location.href);
      return ["http:", "https:"].includes(parsed.protocol) ? parsed.href : "";
    } catch (_error) {
      return "";
    }
  };
  const metric = (label, value, note) => {
    const card = document.createElement("article");
    card.className = "metric";
    const title = document.createElement("div"); title.className = "metric-label"; title.textContent = label;
    const number = document.createElement("div"); number.className = "metric-value"; number.textContent = value == null ? "—" : Number(value).toLocaleString();
    const detail = document.createElement("div"); detail.className = "metric-note"; detail.textContent = note || "Persisted records";
    card.append(title, number, detail);
    return card;
  };
  const studioRoutes = new Set([
    "overview", "newsroom", "nr-generate", "published-news", "nr-desk",
    "nr-drafts", "nr-agents", "nr-sources", "nr-ops",
  ]);
  const navRouteForPanel = { activity: "nr-agents", "article-studio": "nr-drafts", queue: "nr-generate" };
  let activePanelId = "";
  const showPanel = (panelId, { fromHistory = false, force = false } = {}) => {
    const panel = document.getElementById(panelId);
    if (!panel || !panel.classList.contains("panel")) {
      setNotice(`Studio section “${panelId}” is unavailable. Choose a section from the sidebar.`, "error");
      return false;
    }
    const routeId = studioRoutes.has(panelId) ? panelId : (navRouteForPanel[panelId] || "overview");
    if (!fromHistory && window.location.hash !== `#${routeId}`) {
      window.history.pushState({ studioPanel: routeId }, "", `${window.location.pathname}${window.location.search}#${routeId}`);
    }
    document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.panel === routeId));
    document.querySelectorAll(".panel").forEach((item) => item.classList.toggle("active-panel", item.id === panelId));
    const changed = activePanelId !== panelId;
    activePanelId = panelId;
    if (changed || force) document.dispatchEvent(new CustomEvent("igen:panel-change", { detail: { panelId } }));
    return true;
  };
  const requestedRoute = () => {
    const raw = window.location.hash.slice(1);
    try { return decodeURIComponent(raw); } catch (_error) { return raw; }
  };
  const routeFromLocation = () => {
    const requested = requestedRoute();
    if (!requested) return "nr-desk";
    return studioRoutes.has(requested) ? requested : "overview";
  };
  const syncPanelFromLocation = () => {
    const requested = requestedRoute();
    const panelId = routeFromLocation();
    if (requested && !studioRoutes.has(requested)) {
      window.history.replaceState({ studioPanel: panelId }, "", `${window.location.pathname}${window.location.search}#${panelId}`);
      setNotice(`Unknown Studio section “${requested}”. Showing Overview.`, "error");
    }
    showPanel(panelId, { fromHistory: true });
  };
  window.addEventListener("popstate", syncPanelFromLocation);
  window.addEventListener("hashchange", syncPanelFromLocation);
  const detailLine = (container, label, value) => {
    const row = document.createElement("div"); row.className = "detail-line";
    const key = document.createElement("span"); key.textContent = label;
    const detail = document.createElement("strong"); detail.textContent = value == null || value === "" ? "—" : String(value);
    row.append(key, detail); container.appendChild(row);
  };
  const renderArticle = (data) => {
    const draft = data.draft || {};
    const article = data.article || {};
    const source = data.source || {};
    const workflow = data.workflow || {};
    const isMultiSourceRss = source.source_type === "confirmed_cluster_multi_source_rss";
    document.querySelector("#article-detail-empty").hidden = true;
    document.querySelector("#article-detail").hidden = false;
    document.querySelector("#article-headline").textContent = draft.title || article.headline || "Draft headline unavailable";
    document.querySelector("#article-subhead").textContent = `${source.publisher || "Unknown publisher"} · ${source.headline || "Stored RSS headline unavailable"} · source date ${source.publication_date_label || "unavailable"}`;
    const sourceLink = document.querySelector("#editor-source-link");
    const sourceUrl = safeHttpUrl(source.url);
    sourceLink.href = sourceUrl;
    sourceLink.hidden = !sourceUrl;
    document.querySelector("#article-state").textContent = `Draft ${draft.status || "status unavailable"} · ${draft.public_visibility ? "published" : "not published"}`;
    const badges = document.querySelector("#article-badges"); badges.replaceChildren();
    [`${source.permission_status || "unknown"}`, `Age ${source.age_policy_status || "unknown"}`, `Public visibility ${draft.public_visibility === false ? "false" : "blocked"}`].forEach((value) => { const node = pill(value); node.classList.add("amber"); badges.appendChild(node); });

    const sourceBox = document.querySelector("#article-source"); sourceBox.replaceChildren();
    detailLine(sourceBox, "Publisher", source.publisher);
    detailLine(sourceBox, "Source type", source.source_type);
    detailLine(sourceBox, "Source rights", source.permission_status);
    detailLine(sourceBox, "Extraction permission", source.extraction_permission);
    detailLine(sourceBox, "Text retention permission", source.retention_permission);
    detailLine(sourceBox, "Source publication date", source.publication_date_label || source.published_at || "Date unavailable");
    detailLine(sourceBox, "Processing eligible", String(Boolean(source.processing_eligible)));
    detailLine(sourceBox, "RSS observation", source.rss_observation_id);
    detailLine(sourceBox, source.observation_count ? "Retained RSS observations" : "Source count", source.observation_count || source.source_count || 1);
    if (source.publisher_count != null) detailLine(sourceBox, "Distinct publisher labels", source.publisher_count);
    if (source.publisher_independence) detailLine(sourceBox, "Publisher independence", source.publisher_independence);
    (source.sources || []).forEach((record) => {
      const linkUrl = safeHttpUrl(record.url);
      if (!linkUrl) return;
      const row = document.createElement("div"); row.className = "detail-line";
      const label = document.createElement("span");
      label.textContent = `${record.provider || "Provider"} · ${record.license || "licence unavailable"}`;
      const link = document.createElement("a"); link.href = linkUrl; link.target = "_blank";
      link.rel = "noopener noreferrer"; link.textContent = record.publisher || "View source";
      row.append(label, link); sourceBox.appendChild(row);
    });
    detailLine(sourceBox, "AI model", workflow.model);
    detailLine(sourceBox, "Generation status", workflow.status);
    detailLine(sourceBox, "Generation time", workflow.started_at ? formatDate(workflow.started_at) : "Unavailable");
    const evidenceBox = document.querySelector("#article-evidence"); evidenceBox.replaceChildren();
    (data.evidence || []).forEach((evidence) => {
      const card = document.createElement("div"); card.className = "evidence-card";
      const label = document.createElement("strong");
      label.textContent = isMultiSourceRss && evidence.source_id
        ? `${evidence.publisher || "Publisher"} · RSS ${evidence.rss_item_id || "observation"} · Stored RSS ${evidence.field}`
        : evidence.source_provider
        ? `${evidence.source_provider} ${evidence.field} · ${evidence.license || "licence unavailable"}`
        : `Stored RSS ${evidence.field}`;
      const text = document.createElement("p"); text.textContent = evidence.value || "No retained value";
      const hash = document.createElement("small"); hash.textContent = `SHA-256 ${evidence.value_sha256 || "unavailable"}`;
      card.append(label, text, hash);
      if (evidence.source_url && safeHttpUrl(evidence.source_url)) {
        const source = document.createElement("a"); source.href = safeHttpUrl(evidence.source_url);
        source.target = "_blank"; source.rel = "noopener noreferrer";
        source.textContent = `${evidence.publisher || "Source"} · ${formatDate(evidence.published_at)}`;
        card.appendChild(source);
      }
      evidenceBox.appendChild(card);
    });

    const sectorBox = document.querySelector("#article-sector"); sectorBox.replaceChildren();
    detailLine(sectorBox, "Primary (provisional)", data.sector_recommendation?.primary);
    detailLine(sectorBox, "Secondary", (data.sector_recommendation?.secondary || []).join(", ") || "None");
    detailLine(sectorBox, "Taxonomy", data.sector_recommendation?.taxonomy_status || "provisional");
    detailLine(sectorBox, "Industry tags", (article.industry_tags || []).join(", ") || "Withheld pending approved mapping");
    const seoBox = document.querySelector("#article-seo"); seoBox.replaceChildren();
    detailLine(seoBox, "SEO title", article.seo_title);
    detailLine(seoBox, "Meta description", article.meta_description);
    detailLine(seoBox, "Canonical", "Not created; private draft");
    const summaryCard = document.querySelector("#article-summary-card");
    summaryCard.hidden = !article.summary;
    document.querySelector("#article-summary").textContent = article.summary || "";
    document.querySelector("#article-markdown").textContent = draft.markdown || "No article body was persisted for this run.";
    selectedDraftId = draft.id || "";
    document.querySelector("#edit-title").value = draft.title || article.headline || "";
    document.querySelector("#edit-markdown").value = draft.markdown || "";
    document.querySelector("#revision-label").textContent = data.revisions?.length ? `Revision ${data.revisions.at(-1).revision_number}` : "Original AI version";
    const history = document.querySelector("#revision-history"); history.replaceChildren();
    (data.revisions || []).forEach((revision) => { const row = document.createElement("div"); row.className = "history-row"; row.textContent = `v${revision.revision_number} · ${revision.editor_identity} · ${formatDate(revision.created_at)} · ${revision.change_note}`; history.appendChild(row); });
    const reviews = document.querySelector("#review-history"); reviews.replaceChildren();
    (data.review_history || []).forEach((decision) => { const row = document.createElement("div"); row.className = "history-row"; row.textContent = `${decision.decision.toUpperCase()} · ${decision.reviewer_identity} · ${formatDate(decision.created_at)} · ${decision.rationale}`; reviews.appendChild(row); });
    const publishing = document.querySelector("#publishing-history"); publishing.replaceChildren();
    (data.publishing_attempts || []).forEach((attempt) => { const row = document.createElement("div"); row.className = "history-row"; row.textContent = `${attempt.destination} · ${attempt.status} · ${formatDate(attempt.created_at)} · ${attempt.receipt || "No receipt"} · ${attempt.result_detail}`; publishing.appendChild(row); });
    const publicationRecords = document.querySelector("#publication-records"); publicationRecords.replaceChildren();
    selectedPublicationId = "";
    (data.publications || []).forEach((record) => { const row = document.createElement("div"); row.className = "history-row"; row.textContent = `${record.readiness} · ${record.destination} · ${record.receipt || "No receipt"} · ${record.url || "No URL"} · ${formatDate(record.published_at)}`; publicationRecords.appendChild(row); if (record.readiness === "PUBLISHED") selectedPublicationId = record.id; (record.corrections || []).forEach((correction) => { const note = document.createElement("div"); note.className = "history-row"; note.textContent = `${correction.kind.toUpperCase()} · ${correction.editor_identity} · ${formatDate(correction.created_at)} · ${correction.disclosure}`; publicationRecords.appendChild(note); }); });
    document.querySelector("#correction-form").hidden = !selectedPublicationId;
    const localPublishButton = document.querySelector("#publish-local-demo");
    const localPublishNote = document.querySelector("#local-demo-publish-note");
    const localPublication = (data.publications || []).find((record) => record.destination === "local_demo" && record.readiness === "PUBLISHED");
    localPublishButton.hidden = !article.local_demo_article;
    localPublishButton.disabled = !editorReady || !data.publication?.local_demo_enabled || Boolean(localPublication);
    localPublishButton.textContent = localPublication ? "Already published locally" : "Publish local demo article";
    localPublishNote.hidden = !article.local_demo_article;
    localPublishNote.textContent = localPublication
      ? `LOCAL DEMO ARTICLE · Receipt ${localPublication.receipt || "unavailable"} · Source date ${source.publication_date_label || "Date unavailable"}`
      : (data.publication?.local_demo_enabled
        ? "Explicitly publishes this generated RBI article to the local reader site only. It does not pass or alter normal production QA gates."
        : "Local demo publishing is disabled. Set LOCAL_DEMO_ENABLED=true only in APP_ENV=local.");
    const readerPublish = document.querySelector("#publish-reader");
    readerPublish.disabled = !editorReady || Boolean(draft.public_visibility) || Boolean(article.local_demo_article) || !draft.reader_publication_ready;
    readerPublish.textContent = draft.public_visibility
      ? "Already published"
      : draft.reader_publication_ready
        ? "Publish to Reader Platform"
        : draft.approval_is_current
          ? "Publication checks not clear"
          : "Current revision approval required";
    readerPublish.title = (draft.reader_publication_blockers || []).join(" ") || "The current revision has a recorded approval and passed the server publication checks.";

    const claimsBox = document.querySelector("#article-claims"); claimsBox.replaceChildren();
    (data.claims || []).forEach((claim) => {
      const card = document.createElement("div"); card.className = "claim-card";
      const text = document.createElement("p"); text.textContent = claim.text;
      const evidenceLabel = isMultiSourceRss
        ? `evidence fields: ${(claim.evidence_fields || []).join(", ") || "none"} · evidence IDs: ${(claim.evidence_ids || []).join(", ") || "none"}`
        : `evidence: ${(claim.evidence_fields || []).join(", ") || "none"}`;
      const meta = document.createElement("small"); meta.textContent = `${claim.attribution_kind} · ${claim.evidence_status} · ${evidenceLabel}`;
      card.append(text, meta);
      if (claim.reviewer_note) { const note = document.createElement("small"); note.textContent = `Review note: ${claim.reviewer_note}`; card.appendChild(note); }
      claimsBox.appendChild(card);
    });
    if (!(data.claims || []).length) { const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No structured claim mappings were persisted."; claimsBox.appendChild(empty); }

    const findingsBox = document.querySelector("#article-findings"); findingsBox.replaceChildren();
    (data.qa_findings || []).forEach((finding) => {
      const card = document.createElement("div"); card.className = "finding-card";
      const heading = document.createElement("strong"); heading.textContent = `${finding.severity.toUpperCase()} · ${finding.code}`;
      const text = document.createElement("p"); text.textContent = finding.detail;
      card.append(heading, text); findingsBox.appendChild(card);
    });

    const stages = document.querySelector("#article-stages"); stages.replaceChildren();
    (workflow.steps || []).forEach((step) => {
      const card = document.createElement("div"); card.className = "stage-card";
      const heading = document.createElement("strong"); heading.textContent = step.name;
      const state = pill(step.status); state.classList.add("stage-status");
      const duration = document.createElement("small"); duration.textContent = step.duration_seconds == null ? "Duration unavailable" : `${Number(step.duration_seconds).toFixed(2)} s`;
      card.append(heading, state, duration); stages.appendChild(card);
      if (step.name === "source_search" && Array.isArray(step.result?.provider_searches)) {
        step.result.provider_searches.forEach((search) => {
          const diagnostic = document.createElement("small");
          const outcome = search.failure
            ? `failed: ${search.failure}`
            : `${search.accepted_evidence_count} accepted / ${search.result_count} results; ${search.rejected_license_count} licence rejected`;
          diagnostic.textContent = `${search.provider}: ${search.query_performed ? search.query : "not queried"} · ${outcome}`;
          card.appendChild(diagnostic);
        });
      }
    });
    document.querySelector("#article-runtime").textContent = `${workflow.model || "model unknown"} · ${workflow.duration_seconds == null ? "runtime unavailable" : `${Number(workflow.duration_seconds).toFixed(1)} s`}`;
  };
  const renderDashboard = (data) => {
    const metrics = document.querySelector("#metrics");
    metrics.replaceChildren(
      metric("Registered sources", data.sources.total, `${data.sources.enabled} enabled`),
      metric("RSS observations", data.rss.observations, "Retained observations"),
      metric("Canonical items", data.rss.canonical_items, "Not marked as duplicates"),
      metric("Duplicates", data.rss.duplicates, "Linked observations"),
      metric("Event clusters", data.events.clusters, "Persisted clusters"),
      metric("AI workflow runs", data.ai.runs, `${data.ai.successful_runs} reviewable · ${data.ai.failed_runs} failed`),
      metric("Draft versions", data.ai.drafts, "Persisted AI drafts"),
      metric("Failed workflows", data.ai.failed_runs, "Persisted failed runs"),
      metric("QA holds", data.ai.qa_holds, "Drafts with blocking findings"),
      metric("Review queue", data.editorial_review.review_queue, "Drafts with no saved decision"),
      metric("Approved articles", data.editorial_review.approved, "Latest review decision is approve"),
      metric("Published articles", data.publishing.published, "Persisted publication receipts"),
    );
    const rows = [
      ["Review decisions", `${data.editorial_review.decisions} persisted audit decisions`],
      ["Approval gate", "Every required gate must pass before approval is stored"],
      ["Publishing attempts", `${data.publishing.attempts} saved handoff attempts`],
      ["Publication state", data.publishing.reason],
    ];
    const list = document.querySelector("#policy-status"); list.replaceChildren();
    rows.forEach(([key, value]) => {
      const row = document.createElement("div"); row.className = "policy-row";
      const label = document.createElement("span"); label.textContent = key;
      const detail = document.createElement("strong"); detail.textContent = value;
      row.append(label, detail); list.appendChild(row);
    });
  };
  const renderNewsroomDashboard = (data) => {
    const healthNote = Object.entries(data.source_health || {})
      .map(([status, count]) => `${status} ${count}`)
      .join(" · ") || "No registered sources";
    const counts = data.counts || {};
    const automatic = data.automatic_news || {};
    document.querySelector("#newsroom-metrics").replaceChildren(
      metric("Incoming observations", counts.incoming_observations, "Persisted RSS observations"),
      metric("Eligible stories", counts.eligible_stories, "Evidence-resolved; existing gates pass"),
      metric("AI-generated drafts", counts.ai_generated_drafts, "Persisted draft versions"),
      metric("Needs-review drafts", counts.needs_review_drafts, "Persisted draft status"),
      metric("Published stories", counts.published_articles, "Persisted published records"),
      metric("Source health", Object.values(data.source_health || {}).reduce((sum, value) => sum + value, 0), healthNote),
      metric("Source errors", automatic.source_errors, "Persisted source error records"),
    );
    document.querySelector("#newsroom-updated-at").textContent = `Persisted counts · ${new Date().toLocaleTimeString()}`;
    document.querySelector("#automatic-news-status").textContent = automatic.enabled
      ? "ON · worker enabled"
      : "OFF · no scheduler configured";
    const lastCollection = automatic.last_collection_at ? formatDate(automatic.last_collection_at) : "Never recorded";
    document.querySelector("#automatic-news-note").textContent = `${automatic.reason || "No schedule is configured."} Last collection: ${lastCollection}. Next scheduled collection: unavailable.`;
    const cards = document.querySelector("#sector-room-cards"); cards.replaceChildren();
    (data.rooms || []).forEach((room) => {
      const card = document.createElement("button"); card.type = "button"; card.className = "sector-room-card";
      const heading = document.createElement("h3"); heading.textContent = room.sector.name;
      const stats = document.createElement("div"); stats.className = "room-counts";
      [
        ["Observations", room.counts.incoming_observations],
        ["Eligible", room.counts.eligible_stories],
        ["Drafts", room.counts.ai_generated_drafts],
        ["Needs review", room.counts.needs_review_drafts],
      ].forEach(([label, count]) => {
        const tag = pill(`${label} ${count}`); stats.appendChild(tag);
      });
      card.append(heading, stats);
      card.addEventListener("click", () => { void loadSectorRoom(room.sector.slug); });
      cards.appendChild(card);
    });
  };
  const renderSourceRights = (records) => {
    const list = document.querySelector("#source-rights-list"); list.replaceChildren();
    records.forEach((record) => {
      const card = document.createElement("article"); card.className = "source-rights-item";
      const title = document.createElement("strong"); title.textContent = record.provider;
      const state = pill(record.status); const stateLine = document.createElement("div"); stateLine.className = "source-rights-state"; stateLine.append(state);
      const reason = document.createElement("p"); reason.textContent = record.status_reason;
      const terms = document.createElement("p"); terms.textContent = `Commercial use: ${record.commercial_use_status} · Retrieval: ${record.content_retrieval_permission} · Retention: ${record.content_retention_permission}`;
      const link = document.createElement("a"); link.href = safeHttpUrl(record.policy_url); link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = "Rights policy";
      card.append(title, stateLine, reason, terms, link); list.appendChild(card);
    });
  };
  const loadPublications = async () => {
    const rows = await get("/publications");
    const list = document.querySelector("#published-news-list"); list.replaceChildren();
    document.querySelector("#published-news-count").textContent = `${rows.length} persisted publication(s)`;
    if (!rows.length) {
      const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No published articles are recorded.";
      list.appendChild(empty); return;
    }
    rows.forEach((article) => {
      const card = document.createElement("article"); card.className = "published-news-card";
      const heading = document.createElement("h3");
      const link = document.createElement("a"); link.href = safeHttpUrl(article.url); link.textContent = article.headline; heading.appendChild(link);
      const details = document.createElement("p"); details.textContent = `${article.sector_slug || "Sector unavailable"} · ${formatDate(article.published_at)} · Published by ${article.publisher_identity || "editor unavailable"} · ${article.destination}`;
      card.append(heading, details);
      (article.attribution || []).forEach((source) => {
        const attribution = document.createElement("p"); attribution.textContent = `Source: ${source.publisher || "Unknown publisher"}`;
        if (source.url) {
          const sourceLink = document.createElement("a"); sourceLink.href = safeHttpUrl(source.url); sourceLink.target = "_blank"; sourceLink.rel = "noopener noreferrer"; sourceLink.textContent = source.url; attribution.append(" · ", sourceLink);
        }
        card.appendChild(attribution);
      });
      list.appendChild(card);
    });
  };
  const loadSectorRoom = async (slug) => {
    try {
      const room = await get(`/sector-rooms/${encodeURIComponent(slug)}`);
      activeSectorRoom = room;
      renderSectorRoom(room);
    } catch (error) {
      setNotice(`Could not load sector room: ${error.message}`, "error");
    }
  };
  const renderSectorRoom = (room) => {
    const { sector, counts } = room;
    document.querySelector("#sector-room-detail").hidden = false;
    document.querySelector("#sector-room-title").textContent = sector.name;
    document.querySelector("#sector-room-profile").textContent = `Incoming stories and saved drafts for ${sector.name}.`;
    document.querySelector("#sector-room-metrics").replaceChildren(
      metric("Incoming observations", counts.incoming_observations, "Matched from stored RSS story evidence"),
      metric("Eligible stories", counts.eligible_stories, "All source, age, duplicate and processing gates pass"),
      metric("AI-generated drafts", counts.ai_generated_drafts, "Persisted in this room"),
      metric("Needs-review drafts", counts.needs_review_drafts, "Persisted review-needed status"),
      metric("Published articles", counts.published_articles, "Persisted reader publications"),
    );
    renderSectorRoomQueue(room);
    renderSectorRoomActivity(room);
    renderSectorRoomRecords(room);
    document.querySelector("#sector-room-source-health").replaceChildren();
    const health = room.source_health || {};
    if (!Object.keys(health).length) {
      const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No persisted sources currently contribute evidence-resolved stories to this room.";
      document.querySelector("#sector-room-source-health").appendChild(empty);
    } else {
      Object.entries(health).forEach(([status, count]) => {
        const row = document.createElement("div"); row.className = "policy-row";
        const label = document.createElement("span"); label.textContent = "Source health";
        const value = document.createElement("strong"); value.textContent = `${status}: ${count}`;
        row.append(label, value); document.querySelector("#sector-room-source-health").appendChild(row);
      });
    }
  };
  const renderSectorRoomQueue = (room) => {
    const body = document.querySelector("#sector-room-queue"); body.replaceChildren();
    const observations = room.observations || [];
    if (!observations.length) {
      const row = document.createElement("tr"); addCell(row, "No evidence-resolved observations in this room.", "empty-cell"); row.firstChild.colSpan = 5; body.appendChild(row); return;
    }
    observations.forEach((item) => {
      const row = document.createElement("tr");
      const headline = document.createElement("td"); headline.className = "primary-cell";
      headline.textContent = item.headline || "Headline unavailable";
      const note = document.createElement("span"); note.className = "secondary-cell";
      note.textContent = item.summary || "No RSS summary retained.";
      headline.appendChild(note); row.appendChild(headline);
      const publisher = document.createElement("td");
      if (safeHttpUrl(item.item_url)) {
        const link = document.createElement("a"); link.href = safeHttpUrl(item.item_url); link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = item.publisher || "Source"; publisher.appendChild(link);
      } else publisher.textContent = item.publisher || "—";
      row.appendChild(publisher);
      addCell(row, item.published_at ? formatDate(item.published_at) : "UNKNOWN");
      addPillCell(row, item.processing_eligible ? "eligible" : "ineligible");
      const status = item.generation_eligible ? "eligible" : (item.generation_blockers || []).join(" ");
      addCell(row, item.generation_eligible ? "Eligible" : `${item.ai_run_status || "Blocked"} · ${status}`);
      body.appendChild(row);
    });
  };
  const renderSectorRoomActivity = (room) => {
    const list = document.querySelector("#sector-room-activity"); list.replaceChildren();
    if (!(room.runs || []).length) {
      const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No persisted AI executions in this room.";
      list.appendChild(empty); return;
    }
    room.runs.forEach((run) => {
      const card = document.createElement("article"); card.className = "activity-card";
      const top = document.createElement("div"); top.className = "activity-top";
      const heading = document.createElement("h4"); heading.className = "activity-title"; heading.textContent = run.draft_id ? (room.drafts.find((draft) => draft.id === run.draft_id)?.title || "Sector run draft") : "Sector AI workflow run";
      const state = pill(run.status); top.append(heading, state);
      const meta = document.createElement("div"); meta.className = "activity-meta"; meta.textContent = `${run.provider} · ${run.model} · ${formatDate(run.started_at)} · ${run.run_id}`;
      const steps = document.createElement("div"); steps.className = "step-list";
      (run.steps || []).forEach((step) => { const node = document.createElement("span"); node.className = "step"; node.textContent = `${step.name}: ${step.status}`; steps.appendChild(node); });
      card.append(top, meta, steps);
      if (run.error_summary) { const error = document.createElement("p"); error.className = "boundary-foot"; error.textContent = `${run.error_code || "failure"}: ${run.error_summary}`; card.appendChild(error); }
      if (run.draft_id) {
        const inspect = document.createElement("button"); inspect.type = "button"; inspect.className = "button-secondary"; inspect.textContent = "Inspect draft, evidence and review";
        inspect.addEventListener("click", async () => {
          try { renderArticle(await get(`/articles/${encodeURIComponent(run.draft_id)}`)); showPanel("article-studio"); }
          catch (error) { setNotice(error.message, "error"); }
        });
        card.appendChild(inspect);
      }
      list.appendChild(card);
    });
  };
  const renderSectorRoomRecords = (room) => {
    const drafts = document.querySelector("#sector-room-drafts"); drafts.replaceChildren();
    if (!(room.drafts || []).length) {
      const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No persisted drafts in this room.";
      drafts.appendChild(empty);
    }
    (room.drafts || []).forEach((draft) => {
      const card = document.createElement("article"); card.className = "room-draft";
      const heading = document.createElement("h4"); heading.textContent = draft.title || "Untitled persisted draft";
      const status = document.createElement("p"); status.textContent = `Generation: ${draft.status} · ${draft.revision_count} saved edit(s)`;
      const summary = document.createElement("p"); summary.textContent = draft.summary || "No retained source summary.";
      const sourceCount = document.createElement("p"); sourceCount.textContent = `Source count: ${draft.source_count || 0} · Discovered: ${formatDate(draft.discovered_at)}`;
      const publishers = document.createElement("div"); publishers.className = "draft-publishers";
      (draft.publishers || []).forEach((source) => {
        const safeUrl = safeHttpUrl(source.url);
        if (safeUrl) {
          const link = document.createElement("a"); link.href = safeUrl; link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = source.name;
          publishers.appendChild(link);
        }
      });
      const inspect = document.createElement("button"); inspect.type = "button"; inspect.className = "button-secondary"; inspect.textContent = "Edit / preview / publish";
      inspect.addEventListener("click", async () => {
        try { renderArticle(await get(`/articles/${encodeURIComponent(draft.id)}`)); showPanel("article-studio"); }
        catch (error) { setNotice(error.message, "error"); }
      });
      card.append(heading, summary, sourceCount, publishers, status);
      card.appendChild(inspect); drafts.appendChild(card);
    });
    const evidence = document.querySelector("#sector-room-evidence"); evidence.replaceChildren();
    (room.evidence || []).forEach((item) => {
      const card = document.createElement("div"); card.className = "evidence-card room-evidence";
      const label = document.createElement("strong"); label.textContent = `Persisted RSS ${item.field} · run ${item.run_id}`;
      const text = document.createElement("p"); text.textContent = item.value || "Retained value unavailable";
      const hash = document.createElement("small"); hash.textContent = `SHA-256 ${item.value_sha256}`;
      card.append(label, text, hash); evidence.appendChild(card);
    });
    const publications = document.querySelector("#sector-room-publications"); publications.replaceChildren();
    if (!(room.published_history || []).length) {
      const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No persisted publications in this sector.";
      publications.appendChild(empty);
    }
    (room.published_history || []).forEach((article) => {
      const row = document.createElement("div"); row.className = "room-publication";
      const title = document.createElement("strong"); title.textContent = `${article.headline} · ${formatDate(article.published_at)}`;
      const link = document.createElement("a"); link.href = safeHttpUrl(article.url); link.textContent = "Open public article";
      row.append(title, link);
      publications.appendChild(row);
    });
  };
  const renderSources = (rows, sectors) => {
    const body = document.querySelector("#sources-body"); body.replaceChildren();
    document.querySelector("#source-count").textContent = `${rows.length} source records`;
    if (!rows.length) { const tr = document.createElement("tr"); addCell(tr, "No source records.", "empty-cell"); tr.firstChild.colSpan = 8; body.appendChild(tr); return; }
    rows.forEach((source) => {
      const row = document.createElement("tr");
      const name = document.createElement("td"); name.className = "primary-cell"; name.textContent = source.publisher;
      const code = document.createElement("span"); code.className = "secondary-cell"; code.textContent = `${source.code} · ${source.category || "uncategorized"}`; name.appendChild(code); row.appendChild(name);
      addPillCell(row, source.enabled ? `ACTIVE · ${source.status_scope}` : "DISABLED");
      addPillCell(row, source.permission_status);
      addPillCell(row, source.health);
      addCell(row, source.errors);
      addCell(row, formatDate(source.last_successful_poll_at));
      const mappingCell = document.createElement("td"); mappingCell.className = "sector-mapping-cell";
      const mappingSelect = document.createElement("select"); mappingSelect.multiple = true; mappingSelect.size = Math.min(5, Math.max(2, sectors.length));
      mappingSelect.setAttribute("aria-label", `Sector routing hints for ${source.publisher}`);
      const selectedSlugs = new Set((source.sector_mappings || []).map((mapping) => mapping.slug));
      sectors.forEach((sector) => {
        const option = document.createElement("option"); option.value = sector.slug; option.textContent = sector.name;
        option.selected = selectedSlugs.has(sector.slug); mappingSelect.appendChild(option);
      });
      mappingSelect.disabled = !editorReady;
      const mappingStatus = document.createElement("span"); mappingStatus.className = "secondary-cell";
      mappingStatus.textContent = source.sector_mappings?.length
        ? source.sector_mappings.map((mapping) => `${mapping.name} (${mapping.status})`).join(", ")
        : "No canonical hints mapped";
      const saveMappings = document.createElement("button"); saveMappings.type = "button"; saveMappings.className = "button-secondary"; saveMappings.textContent = "Save mappings"; saveMappings.disabled = !editorReady;
      saveMappings.title = "Reviewed source routing hints only; does not change item classification, feed state, or permissions";
      saveMappings.addEventListener("click", async () => {
        saveMappings.disabled = true;
        try {
          const sector_slugs = Array.from(mappingSelect.selectedOptions, (option) => option.value);
          await write("PUT", `/sources/${encodeURIComponent(source.id)}/sectors`, { sector_slugs });
          setNotice(`Reviewed sector routing hints saved for ${source.publisher}. Source status and permissions were not changed.`, "success");
          await load();
        } catch (error) {
          setNotice(error.message, "error");
        } finally {
          saveMappings.disabled = !editorReady;
        }
      });
      mappingCell.append(mappingSelect, mappingStatus, saveMappings); row.appendChild(mappingCell);
      const action = document.createElement("td");
      const eligibleSectors = source.directory_poll_sectors || [];
      const sectorSelect = document.createElement("select");
      sectorSelect.setAttribute("aria-label", `Selected directory sector for ${source.publisher}`);
      eligibleSectors.forEach((sector) => {
        const option = document.createElement("option"); option.value = sector.slug; option.textContent = sector.name; sectorSelect.appendChild(option);
      });
      sectorSelect.hidden = eligibleSectors.length < 2;
      const poll = document.createElement("button"); poll.type = "button"; poll.className = "button-secondary";
      poll.textContent = eligibleSectors.length ? "Poll once" : "Not eligible";
      poll.disabled = !editorReady || !eligibleSectors.length;
      poll.title = eligibleSectors.length
        ? "Explicit operator action. The selected workbook assignment, reviewed sector mapping, enabled state, source permission, and local polling policy are checked before fetching."
        : (source.directory_poll_blockers || []).join(" ") || "No eligible selected directory assignment is registered for this source.";
      poll.addEventListener("click", async () => {
        poll.disabled = true;
        try {
          const sector = sectorSelect.value || eligibleSectors[0]?.slug;
          const result = await write("POST", `/sources/${encodeURIComponent(source.id)}/poll?sector_slug=${encodeURIComponent(sector)}`);
          setNotice(`Poll ${result.status}: ${result.stored_observation_count} observations stored.`, result.status === "succeeded" ? "success" : "error");
          await load();
        } catch (error) { setNotice(error.message, "error"); }
        finally { poll.disabled = !editorReady || !eligibleSectors.length; }
      });
      action.append(sectorSelect, poll); row.appendChild(action);
      body.appendChild(row);
    });
  };
  const renderSourceDirectory = (report) => {
    const summary = document.querySelector("#source-directory-summary");
    const body = document.querySelector("#source-directory-body");
    if (!summary || !body) return;
    const eligible = report.collection_eligible_assignment_count || 0;
    const registered = report.registered_assignment_count || 0;
    summary.textContent = `${report.sector_count} workbook sectors · ${report.selected_assignment_count} selected feed assignments · ${eligible} currently eligible for explicit local collection · ${registered} assignments match registered source records. Workbook status does not grant permission.`;
    body.replaceChildren();
    (report.assignments || []).forEach((assignment) => {
      const row = document.createElement("tr");
      addCell(row, `${assignment.sector_code} · ${assignment.sector_name}`);
      addCell(row, `${assignment.publisher} · ${assignment.feed_url}`);
      addCell(row, assignment.workbook_status);
      addCell(row, assignment.registration_status);
      addCell(row, assignment.collection_eligible ? "Eligible for explicit local poll" : "Blocked");
      addCell(row, (assignment.blockers || []).map((item) => `${item.code}: ${item.message}`).join("; ") || "No current blocker");
      body.appendChild(row);
    });
  };
  const proposalEvidence = (observation, members = []) => {
    const evidence = [];
    const seen = new Set();
    const add = (rssItemId, fieldName) => {
      if (!rssItemId) return;
      const key = `${rssItemId}:${fieldName}`;
      if (seen.has(key)) return;
      seen.add(key);
      evidence.push({ rss_item_id: rssItemId, field_name: fieldName });
    };
    const addRecord = (record, rssItemId, label) => {
      const headline = typeof record.headline === "string" ? record.headline.trim() : "";
      const summary = record.summary_available === true
        || (typeof record.summary === "string" && record.summary.trim().length > 0);
      if (headline) add(rssItemId, "headline");
      if (summary) add(rssItemId, "summary");
      if (!headline && !summary) {
        throw new Error(`${label} has no retained headline or summary, so it cannot supply proposal evidence.`);
      }
    };
    addRecord(observation, observation.id, "The selected RSS observation");
    members.forEach((member) => {
      if (member.rss_item_id === observation.id) return;
      addRecord(member, member.rss_item_id, `Cluster member ${member.rss_item_id}`);
    });
    return evidence;
  };
  const proposeFinanceCluster = async (item, button) => {
    const previous = button.textContent;
    button.disabled = true;
    button.textContent = "Loading clusters...";
    try {
      const clusters = await get("/clusters");
      const choices = clusters.map((cluster, index) => {
        const headline = cluster.members[0]?.headline || "Untitled cluster";
        return `${index + 1}. ${headline} (${cluster.members.length} member${cluster.members.length === 1 ? "" : "s"})`;
      });
      const promptText = [
        "Choose an existing Finance cluster by number, or leave blank to start a new cluster.",
        ...choices,
      ].join("\n");
      const choice = window.prompt(promptText, "");
      if (choice === null) return;
      let targetCluster = null;
      let targetClusterId = null;
      const trimmed = choice.trim();
      if (trimmed) {
        const index = Number.parseInt(trimmed, 10);
        if (!Number.isInteger(index) || index < 1 || index > clusters.length) {
          throw new Error("Enter a listed cluster number or leave blank to start a new cluster.");
        }
        targetCluster = clusters[index - 1];
        targetClusterId = targetCluster.cluster_id;
      }
      const reason = window.prompt(
        "Reason for proposing this retained RSS observation:",
        "Retained headline and summary describe the same Finance story.",
      );
      if (reason === null) return;
      const evidence = proposalEvidence(item, targetCluster ? targetCluster.members : []);
      button.textContent = "Recording proposal...";
      const proposal = await write(
        "POST",
        "/clusters/proposals",
        { rss_item_id: item.id, reason, target_cluster_id: targetClusterId, evidence },
        { "Idempotency-Key": idempotencyKey("proposal") },
      );
      setNotice(`Cluster proposal ${proposal.proposal_id} recorded. A separate editor decision is required; no membership exists yet.`, "success");
      if (!window.confirm("Accept this proposal now and create the confirmed membership?")) return;
      button.textContent = "Recording decision...";
      const decision = await write(
        "POST",
        `/clusters/proposals/${encodeURIComponent(proposal.proposal_id)}/accept`,
        { reason: "Editor confirms the proposed Finance story membership." },
        { "Idempotency-Key": idempotencyKey("accept") },
      );
      setNotice(`Membership confirmed for cluster ${decision.cluster_id}. Generate the Finance multi-source draft only after at least two observations are confirmed.`, "success");
      await load();
    } catch (error) {
      setNotice(error.message, "error");
    } finally {
      button.disabled = !editorReady;
      button.textContent = previous;
    }
  };
  const renderQueue = (rows) => {
    const body = document.querySelector("#queue-body"); body.replaceChildren();
    document.querySelector("#queue-count").textContent = `${rows.length} recent observations`;
    if (!rows.length) { const tr = document.createElement("tr"); addCell(tr, "No retained RSS observations.", "empty-cell"); tr.firstChild.colSpan = 9; body.appendChild(tr); return; }
    rows.forEach((item) => {
      const row = document.createElement("tr");
      const title = document.createElement("td"); title.className = "primary-cell"; title.textContent = item.headline || "Headline unavailable";
      const id = document.createElement("span"); id.className = "secondary-cell"; id.textContent = `${item.id} · Stored RSS summary ${item.summary_available ? "available" : "missing"} · Event ${item.event_identity || "unassigned"} · Article-page extraction ${item.source_extraction_permission || "unknown"}; retention ${item.source_retention_permission || "unknown"} (not used by this RSS-only flow)`; title.appendChild(id); row.appendChild(title);
      const sourceHints = (item.source_sector_hints || []).map((hint) => `${hint.name} (${hint.status})`);
      if (!sourceHints.length && item.legacy_source_sector_hint) sourceHints.push(`Legacy source hint: ${item.legacy_source_sector_hint}`);
      addCell(row, item.publisher); addCell(row, sourceHints.length ? `No item classification · Source hints: ${sourceHints.join(", ")}` : "No item classification or source hints"); addCell(row, item.published_at ? formatDate(item.published_at) : "UNKNOWN");
      addPillCell(row, item.duplicate ? "duplicate" : "canonical");
      addPillCell(row, item.processing_eligible ? "eligible" : "ineligible");
      addPillCell(row, `${item.source_permission} · ${item.source_status}`);
      addCell(row, `${item.ai_run_status || "not started"} · ${(item.hold_reasons || []).join(" · ") || "No recorded hold reason"}`);
      const action = document.createElement("td");
      const button = document.createElement("button"); button.type = "button"; button.className = "button-secondary";
      if (item.local_demo_target) {
        const existingDemo = item.local_demo_run_id && item.local_demo_status !== "failed";
        button.textContent = existingDemo && item.local_demo_draft_id
          ? "Inspect AI Article"
          : existingDemo ? "Generating…" : "Generate AI Article";
        button.disabled = !editorReady || (existingDemo
          ? !item.local_demo_draft_id
          : !item.local_demo_eligible);
        button.title = existingDemo
          ? "Open the persisted local RBI demo article or run."
          : ((item.local_demo_blockers || []).join(" ") || "One native local Qwen request uses only the stored RSS headline and summary.");
        if (existingDemo && item.local_demo_draft_id) {
          button.addEventListener("click", async () => {
            try { renderArticle(await get(`/articles/${encodeURIComponent(item.local_demo_draft_id)}`)); showPanel("article-studio"); }
            catch (error) { setNotice(error.message, "error"); }
          });
        } else if (!existingDemo) {
          button.addEventListener("click", async () => {
            button.disabled = true; button.textContent = "Generating…";
            setNotice("The local RBI demo run is being persisted before its single native Ollama request.");
            try {
              const result = await write("POST", `/observations/${encodeURIComponent(item.id)}/local-demo/generate`);
              setNotice(`Local demo run ${result.run_id} started with ${result.model}.`, "success");
              showPanel("activity"); void trackRun(result.run_id, true);
            } catch (error) {
              setNotice(error.message, "error");
              button.disabled = !editorReady || !item.local_demo_eligible;
              button.textContent = "Generate AI Article";
            }
          });
        }
        action.appendChild(button);
      } else if (item.ai_run_id) {
        button.textContent = "View run";
        button.disabled = !editorReady;
        button.title = "Inspect the existing persisted attempt; legacy generation is disabled.";
        button.addEventListener("click", () => showPanel("activity"));
        action.appendChild(button);
      } else {
        const note = document.createElement("span");
        note.className = "secondary-cell";
        note.textContent = "Generation is available from the current sector room.";
        action.appendChild(note);
      }
      if ((item.evidence_sector_slugs || []).includes("finance-banking")) {
        const openFinance = document.createElement("button");
        openFinance.type = "button";
        openFinance.className = "button-secondary";
        openFinance.textContent = "Open Finance room";
        openFinance.addEventListener("click", () => {
          document.dispatchEvent(new CustomEvent("igen:open-sector-room", { detail: { slug: "finance-banking" } }));
        });
        action.appendChild(openFinance);
      }
      row.appendChild(action);
      const actionBlockers = item.local_demo_target ? item.local_demo_blockers : blockers;
      if ((!item.ai_run_id || item.local_demo_target) && actionBlockers.length && !item.local_demo_draft_id) { const explanation = document.createElement("div"); explanation.className = "queue-action-note"; explanation.textContent = actionBlockers.join(" "); action.appendChild(explanation); }
      body.appendChild(row);
    });
  };
  const trackRun = async (runId, openArticle = false, sectorSlug = null) => {
    for (let attempt = 0; attempt < 200; attempt += 1) {
      try {
        const runs = await get("/ai-runs?limit=100"); renderRuns(runs);
        const run = runs.find((entry) => entry.run_id === runId);
            if (run && run.status !== "started") {
          await load();
          if (sectorSlug) await loadSectorRoom(sectorSlug);
              if (["failed", "blocked", "insufficient_evidence"].includes(run.status)) setNotice(`AI workflow ended with ${run.status} (${run.error_code || "no usable evidence"}): ${run.error_summary || "No article draft was created."} Run ${runId}.`, "error");
          else if (openArticle && run.draft?.id) {
            renderArticle(await get(`/articles/${encodeURIComponent(run.draft.id)}`));
            showPanel("article-studio");
            setNotice(`Generated article persisted from ${run.model}. It remains unapproved and normal QA status is HOLD.`, "success");
          } else setNotice(`AI workflow finished with status ${run.status}. Inspect the persisted run for its article, evidence, stages and QA findings.`, "success");
          return;
        }
      } catch (error) { setNotice(`Run ${runId} is still being tracked. ${error.message}`, "error"); }
      await new Promise((resolve) => setTimeout(resolve, 3000));
    }
    setNotice(`Run ${runId} remains in progress. Its audit history is persisted under AI activity; refresh records to check its latest state.`, "error");
  };
  const renderRuns = (rows) => {
    const list = document.querySelector("#activity-list"); list.replaceChildren();
    document.querySelector("#activity-count").textContent = `${rows.length} persisted runs`;
    if (!rows.length) { const empty = document.createElement("div"); empty.className = "empty-state"; empty.textContent = "No AI workflow runs are persisted."; list.appendChild(empty); return; }
    rows.forEach((run) => {
      const card = document.createElement("article"); card.className = "activity-card";
      const top = document.createElement("div"); top.className = "activity-top";
      const title = document.createElement("div");
      const heading = document.createElement("h3"); heading.className = "activity-title"; heading.textContent = run.draft?.title || "AI workflow run";
      const meta = document.createElement("div"); meta.className = "activity-meta"; meta.textContent = `${run.model} · ${formatDate(run.started_at)} · ${run.run_id}`;
      title.append(heading, meta); top.appendChild(title); top.appendChild(pill(run.status)); card.appendChild(top);
      const stats = document.createElement("div"); stats.className = "activity-stats";
      [ `Evidence ${run.evidence_count}`, `Draft ${run.draft?.status || "none"}`, `Finished ${formatDate(run.completed_at)}` ].forEach((value) => { const tag = document.createElement("span"); tag.className = "pill"; tag.textContent = value; stats.appendChild(tag); });
      card.appendChild(stats);
      if (run.error_summary) { const error = document.createElement("p"); error.className = "boundary-foot"; error.textContent = `${run.error_code || "error"}: ${run.error_summary}`; card.appendChild(error); }
      if (run.draft?.id) {
        const inspect = document.createElement("button"); inspect.type = "button"; inspect.className = "button-secondary"; inspect.textContent = "Inspect article";
        inspect.addEventListener("click", async () => {
          inspect.disabled = true; inspect.textContent = "Loading article…";
          try { renderArticle(await get(`/articles/${encodeURIComponent(run.draft.id)}`)); showPanel("article-studio"); }
          catch (error) { setNotice(error.message, "error"); }
          finally { inspect.disabled = false; inspect.textContent = "Inspect article"; }
        });
        card.appendChild(inspect);
      }
      const steps = document.createElement("div"); steps.className = "step-list";
      run.steps.forEach((step) => { const node = document.createElement("span"); node.className = "step"; node.textContent = `${step.name}: ${step.status}`; steps.appendChild(node); });
      card.appendChild(steps); list.appendChild(card);
    });
  };
  const load = async () => {
    const [overview, newsroom, sourceRows, sectorData, queueRows, runRows, candidateRows, rightsRows, directoryData] = await Promise.all([
      get("/dashboard"), get("/newsroom/dashboard"), get("/sources"), get("/sectors"), get("/queue?limit=50"), get("/ai-runs?limit=50"), get("/source-candidates"), get("/source-rights"), get("/source-directory"),
    ]);
    renderDashboard(overview); renderNewsroomDashboard(newsroom); renderSources(sourceRows, sectorData.sectors); renderQueue(queueRows); renderRuns(runRows); renderCandidates(candidateRows);
    renderSourceDirectory(directoryData);
    renderSourceRights(rightsRows);
    await loadPublications();
    if (activeSectorRoom) await loadSectorRoom(activeSectorRoom.sector.slug);
    document.querySelector("#updated-at").textContent = `Updated ${new Date().toLocaleTimeString()}`;
    connectionLabel.textContent = "Connected to local records"; statusDot.classList.add("connected");
    setNotice("Records loaded from the local database. Read and write permissions are enforced by this editor session.", "success");
    document.dispatchEvent(new CustomEvent("igen:studio-ready"));
  };
  const showLogin = (note = "") => {
    studioShell.hidden = true; accessPanel.hidden = false;
    document.querySelector("#studio-login-form").hidden = false;
    document.querySelector("#studio-access-title").textContent = "Editor sign in";
    document.querySelector("#editor-declaration").hidden = true;
    document.querySelector("#studio-bootstrap-note").textContent = note;
  };
  const showAdultDeclaration = (identity) => {
    activeIdentity = identity;
    studioShell.hidden = true; accessPanel.hidden = false;
    document.querySelector("#studio-login-form").hidden = true;
    document.querySelector("#studio-access-title").textContent = "One last step";
    document.querySelector("#studio-bootstrap-note").textContent = "Declare that you are 18 or older to access private editorial records.";
    document.querySelector("#editor-declaration").hidden = false;
  };
  const enterStudio = async (identity) => {
    activeIdentity = identity; editorReady = true;
    sessionStorage.setItem("igen-editor-csrf", csrf());
    accessPanel.hidden = true; studioShell.hidden = false;
    document.querySelector("#editor-identity-label").textContent = identity;
    await load();
  };
  const checkAuth = async () => {
    const message = document.querySelector("#studio-login-message");
    try {
      const status = await fetch(`${apiBase}/auth/status`, { credentials: "same-origin", cache: "no-store" }).then(async (response) => { if (!response.ok) throw new Error(errorDetail((await response.json().catch(() => ({}))).detail, response.status)); return response.json(); });
      document.querySelector("#studio-login-form").hidden = false;
      document.querySelector("#studio-access-title").textContent = "Editor sign in";
      if (!status.configured) document.querySelector("#studio-bootstrap-note").textContent = "Local editor identity is not configured. Set it in the ignored .env, then run scripts/bootstrap_local_editor.py.";
      else if (!status.provisioned) document.querySelector("#studio-bootstrap-note").textContent = "First run: from the project root, run .\\.venv\\Scripts\\python.exe scripts\\bootstrap_local_editor.py and set your editor password at the secure prompts.";
      else document.querySelector("#studio-bootstrap-note").textContent = "Use your configured local editor identity and the password you set during first-run bootstrap.";
      if (status.authenticated) {
        sessionStorage.setItem("igen-editor-csrf", status.csrf_token);
        if (!status.declared) showAdultDeclaration("Editor session");
        else await enterStudio("Editor session active");
      } else showLogin(document.querySelector("#studio-bootstrap-note").textContent);
    } catch (error) {
      showLogin(error.message);
      if (message) message.textContent = error.message;
    }
  };
  const loginForm = document.querySelector("#studio-login-form");
  const loginMessage = document.querySelector("#studio-login-message");
  const loginButton = document.querySelector("#editor-login-submit");
  if (loginForm instanceof HTMLFormElement) loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const passwordInput = loginForm.elements.namedItem("password");
    if (!(passwordInput instanceof HTMLInputElement) || passwordInput.type !== "password") {
      if (loginMessage) loginMessage.textContent = "The password field is unavailable. Reload Studio and try again.";
      return;
    }
    if (passwordInput.value.length === 0) {
      if (loginMessage) loginMessage.textContent = "Enter your editor password.";
      passwordInput.focus();
      return;
    }
    if (!(loginButton instanceof HTMLButtonElement)) {
      if (loginMessage) loginMessage.textContent = "The sign-in control is unavailable. Reload Studio and try again.";
      return;
    }
    loginButton.disabled = true;
    loginButton.textContent = "Signing in...";
    if (loginMessage) loginMessage.textContent = "";
    try {
      const response = await fetch(`${apiBase}/auth/login`, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: passwordInput.value }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(errorDetail(data.detail, response.status));
      sessionStorage.setItem("igen-editor-csrf", data.csrf_token);
      if (!data.declared) showAdultDeclaration("Editor session");
      else {
        await enterStudio("Editor session active");
        broadcastEditorAuth("signed-in");
      }
    } catch (error) {
      if (loginMessage) loginMessage.textContent = error.message;
    } finally {
      loginButton.disabled = false;
      loginButton.textContent = "Sign in";
    }
  });

  const declarationButton = document.querySelector("#declare-editor");
  if (declarationButton instanceof HTMLButtonElement) declarationButton.addEventListener("click", async () => {
    const message = document.querySelector("#editor-declaration-message");
    const adultDeclaration = document.querySelector("#editor-adult-declaration");
    if (!(adultDeclaration instanceof HTMLInputElement) || adultDeclaration.type !== "checkbox") {
      if (message) message.textContent = "The adult-editor declaration control is unavailable. Reload Studio and try again.";
      return;
    }
    try {
      await write("POST", "/editor/declaration", { adult_declaration: adultDeclaration.checked });
      if (loginForm) loginForm.hidden = false;
      await enterStudio(activeIdentity);
      broadcastEditorAuth("signed-in");
    } catch (error) {
      if (message) message.textContent = error.message;
    }
  });
  const reloadArticle = async () => renderArticle(await get(`/articles/${encodeURIComponent(selectedDraftId)}`));
  document.querySelector("#save-revision").addEventListener("click", async () => {
    if (!selectedDraftId) return;
    try {
      const result = await write("PUT", `/articles/${encodeURIComponent(selectedDraftId)}`, { title: document.querySelector("#edit-title").value, markdown: document.querySelector("#edit-markdown").value, change_note: document.querySelector("#change-note").value.trim() || "Editor revision" });
      document.querySelector("#change-note").value = ""; setNotice(`Saved append-only revision ${result.revision_number}.`, "success"); await reloadArticle();
    } catch (error) { setNotice(error.message, "error"); }
  });
  document.querySelector("#publish-reader").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (!selectedDraftId || button.disabled) return;
    button.disabled = true;
    button.textContent = "Publishing…";
    try {
      const result = await write("POST", `/articles/${encodeURIComponent(selectedDraftId)}/publish-reader`);
      setNotice(`Published to the Reader Platform in ${result.sector_slug}.`, "success");
      await reloadArticle();
      await loadPublications();
    } catch (error) {
      setNotice(error.message, "error");
      button.disabled = false;
      button.textContent = "Publish to Reader Platform";
    }
  });
  document.querySelectorAll(".review-action").forEach((button) => button.addEventListener("click", async () => {
    if (!selectedDraftId) return;
    try {
      await write("POST", `/articles/${encodeURIComponent(selectedDraftId)}/review`, { decision: button.dataset.decision, rationale: document.querySelector("#review-rationale").value });
      document.querySelector("#review-rationale").value = ""; setNotice(`Saved ${button.dataset.decision} decision with reviewer identity and audit timestamp.`, "success"); await reloadArticle();
    } catch (error) { setNotice(error.message, "error"); }
  }));
  document.querySelector("#prepare-publish").addEventListener("click", async () => {
    if (!selectedDraftId) return;
    try { const result = await write("POST", `/articles/${encodeURIComponent(selectedDraftId)}/publish`); setNotice(`${result.status}: ${result.result_detail}`, "error"); await reloadArticle(); }
    catch (error) { setNotice(error.message, "error"); }
  });
  document.querySelector("#publish-local-demo").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (!selectedDraftId || button.disabled) return;
    button.disabled = true;
    button.textContent = "Publishing locally…";
    try {
      const result = await write("POST", `/articles/${encodeURIComponent(selectedDraftId)}/publish-local-demo`);
      setNotice(`LOCAL DEMO ARTICLE ${result.status}. Receipt ${result.receipt}. ${result.source_publication_date_label}.`, "success");
      await reloadArticle();
    } catch (error) {
      setNotice(error.message, "error");
      button.disabled = false;
      button.textContent = "Publish local demo article";
    }
  });
  document.querySelector("#preview-article").addEventListener("click", async () => {
    if (!selectedDraftId) return;
    try {
      const response = await fetch(`${apiBase}/articles/${encodeURIComponent(selectedDraftId)}/preview`, { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw new Error(`Preview failed (${response.status})`);
      const url = URL.createObjectURL(await response.blob()); window.open(url, "_blank", "noopener,noreferrer"); setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (error) { setNotice(error.message, "error"); }
  });
  document.querySelector("#correction-form").addEventListener("submit", async (event) => {
    event.preventDefault(); if (!selectedPublicationId) return;
    try { await write("POST", `/publications/${encodeURIComponent(selectedPublicationId)}/corrections`, { kind: document.querySelector("#correction-kind").value, disclosure: document.querySelector("#correction-disclosure").value }); document.querySelector("#correction-disclosure").value = ""; setNotice("Correction or retraction was appended to the publication audit.", "success"); await reloadArticle(); }
    catch (error) { setNotice(error.message, "error"); }
  });
  document.querySelector("#candidate-form").addEventListener("submit", async (event) => {
    event.preventDefault(); const form = new FormData(event.currentTarget); const message = document.querySelector("#candidate-message");
    const body = { publisher: form.get("publisher"), domain: form.get("domain"), discovery_url: form.get("discovery_url"), feed_url: form.get("feed_url") || null, category: form.get("category"), sector_slugs: String(form.get("sector_slugs") || "").split(",").map((s) => s.trim()).filter(Boolean), country: form.get("country") || null, language: form.get("language") || null, attribution: form.get("attribution") || null };
    try { const result = await write("POST", "/source-candidates", body); message.textContent = `Saved as ${result.status}; no permissions granted.`; event.currentTarget.reset(); await load(); }
    catch (error) { message.textContent = error.message; }
  });
  document.querySelector("#open-newsroom-desk").addEventListener("click", () => {
    document.querySelector('.nav-item[data-panel="nr-desk"]')?.click();
  });
  document.querySelector("#open-finance-room").addEventListener("click", () => {
    document.dispatchEvent(new CustomEvent("igen:open-sector-room", { detail: { slug: "finance-banking" } }));
  });
  function renderCandidates(rows) {
    const body = document.querySelector("#candidate-body"); body.replaceChildren();
    if (!rows.length) { const row = document.createElement("tr"); addCell(row, "No source discovery candidates have been submitted.", "empty-cell"); row.firstChild.colSpan = 6; body.appendChild(row); return; }
    rows.forEach((candidate) => { const row = document.createElement("tr"); addCell(row, candidate.publisher); addCell(row, `${candidate.domain || "Domain not selected"} · ${candidate.discovery_url || "No discovery URL"}`); addCell(row, candidate.feed_url || "No direct feed endpoint recorded"); addPillCell(row, candidate.technical_status); addPillCell(row, candidate.rights_status); addCell(row, (candidate.sector_slugs || []).join(", ") || "None mapped"); body.appendChild(row); });
  }
  document.querySelector("#editor-signout").addEventListener("click", async () => {
    const button = document.querySelector("#editor-signout");
    button.disabled = true;
    try {
      await write("POST", "/auth/logout");
      clearEditorSessionView("You have signed out of the local Editorial Studio.");
      broadcastEditorAuth("signed-out");
    } catch (error) {
      if (editorReady) setNotice(`Sign out failed: ${error.message}`, "error");
    } finally {
      button.disabled = false;
    }
  });
  document.querySelectorAll(".nav-item").forEach((button) => button.addEventListener("click", () => showPanel(button.dataset.panel)));
  document.querySelector("#sector-room-back").addEventListener("click", () => {
    document.querySelector("#sector-room-detail").hidden = true;
    activeSectorRoom = null;
  });
  syncPanelFromLocation();
  checkAuth();
})();

(() => {
  "use strict";
  const API = "/api/v1/studio/newsroom";
  const STUDIO = "/api/v1/studio";
  const csrf = () => sessionStorage.getItem("igen-editor-csrf") || decodeURIComponent((document.cookie.match(/(?:^|; )igen_editor_csrf=([^;]*)/) || [])[1] || "");
  const errText = (body, status) => {
    const d = body && body.detail;
    if (Array.isArray(d)) return d.map((i) => i.msg || "Invalid value").join("; ");
    if (typeof d === "string") return d;
    if (d && Array.isArray(d.blockers)) return `${d.message || "Blocked"}: ${d.blockers.join(" ")}`;
    if (d && d.message) return d.message;
    return `Request failed (${status})`;
  };
  const req = async (method, url, body) => {
    const headers = { "Content-Type": "application/json" };
    if (method !== "GET") headers["X-CSRF-Token"] = csrf();
    const res = await fetch(url, { method, headers, credentials: "same-origin", cache: "no-store", body: body === undefined ? undefined : JSON.stringify(body) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errText(data, res.status));
    return data;
  };
  const get = (p) => req("GET", `${API}${p}`);
  const post = (p, b) => req("POST", `${API}${p}`, b || {});
  const notice = () => document.querySelector("#notice");
  const say = (msg, kind = "") => { const n = notice(); if (n) { n.textContent = msg; n.className = `notice ${kind}`.trim(); } };
  const h = (tag, props = {}, ...kids) => {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "onclick") el.addEventListener("click", v);
      else if (k === "oninput") el.addEventListener("input", v);
      else if (k === "onchange") el.addEventListener("change", v);
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    return el;
  };
  const when = (v) => (v ? new Date(v).toLocaleString() : "—");
  const tone = (s) => {
    s = String(s || "").toLowerCase();
    if (["pass", "succeeded", "ready_for_review", "healthy", "eligible", "verified", "approved", "running", "ok", "published", "accepted", "generated"].includes(s)) return "green";
    if (["failed", "dead", "reject", "blocked", "withheld", "contradicted", "unsupported", "fail", "down", "not running"].includes(s)) return "red";
    return "amber";
  };
  const pill = (text, t) => h("span", { class: `pill ${t || tone(text)}`, text: text == null || text === "" ? "—" : String(text) });
  const metric = (label, value, note) => h("div", { class: "metric" }, h("div", { class: "metric-label", text: label }), h("div", { class: "metric-value", text: value ?? "—" }), note ? h("div", { class: "metric-note", text: note }) : null);
  const card = (title, eyebrow, ...body) => h("article", { class: "card nr-card" }, h("div", { class: "card-heading" }, h("div", {}, eyebrow ? h("p", { class: "eyebrow", text: eyebrow }) : null, h("h3", { text: title }))), ...body);
  const table = (heads, rows, empty = "Nothing recorded yet.") => h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, heads.map((x) => h("th", { text: x })))), h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { class: "empty-cell", colspan: heads.length, text: empty })))));
  const td = (...kids) => h("td", {}, ...kids);
  const btn = (text, onclick, cls = "button-secondary", disabled = false) => h("button", { class: cls, type: "button", onclick, disabled: disabled || null, text });

  // modal form -> Promise(values | null)
  const ask = (title, fields, submitLabel = "Confirm", intro = "") => new Promise((resolve) => {
    const dlg = h("dialog", { class: "nr-dialog" });
    const form = h("form", { method: "dialog" }, h("h3", { text: title }), intro ? h("p", { class: "boundary-foot", text: intro }) : null);
    const inputs = {};
    for (const f of fields) {
      let input;
      if (f.type === "select") input = h("select", { name: f.name }, f.options.map((o) => h("option", { value: o, text: o, selected: o === f.value || null })));
      else if (f.type === "textarea") input = h("textarea", { name: f.name, rows: 4, maxlength: f.max || 3000, text: f.value || "" });
      else if (f.type === "checkbox") input = h("input", { name: f.name, type: "checkbox", checked: f.value || null });
      else input = h("input", { name: f.name, type: f.type || "text", value: f.value || "", maxlength: f.max || 1000, placeholder: f.placeholder || "" });
      inputs[f.name] = input;
      form.append(h("label", { class: "nr-field" }, h("span", { text: f.label }), input));
    }
    const done = (v) => { dlg.close(); dlg.remove(); resolve(v); };
    form.append(h("div", { class: "nr-actions" }, btn("Cancel", () => done(null)), h("button", { class: "button-primary nr-submit", type: "submit", text: submitLabel })));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const values = {};
      for (const f of fields) {
        const el = inputs[f.name];
        values[f.name] = f.type === "checkbox" ? el.checked : el.value.trim();
        if (f.required && f.type !== "checkbox" && !values[f.name]) { el.focus(); return; }
      }
      done(values);
    });
    dlg.append(form); document.body.append(dlg); dlg.showModal();
  });
  const guard = async (fn) => { try { return await fn(); } catch (e) { say(e.message, "error"); } };

  const panels = {};
  const mount = (id, title, eyebrow) => {
    const root = document.querySelector(`#${id}`);
    root.replaceChildren(h("div", { class: "section-heading" }, h("div", {}, h("p", { class: "eyebrow", text: eyebrow }), h("h2", { text: title }))));
    const body = h("div", { class: "nr-body" });
    root.append(body);
    panels[id] = body; return body;
  };
  let programmaticNav = false;
  let pollToken = 0;
  const goto = (panel) => {
    pollToken += 1;
    programmaticNav = true;
    document.querySelector(`.nav-item[data-panel="${panel}"]`)?.click();
    programmaticNav = false;
  };
  const activeRun = (status) => ["queued", "pending", "preflight", "running"].includes(status);

  // ------------------------------------------------------------------ Newsroom Desk
  let sectorCache = [];
  const loadDesk = async () => {
    const body = mount("nr-desk", "Newsroom desk", "LIVE DATABASE STATE");
    body.append(h("div", { class: "empty-state", text: "Loading…" }));
    const [ov, sec] = await Promise.all([get("/overview"), get("/sectors")]);
    sectorCache = sec.sectors;
    const deskSectors = sec.sectors.filter((s) => s.has_profile);
    const provisionalCount = sec.sectors.length - deskSectors.length;
    const jobs = ov.jobs || {}; const runs = ov.workflow_runs || {};
    const publishedTotal = ov.articles_published_total ?? ((ov.articles_published || 0) + (ov.articles_published_local_demo || 0));
    const grid = h("div", { class: "metric-grid" },
      metric("Sectors", ov.sectors_total ?? sec.sectors.length, `${ov.sectors ?? deskSectors.length} with current profiles`), metric("Feeds enabled / total", `${ov.sources_enabled} / ${ov.sources_total}`, `${ov.sources_healthy} healthy · ${ov.sources_failing} failing`),
      metric("RSS observations", ov.observations, `${ov.observations_24h} in 24h · ${ov.duplicates} duplicates`), metric("Eligible stories", ov.eligible_stories, `${(ov.candidates || {}).awaiting_coverage || 0} awaiting coverage`),
      metric("AI runs", ov.workflow_runs_total, `${runs.failed || 0} failed · ${(runs.ready_for_review || 0) + (runs.needs_review || 0)} awaiting review`), metric("Drafts to review", ov.drafts_awaiting_review),
      metric("Approvals / published", `${ov.articles_approved} / ${publishedTotal}`, `${ov.articles_published_local_demo || 0} local demo · ${ov.articles_published || 0} production`), metric("Jobs", `${jobs.queued || 0} queued`, `${jobs.running || 0} running · ${jobs.dead || 0} dead`));
    const filter = h("input", { class: "nr-filter", type: "search", placeholder: `Filter ${deskSectors.length} profiled sectors…`, oninput: () => draw() });
    const tiles = h("div", { class: "sector-room-grid" });
    const draw = () => {
      const q = filter.value.trim().toLowerCase();
      tiles.replaceChildren(...deskSectors.filter((s) => !q || `${s.name} ${s.code} ${s.slug}`.toLowerCase().includes(q)).map((s) => h("button", { class: "sector-room-card nr-tile", type: "button", onclick: () => openRoom(s.slug) },
        h("strong", { text: s.name }), h("small", { text: `${s.code} · ${s.feeds} feeds (${s.enabled_feeds} enabled)` }),
        h("span", { class: "nr-tile-stats" }, pill(`${s.eligible} eligible`, s.eligible ? "green" : ""), pill(`${s.awaiting_coverage} waiting`), pill(`${s.drafts_for_review} drafts`), pill(`${s.published_local_demo ? `${s.published_local_demo} local` : `${s.published} published`}`, s.published ? "green" : "")))));
    };
    draw();
    const act = ov.recent_activity.map((a) => h("tr", {}, td(when(a.at)), td(a.actor), td(a.action), td(a.entity, a.id ? ` ${String(a.id).slice(0, 8)}` : "")));
    const fails = ov.recent_failures.map((f) => h("tr", {}, td(when(f.at)), td(f.sector), td(pill(f.error_code || "failed", "red")), td(btn("Open", () => openRun(f.run_id)))));
    const catalogNote = provisionalCount
      ? h("span", { class: "muted", text: `${provisionalCount} provisional sector${provisionalCount === 1 ? "" : "s"} have no accepted current profile and are not generation-enabled.` })
      : null;
    body.replaceChildren(grid, h("div", { class: "nr-toolbar" }, filter, btn("Refresh", () => guard(loadDesk)), catalogNote), tiles,
      h("div", { class: "two-col" }, card("Recent activity", "AUDIT TRAIL", table(["When", "Actor", "Action", "Entity"], act)), card("Recent AI failures", "RECOVERABLE", table(["When", "Sector", "Code", ""], fails, "No failed runs."))));
  };

  const loadGenerate = async () => {
    const body = mount("nr-generate", "Generate News Now", "CURRENT SECTOR WORKFLOW");
    body.append(h("div", { class: "empty-state", text: "Loading current sector profiles..." }));
    const data = await get("/sectors");
    const profiled = (data.sectors || []).filter((sector) => sector.has_profile);
    if (!profiled.length) {
      body.replaceChildren(h("div", { class: "notice error", text: "No current profiled sectors are available. Review the sector profile before using the production generation workflow." }));
      return;
    }
    const selector = h("select", { "aria-label": "Choose a sector for the generation workflow" }, profiled.map((sector) => h("option", { value: sector.slug, text: `${sector.name} (${sector.code})` })));
    const openRoomButton = btn("Open selected sector room", () => {
      if (!selector.value) {
        say("Choose a profiled sector first.", "error");
        return;
      }
      document.dispatchEvent(new CustomEvent("igen:open-sector-room", { detail: { slug: selector.value } }));
    }, "button-primary");
    body.replaceChildren(
      card("Choose a profiled sector", "GENERATION CONTROLS LIVE IN THE SECTOR ROOM",
        h("p", { class: "boundary-foot", text: "Open a sector room to inspect current candidates and the production Generate Now control. Its publisher, source permission, evidence, QA and approval gates remain enforced." }),
        h("label", { class: "nr-field" }, h("span", { text: "Sector" }), selector),
        h("div", { class: "nr-actions" }, openRoomButton)),
    );
  };

  // ------------------------------------------------------------------ Sector room
  const openRoom = async (slug) => { goto("nr-desk"); await guard(() => loadRoom(slug)); };
  document.addEventListener("igen:open-sector-room", (event) => {
    const slug = event.detail && typeof event.detail.slug === "string" ? event.detail.slug : "";
    if (slug) void openRoom(slug);
  });
  const loadRoom = async (slug) => {
    const body = mount("nr-desk", "Sector room", "LOADING");
    const room = await get(`/sectors/${encodeURIComponent(slug)}/room`);
    const root = mount("nr-desk", room.sector.name, `${room.sector.code} · ${room.sector.ministry || ""}`);
    const need = room.requirement;
    const head = h("div", { class: "nr-toolbar" }, btn("← All sectors", () => guard(loadDesk)), btn("Refresh stories", () => guard(async () => {
      const result = await post("/candidates/refresh", { sector_slug: slug });
      await loadRoom(slug);
      say(result.message || `${(result.candidates || []).length} candidate(s) refreshed.`, (result.candidates || []).length ? "success" : "error");
    })),
      room.profile ? btn("Generate Now", () => guard(() => startSectorGeneration(slug)), "button-primary") : null,
      room.local_demo_enabled && room.profile ? btn("Generate local demo", () => guard(() => startSectorLocalDemo(slug))) : null,
      room.local_demo_enabled ? pill("local demo enabled", "amber") : null,
      room.profile ? null : pill("no current profile", "red"),
      h("span", { class: "muted", text: `Production requires at least ${need.min_independent_publishers} independent publishers; ownership must be ${need.require_verified_ownership ? "administrator-verified" : "any status"}. Local demo uses one permitted RSS observation and stays local-only.` }));
    const profileNote = room.profile
      ? h("span", { hidden: true })
      : h("div", { class: "notice error", text: "This provisional sector has no accepted current sector profile. It remains visible for completeness, but generation is unavailable until a reviewed profile and permitted sources exist." });
    const stories = room.candidates.map((c) => {
      const observations = c.observations || [];
      const usable = observations.filter((o) => o.usable).length;
      const sourceLinks = observations.map((o) => h("div", { class: "secondary-cell" },
        o.url ? h("a", { href: o.url, target: "_blank", rel: "noopener noreferrer", text: `${o.publisher} - ${when(o.published_at)}` }) : `${o.publisher} - ${when(o.published_at)}`,
        o.duplicate ? pill("this observation is a duplicate", "amber") : null,
        o.blockers.length ? h("small", { class: "secondary-cell", text: o.blockers.join("; ") }) : null));
      const blockers = c.generation_blockers || [];
      const localCanRun = c.local_demo && room.local_demo_enabled && blockers.length === 0 && !["generated", "dismissed"].includes(c.status);
      const eligibility = c.local_demo
        ? (localCanRun ? "eligible for local demo" : `local demo - ${usable} usable source${usable === 1 ? "" : "s"}`)
        : c.status;
      return h("tr", {},
        td(h("strong", { text: c.headline }),
          h("small", { class: "secondary-cell", text: `${c.sector} - candidate ${c.id} - ${c.items} supporting observation(s)` }),
          ...sourceLinks,
          c.breaking ? pill("BREAKING", "red") : null,
          c.local_demo ? pill("local demo", "amber") : null),
        td(pill(eligibility), c.missing ? h("small", { class: "secondary-cell", text: `needs ${c.missing} more verified independent publishers` }) : null),
        td(pill(c.generation_status || "not_started"), c.generation_job_id ? h("small", { class: "secondary-cell", text: `job ${c.generation_job_id}` }) : null,
          c.generation_run_id ? h("small", { class: "secondary-cell", text: `run ${c.generation_run_id}` }) : null,
          ...blockers.map((reason) => h("small", { class: "secondary-cell", text: reason }))),
        td(`${c.independent} / ${c.required}`, c.coverage_mode ? pill(c.coverage_mode) : (c.confidence != null ? `${c.confidence}%` : "-")),
        td(...(c.conflicts.length ? [pill(`${c.conflicts.length} conflicts`, "amber")] : []), ...(c.syndication_suspected.length ? [pill("syndication?", "amber")] : [])),
        td(h("div", { class: "nr-actions" }, btn("Inspect", () => guard(() => inspectCandidate(c.id))),
          c.status === "eligible" && !c.local_demo ? btn("Accept cluster", () => guard(() => acceptCandidate(c, slug)), "button-primary") : null,
          ["accepted", "generated"].includes(c.status) && !c.local_demo ? btn(c.status === "generated" ? "Generated" : "Generate article", () => guard(() => generateCandidate(c, slug)), "button-primary", c.status === "generated") : null,
          c.local_demo ? btn("Generate local demo", () => guard(() => startSectorLocalDemo(slug, c.id)), "button-primary", !localCanRun) : null,
          !["accepted", "generated", "dismissed"].includes(c.status) && !c.local_demo ? btn("Dismiss", () => guard(() => dismissCandidate(c, slug))) : null)));
    });
    const incoming = room.incoming.map((i) => h("tr", {}, td(h("a", { href: i.url, target: "_blank", rel: "noopener noreferrer", text: i.headline }), h("small", { class: "secondary-cell", text: i.summary ? i.summary.slice(0, 140) : "" })), td(i.publisher), td(when(i.published_at)), td(when(i.collected_at)), td(pill(i.clustered ? "in story" : "unclustered", i.clustered ? "green" : "")), td(pill(i.eligible ? "processable" : i.age_policy, i.eligible ? "green" : "amber"))));
    const drafts = room.drafts.map((d) => h("tr", {}, td(h("strong", { text: d.title || "—" }), d.published_slug ? pill("published", "green") : null), td(pill(d.qa_outcome)), td(when(d.created_at)), td(btn("Review", () => guard(() => openDraft(d.id))))));
    const runs = room.runs.map((r) => h("tr", {}, td(when(r.started_at)), td(pill(r.status)), td(r.model), td(r.error_code || "—"), td(btn("Agents", () => guard(() => openRun(r.id))))));
    const published = room.published.map((p) => h("tr", {}, td(p.headline), td(when(p.published_at)), td(pill(p.status)), td(p.local ? "local demo" : "reader")));
    const sources = room.sources.map((s) => h("tr", {}, td(h("strong", { text: s.name }), h("small", { class: "secondary-cell", text: s.feed_url })), td(s.publisher || "—", h("small", { class: "secondary-cell", text: `${s.org_type || ""} · ownership ${s.ownership || "?"}${s.ownership_group ? ` · group ${s.ownership_group}` : ""}` })), td(pill(s.permission), " ", pill(s.enabled ? "enabled" : "disabled", s.enabled ? "green" : "")), td(pill(s.health)), td(when(s.last_success)), td(s.last_error || "—")));
    const failed = room.failed_jobs.map((j) => h("tr", {}, td(j.type), td(j.attempts), td(j.error || "—"), td(btn("Retry", () => guard(async () => { await post(`/jobs/${j.id}/retry`); await loadRoom(slug); })))));
    const p = room.profile;
    root.append(head, profileNote,
      card("Story candidates", "ELIGIBILITY AND GENERATION STATUS ARE SEPARATE", table(["Story, sources and candidate ID", "Eligibility", "Generation and blockers", "Publisher coverage", "Flags", "Actions"], stories, "No related stories yet. Local-demo candidates can use one permitted RSS observation.")),
      card("Incoming RSS observations", "LATEST 40", table(["Headline", "Publisher", "Published", "Collected", "Cluster", "Eligibility"], incoming, "No observations collected for this sector yet.")),
      h("div", { class: "two-col" }, card("Drafts", "AWAITING HUMAN REVIEW", table(["Draft", "QA", "Created", ""], drafts, "No drafts.")), card("Generation history", "AI RUNS", table(["Started", "Status", "Model", "Error", ""], runs, "No runs."))),
      card("Feeds and publisher ownership", `${room.sources.length} ASSIGNED`, table(["Feed", "Publisher organization", "Permission", "Health", "Last success", "Last error"], sources)),
      h("div", { class: "two-col" }, card("Published", "READER", table(["Headline", "When", "Status", "Where"], published, "Nothing published.")), card("Failed jobs", "NEEDS ATTENTION", table(["Type", "Tries", "Error", ""], failed, "None."))),
      p ? card("Sector agent profile in use", `${p.profile_version} · family ${p.family}`, h("p", { class: "boundary-foot", text: `Topics: ${p.topics.join(", ")}` }), h("p", { class: "boundary-foot", text: `Regulators/bodies: ${p.regulators.join(", ")}` }), h("p", { class: "boundary-foot", text: `Claim rules: ${p.claim_rules.join(" | ")}` })) : null);
  };
  const inspectCandidate = async (id) => {
    const c = await get(`/candidates/${id}`);
    const rows = (c.observations || []).map((i) => h("tr", {},
      td(i.url ? h("a", { href: i.url, target: "_blank", rel: "noopener noreferrer", text: i.headline }) : i.headline),
      td(i.publisher), td(when(i.published_at)), td(i.duplicate ? pill("duplicate observation", "amber") : pill("canonical observation", "green")),
      td(i.blockers.length ? pill(i.blockers.join(", "), "red") : pill("usable", "green"))));
    const ex = (c.excluded || []).map((e) => h("li", { text: `${e.publisher_key}: ${e.reason}` }));
    const dlg = h("dialog", { class: "nr-dialog nr-wide" }, h("h3", { text: c.headline }),
      h("p", { class: "boundary-foot", text: `Candidate ${c.id} - ${c.sector} - ${c.status} coverage - ${c.generation_status || "not_started"} generation - ${c.independent} of ${c.required} production publishers` }),
      h("p", { class: "boundary-foot", text: "Candidate eligibility describes the story group. Duplicate and permission blockers below describe each individual RSS observation." }),
      table(["Observation and source link", "Publisher", "Published", "Duplicate state", "AI use"], rows),
      c.generation_blockers.length ? h("p", { class: "notice error", text: c.generation_blockers.join(" ") }) : null,
      h("h4", { text: "Not counted as independent" }), ex.length ? h("ul", {}, ex) : h("p", { class: "muted", text: "No exclusions." }),
      c.conflicts.length ? h("p", { class: "boundary-foot", text: `Conflicting figures: ${c.conflicts.join("; ")}` }) : null,
      h("div", { class: "nr-actions" }, btn("Close", () => { dlg.close(); dlg.remove(); })));
    document.body.append(dlg); dlg.showModal();
  };
  const acceptCandidate = async (c, slug) => {
    const v = await ask("Accept this story cluster", [{ name: "reason", label: "Why are these reports the same event?", type: "textarea", required: true }], "Accept cluster", "Records a reviewed cluster with your identity and every observation as evidence.");
    if (!v) return; await post(`/candidates/${c.id}/accept`, { reason: v.reason }); say("Cluster accepted and recorded.", "success"); await loadRoom(slug);
  };
  const dismissCandidate = async (c, slug) => {
    const v = await ask("Dismiss this story group", [{ name: "reason", label: "Reason", type: "textarea", required: true }], "Dismiss");
    if (!v) return; await post(`/candidates/${c.id}/dismiss`, { reason: v.reason }); await loadRoom(slug);
  };
  const watchSectorGeneration = async (r, slug, label) => {
    goto("nr-agents");
    const token = ++pollToken;
    say(`${label} queued (job ${r.job_id.slice(0, 8)}). Waiting for the real workflow to start…`, "success");
    const waitForRun = async () => {
      if (token !== pollToken) return;
      const data = await get("/runs");
      const run = data.runs.find((x) => x.candidate_id === r.candidate_id);
      if (!run) {
        const body = mount("nr-agents", "Generating news", `${slug.toUpperCase()} · WAITING FOR QUEUED JOB`);
        body.append(h("div", { class: "empty-state", text: "The job is queued. A worker must be running for the agents to begin." }), h("div", { class: "nr-toolbar" }, btn("Refresh", () => guard(waitForRun))));
        setTimeout(() => guard(waitForRun), 2500);
        return;
      }
      await renderRun(run.id);
    };
    await waitForRun();
  };
  const startSectorGeneration = async (slug) => {
    const r = await post(`/sectors/${slug}/generate`, {});
    await watchSectorGeneration(r, slug, "Production generation");
  };
  const startSectorLocalDemo = async (slug, candidateId = null) => {
    const r = await post(`/sectors/${slug}/generate-local-demo`, candidateId ? { candidate_id: candidateId } : {});
    await watchSectorGeneration(r, slug, "Local demo generation");
  };
  const generateCandidate = async (c, slug) => {
    const r = await post(`/candidates/${c.id}/generate`, {});
    const health = await get("/health");
    say(`Generation queued (job ${r.job_id.slice(0, 8)}).${health.worker_status !== "running" ? " WARNING: no worker is running - start `python -m india_global_news_api.newsroom run`." : " The three agents are running now - watch the Agent Monitor."}`, health.worker_status !== "running" ? "error" : "success");
    goto("nr-agents"); await guard(loadAgents);
  };

  // ------------------------------------------------------------------ Agent monitor
  const loadAgents = async () => {
    pollToken += 1;
    const body = mount("nr-agents", "Agent monitor", "REAL EXECUTION RECORDS · NOT STARTED MEANS NOT STARTED");
    const data = await get("/runs");
    const rows = data.runs.map((r) => h("tr", {}, td(when(r.started_at)), td(r.sector, r.local_demo ? pill("local demo", "amber") : null), td(pill(r.status)),
      ...["research_analyst", "staff_writer", "fact_checking_editor", "staff_writer_revision", "fact_checking_editor_revision"].map((a) => td(pill(r.agents[a].toUpperCase().replace(/_/g, " ")))), td(r.qa_outcome ? pill(r.qa_outcome) : "—"), td(btn("Inspect", () => guard(() => openRun(r.id))))));
    body.append(h("div", { class: "nr-toolbar" }, btn("Refresh", () => guard(loadAgents))), table(["Started", "Sector", "Run", "Research Analyst", "Staff Writer", "Fact-Checking Editor", "Writer Revision", "Editor Recheck", "QA", ""], rows, "No generation runs yet."));
  };
  const openRun = async (id) => {
    goto("nr-agents");
    const token = ++pollToken;
    await guard(() => renderRun(id, token));
  };
  const renderRun = async (id, token = pollToken) => {
    const r = await get(`/runs/${id}`);
    if (token !== pollToken) return;
    const body = mount("nr-agents", "Run detail", `${r.sector} · ${r.status.toUpperCase()}${r.local_demo ? " · LOCAL DEMO" : ""}`);
    const agents = r.agents.map((a) => card(a.agent.replace(/_/g, " "), a.status, h("div", { class: "detail-list" },
      ...[["Model", a.model], ["Started", when(a.started_at)], ["Finished", when(a.completed_at)], ["Duration", a.duration_ms != null ? `${a.duration_ms} ms` : "—"], ["Attempts", a.attempts], ["Error", a.error_code ? `${a.error_code}: ${a.error_detail || ""}` : "—"]].map(([k, v]) => h("div", { class: "detail-line" }, h("span", { text: k }), h("strong", { text: v == null || v === "" ? "—" : String(v) })))),
      a.output ? h("pre", { class: "article-markdown nr-pre", text: a.output }) : h("p", { class: "muted", text: a.status === "NOT STARTED" ? "This agent has not run." : "No output recorded." })));
    const qa = r.qa ? card("Deterministic QA", r.qa.outcome, table(["Check", "Result", "Detail"], r.qa.checks.map((c) => h("tr", {}, td(c.name), td(pill(c.status)), td(c.detail || JSON.stringify(c.metric)))))) : null;
    const initialQa = r.initial_qa ? card("Initial deterministic QA before correction", r.initial_qa.outcome, table(["Check", "Result", "Detail"], r.initial_qa.checks.map((c) => h("tr", {}, td(c.name), td(pill(c.status)), td(c.detail || JSON.stringify(c.metric)))))) : null;
    const ev = card("Evidence pack used", `${r.evidence.length} OBSERVATIONS`, table(["#", "Publisher", "Headline"], r.evidence.map((e) => h("tr", {}, td(e.index), td(e.publisher), td(e.headline)))));
    body.append(h("div", { class: "nr-toolbar" }, btn("← Runs", () => guard(loadAgents)), r.draft_id ? btn("Open draft", () => guard(() => openDraft(r.draft_id)), "button-primary") : null,
      r.local_demo ? pill("local demo · not corroborated production reporting", "amber") : null),
      h("div", { class: "detail-list nr-meta" }, ...[["Idempotency key", r.idempotency_key], ["Requested by", r.requested_by], ["Coverage mode", r.coverage_mode], ["Independent publishers", `${r.independence.independent} of ${r.independence.required}`], ["Sector profile", r.sector_profile ? `${r.sector_profile.code} v${r.sector_profile.profile_version} (${r.sector_profile.family})` : "—"], ["Run error", r.error_code ? `${r.error_code}: ${r.error_detail || ""}` : "—"]].map(([k, v]) => h("div", { class: "detail-line" }, h("span", { text: k }), h("strong", { text: v || "—" })))),
      r.preflight ? card("Ollama preflight", r.preflight.status, h("p", { text: r.preflight.error_detail || "" })) : null, ...agents, initialQa, qa, ev);
    if (activeRun(r.status) && token === pollToken) {
      setTimeout(() => guard(() => renderRun(id, token)), 2500);
    }
  };

  // ------------------------------------------------------------------ Draft review
  const loadDrafts = async () => {
    const body = mount("nr-drafts", "Draft review", "HUMAN EDITORIAL REVIEW · NOTHING PUBLISHES AUTOMATICALLY");
    const data = await get("/drafts");
    const rows = data.drafts.map((d) => h("tr", {}, td(h("strong", { text: d.title || "—" })), td(d.sector), td(pill(d.qa_outcome)), td(d.coverage != null ? `${d.coverage}%` : "—"), td(d.latest_decision ? pill(d.latest_decision) : "—"), td(d.published_slug ? pill("published", "green") : "—"), td(when(d.created_at)), td(btn("Review", () => guard(() => openDraft(d.id)), "button-primary"))));
    body.append(h("div", { class: "nr-toolbar" }, btn("Refresh", () => guard(loadDrafts))), table(["Draft", "Sector", "QA", "Evidence coverage", "Decision", "Reader", "Created", ""], rows, "No drafts yet."));
  };
  const openDraft = async (id) => { goto("nr-drafts"); await guard(async () => {
    const d = await get(`/drafts/${id}`);
    const body = mount("nr-drafts", d.headline || "Draft", `${d.sector} · QA ${d.qa_outcome} · revision ${d.revision_number}${d.local_demo ? " · LOCAL DEMO" : ""}`);
    const b = d.breakdown || {};
    const breakdown = h("div", { class: "metric-grid" }, metric("Evidence coverage", `${b.evidence_coverage_percent ?? 0}%`), metric("Unsupported claims", b.unsupported_claims), metric("Numbers", b.numerical_verification), metric("Publisher diversity", b.publisher_diversity), metric("Headline accuracy", b.headline_accuracy), metric("Sector compliance", b.sector_compliance), metric("Sector relevance", b.sector_relevance || "—"), metric("Originality", b.originality), metric("Image", b.image_verification), metric("Editor agent (advisory)", b.editor_verdict_advisory || "—"));
    const text = h("textarea", { class: "nr-editor", rows: 16, text: d.markdown || "" });
    const title = h("input", { class: "nr-title", value: d.headline || "" });
    const checks = table(["Check", "Result", "Blocking", "Detail"], d.checks.map((c) => h("tr", {}, td(c.name), td(pill(c.status)), td(c.blocking ? "yes" : "no"), td(c.detail || JSON.stringify(c.metric)))));
    const claims = table(["#", "Claim", "Status", "Evidence"], d.claims.map((c) => h("tr", {}, td(c.ordinal), td(c.text), td(pill(c.status)), td(c.evidence.length ? c.evidence.map((e) => h("div", {}, h("strong", { text: e.publisher }), h("small", { class: "secondary-cell", text: e.excerpt }))) : pill("no evidence", "red")))));
    const images = d.images.map((i) => h("div", { class: "nr-image" }, h("img", { src: i.url, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }), h("div", {}, pill(i.status), " ", pill(`rights: ${i.rights_status}`, i.rights_status === "unknown" ? "red" : "green"), h("small", { class: "secondary-cell", text: `${i.provider} · ${i.attribution || ""}` }),
      h("div", { class: "nr-actions" }, i.status !== "selected" ? btn("Use this image", () => guard(() => selectImage(i, id))) : null, i.status === "selected" ? btn("Remove", () => guard(async () => { await post(`/images/${i.id}/remove`); await openDraft(id); })) : null))));
    const approveBlock = d.approval_blockers.length || d.publish_blockers.length ? h("div", { class: "notice error" }, h("strong", { text: "Blocking publication: " }), [...new Set([...d.approval_blockers, ...d.publish_blockers])].join(" ")) : h("div", { class: "notice success", text: d.local_demo ? "Local-demo gates pass. This article is not corroborated production reporting; human approval and an explicit local publish action are still required." : "All automated gates pass. Human approval and an explicit publish action are still required." });
    if (d.local_demo) approveBlock.prepend(pill("local demo · uncorroborated", "amber"), " ");
    const actions = h("div", { class: "nr-actions" },
      btn("Save revision (re-runs QA)", () => guard(async () => { const v = await ask("Save revision", [{ name: "note", label: "What did you change?", required: true }], "Save"); if (!v) return; await req("PUT", `${STUDIO}/articles/${id}`, { title: title.value, markdown: text.value, change_note: v.note }); say("Revision saved and deterministic QA re-run.", "success"); await openDraft(id); })),
      btn("Request AI revision", () => guard(async () => { const v = await ask("Request AI revision", [{ name: "feedback", label: "Feedback for the Staff Writer", type: "textarea", required: true }], "Queue revision"); if (!v) return; const r = await post(`/drafts/${id}/request-revision`, v); say(`Revision queued (job ${r.job_id.slice(0, 8)}).`, "success"); })),
      btn("Approve", () => guard(async () => { const v = await ask("Approve this article", [{ name: "rationale", label: "Approval rationale", type: "textarea", required: true }], "Approve", "Your identity and this exact revision are recorded. Approval does not publish."); if (!v) return; await req("POST", `${STUDIO}/articles/${id}/review`, { decision: "approve", rationale: v.rationale }); say("Approval recorded for the current revision.", "success"); await openDraft(id); }), "button-primary", d.approval_blockers.length > 0),
      btn("Return for corrections", () => guard(() => decide(id, "return_for_revision"))), btn("Reject", () => guard(() => decide(id, "reject"))),
      d.local_demo ? btn("Publish local demo…", () => guard(async () => { if (!window.confirm(`Publish "${d.headline}" to the local reader as a clearly labelled demo?\n\nIt is not corroborated production reporting.`)) return; const r = await req("POST", `${STUDIO}/articles/${id}/publish-newsroom-demo`); say(`Published as local demo: ${r.url}`, "success"); await openDraft(id); }), "button-primary", d.publish_blockers.length > 0 || !!d.published)
        : btn("Publish to reader…", () => guard(async () => { if (!window.confirm(`Publish "${d.headline}" to the reader site now?\n\nThis makes it visible to readers.`)) return; await req("POST", `${STUDIO}/articles/${id}/publish-reader`); say("Published to the reader platform.", "success"); await openDraft(id); }), "button-primary", d.publish_blockers.length > 0 || !!d.published));
    body.append(h("div", { class: "nr-toolbar" }, btn("← Drafts", () => guard(loadDrafts)), btn("Agent runs", () => openRun(d.run_id)), d.published ? pill(`Published: ${d.published.slug}`, "green") : null), approveBlock, breakdown,
      card("Article (editable)", "AI-ASSISTED DRAFT · first paragraph is the summary", title, text, actions),
      card("Claim-to-evidence mapping", `${d.claims.length} CLAIMS`, claims), card("Quality checks", "COMPUTED, NOT MODEL-ASSERTED", checks),
      card("Images and provenance", "RIGHTS ARE NEVER ASSUMED", images.length ? h("div", { class: "nr-images" }, images) : h("p", { class: "muted", text: "No image candidates in the RSS metadata." }), btn("Add licensed or original image", () => guard(() => addImage(id)))),
      h("div", { class: "two-col" }, card("Revisions", "HISTORY", table(["#", "Editor", "Note", "When"], d.revisions.map((r) => h("tr", {}, td(r.number), td(r.editor), td(r.note), td(when(r.at)))))), card("Review decisions", "AUDIT", table(["Decision", "Reviewer", "Rationale", "When"], d.decisions.map((x) => h("tr", {}, td(pill(x.decision)), td(x.reviewer), td(x.rationale), td(when(x.at)))), "No decision recorded."))),
      card("Source reports used", `${d.independence.independent} of ${d.independence.required} independent publishers`, table(["#", "Publisher", "Headline", "Link"], d.sources.map((s) => h("tr", {}, td(s.index), td(s.publisher), td(s.headline), td(s.url ? h("a", { href: s.url, target: "_blank", rel: "noopener noreferrer", text: "original" }) : "—"))))));
  }); };
  const decide = async (id, decision) => { const v = await ask(decision === "reject" ? "Reject article" : "Return for corrections", [{ name: "rationale", label: "Reason", type: "textarea", required: true }], "Record decision"); if (!v) return; await req("POST", `${STUDIO}/articles/${id}/review`, { decision, rationale: v.rationale }); await openDraft(id); };
  const RIGHTS = ["publisher_permitted", "licensed", "original_ai", "editor_confirmed"];
  const selectImage = async (image, draftId) => {
    const v = await ask("Select image for this article", [{ name: "rights_status", label: "Rights basis", type: "select", options: RIGHTS, value: RIGHTS[3] }, { name: "rights_reference", label: "Licence / permission reference (required)", required: true, placeholder: "e.g. licence number or written permission" }, { name: "attribution", label: "Attribution", value: image.attribution || "" }], "Use image", "Rights are not assumed. Record exactly why this image may be used; the link is checked first.");
    if (!v) return; const r = await post(`/images/${image.id}/select`, v); say(`Image selected. QA outcome: ${r.qa_outcome}.`, "success"); await openDraft(draftId);
  };
  const addImage = async (id) => {
    const v = await ask("Add image", [{ name: "image_url", label: "Image URL (https)", required: true }, { name: "provider", label: "Provider / source", required: true }, { name: "attribution", label: "Attribution", required: true }, { name: "source_page_url", label: "Source page URL" }, { name: "rights_status", label: "Rights basis", type: "select", options: RIGHTS, value: "licensed" }, { name: "rights_reference", label: "Licence / permission reference", required: true }], "Add image");
    if (!v) return; if (!v.source_page_url) delete v.source_page_url; await post(`/drafts/${id}/images`, v); await openDraft(id);
  };

  // ------------------------------------------------------------------ Sources & publishers
  const loadSources = async () => {
    const body = mount("nr-sources", "Source directory and permissions", "FEED AVAILABILITY IS NOT PERMISSION");
    const state = { q: "", sector: "", permission: "", offset: 0 };
    const box = h("div");
    const sectors = sectorCache.length ? sectorCache : (await get("/sectors")).sectors;
    sectorCache = sectors;
    const q = h("input", { class: "nr-filter", type: "search", placeholder: "Search publisher or feed URL" });
    const sec = h("select", {}, h("option", { value: "", text: "All sectors" }), sectors.map((s) => h("option", { value: s.slug, text: `${s.code} ${s.name}` })));
    const perm = h("select", {}, ["", "unknown", "pending_license_review", "development_testing_only", "approved", "restricted", "revoked"].map((p) => h("option", { value: p, text: p || "Any permission" })));
    const run = async () => {
      const params = new URLSearchParams({ limit: "50", offset: String(state.offset) });
      if (q.value.trim()) params.set("q", q.value.trim()); if (sec.value) params.set("sector_slug", sec.value); if (perm.value) params.set("permission", perm.value);
      const d = await get(`/sources?${params}`);
      const rows = d.sources.map((s) => h("tr", {}, td(h("strong", { text: s.name }), h("small", { class: "secondary-cell", text: s.feed_url })), td(s.publisher || "—", h("small", { class: "secondary-cell", text: `${s.org_type || ""} · ${s.ownership || "unverified"}` })), td(s.sectors.length), td(pill(s.permission), " ", pill(s.enabled ? `enabled · ${s.scope}` : "disabled", s.enabled ? "green" : "")),
        td(pill(s.health), h("small", { class: "secondary-cell", text: `ok ${when(s.last_success)}` }), s.last_error ? h("small", { class: "secondary-cell", text: s.last_error }) : null), td(`${s.observations} (${s.duplicates} dup)`),
        td(h("div", { class: "nr-actions" }, btn("Permission", () => guard(() => editPermission(s, run))), btn("History", () => guard(() => permHistory(s))), s.enabled && s.sectors[0] ? btn("Poll now", () => guard(async () => { await post("/poll", { source_id: s.id, sector_slug: sec.value || s.sectors[0] }); say("Poll queued for the worker.", "success"); })) : null))));
      box.replaceChildren(h("p", { class: "muted", text: `${d.total} feeds match. Unknown permission is never treated as permission.` }), table(["Feed", "Publisher organization", "Sectors", "Permission", "Health", "Items", ""], rows),
        h("div", { class: "nr-actions" }, btn("Previous", () => { state.offset = Math.max(0, state.offset - 50); void run(); }, "button-secondary", state.offset === 0), btn("Next", () => { state.offset += 50; void run(); }, "button-secondary", state.offset + 50 >= d.total)));
    };
    for (const el of [q, sec, perm]) el.addEventListener(el === q ? "change" : "change", () => { state.offset = 0; guard(run); });
    body.append(h("div", { class: "nr-toolbar" }, q, sec, perm, btn("Search", () => { state.offset = 0; guard(run); })), box);
    const pub = h("div");
    body.append(card("Publisher organizations and ownership", "INDEPENDENCE IS COUNTED PER OWNERSHIP GROUP", pub));
    const loadPubs = async (status) => {
      const d = await get(`/publishers?limit=100${status ? `&status=${status}` : ""}`);
      pub.replaceChildren(h("div", { class: "nr-toolbar" }, ["", "unverified", "likely", "verified"].map((s) => btn(s || "All", () => guard(() => loadPubs(s))))), h("p", { class: "muted", text: `${d.total} organizations` }),
        table(["Key", "Name", "Type", "Group", "Ownership", "Feeds", ""], d.publishers.map((p) => h("tr", {}, td(p.key), td(p.name), td(p.type), td(p.group || "—"), td(pill(p.ownership)), td(p.feeds), td(btn("Set ownership", () => guard(() => editOwnership(p, () => loadPubs(status)))))))));
    };
    await run(); await loadPubs("");
  };
  const editPermission = async (s, refresh) => {
    const v = await ask(`Permission: ${s.name}`, [
      { name: "permission_status", label: "Permission status", type: "select", options: ["unknown", "pending_license_review", "development_testing_only", "approved", "restricted", "revoked"], value: s.permission },
      { name: "environment_scope", label: "Environment scope", type: "select", options: ["none", "local", "any"], value: s.scope },
      { name: "enabled", label: "Enabled for polling", type: "checkbox", value: s.enabled },
      { name: "extraction_status", label: "Article extraction permission", type: "select", options: ["unknown", "pending_review", "approved", "denied"], value: s.extraction },
      { name: "retention_status", label: "Text retention permission", type: "select", options: ["unknown", "pending_review", "approved", "denied"], value: s.retention },
      { name: "reference", label: "Authorization reference (required)", required: true, placeholder: "who authorised this and where it is documented" }, { name: "reason", label: "Reason" }], "Record change",
      "Never grant permission you cannot document. The change, your identity and the reference are stored permanently.");
    if (!v) return; const out = await post(`/sources/${s.id}/permission`, v); say(out.changed ? "Permission change recorded in the audit history." : "No change.", "success"); await refresh();
  };
  const permHistory = async (s) => {
    const d = await get(`/sources/${s.id}/permission-history`);
    const dlg = h("dialog", { class: "nr-dialog nr-wide" }, h("h3", { text: `Permission history: ${s.name}` }), table(["When", "Actor", "Reference", "Change"], d.events.map((e) => h("tr", {}, td(when(e.at)), td(e.actor), td(e.reference), td(`${e.change.before.permission_status} → ${e.change.after.permission_status}; enabled ${e.change.before.enabled} → ${e.change.after.enabled}; scope ${e.change.before.environment_scope} → ${e.change.after.environment_scope}`))), "No changes recorded (unknown by default)."), h("div", { class: "nr-actions" }, btn("Close", () => { dlg.close(); dlg.remove(); })));
    document.body.append(dlg); dlg.showModal();
  };
  const editOwnership = async (p, refresh) => {
    const v = await ask(`Ownership: ${p.name}`, [{ name: "ownership_status", label: "Ownership status", type: "select", options: ["unverified", "likely", "verified"], value: p.ownership }, { name: "ownership_group", label: "Ownership group (same owner = same group)", value: p.group || "" }, { name: "org_type", label: "Organization type", type: "select", options: ["publisher", "trade_press", "government", "regulator", "aggregator", "association"], value: p.type }, { name: "reference", label: "Verification reference (required)", required: true, placeholder: "e.g. annual report / corporate registry URL" }], "Save", "Only mark 'verified' after confirming ownership. Verified organizations count toward the independent-publisher requirement.");
    if (!v) return; await post(`/publishers/${encodeURIComponent(p.key)}/ownership`, v); say("Ownership recorded and audited.", "success"); await refresh();
  };

  // ------------------------------------------------------------------ Operations
  const loadOps = async () => {
    const body = mount("nr-ops", "Operations", "HEALTH · JOBS · SETTINGS · AUDIT · USERS");
    const [hl, js, st, au, us] = await Promise.all([get("/health"), get("/jobs?limit=40"), get("/settings"), get("/audit?limit=60"), get("/users")]);
    const o = hl.ollama;
    const kv = (rows) => h("div", { class: "detail-list" }, rows.map(([k, v]) => h("div", { class: "detail-line" }, h("span", { text: k }), h("strong", {}, v instanceof Node ? v : String(v ?? "—")))));
    const healthCard = card("System health", "LIVE CHECKS", kv([
      ["API", pill(hl.api.status)], ["PostgreSQL", pill(hl.postgresql.status)],
      ["Ollama", pill(o.reachable ? "reachable" : "unreachable", o.reachable ? "green" : "red")], ["Ollama URL", hl.ollama.base_url],
      ["Models required", (o.required || Object.values(o.agent_models)).join(", ")], ["Models missing", (o.missing || []).join(", ") || "none"],
      ["Worker", pill(hl.worker_status)], ["Scheduler", pill(hl.scheduler.status)],
      ["Jobs", Object.entries(hl.jobs).map(([k, v]) => `${k}: ${v}`).join(" · ")], ["Message bus", hl.nats]]));
    const changeSetting = (s) => guard(async () => {
      const v = await ask(`Change ${s.name}`, [{ name: "value", label: s.description, value: String(s.value), required: true }], "Save");
      if (!v) return;
      const parsed = typeof s.default === "boolean" ? v.value === "true" : Number(v.value);
      await req("PUT", `${API}/settings/${s.name}`, { value: parsed });
      say("Setting saved.", "success");
      await loadOps();
    });
    const settingRows = st.settings.map((s) => h("tr", {}, td(h("strong", { text: s.name }), h("small", { class: "secondary-cell", text: s.description })), td(String(s.value)), td(btn("Change", () => changeSetting(s)))));
    const settingsCard = card("Newsroom settings", "ADMINISTRATOR", table(["Setting", "Value", ""], settingRows));
    const errorRows = hl.recent_ai_errors.map((e) => h("tr", {}, td(when(e.at)), td(pill(e.error_code, "red")), td(e.detail)));
    const errorsCard = card("Recent AI errors", "VISIBLE FAILURES", table(["When", "Code", "Detail"], errorRows, "None."));
    const retry = (j) => btn("Retry", () => guard(async () => { await post(`/jobs/${j.id}/retry`); await loadOps(); }));
    const jobRows = js.jobs.map((j) => h("tr", {}, td(j.type), td(pill(j.status)), td(`${j.attempts}/${j.max_attempts}`), td(j.error || "—"), td(["dead", "failed"].includes(j.status) ? retry(j) : "")));
    const jobsCard = card("Jobs", "DURABLE QUEUE", table(["Type", "Status", "Tries", "Error", ""], jobRows, "No jobs."));
    const userRows = us.users.map((u) => h("tr", {}, td(u.identity), td(u.role), td(u.adult_declaration)));
    const usersCard = card("Users and roles", "LOCAL WORKSPACE", h("p", { class: "boundary-foot", text: us.note }), table(["Identity", "Role", "18+ declaration"], userRows));
    const auditRows = au.events.map((e) => h("tr", {}, td(when(e.at)), td(e.actor), td(e.action), td(`${e.entity_type} ${e.entity_id ? String(e.entity_id).slice(0, 8) : ""}`), td(JSON.stringify(e.detail).slice(0, 140))));
    const auditCard = card("Audit log", "APPEND-ONLY", table(["When", "Actor", "Action", "Entity", "Detail"], auditRows, "Nothing audited yet."));
    body.append(h("div", { class: "two-col" }, healthCard, settingsCard), h("div", { class: "two-col" }, errorsCard, jobsCard), h("div", { class: "two-col" }, usersCard, auditCard));
  };

  const loaders = { "nr-generate": loadGenerate, "nr-desk": loadDesk, "nr-drafts": loadDrafts, "nr-agents": loadAgents, "nr-sources": loadSources, "nr-ops": loadOps };
  document.addEventListener("igen:panel-change", (event) => {
    if (programmaticNav) return;
    const loader = loaders[event.detail?.panelId];
    if (!loader) return;
    pollToken += 1;
    guard(loader);
  });
  document.addEventListener("igen:studio-ready", () => {
    const activePanel = document.querySelector(".panel.active-panel")?.id;
    const loader = loaders[activePanel];
    if (!loader) return;
    pollToken += 1;
    guard(loader);
  });
})();

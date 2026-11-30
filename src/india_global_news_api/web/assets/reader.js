(() => {
  const main = document.querySelector("#reader-main");
  const path = window.location.pathname;
  const csrfKey = "igen-reader-csrf";
  const pageSize = 12;
  const prioritySectors = [
    "technology",
    "sports",
    "education",
    "pharmaceuticals-healthcare",
    "automotive",
  ];
  let cataloguePromise = null;
  const csrf = () => sessionStorage.getItem(csrfKey)
    || decodeURIComponent((document.cookie.match(/(?:^|; )igen_reader_csrf=([^;]*)/) || [])[1] || "");
  const escapeText = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
  const api = async (url, options = {}) => {
    const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
    if (["POST", "PUT", "DELETE"].includes((options.method || "GET").toUpperCase())
      && !url.endsWith("/signup") && !url.endsWith("/login")) {
      headers["X-CSRF-Token"] = csrf();
    }
    const response = await fetch(url, {
      credentials: "same-origin", cache: "no-store", ...options, headers,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = data.detail;
      const message = Array.isArray(detail)
        ? detail.map((issue) => issue.msg || "Invalid value").join("; ")
        : (detail?.message || detail || `Request failed (${response.status})`);
      throw new Error(typeof message === "string" ? message : `Request failed (${response.status})`);
    }
    return data;
  };
  const formatDate = (value) => {
    if (!value) return "Publication date unavailable";
    const date = new Date(value);
    if (Number.isNaN(date.valueOf())) return "Publication date unavailable";
    return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" }).format(date);
  };
  const articleUrl = (item) => `/articles/${encodeURIComponent(item.slug)}`;
  const storyCard = (item, index = 0) => `
    <article class="story-card${index === 0 ? " story-card-featured" : ""}">
      <a class="story-card-link" href="${articleUrl(item)}">
        <span class="story-sector">${escapeText(item.sector_slug)}</span>
        <span class="story-headline">${escapeText(item.headline)}</span>
      </a>
      <div class="story-meta">
        <span>${escapeText(item.publisher_identity || "Publisher not recorded")}</span>
        <time datetime="${escapeText(item.published_at)}">${escapeText(formatDate(item.published_at))}</time>
      </div>
      ${item.is_local_demo
        ? `<p class="demo-label">Local demo article · Source date ${escapeText(item.source_publication_date_label || "Date unavailable")}</p>`
        : ""}
    </article>`;
  const emptyState = (title, description) => `
    <div class="empty-state" role="status">
      <span class="empty-state-mark" aria-hidden="true">IG</span>
      <strong>${escapeText(title)}</strong>
      <p>${escapeText(description)}</p>
    </div>`;
  const errorState = (message) => `
    <section class="content error-panel" role="alert">
      <p class="eyebrow">WE COULDN’T LOAD THE READER</p>
      <h1>Published coverage is temporarily unavailable.</h1>
      <p>${escapeText(message)}</p>
      <button class="button" type="button" id="reader-retry">Try again</button>
    </section>`;
  const sectionHeading = (title, description, eyebrow = "THE NEWSROOM") => `
    <div class="section-heading">
      <div><p class="eyebrow">${escapeText(eyebrow)}</p><h2>${escapeText(title)}</h2>
      <p>${escapeText(description)}</p></div>
    </div>`;
  const renderAuthenticatedNav = (me) => {
    const nav = document.querySelector(".reader-header nav");
    sessionStorage.setItem(csrfKey, me.csrf_token);
    nav.innerHTML = `
      <a href="/">Home</a><a href="/sectors">Sectors</a><a href="/feed">My feed</a>
      <a href="/profile/preferences">Preferences</a>
      <button class="reader-signout" type="button">Sign out</button>`;
    nav.querySelector(".reader-signout").addEventListener("click", async () => {
      try {
        await api("/api/v1/reader/logout", { method: "POST" });
        sessionStorage.removeItem(csrfKey);
        location.href = "/";
      } catch (error) {
        showError(error.message, () => { location.reload(); });
      }
    });
  };
  const showError = (message, retry) => {
    main.innerHTML = errorState(message);
    document.querySelector("#reader-retry")?.addEventListener("click", retry);
  };
  const getCatalogue = () => {
    if (!cataloguePromise) {
      cataloguePromise = Promise.all([
        api("/api/v1/reader/sectors"),
        api("/api/v1/public/coverage"),
      ]).then(([catalogue, coverage]) => {
        const counts = new Map(coverage.sectors.map((sector) => [sector.slug, sector.published_count]));
        return catalogue.sectors.map((sector) => ({
          ...sector,
          published_count: counts.get(sector.slug) || 0,
        }));
      }).catch((error) => {
        cataloguePromise = null;
        throw error;
      });
    }
    return cataloguePromise;
  };
  const orderedPrimarySectors = (sectors) => {
    const bySlug = new Map(sectors.map((sector) => [sector.slug, sector]));
    return prioritySectors.map((slug) => bySlug.get(slug)).filter(Boolean);
  };
  const sectorHref = (slug) => `/sectors/${encodeURIComponent(slug)}`;
  const renderSectorNav = (sectors) => {
    const nav = document.querySelector("#reader-sector-nav");
    const links = orderedPrimarySectors(sectors);
    nav.innerHTML = `
      <div class="sector-nav-inner">
        <a class="sector-nav-label" href="/sectors">Sections</a>
        ${links.map((sector) => `<a href="${sectorHref(sector.slug)}">${escapeText(sector.name)}</a>`).join("")}
        <a class="sector-nav-all" href="/sectors">All sectors <span aria-hidden="true">→</span></a>
      </div>`;
  };
  const fetchStories = async ({ sector, query, offset = 0, limit = pageSize } = {}) => {
    const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    if (sector) params.set("sector", sector);
    if (query) params.set("q", query);
    return api(`/api/v1/public/articles?${params.toString()}`);
  };
  const renderLoadMore = (data, buttonId = "load-more") => data.has_more
    ? `<div class="load-more-wrap"><button id="${buttonId}" class="button button-outline" type="button">Load more stories</button><span class="muted">Showing ${data.offset + data.articles.length} of ${data.total} published stories</span></div>`
    : `<p class="result-count">${data.total ? `${data.total} published ${data.total === 1 ? "story" : "stories"}` : ""}</p>`;
  const renderHome = async () => {
    document.title = "India Global News — Reporting with context";
    const query = new URLSearchParams(location.search).get("q")?.trim() || "";
    const [data, sectors] = await Promise.all([
      fetchStories({ query, limit: pageSize }),
      getCatalogue(),
    ]);
    renderSectorNav(sectors);
    if (query) {
      main.innerHTML = `
        <section class="page-intro"><p class="eyebrow">SEARCH THE ARCHIVE</p><h1>Published coverage</h1>
          <p>Search matches persisted published headlines. Private drafts are never included.</p></section>
        <section class="content">
          <form id="search-form" class="search-form" role="search">
            <label for="search-query">Search published headlines</label>
            <div class="search-controls"><input id="search-query" name="q" value="${escapeText(query)}" maxlength="120">
            <button class="button" type="submit">Search</button></div>
          </form>
          ${sectionHeading(`Results for “${query}”`, "Results are limited to eligible public publications.", "SEARCH")}
          <div id="search-results" class="story-grid">${data.articles.map(storyCard).join("")}</div>
          ${data.articles.length ? renderLoadMore(data, "search-load-more") : emptyState("No matching published stories", "Try another headline or browse the available sectors.")}
        </section>`;
      wireSearch();
      wireLoadMore({ buttonId: "search-load-more", containerId: "search-results", initial: data, query });
      return;
    }

    const lead = data.articles[0];
    const support = data.articles.slice(1, 3);
    const latest = data.articles.slice(3);
    const publishedSectors = sectors.filter((sector) => sector.published_count > 0);
    const priority = orderedPrimarySectors(sectors);
    const popular = [...publishedSectors].sort((a, b) => b.published_count - a.published_count).slice(0, 5);
    main.innerHTML = `
      <section class="home-masthead content">
        <div class="masthead-copy">
          <p class="eyebrow">INDIA · BUSINESS · POLICY · WORLD</p>
          <h1>Understand the forces shaping India and the world.</h1>
          <p>Source-attributed coverage, presented with editorial context and clear publication records.</p>
        </div>
        <form id="search-form" class="search-form home-search" role="search">
          <label for="search-query">Search published headlines</label>
          <div class="search-controls"><input id="search-query" name="q" maxlength="120" placeholder="Search the newsroom">
          <button class="button" type="submit">Search</button></div>
        </form>
      </section>
      <section class="content lead-section" aria-labelledby="lead-title">
        <div class="section-kicker"><span class="eyebrow">THE LATEST</span><span class="section-rule"></span></div>
        ${lead ? `
          <div class="lead-layout">
            <article class="lead-story">
              <p class="eyebrow">LEAD STORY · ${escapeText(lead.sector_slug)}</p>
              <h2 id="lead-title"><a href="${articleUrl(lead)}">${escapeText(lead.headline)}</a></h2>
              <p class="lead-deck">Read the published report, its recorded attribution and publication metadata.</p>
              <div class="story-meta"><span>${escapeText(lead.publisher_identity || "Publisher not recorded")}</span><time datetime="${escapeText(lead.published_at)}">${escapeText(formatDate(lead.published_at))}</time></div>
              ${lead.is_local_demo ? `<p class="demo-label">Local demo article · Source date ${escapeText(lead.source_publication_date_label || "Date unavailable")}</p>` : ""}
            </article>
            <div class="supporting-stories">
              ${support.length ? support.map((item, index) => `
                <article class="support-story">
                  <p class="eyebrow">${escapeText(item.sector_slug)}</p>
                  <h3><a href="${articleUrl(item)}">${escapeText(item.headline)}</a></h3>
                  <div class="story-meta"><span>${escapeText(item.publisher_identity || "Publisher not recorded")}</span><time datetime="${escapeText(item.published_at)}">${escapeText(formatDate(item.published_at))}</time></div>
                  ${item.is_local_demo ? `<p class="demo-label">Local demo · Source date ${escapeText(item.source_publication_date_label || "Date unavailable")}</p>` : ""}
                </article>`).join("") : emptyState("No supporting stories yet", "New coverage appears here only after it has a persisted public publication.")}
            </div>
          </div>`
          : emptyState("No published stories yet", "The newsroom will feature coverage here after a genuine publication is recorded. Drafts and held articles remain private.")}
      </section>
      <section class="content sector-feature" aria-labelledby="sector-title">
        ${sectionHeading("Explore the sectors", "Follow coverage through the existing provisional taxonomy.", "SECTOR DESK")}
        <div class="sector-grid" id="home-sector-grid">
          ${priority.map((sector) => sectorTile(sector)).join("")}
        </div>
        <a class="text-link" href="/sectors">Explore all sectors <span aria-hidden="true">→</span></a>
      </section>
      <section class="content coverage-section" aria-labelledby="coverage-title">
        ${sectionHeading("Trending coverage", "Ranked by persisted published story volume—not readership or engagement data.", "THE COVERAGE INDEX")}
        ${popular.length
          ? `<div class="coverage-list">${popular.map((sector, index) => `
              <a class="coverage-row" href="${sectorHref(sector.slug)}">
                <span class="coverage-rank">${String(index + 1).padStart(2, "0")}</span>
                <span class="coverage-name">${escapeText(sector.name)}</span>
                <span class="coverage-count">${sector.published_count} ${sector.published_count === 1 ? "story" : "stories"}</span>
                <span aria-hidden="true">↗</span>
              </a>`).join("")}</div>`
          : emptyState("No published coverage to rank", "Sector volume appears when genuinely published articles are available.")}
      </section>
      <section class="content latest-section" aria-labelledby="latest-title">
        ${sectionHeading("Latest stories", "The newest published articles in the public archive.", "FROM THE NEWSROOM")}
        <div class="story-grid latest-grid" id="latest-stories">${latest.length
          ? latest.map(storyCard).join("")
          : emptyState(
            data.articles.length ? "You’re up to date" : "No published stories yet",
            data.articles.length
              ? "All currently published stories are featured above."
              : "Latest coverage will appear here after it has a persisted public publication.",
          )}</div>
        ${data.articles.length > 3
          ? renderLoadMore(data, "home-load-more")
          : (!data.articles.length ? "" : `<p class="result-count">${data.total} published ${data.total === 1 ? "story" : "stories"} in the archive</p>`)}
      </section>`;
    wireSearch();
    if (data.articles.length > 3) {
      wireLoadMore({ buttonId: "home-load-more", containerId: "latest-stories", initial: data });
    }
  };
  const sectorTile = (sector) => `
    <a class="sector-card" href="${sectorHref(sector.slug)}">
      <span class="sector-card-arrow" aria-hidden="true">↗</span>
      <strong>${escapeText(sector.name)}</strong>
      <span>${sector.published_count} published ${sector.published_count === 1 ? "story" : "stories"}</span>
    </a>`;
  const wireSearch = () => {
    document.querySelector("#search-form")?.addEventListener("submit", (event) => {
      event.preventDefault();
      const query = new FormData(event.currentTarget).get("q")?.toString().trim() || "";
      location.href = query ? `/?q=${encodeURIComponent(query)}` : "/";
    });
  };
  const wireLoadMore = ({ buttonId, containerId, initial, sector, query, startIndex = 0 }) => {
    const button = document.querySelector(`#${buttonId}`);
    if (!button) return;
    button.addEventListener("click", async () => {
      button.disabled = true;
      button.textContent = "Loading stories…";
      try {
        const offset = initial.offset + initial.articles.length;
        const next = await fetchStories({ sector, query, offset, limit: pageSize });
        document.querySelector(`#${containerId}`).insertAdjacentHTML(
          "beforeend",
          next.articles.map(storyCard).join(""),
        );
        initial.articles.push(...next.articles);
        initial.offset = next.offset;
        initial.total = next.total;
        initial.has_more = next.has_more;
        const wrapper = button.closest(".load-more-wrap");
        if (!next.has_more) {
          wrapper.outerHTML = `<p class="result-count">${next.total} published ${next.total === 1 ? "story" : "stories"}</p>`;
        } else {
          button.disabled = false;
          button.textContent = "Load more stories";
          const label = wrapper.querySelector(".muted");
          if (label) label.textContent = `Showing ${offset + next.articles.length} of ${next.total} published stories`;
        }
      } catch (error) {
        const wrapper = button.closest(".load-more-wrap");
        wrapper.insertAdjacentHTML("beforeend", `<p class="form-message" role="alert">${escapeText(error.message)}</p>`);
        button.disabled = false;
        button.textContent = "Try loading again";
      }
    });
  };
  const renderSectors = async () => {
    document.title = "Sectors — India Global News";
    const sectors = await getCatalogue();
    renderSectorNav(sectors);
    const prioritized = orderedPrimarySectors(sectors);
    const additional = sectors.filter((sector) => !prioritySectors.includes(sector.slug));
    main.innerHTML = `
      <section class="page-intro"><p class="eyebrow">SECTOR DESK</p><h1>Explore the coverage.</h1>
        <p>Each section shows only articles published with that persisted sector classification.</p></section>
      <section class="content">
        ${sectionHeading("Specialist sections", "Browse stories by their recorded publication sector.", "FIVE SECTOR ROOMS")}
        <div class="sector-grid sector-grid-primary">${prioritized.map(sectorTile).join("")}</div>
        ${additional.length ? `
          <div class="additional-sectors">
            ${sectionHeading("More sectors", "Other active sectors in the current provisional taxonomy.", "MORE SECTIONS")}
            <div class="sector-grid">${additional.map(sectorTile).join("")}</div>
          </div>` : ""}
      </section>`;
  };
  const renderSector = async (slug) => {
    const [sectors, data] = await Promise.all([
      getCatalogue(),
      fetchStories({ sector: slug, limit: pageSize }),
    ]);
    renderSectorNav(sectors);
    const sector = sectors.find((item) => item.slug === slug);
    if (!sector) {
      document.title = "Sector not found — India Global News";
      main.innerHTML = `<section class="content">${emptyState("Sector not found", "This sector is not part of the current active taxonomy.")}<p><a class="text-link" href="/sectors">Browse all sectors</a></p></section>`;
      return;
    }
    document.title = `${sector.name} — India Global News`;
    const stories = data.articles;
    const lead = stories[0];
    const others = stories.slice(1);
    main.innerHTML = `
      <section class="page-intro sector-page-intro">
        <a class="back-link" href="/sectors">← All sectors</a>
        <p class="eyebrow">SECTOR DESK · ${escapeText(sector.slug)}</p>
        <h1>${escapeText(sector.name)}</h1>
        <p>${escapeText(sector.definition || "Coverage classified to this sector in the persisted publication record.")}</p>
        <span class="taxonomy-note">Provisional taxonomy · ${escapeText(sector.taxonomy_version || "version not recorded")}</span>
      </section>
      <section class="content">
        ${lead
          ? `<article class="sector-lead">
              <p class="eyebrow">LATEST IN ${escapeText(sector.name)}</p>
              <h2><a href="${articleUrl(lead)}">${escapeText(lead.headline)}</a></h2>
              <div class="story-meta"><span>${escapeText(lead.publisher_identity || "Publisher not recorded")}</span><time datetime="${escapeText(lead.published_at)}">${escapeText(formatDate(lead.published_at))}</time></div>
              ${lead.is_local_demo ? `<p class="demo-label">Local demo article · Source date ${escapeText(lead.source_publication_date_label || "Date unavailable")}</p>` : ""}
            </article>`
          : emptyState(`No ${sector.name} stories yet`, "This section will list only genuinely published stories whose saved publication sector matches this section.")}
        ${sectionHeading("All published stories", `${data.total} matching ${data.total === 1 ? "publication" : "publications"}.`, "THE ARCHIVE")}
        <div class="story-grid" id="sector-stories">${others.map(storyCard).join("")}</div>
        ${data.has_more
          ? renderLoadMore(data, "sector-load-more")
          : (data.total > 1 ? `<p class="result-count">${data.total} published ${data.total === 1 ? "story" : "stories"}</p>` : "")}
      </section>`;
    if (data.has_more) {
      wireLoadMore({ buttonId: "sector-load-more", containerId: "sector-stories", initial: data, sector: slug });
    }
  };
  const signup = () => {
    document.title = "Join India Global News";
    main.innerHTML = `
      <section class="form-wrap auth-card">
        <p class="eyebrow">READER MEMBERSHIP · STEP 1 OF 2</p>
        <h1>Make room for better context.</h1>
        <p>Build a personal reading list around the sectors you follow. Reader accounts are for adults 18 and older; the self-declaration is not identity verification.</p>
        <form id="auth-form">
          <div class="field"><label for="signup-email">Email address</label><input id="signup-email" name="email" type="email" autocomplete="email" required maxlength="320"></div>
          <div class="field"><label for="signup-password">Password</label><input id="signup-password" name="password" type="password" autocomplete="new-password" minlength="12" maxlength="200" required><span class="field-help">Use at least 12 characters.</span></div>
          <label class="check-row"><input name="adult_declaration" type="checkbox" required><span>I declare that I am 18 years of age or older.</span></label>
          <button class="button" type="submit">Create reader account</button>
          <div class="form-message" role="status" aria-live="polite"></div>
        </form>
        <p class="auth-switch">Already a member? <a href="/login">Sign in</a></p>
      </section>`;
    document.querySelector("#auth-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      const message = document.querySelector(".form-message");
      const button = event.currentTarget.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const result = await api("/api/v1/reader/signup", {
          method: "POST",
          body: JSON.stringify({
            email: form.get("email"),
            password: form.get("password"),
            adult_declaration: form.get("adult_declaration") === "on",
          }),
        });
        sessionStorage.setItem(csrfKey, result.csrf_token);
        location.href = "/profile/preferences";
      } catch (error) {
        message.textContent = error.message;
        button.disabled = false;
      }
    });
  };
  const login = () => {
    document.title = "Sign in — India Global News";
    main.innerHTML = `
      <section class="form-wrap auth-card">
        <p class="eyebrow">READER MEMBERSHIP</p><h1>Welcome back.</h1>
        <p>Sign in to your private feed and saved sector preferences.</p>
        <form id="auth-form">
          <div class="field"><label for="login-email">Email address</label><input id="login-email" name="email" type="email" autocomplete="username" required maxlength="320"></div>
          <div class="field"><label for="login-password">Password</label><input id="login-password" name="password" type="password" autocomplete="current-password" required maxlength="200"></div>
          <button class="button" type="submit">Sign in</button><div class="form-message" role="status" aria-live="polite"></div>
        </form><p class="auth-switch">New to IGEN? <a href="/signup">Create an account</a></p>
      </section>`;
    document.querySelector("#auth-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      const message = document.querySelector(".form-message");
      const button = event.currentTarget.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const result = await api("/api/v1/reader/login", {
          method: "POST",
          body: JSON.stringify({ email: form.get("email"), password: form.get("password") }),
        });
        sessionStorage.setItem(csrfKey, result.csrf_token);
        location.href = "/feed";
      } catch (error) {
        message.textContent = error.message;
        button.disabled = false;
      }
    });
  };
  const getMe = async () => {
    const result = await api("/api/v1/reader/me");
    renderAuthenticatedNav(result);
    return result;
  };
  const preferences = async () => {
    document.title = "Your sector preferences — India Global News";
    const me = await getMe();
    const [catalogue, saved] = await Promise.all([
      api("/api/v1/reader/sectors"),
      api("/api/v1/reader/preferences"),
    ]);
    const unresolved = (saved.unresolved_sectors || []).length
      ? `<div class="notice notice-warning">Unresolved legacy preferences remain stored and were not converted: ${saved.unresolved_sectors.map((item) => `${escapeText(item.slug)} (${escapeText(item.status)})`).join(", ")}. Choose valid active sectors and save only if you intend to replace them.</div>`
      : "";
    main.innerHTML = `
      <section class="form-wrap preferences-card">
        <p class="eyebrow">${saved.sector_slugs.length ? "YOUR READER PROFILE" : "READER MEMBERSHIP · STEP 2 OF 2"}</p>
        <h1>Choose your coverage.</h1>
        <p>Signed in as <strong>${escapeText(me.email)}</strong>. Select the sectors you want in your personalized feed. You can change these choices at any time.</p>
        ${unresolved}
        <form id="preferences-form">
          <fieldset><legend class="sr-only">Choose sectors for your feed</legend>
            <div class="checkbox-grid">${catalogue.sectors.map((sector) => `
              <label class="checkbox-option">
                <input type="checkbox" value="${escapeText(sector.slug)}" ${saved.sector_slugs.includes(sector.slug) ? "checked" : ""}>
                <span><strong>${escapeText(sector.name)}</strong><small>${escapeText(sector.definition)}</small></span>
              </label>`).join("")}
            </div>
          </fieldset>
          <button class="button" type="submit">Save my sectors</button>
          <div class="form-message" role="status" aria-live="polite"></div>
        </form>
        <p class="auth-switch"><a href="/feed">Continue to my feed →</a></p>
      </section>`;
    document.querySelector("#preferences-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const slugs = [...event.currentTarget.querySelectorAll("input:checked")].map((input) => input.value);
      const message = event.currentTarget.querySelector(".form-message");
      const button = event.currentTarget.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        await api("/api/v1/reader/preferences", { method: "PUT", body: JSON.stringify({ sector_slugs: slugs }) });
        message.textContent = "Your preferences are saved.";
        message.classList.add("form-message-success");
      } catch (error) {
        message.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  };
  const readerFeed = async () => {
    document.title = "Your reading list — India Global News";
    const [me, data] = await Promise.all([getMe(), api("/api/v1/reader/feed")]);
    main.innerHTML = `
      <section class="page-intro"><p class="eyebrow">YOUR READER PROFILE</p><h1>Your reading list.</h1>
        <p>Personalized for ${escapeText(me.email)} from the sector preferences saved to your account.</p>
        <a class="button button-outline" href="/profile/preferences">Edit preferences</a></section>
      <section class="content">
        ${sectionHeading("Your feed", `Based on ${data.sector_slugs.length} selected ${data.sector_slugs.length === 1 ? "sector" : "sectors"}.`, "FOR YOU")}
        ${data.articles.length
          ? `<div class="story-grid feed-grid">${data.articles.map(storyCard).join("")}</div>`
          : emptyState(
            data.sector_slugs.length ? "No matching published stories yet" : "Choose sectors to personalize your feed",
            data.sector_slugs.length
              ? "Your preferences are saved. Stories will appear here only after publication and matching sector classification."
              : "Select one or more active sectors and save your preferences to start building your reading list.",
          )}
        ${!data.sector_slugs.length ? `<p><a class="button" href="/profile/preferences">Choose sectors</a></p>` : ""}
      </section>`;
  };
  const route = async () => {
    void getCatalogue().then(renderSectorNav).catch((error) => {
      const status = document.querySelector("#reader-status");
      if (status) status.textContent = `Sector navigation unavailable: ${error.message}`;
    });
    try {
      if (path === "/signup") return signup();
      if (path === "/login") return login();
      if (path === "/profile/preferences") return await preferences();
      if (path === "/feed") return await readerFeed();
      const sectorPath = path.match(/^\/sectors\/([^/]+)$/);
      if (sectorPath) return await renderSector(decodeURIComponent(sectorPath[1]));
      if (path === "/sectors") return await renderSectors();
      return await renderHome();
    } catch (error) {
      if ((path === "/feed" || path === "/profile/preferences")
        && (error.message.includes("Sign in to continue") || error.message.includes("Adult eligibility"))) {
        main.innerHTML = `
          <section class="form-wrap auth-card">
            ${emptyState("Sign in to continue", "Your feed and preferences are private to your reader account.")}
            <p><a class="button" href="/login">Sign in</a> <a class="text-link" href="/signup">Create an account</a></p>
          </section>`;
        return;
      }
      showError(error.message, () => { void route(); });
    }
  };
  route();
})();

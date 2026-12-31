(() => {
  const catalog = document.querySelector("[data-star-catalog]");
  if (!catalog || catalog.hasAttribute("data-star-enhanced")) return;
  catalog.setAttribute("data-star-enhanced", "");

  const form = catalog.querySelector("[data-star-form]");
  const search = form.elements.q;
  const project = form.elements.project;
  const unavailable = project.querySelector('option[value="!"]');
  const order = form.elements.sort;
  const activity = form.elements.activity;
  const facets = [...form.querySelectorAll("[data-star-facet]")];
  const drawer = form.querySelector("details");
  const title = catalog.querySelector("[data-star-title]");
  const mapLink = catalog.querySelector("[data-star-map-link]");
  const count = catalog.querySelector("[data-result-count]");
  let results = catalog.querySelector("[data-star-results]");
  let current = new URL(window.location.href);
  let searchEntry = false;
  let pending;
  let timer;

  function controlsURL() {
    const url = new URL(form.action);
    const values = new FormData(form);
    values.set("q", search.value.trim());
    // The document intentionally never echoes the name of an unavailable project.
    if (project.value === "!") {
      values.set("project", new URLSearchParams(window.location.search).get("project") || "!");
    }
    for (const [name, value] of values) {
      if (value) url.searchParams.append(name, value);
    }
    return url;
  }

  function restoreControls(url) {
    const params = url.searchParams;
    search.value = (params.get("q") || "").trim();
    const selectedOrder = params.get("sort");
    order.value = Array.from(order.options).some((option) => option.value === selectedOrder)
      ? selectedOrder : "";
    if (activity) activity.value = params.get("activity") === "weekly" ? "weekly" : "";
    project.value = (params.get("project") || "").trim().toLowerCase();
    unavailable.hidden = project.selectedIndex !== -1 && project.value !== "!";
    if (!unavailable.hidden) project.value = "!";
    for (const facet of facets) {
      facet.checked = params.getAll(facet.name).includes(facet.value);
    }
    if (facets.some((facet) => facet.checked)) drawer.open = true;
  }

  function restoreSelection() {
    const selected = history.state?.starListSelection;
    const row = selected
      ? [...results.querySelectorAll("[data-star-row]")]
        .find((link) => link.getAttribute("href") === selected)
      : results.querySelector("[data-star-selected]");
    if (!row) return;
    row.focus({ preventScroll: true });
    if (row.dataset.starName.includes("/")) {
      const url = new URL(mapLink.href);
      url.searchParams.set("selected", row.dataset.starName);
      mapLink.href = url;
    }
  }

  function updateMapLink(url) {
    if (!url || url.href === current.href) {
      mapLink.href = results.dataset.mapHref;
      return;
    }
    const mapURL = new URL(url);
    mapURL.searchParams.set("view", "map");
    mapLink.href = mapURL;
  }

  function cancelRefresh() {
    clearTimeout(timer);
    pending?.abort();
    results.removeAttribute("aria-busy");
  }

  function refresh(url, { typed = false, restore = false, delay = 0 } = {}) {
    cancelRefresh();
    updateMapLink(url);
    const refreshActivity = restore && results.hasAttribute("data-activity-response");
    if (refreshActivity) results.replaceChildren();
    if (!refreshActivity && url.href === current.href && url.href === window.location.href) {
      if (restore) restoreSelection();
      return;
    }
    const request = new AbortController();
    pending = request;
    timer = setTimeout(async () => {
      results.setAttribute("aria-busy", "true");
      try {
        const response = await fetch(url, {
          headers: { "HX-Request": "true" },
          cache: activity ? "no-store" : "default",
          signal: request.signal,
        });
        if (!response.ok) throw new Error("Unable to load Stars");
        const markup = await response.text();
        if (request.signal.aborted) return;
        const documentFragment = new DOMParser().parseFromString(markup, "text/html");
        const next = documentFragment.querySelector("[data-star-results]");
        if (!next) throw new Error("Missing Star results");
        if (!restore) {
          if (typed && searchEntry) history.replaceState(null, "", url);
          else history.pushState(null, "", url);
          searchEntry = typed && document.activeElement === search;
        }
        current = url;
        title.textContent = next.dataset.title;
        if (count.textContent !== next.dataset.count) count.textContent = next.dataset.count;
        results.replaceWith(next);
        results = next;
        updateMapLink();
        unavailable.hidden = project.value !== "!";
        if (restore) restoreSelection();
      } catch {
        if (request.signal.aborted) return;
        if (restore) window.location.reload();
        else window.location.assign(url);
      }
    }, delay);
  }

  search.addEventListener("blur", () => { searchEntry = false; });
  form.addEventListener("input", (event) => {
    if (event.target === search && !event.isComposing) {
      refresh(controlsURL(), { typed: true, delay: 220 });
    }
  });
  form.addEventListener("change", (event) => {
    if (event.target !== search) refresh(controlsURL());
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    refresh(controlsURL(), { typed: document.activeElement === search });
  });
  catalog.addEventListener("click", (event) => {
    const row = event.target.closest("[data-star-row]");
    if (row && !event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey) {
      history.replaceState({ ...history.state, starListSelection: row.getAttribute("href") }, "");
    }
  });
  window.addEventListener("popstate", () => {
    const url = new URL(window.location.href);
    if (!catalog.isConnected || url.pathname !== current.pathname ||
        url.searchParams.has("name") || url.searchParams.get("view") === "map") {
      return;
    }
    searchEntry = false;
    restoreControls(url);
    refresh(url, { restore: true });
  });
  if (window.location.hash === "#selected-star") restoreSelection();
  window.addEventListener("pagehide", () => {
    cancelRefresh();
    if (results.hasAttribute("data-activity-response")) results.replaceChildren();
  });
  window.addEventListener("pageshow", (event) => {
    const navigation = performance.getEntriesByType("navigation")[0];
    if (event.persisted || navigation?.type === "back_forward") {
      const url = new URL(window.location.href);
      restoreControls(url);
      if (event.persisted && results.hasAttribute("data-activity-response")) {
        refresh(url, { restore: true });
      } else {
        updateMapLink();
        restoreSelection();
      }
    }
  });
})();

(() => {
  const map = document.querySelector("[data-sky-map]");
  if (!map || map.hasAttribute("data-sky-enhanced")) return;
  map.setAttribute("data-sky-enhanced", "");

  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const announcement = map.querySelector("[data-sky-announcement]");
  const memories = new Map(Object.entries(history.state?.skySelections || {}));
  let results = map.querySelector("[data-sky-results]");
  let request;
  let wheelTotal = 0;
  let wheelStepped = false;
  let wheelTimer;
  let touch;

  function selectedURL(url) {
    const { skyCurrent, skySelection } = results.dataset;
    const exact = new URL(url);
    if (skyCurrent && skySelection) {
      exact.searchParams.set("sky", skyCurrent);
      exact.searchParams.set("selected", skySelection);
    }
    return exact;
  }

  function remember() {
    const { skyCurrent, skySelection } = results.dataset;
    if (skyCurrent && skySelection) memories.set(skyCurrent, skySelection);
    return Object.fromEntries(memories);
  }

  function installPanel() {
    const gesture = results.querySelector("[data-sky-gesture]");
    if (gesture) gesture.hidden = false;
    const rail = results.querySelector("[data-sky-rail]");
    const current = rail?.querySelector("[aria-current]");
    if (current) {
      const railRect = rail.getBoundingClientRect();
      const currentRect = current.getBoundingClientRect();
      if (currentRect.top < railRect.top || currentRect.bottom > railRect.bottom) {
        rail.scrollTop += currentRect.top - railRect.top;
      }
    }
  }

  function focusPanel(target) {
    if (!target) return;
    const control = results.querySelector(target) || results.querySelector("[data-sky-chart]");
    control?.focus({ preventScroll: true });
  }

  function clearActivity() {
    if (!results.hasAttribute("data-activity-response")) return;
    results.replaceChildren();
    announcement.textContent = "";
  }

  async function move(url, { project = false, replace = false, restore = false, focus } = {}) {
    const destination = new URL(url, window.location.href);
    const namespace = destination.searchParams.get("sky");
    if (project && memories.has(namespace)) {
      destination.searchParams.set("selected", memories.get(namespace));
    }
    request?.abort();
    const controller = new AbortController();
    request = controller;
    map.setAttribute("aria-busy", "true");
    if (restore) clearActivity();
    try {
      const response = await fetch(destination, {
        headers: { "HX-Request": "true" },
        cache: map.hasAttribute("hx-history") ? "no-store" : "default",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error("Unable to load the project sky");
      const markup = await response.text();
      if (controller.signal.aborted || !map.isConnected) return;
      const fragment = new DOMParser().parseFromString(markup, "text/html");
      const next = fragment.querySelector("[data-sky-results]");
      if (!next) throw new Error("Missing project sky");
      const direction = Number(next.dataset.skyIndex) - Number(results.dataset.skyIndex);
      if (direction && !reducedMotion.matches) next.dataset.skyDirection = direction > 0 ? "next" : "previous";
      results.replaceWith(next);
      results = next;
      const exact = selectedURL(destination);
      const skySelections = remember();
      if (restore || replace) history.replaceState({ ...history.state, skySelections }, "", exact);
      else history.pushState({ skySelections }, "", exact);
      installPanel();
      focusPanel(focus);
      announcement.textContent = results.dataset.skySelection
        ? `Project ${results.dataset.skyCurrent}. Selected ${results.dataset.skySelection}.`
        : "No Stars to display.";
    } catch {
      if (controller.signal.aborted) return;
      if (restore) window.location.reload();
      else window.location.assign(destination);
    } finally {
      if (request === controller) {
        map.removeAttribute("aria-busy");
        request = undefined;
      }
    }
  }

  const stepSelector = (direction) => `[data-sky-project-step="${direction}"]`;
  const projectStep = (direction) => results.querySelector(stepSelector(direction));

  map.addEventListener("click", (event) => {
    const link = event.target.closest("a");
    if (!link || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (link.hasAttribute("data-sky-open")) {
      history.replaceState({ ...history.state, skyOpenFocus: true }, "");
      return;
    }
    if (link.hasAttribute("data-sky-project")) {
      event.preventDefault();
      if (!link.hasAttribute("aria-current")) {
        move(link.href, { project: true, focus: "[data-sky-project][aria-current]" });
      }
    } else if (link.dataset.skyProjectStep) {
      event.preventDefault();
      move(link.href, { project: true, focus: stepSelector(link.dataset.skyProjectStep) });
    } else if (link.dataset.skyOrbitStep) {
      event.preventDefault();
      move(link.href, { focus: `[data-sky-orbit-step="${link.dataset.skyOrbitStep}"]` });
    } else if (link.matches("[data-sky-planet], [data-sky-preview-link]")) {
      event.preventDefault();
      if (!link.hasAttribute("aria-current")) {
        const focus = link.hasAttribute("data-sky-planet")
          ? "[data-sky-planet][aria-current]"
          : "[data-sky-preview-link][aria-current]";
        move(link.getAttribute("href"), { replace: true, focus });
      }
    }
  });

  function jump(form) {
    if (form.elements.sky.value === results.dataset.skyCurrent) return;
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form));
    move(url, { project: true, focus: "[data-sky-jump] select" });
  }

  function changePresentation(form, control) {
    const url = new URL(form.action);
    for (const [name, value] of new FormData(form)) {
      if (value) url.searchParams.append(name, value);
    }
    move(url, { focus: `[data-sky-activity] select[name="${control.name}"]` });
  }

  map.addEventListener("submit", (event) => {
    if (event.target.matches("[data-sky-activity]")) {
      event.preventDefault();
      changePresentation(event.target, event.target.elements.activity);
      return;
    }
    if (!event.target.matches("[data-sky-jump]")) return;
    event.preventDefault();
    jump(event.target);
  });

  map.addEventListener("change", (event) => {
    const activityForm = event.target.closest("[data-sky-activity]");
    if (activityForm) {
      changePresentation(activityForm, event.target);
      return;
    }
    const form = event.target.closest("[data-sky-jump]");
    if (form) jump(form);
  });

  map.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        event.target.closest("form")) return;
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    const step = projectStep(event.key === "ArrowDown" ? "next" : "previous");
    if (!step) return;
    event.preventDefault();
    if (!request && !event.repeat) move(step.href, { project: true, focus: "[data-sky-chart]" });
  });

  map.addEventListener("wheel", (event) => {
    if (!event.target.closest("[data-sky-chart]") || event.ctrlKey ||
        Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
    const step = projectStep(event.deltaY > 0 ? "next" : "previous");
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(() => { wheelTotal = 0; wheelStepped = false; }, 180);
    if (!step) return;
    event.preventDefault();
    if (wheelStepped || request) return;
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? innerHeight : 1;
    wheelTotal += event.deltaY * unit;
    if (Math.abs(wheelTotal) >= 40) {
      wheelStepped = true;
      move(step.href, { project: true, focus: "[data-sky-chart]" });
    }
  }, { passive: false });

  map.addEventListener("touchstart", (event) => {
    touch = undefined;
    if (event.touches.length !== 1 || !event.target.closest("[data-sky-chart]")) return;
    const { clientX, clientY } = event.touches[0];
    touch = { x: clientX, y: clientY };
  }, { passive: true });

  map.addEventListener("touchmove", (event) => {
    if (!touch || event.touches.length !== 1) return;
    const { clientX, clientY } = event.touches[0];
    const delta = touch.y - clientY;
    touch.step = Math.abs(delta) > Math.abs(clientX - touch.x) &&
      projectStep(delta > 0 ? "next" : "previous");
    if (!touch.step || !event.cancelable) return;
    event.preventDefault();
    touch.travel = Math.abs(delta) >= 38;
  }, { passive: false });

  map.addEventListener("touchend", () => {
    if (touch?.step && touch.travel && !request) {
      move(touch.step.href, { project: true, focus: "[data-sky-chart]" });
    }
    touch = undefined;
  });

  map.addEventListener("touchcancel", () => { touch = undefined; });

  window.addEventListener("popstate", () => {
    const url = new URL(window.location.href);
    if (map.isConnected && url.pathname === "/stars" && url.searchParams.get("view") === "map") {
      move(url, { restore: true, focus: "[data-sky-chart]" });
    }
  });
  window.addEventListener("pagehide", () => {
    request?.abort();
    map.removeAttribute("aria-busy");
    clearActivity();
    clearTimeout(wheelTimer);
    wheelTotal = 0;
    wheelStepped = false;
    touch = undefined;
  });

  function focusOpen() {
    if (history.state?.skyOpenFocus) {
      focusPanel("[data-sky-open]");
      history.replaceState({ ...history.state, skyOpenFocus: false }, "");
    }
  }

  window.addEventListener("pageshow", (event) => {
    if (event.persisted && results.hasAttribute("data-activity-response")) {
      const focus = history.state?.skyOpenFocus ? "[data-sky-open]" : undefined;
      move(location.href, { restore: true, focus });
    } else if (event.persisted) {
      focusOpen();
    }
  });
  history.replaceState({ ...history.state, skySelections: remember() }, "", selectedURL(location.href));
  installPanel();
  focusOpen();
})();

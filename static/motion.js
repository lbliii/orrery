/* Orrery mock motion — interaction-first, not load theater */

(function () {
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
  const root = document.documentElement;

  function syncMotionPref() {
    root.dataset.motion = reduce.matches ? "reduce" : "full";
  }
  syncMotionPref();
  reduce.addEventListener("change", syncMotionPref);

  function prefersReduce() {
    return reduce.matches;
  }

  function settleDigest(el, finalText, ms) {
    if (!el || prefersReduce()) {
      if (el) el.textContent = finalText;
      return;
    }
    const chars = "0123456789abcdef";
    const prefix = finalText.startsWith("sha256:") ? "sha256:" : "";
    const body = finalText.slice(prefix.length);
    const start = performance.now();
    function frame(now) {
      const t = Math.min(1, (now - start) / ms);
      if (t < 0.75) {
        let out = prefix;
        for (let i = 0; i < body.length; i++) {
          out += body[i] === "…" || body[i] === "." ? body[i] : chars[(Math.random() * 16) | 0];
        }
        el.textContent = out;
        requestAnimationFrame(frame);
      } else {
        el.textContent = finalText;
        el.classList.add("value-settled");
      }
    }
    requestAnimationFrame(frame);
  }

  function tokenMs(name, fallback) {
    const raw = getComputedStyle(root).getPropertyValue(name).trim();
    const ms = parseFloat(raw);
    return Number.isFinite(ms) ? ms : fallback;
  }

  function settleMs() {
    return tokenMs("--settle", 280);
  }

  function flashMs() {
    return tokenMs("--flash", 180);
  }

  /** Resolve: settle the server-matched digest after a real GET. */
  function initMatchedDigest() {
    const digest = document.querySelector("[data-resolve-matched] [data-digest]");
    if (digest?.dataset.final) settleDigest(digest, digest.dataset.final, settleMs());
  }

  /** Constellation: quick staggered reveal only when the chart enters view. */
  function initConstellation() {
    const stage = document.querySelector("[data-constellation]");
    if (!stage) return;

    if (prefersReduce()) {
      stage.classList.add("is-revealed", "is-static");
      return;
    }

    const reveal = () => stage.classList.add("is-revealed");

    if ("IntersectionObserver" in window) {
      const io = new IntersectionObserver(
        (entries) => {
          if (entries.some((e) => e.isIntersecting)) {
            reveal();
            io.disconnect();
          }
        },
        { threshold: 0.25 },
      );
      io.observe(stage);
    } else {
      requestAnimationFrame(reveal);
    }
  }

  /** Copy MCP URL from star manifest (issue #25). Copied beat uses --flash. */
  function initCopyMcp() {
    document.querySelectorAll("[data-copy-mcp]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const url = btn.getAttribute("data-mcp-url");
        if (!url) return;
        try {
          await navigator.clipboard.writeText(url);
          const prev = btn.textContent;
          btn.textContent = "Copied";
          btn.classList.add("is-copied");
          if (!prefersReduce() && typeof navigator.vibrate === "function") {
            navigator.vibrate(12);
          }
          window.setTimeout(() => {
            btn.textContent = prev;
            btn.classList.remove("is-copied");
          }, flashMs());
        } catch {
          btn.textContent = "Copy failed";
        }
      });
    });
  }

  function selectPlanet(dial, planet) {
    if (planet.closest("[data-dial-group][hidden]")) return;
    const reading = document.getElementById(`dial-reading-${planet.dataset.dialPlanet}`);
    if (!dial.contains(reading) || reading.hasAttribute("data-current")) return;

    dial.querySelector(".dial-reading[data-current]")?.removeAttribute("data-current");
    dial.querySelector(".dial-planet[aria-current]")?.removeAttribute("aria-current");
    reading.setAttribute("data-current", "");
    planet.setAttribute("aria-current", "true");
  }

  function turnDial(dial, step) {
    const groups = Array.from(dial.querySelectorAll("[data-dial-group]"));
    const current = groups.findIndex((group) => !group.hasAttribute("hidden"));
    const next = (current + step + groups.length) % groups.length;
    groups[current].setAttribute("hidden", "");
    groups[next].removeAttribute("hidden");
    const planet = groups[next].querySelector(".dial-planet");
    selectPlanet(dial, planet);
    dial.querySelector("[data-dial-count]").textContent = `${next + 1} / ${groups.length}`;
  }

  document.addEventListener("focusin", (event) => {
    const planet = event.target.closest(".dial-planet");
    if (planet) selectPlanet(planet.closest("[data-star-dial]"), planet);
  });

  document.addEventListener("click", (event) => {
    const dial = event.target.closest("[data-star-dial]");
    if (!dial) return;
    const planet = event.target.closest(".dial-planet");
    if (planet) {
      event.preventDefault();
      selectPlanet(dial, planet);
      if (event.detail === 0) dial.querySelector(".dial-reading[data-current] a")?.focus();
    }
    const turn = event.target.closest("[data-dial-step]");
    if (turn) turnDial(dial, Number(turn.dataset.dialStep));
  });

  let dialTouch;
  document.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary || event.pointerType !== "touch") return;
    const dial = event.target.closest(".dial-chart")?.closest("[data-star-dial]");
    if (!dial?.querySelector("[data-dial-pagination]")) return;
    dialTouch = { dial, id: event.pointerId, x: event.clientX, y: event.clientY };
  });

  document.addEventListener("pointercancel", (event) => {
    if (dialTouch?.id === event.pointerId) dialTouch = undefined;
  });

  document.addEventListener("pointerup", (event) => {
    if (dialTouch?.id !== event.pointerId) return;
    const { dial, x, y } = dialTouch;
    dialTouch = undefined;
    const dx = event.clientX - x;
    const dy = event.clientY - y;
    if (dial.isConnected && Math.abs(dx) > Math.max(48, Math.abs(dy) * 1.4)) {
      turnDial(dial, dx < 0 ? 1 : -1);
    }
  });

  function initDial() {
    const dial = document.querySelector("[data-star-dial]");
    if (!dial || dial.hasAttribute("data-dial-ready")) return;
    const pagination = dial.querySelector("[data-dial-pagination]");
    if (pagination) pagination.hidden = false;
    const planet = Array.from(dial.querySelectorAll("[data-dial-group]:not([hidden]) a"))
      .find((link) => link.getAttribute("href") === location.hash);
    if (planet) selectPlanet(dial, planet);
    dial.setAttribute("data-dial-ready", "");
  }

  const observedFeeds = new WeakSet();

  /** Arrive: new feed rows get a one-shot class; do not re-animate the list. */
  function initFeedArrive() {
    const activity = document.querySelector(".activity");
    if (!activity || observedFeeds.has(activity)) return;
    observedFeeds.add(activity);

    const oneShot = (el) => {
      if (!(el instanceof Element) || !el.classList.contains("activity-item")) {
        return;
      }
      if (prefersReduce()) {
        el.classList.remove("is-arriving");
        return;
      }
      el.classList.add("is-arriving");
      el.addEventListener(
        "animationend",
        () => el.classList.remove("is-arriving"),
        { once: true },
      );
    };

    activity.querySelectorAll(".activity-item").forEach((el) => {
      el.classList.remove("is-arriving");
    });

    const mo = new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const n of m.addedNodes) {
          if (n.nodeType !== 1) continue;
          if (n.classList?.contains("activity-item")) oneShot(n);
          n.querySelectorAll?.(".activity-item").forEach(oneShot);
        }
      }
    });
    mo.observe(activity, { childList: true, subtree: true });
  }

  // Delegate so the disclosure also works after Plume refreshes the nav.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    const disclosure = document.querySelector(".nav-dropdown[open]");
    if (!disclosure) return;
    const focusInside = disclosure.contains(document.activeElement);
    disclosure.open = false;
    if (focusInside) {
      event.preventDefault();
      disclosure.querySelector("summary").focus();
    }
  }, true);

  for (const eventName of ["click", "focusin"]) {
    document.addEventListener(eventName, (event) => {
      const disclosure = document.querySelector(".nav-dropdown[open]");
      if (disclosure && !disclosure.contains(event.target)) disclosure.open = false;
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initMatchedDigest();
    initConstellation();
    initCopyMcp();
    initDial();
    initFeedArrive();
  });

  for (const event of ["htmx:load", "htmx:historyRestore"]) {
    document.addEventListener(event, () => {
      initDial();
      initFeedArrive();
    });
  }
})();

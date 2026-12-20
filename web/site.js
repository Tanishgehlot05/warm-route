/* Public page: live shelter map and the DUSIB data line. */
(function () {
  "use strict";
  const M = window.WRMap;
  const esc = M.esc;

  async function getJSON(path) {
    const r = await fetch(path, { credentials: "same-origin" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  function tonightLine(sum) {
    const src = sum.source;
    const el = document.getElementById("tonight-line");
    if (src.stale) {
      el.innerHTML = '<span class="warn">Bed numbers are not shown right now.</span> ' + esc(src.staleReason) +
        ". Shelters are still asked in order of driving time, and each operator confirms beds directly.";
    } else {
      el.innerHTML = (src.replay ? "<strong>Demo:</strong> replaying a saved copy of the real report. " : "") + "DUSIB occupancy report (" + esc(M.fmtNight(src.latestNight)) + "): <strong>" +
        sum.sheltersWithFreeBeds + " shelters reported free beds</strong>, " + sum.sheltersFull + " were full or over capacity, " +
        sum.sheltersUnknown + " have no count. Report read " + esc(M.ago(src.lastSuccessAt)) + ".";
    }
    const facts = document.getElementById("source-facts");
    const rows = [
      ["Shelters in the DUSIB list", sum.shelters],
      ["Shelters on the map", sum.located],
      ["Shelters with an operator on WarmRoute", sum.sheltersWithOperator],
      ["Rescues completed", sum.rescuesCompleted],
    ];
    facts.innerHTML = rows.map(([k, v]) => "<div><dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd></div>").join("");
  }

  // The first thing on the page: what DUSIB reported for its last counted night, computed by the
  // server from the stored report. Nothing here is typed in by hand.
  function liveFact(sum) {
    const el = document.getElementById("live-fact");
    if (!el) return;
    const n = sum.lastNight, src = sum.source;
    const fmt = (x) => Number(x).toLocaleString("en-IN");
    if (src.stale || !n) {
      el.textContent = "Bed counts are hidden right now: " + (src.staleReason || "no recent DUSIB report") +
        ". Shelters still confirm beds directly.";
      el.classList.add("stale");
      return;
    }
    const night = new Date(n.night + "T12:00:00+05:30").toLocaleDateString("en-IN", { day: "numeric", month: "short", timeZone: "Asia/Kolkata" });
    el.innerHTML = '<strong class="fact-number">' + esc(fmt(n.emptyBeds)) + " empty beds</strong> in Delhi’s night shelters on " + esc(night) +
      ", while " + esc(fmt(n.people)) + " people slept in " + esc(fmt(n.shelters)) + " shelters" +
      (n.overCapacity ? " and " + esc(fmt(n.overCapacity)) + " shelters were over capacity" : "") +
      '. <span class="fact-source">DUSIB occupancy report' + (src.replay ? ", replayed in the demo" : "") + ". " +
      esc(fmt(n.beds)) + " beds in total.</span>";
  }

  async function init() {
    let cfg = null;
    try { cfg = await getJSON("/api/config"); } catch (e) { /* map still works with defaults */ }
    const routing = cfg && cfg.routing && cfg.routing.available ? cfg.routing.label : null;
    document.querySelectorAll(".routing-name").forEach((el) => { if (routing) el.textContent = routing; });
    const credit = document.getElementById("routing-credit");
    if (credit) credit.textContent = routing ? "Routes: " + routing + "." : "Road routing is not set up on this server; distances are straight-line estimates.";
    // "Try the demo" points at DEMO_URL when it is set, else at /demo on a server in demo mode.
    const link = document.querySelector(".demo-link");
    if (link && cfg && cfg.demoUrl) { link.href = cfg.demoUrl; link.hidden = false; }
    // In demo mode "/" is the gateway page, so the logo leads back to this landing page instead.
    if (cfg && cfg.demoMode) document.querySelectorAll("a.brand").forEach((a) => { a.href = "/home"; });
    const map = M.makeMap(document.getElementById("hero-map"), cfg, { zoom: 11, scrollWheelZoom: false });
    try {
      const [sum, data] = await Promise.all([getJSON("/api/public/summary"), getJSON("/api/shelters")]);
      tonightLine(sum);
      liveFact(sum);
      const entries = data.shelters.flatMap((s) => {
        if (!Number.isFinite(s.lat) || !Number.isFinite(s.lng)) return [];
        const a = s.availability || {};
        const status = !sum.source.stale && ["available", "full"].includes(a.status) ? a.status : "unknown";
        const point = [s.lat, s.lng];
        const marker = L.marker(point, { icon: M.lampIcon(status, status === "available" ? 16 : 12), title: s.name, alt: s.name });
        const line = status === "available" ? (a.reason || "Beds reported free") + " (estimate)" :
          status === "full" ? (a.reason || "Reported full") : "No current count";
        marker.bindPopup('<div class="lamp-popup"><strong>' + esc(s.name) + "</strong>NS " + esc(s.id) + " · " + esc(s.capacity) +
          " capacity" + (s.purpose ? " · " + esc(s.purpose) : "") + "<br>" + esc(line) + "</div>");
        return [{ marker, status, point }];
      });
      const buttons = Array.from(document.querySelectorAll("[data-map-status]"));
      const result = document.getElementById("map-result");
      const reset = document.getElementById("map-reset");
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
      let active = "all";
      function refresh(animate) {
        map.closePopup();
        const pts = [];
        for (const {marker, status, point} of entries) {
          if (active === "all" || active === status) {
            marker.addTo(map);
            pts.push(point);
          } else marker.remove();
        }
        for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.mapStatus === active));
        result.textContent = pts.length ? pts.length + (pts.length === 1 ? " shelter on map" : " shelters on map") :
          "No shelters on the map for this filter.";
        if (pts.length) map.fitBounds(pts, { padding:[26,26], maxZoom:13, animate:animate && !reduced.matches, duration:.3 });
      }
      for (const button of buttons) {
        button.disabled = false;
        button.addEventListener("click", () => { active = button.dataset.mapStatus; refresh(true); });
      }
      reset.disabled = false;
      reset.addEventListener("click", () => refresh(true));
      refresh(false);
    } catch (e) {
      document.getElementById("tonight-line").textContent = "Shelter data could not be loaded. Try refreshing, or call the DUSIB shelter helpline at 14461.";
      document.getElementById("map-result").textContent = "Shelter locations are unavailable right now.";
    }
  }

  function revealLinkedSection() {
    const target = document.getElementById(location.hash.slice(1));
    if (target) {
      const details = target.querySelector(".service-detail");
      if (details) details.open = true;
    }
  }
  window.addEventListener("hashchange", revealLinkedSection);
  revealLinkedSection();
  init();

  // Close the sign-in menu on an outside click or Escape.
  const menu = document.querySelector(".signin-menu");
  if (menu) {
    document.addEventListener("click", (e) => { if (menu.open && !menu.contains(e.target)) menu.open = false; });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && menu.open) { menu.open = false; menu.querySelector("summary").focus(); } });
  }
})();

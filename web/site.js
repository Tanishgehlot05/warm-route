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
      el.innerHTML = "DUSIB counted last night (" + esc(M.fmtNight(src.latestNight)) + "): <strong>" +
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

  async function init() {
    let cfg = null;
    try { cfg = await getJSON("/api/config"); } catch (e) { /* map still works with defaults */ }
    const map = M.makeMap(document.getElementById("hero-map"), cfg, { zoom: 11, scrollWheelZoom: false });
    try {
      const [sum, data] = await Promise.all([getJSON("/api/public/summary"), getJSON("/api/shelters")]);
      tonightLine(sum);
      const pts = [];
      data.shelters.forEach((s) => {
        if (s.lat == null) return;
        const a = s.availability || {};
        const status = a.status || "unknown";
        const m = L.marker([s.lat, s.lng], { icon: M.lampIcon(status, status === "available" ? 16 : 12), keyboard: false });
        let line;
        if (status === "available") line = a.reason + " (estimate)";
        else if (status === "full") line = a.reason;
        else line = a.reason || "No current count";
        m.bindPopup('<div class="lamp-popup"><strong>' + esc(s.name) + "</strong>NS " + esc(s.id) + " · " + esc(s.capacity) +
          " beds" + (s.purpose ? " · " + esc(s.purpose) : "") + "<br>" + esc(line) + "</div>");
        m.addTo(map);
        pts.push([s.lat, s.lng]);
      });
      if (pts.length) map.fitBounds(pts, { padding: [24, 24], maxZoom: 12 });
    } catch (e) {
      document.getElementById("tonight-line").textContent = "Shelter data could not be loaded. Try refreshing the page.";
    }
  }

  init();
})();

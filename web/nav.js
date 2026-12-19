/* Turn-by-turn directions on the rescue page, for whoever takes the person to the shelter.
   Shows the next turn and the distance to it, the distance and time left, every step,
   and the route on the map; the person picks bike, car, bus or walking. Directions come
   from the server (/api/requests/{id}/directions), which keeps any routing key private.
   As the phone moves, progress is measured along the route; leaving the route by more
   than ~60 m asks for a new one. */
(function () {
  "use strict";
  const M = window.WRMap;
  const esc = M.esc;

  const MODES = [
    ["bike", "Bike", "Motorbike or scooter"],
    ["car", "Car", "Car, auto or e-rickshaw"],
    ["bus", "Bus", "Bus or metro"],
    ["walk", "Walk", "On foot"],
  ];
  const OFF_ROUTE_M = 60;
  const REFETCH_MS = 15000;

  // ---------------------------------------------------------------- geometry
  const R = 6371000, RAD = Math.PI / 180;
  function dist(a, b) {
    const x = Math.sin((b[0] - a[0]) * RAD / 2) ** 2 + Math.cos(a[0] * RAD) * Math.cos(b[0] * RAD) * Math.sin((b[1] - a[1]) * RAD / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(x));
  }
  function cumulative(path) {
    const c = [0];
    for (let i = 1; i < path.length; i += 1) c.push(c[i - 1] + dist(path[i - 1], path[i]));
    return c;
  }
  // Nearest point on the route: which segment, how far along it, and how far off the route.
  function project(path, cum, p) {
    let best = { i: 0, along: 0, off: Infinity };
    const kx = Math.cos(p[0] * RAD) * R * RAD, ky = R * RAD;
    for (let i = 0; i < path.length - 1; i += 1) {
      const ax = (path[i][1] - p[1]) * kx, ay = (path[i][0] - p[0]) * ky;
      const bx = (path[i + 1][1] - p[1]) * kx, by = (path[i + 1][0] - p[0]) * ky;
      const dx = bx - ax, dy = by - ay, len2 = dx * dx + dy * dy;
      let t = len2 ? -(ax * dx + ay * dy) / len2 : 0;
      t = Math.max(0, Math.min(1, t));
      const ex = ax + t * dx, ey = ay + t * dy;
      const off = Math.sqrt(ex * ex + ey * ey);
      if (off < best.off) best = { i, along: cum[i] + t * (cum[i + 1] - cum[i]), off };
    }
    if (path.length === 1) best = { i: 0, along: 0, off: dist(path[0], p) };
    return best;
  }

  // ---------------------------------------------------------------- icons
  const ARROW = '<path d="M12 20V5M6 11l6-6 6 6" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>';
  const TURN = '<path d="M7 21v-8a4 4 0 0 1 4-4h8M15 5l4 4-4 4" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>';
  function icon(m) {
    let body = ARROW, tf = "";
    switch (m) {
      case "right": body = TURN; break;
      case "left": body = TURN; tf = "scale(-1 1) translate(-24 0)"; break;
      case "slight-right": tf = "rotate(40 12 12)"; break;
      case "slight-left": tf = "rotate(-40 12 12)"; break;
      case "sharp-right": tf = "rotate(130 12 12)"; break;
      case "sharp-left": tf = "rotate(-130 12 12)"; break;
      case "uturn": body = '<path d="M8 21V10a4 4 0 0 1 8 0v4M12 11l4 4 4-4" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>'; tf = "scale(-1 1) translate(-24 0)"; break;
      case "roundabout": body = '<circle cx="12" cy="10" r="4" fill="none" stroke="currentColor" stroke-width="2.4"/><path d="M12 21v-7M16 10h5M18 7l3 3-3 3" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'; break;
      case "arrive": body = '<path d="M12 22s7-6.2 7-12a7 7 0 1 0-14 0c0 5.8 7 12 7 12z" fill="none" stroke="currentColor" stroke-width="2.4"/><circle cx="12" cy="10" r="2.6" fill="currentColor"/>'; break;
      case "transit": body = '<rect x="5" y="3" width="14" height="15" rx="3" fill="none" stroke="currentColor" stroke-width="2.4"/><path d="M5 11h14M8 21l1.5-3M16 21l-1.5-3" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/><circle cx="9" cy="14.5" r="1.2" fill="currentColor"/><circle cx="15" cy="14.5" r="1.2" fill="currentColor"/>'; break;
      default: break;
    }
    return '<svg viewBox="0 0 24 24" width="100%" height="100%" aria-hidden="true"><g' + (tf ? ' transform="' + tf + '"' : "") + ">" + body + "</g></svg>";
  }

  function fmtDist(m) {
    if (m == null) return "";
    if (m < 50) return "Now";
    if (m < 1000) return (Math.round(m / 10) * 10) + " m";
    return (m / 1000).toFixed(m < 10000 ? 1 : 0) + " km";
  }
  function fmtDur(s) {
    if (s == null) return "";
    const min = Math.max(1, Math.round(s / 60));
    return min < 60 ? min + " min" : Math.floor(min / 60) + " h " + (min % 60) + " min";
  }
  function clock(sFromNow) {
    return new Date(Date.now() + sFromNow * 1000).toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" });
  }
  function transitLine(t) {
    return "Take " + esc(t.vehicle ? t.vehicle.toLowerCase() : "bus") + " " + (t.line ? "<b class=\"nav-line\">" + esc(t.line) + "</b> " : "") +
      (t.headsign ? "towards " + esc(t.headsign) + " " : "") + (t.from ? "from " + esc(t.from) : "") +
      (t.to ? ", get off at " + esc(t.to) : "") + (t.stops ? " (" + esc(t.stops) + " stops)" : "") + (t.departs ? ". Leaves " + esc(t.departs) : "");
  }

  function defaultMode(me) {
    const saved = localStorage.getItem("wr-nav-mode");
    if (saved && MODES.some((m) => m[0] === saved)) return saved;
    const v = (me && me.vehicle || "").toLowerCase();
    if (/bike|scooter|motor|two/.test(v)) return "bike";
    if (/car|auto|rickshaw|van|cab|taxi/.test(v)) return "car";
    return me && me.transportOptIn ? "car" : "walk";
  }

  // ---------------------------------------------------------------- one directions panel
  function create(opts) {
    const st = {
      rid: opts.rid, el: opts.container, key: null, mode: defaultMode(opts.me), data: null, cum: null,
      pos: null, watch: null, fetching: false, lastFetch: 0, error: null, layer: null, you: null, enabled: false,
    };

    function layer() {
      const map = opts.getMap();
      if (!map) return null;
      if (!st.layer || st.layerMap !== map) { st.layer = L.layerGroup().addTo(map); st.layerMap = map; st.you = null; }
      return st.layer;
    }

    function drawRoute() {
      const g = layer();
      if (!g) return;
      g.clearLayers(); st.you = null;
      if (!st.data || !st.data.path || st.data.path.length < 2) return;
      const dash = st.data.estimate ? "8 10" : null;
      L.polyline(st.data.path, { color: "#0b1f3a", weight: 10, opacity: 0.55, dashArray: dash }).addTo(g);
      L.polyline(st.data.path, { color: "#3d8bfd", weight: 6, dashArray: dash }).addTo(g);
      st.data.steps.forEach((s) => {
        if (s.at && s.at[0] != null && s.maneuver !== "depart" && s.maneuver !== "arrive") {
          L.circleMarker(s.at, { radius: 4, color: "#0b1f3a", weight: 2, fillColor: "#fff", fillOpacity: 1 }).addTo(g);
        }
      });
      const map = opts.getMap();
      if (map && !st.fitted) { map.fitBounds(st.data.path, { padding: [40, 40], maxZoom: 17, animate: false }); st.fitted = true; }
      drawYou();
    }

    function drawYou() {
      const g = layer();
      if (!g || !st.pos) return;
      if (!st.you) {
        st.you = L.circleMarker(st.pos, { radius: 9, color: "#fff", weight: 3, fillColor: "#3d8bfd", fillOpacity: 1 }).addTo(g).bindTooltip("You");
      } else st.you.setLatLng(st.pos);
    }

    async function fetchRoute() {
      if (st.fetching) return;
      st.fetching = true; st.lastFetch = Date.now();
      const q = "mode=" + st.mode + (st.pos ? "&lat=" + st.pos[0].toFixed(6) + "&lng=" + st.pos[1].toFixed(6) : "");
      try {
        const d = await opts.api("GET", "/api/requests/" + st.rid + "/directions?" + q);
        st.data = d; st.cum = cumulative(d.path); st.error = null; st.fitted = false;
        drawRoute();
      } catch (e) {
        st.error = e.message;
      } finally {
        st.fetching = false;
        render();
      }
    }

    function progress() {
      const d = st.data;
      if (!d) return null;
      const total = st.cum[st.cum.length - 1] || 0;
      let along = 0, off = 0, seg = 0;
      if (st.pos && d.path.length > 1) {
        const p = project(d.path, st.cum, st.pos);
        along = p.along; off = p.off; seg = p.i;
      }
      const leftM = d.estimate && st.pos ? dist(st.pos, d.path[d.path.length - 1]) * 1.35 : Math.max(0, total - along) * (d.distanceM / (total || 1));
      let cur = 0;
      d.steps.forEach((s, k) => { if (s.startIndex <= seg) cur = k; });
      if (d.steps[cur] && d.steps[cur].maneuver === "arrive" && cur > 0) cur -= 1;
      const next = d.steps[cur + 1] || d.steps[cur];
      const toNext = next ? Math.max(0, st.cum[Math.min(next.startIndex, st.cum.length - 1)] - along) : leftM;
      const share = d.distanceM ? leftM / d.distanceM : 1;
      return { leftM, leftS: (d.durationS || 0) * Math.min(1, share), off, cur, next, toNext };
    }

    function onFix(p) {
      st.pos = [p.coords.latitude, p.coords.longitude];
      drawYou();
      if (!st.data && !st.fetching) { fetchRoute(); return; }
      const pr = progress();
      if (pr && st.data && !st.data.estimate && pr.off > OFF_ROUTE_M && Date.now() - st.lastFetch > REFETCH_MS) fetchRoute();
      else render();
    }

    function watch() {
      if (st.watch !== null || !navigator.geolocation) return;
      st.watch = navigator.geolocation.watchPosition(onFix, () => { /* directions still work from the last known point */ },
        { enableHighAccuracy: true, maximumAge: 5000, timeout: 30000 });
    }
    function unwatch() {
      if (st.watch !== null && navigator.geolocation) navigator.geolocation.clearWatch(st.watch);
      st.watch = null;
    }

    function render() {
      if (!st.enabled) { st.el.hidden = true; st.el.innerHTML = ""; return; }
      st.el.hidden = false;
      const d = st.data;
      const modes = '<div class="nav-modes" role="group" aria-label="How are you travelling?">' + MODES.map(([k, label, hint]) =>
        '<button type="button" data-mode="' + k + '" aria-pressed="' + (k === st.mode) + '" title="' + esc(hint) + '">' + esc(label) + "</button>").join("") + "</div>";
      if (!d) {
        st.el.innerHTML = '<p class="nav-kicker">Directions</p>' + modes +
          (st.error ? '<div class="error">' + esc(st.error) + "</div>" : '<p class="hint">Finding the way…</p>');
        bind();
        return;
      }
      const wasOpen = !!(st.el.querySelector(".nav-steps") && st.el.querySelector(".nav-steps").open);
      const pr = progress();
      const next = pr.next;
      let nextHtml;
      if (next && next.maneuver === "transit" && next.transit) nextHtml = transitLine(next.transit);
      else nextHtml = next ? esc(next.text) : "Arrive at the destination";
      const arriving = pr.leftM < 40;
      const allSteps = d.steps.map((s, k) =>
        '<li class="' + (k <= pr.cur && k < d.steps.length - 1 ? "done" : "") + (k === pr.cur + 1 ? " next" : "") + '"><span class="nav-ico">' + icon(s.maneuver) + "</span><span>" +
        (s.transit ? transitLine(s.transit) : esc(s.text)) + (s.distanceM ? ' <small>' + esc(fmtDist(s.distanceM) === "Now" ? s.distanceM + " m" : fmtDist(s.distanceM)) + "</small>" : "") + "</span></li>").join("");
      st.el.innerHTML =
        '<p class="nav-kicker">Directions to ' + esc(d.to === "pickup" ? "the pickup point" : d.toName) + "</p>" + modes +
        '<div class="nav-next' + (arriving ? " arriving" : "") + '" aria-live="polite">' +
          '<span class="nav-ico big">' + icon(arriving ? "arrive" : (next ? next.maneuver : "arrive")) + "</span>" +
          '<div><strong class="nav-dist">' + esc(arriving ? "You have arrived" : (next && next.maneuver === "arrive" ? fmtDist(pr.leftM) : fmtDist(pr.toNext))) + "</strong>" +
          "<span>" + (arriving ? (d.to === "pickup" ? "Find the person, then press “Start the trip”." : "Press “We have arrived” below.") : nextHtml) + "</span></div></div>" +
        '<p class="nav-sum"><b>' + esc(fmtDist(pr.leftM) === "Now" ? Math.round(pr.leftM) + " m" : fmtDist(pr.leftM)) + "</b> left · <b>" + esc(fmtDur(pr.leftS)) +
          "</b> · arrive about " + esc(clock(pr.leftS)) + (d.estimate ? " <span class=\"nav-est\">estimate</span>" : "") + "</p>" +
        (d.note ? '<p class="hint nav-note">' + esc(d.note) + "</p>" : "") +
        '<details class="nav-steps"' + (wasOpen ? " open" : "") + '><summary>All ' + d.steps.length + " steps</summary><ol>" + allSteps + "</ol></details>" +
        '<p class="nav-foot"><a href="' + esc(d.googleMapsUrl) + '" target="_blank" rel="noopener">Open in Google Maps</a>' +
          '<span class="hint">' + esc({ "aws-location": "Route: Amazon Location Service", "google-routes": "Route: Google Maps", openstreetmap: "Route: OpenStreetMap", estimate: "No routing service reached" }[d.provider] || "") + "</span></p>";
      bind();
    }

    function bind() {
      st.el.querySelectorAll("[data-mode]").forEach((b) => {
        b.onclick = () => {
          if (st.mode === b.dataset.mode) return;
          st.mode = b.dataset.mode;
          localStorage.setItem("wr-nav-mode", st.mode);
          st.data = null; render(); fetchRoute();
        };
      });
    }

    const api = {
      sync(r) {
        const on = !!(r.allowed && r.allowed.directions);
        const key = on ? [r.phase, r.transportState, r.destination ? r.destination.shelter.id : ""].join("|") : null;
        st.enabled = on;
        if (!on) { unwatch(); st.data = null; if (st.layer) st.layer.clearLayers(); render(); return; }
        watch();
        if (key !== st.key) { st.key = key; st.data = null; render(); fetchRoute(); }
        else { if (st.data && st.layerMap !== opts.getMap()) drawRoute(); render(); }
      },
      active: () => (st.enabled ? { mode: st.mode, data: st.data } : null),
      destroy() { unwatch(); if (window.WRNav.current === api) window.WRNav.current = null; },
    };
    window.WRNav.current = api;
    return api;
  }

  window.WRNav = { create, current: null, project, cumulative };
})();

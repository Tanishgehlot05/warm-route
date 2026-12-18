/* Demo mode, inside one app frame (/app?demo=helper|volunteer|operator).
   Loaded before app.js and does nothing unless the page was opened with ?demo=.
   - Signs this frame in with its own session, kept in memory and sent as a header, so the
     three frames of /demo can be three different people in one browser.
   - Replaces the phone's GPS with a simulated position: the helper stands at the pickup,
     the volunteer waits near Tis Hazari and can "drive" to the pickup and on to the shelter.
   - The shelter-operator frame follows the request: when it moves to another shelter, the
     frame signs in again as that shelter's operator. */
(function () {
  "use strict";
  const who = new URLSearchParams(location.search).get("demo");
  if (!["helper", "volunteer", "operator"].includes(who)) return;

  const D = { who, token: null, state: null, shelterId: null };
  window.WRDemo = D;

  // ---------------------------------------------------------------- session header on every API call
  const realFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    const url = typeof input === "string" ? input : input.url;
    if (D.token && url.startsWith("/api/")) {
      init = Object.assign({}, init);
      const h = new Headers(init.headers || {});
      h.set("X-WarmRoute-Session", D.token);
      init.headers = h;
    }
    return realFetch(input, init);
  };
  if (window.EventSource) {
    const RealES = window.EventSource;
    window.EventSource = function (url, cfg) {
      if (D.token && url.startsWith("/api/")) url += (url.includes("?") ? "&" : "?") + "session=" + encodeURIComponent(D.token);
      return new RealES(url, cfg);
    };
    window.EventSource.prototype = RealES.prototype;
  }

  async function post(path, body) {
    const r = await realFetch(path, { method: "POST", headers: { "Content-Type": "application/json", "X-Requested-With": "WarmRoute" },
      body: JSON.stringify(body || {}) });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }
  async function getState() {
    const r = await realFetch("/api/demo/state");
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  // ---------------------------------------------------------------- simulated GPS
  const pos = { lat: 0, lng: 0 };
  const watchers = new Map();
  let watchId = 0;
  function fix() {
    return { coords: { latitude: pos.lat, longitude: pos.lng, accuracy: 8, altitude: null, altitudeAccuracy: null, heading: null, speed: null },
      timestamp: Date.now() };
  }
  function emit() { watchers.forEach((cb) => { try { cb(fix()); } catch (e) { /* the app handles its own errors */ } }); }
  const fakeGeo = {
    getCurrentPosition(ok) { setTimeout(() => ok(fix()), 300); },
    watchPosition(ok) { watchId += 1; watchers.set(watchId, ok); setTimeout(() => ok(fix()), 300); return watchId; },
    clearWatch(id) { watchers.delete(id); },
  };
  try { Object.defineProperty(navigator, "geolocation", { value: fakeGeo, configurable: true }); } catch (e) { /* keep the real one */ }
  D.moveTo = (lat, lng) => { pos.lat = lat; pos.lng = lng; emit(); };

  // Straight-line drive in small steps; each step is far enough for the app to send it.
  let driving = null;
  function animate(points, stepMs, done) {
    clearInterval(driving);
    let i = 0;
    driving = setInterval(() => {
      if (i >= points.length) { clearInterval(driving); driving = null; if (done) done(); return; }
      D.moveTo(points[i][0], points[i][1]);
      i += 1;
    }, stepMs);
  }
  function line(a, b, n) {
    const out = [];
    for (let k = 1; k <= n; k += 1) out.push([a.lat + (b.lat - a.lat) * k / n, a.lng + (b.lng - a.lng) * k / n]);
    return out;
  }

  async function currentTrip() {
    const r = await realFetch("/api/requests?scope=trips", { headers: { "X-WarmRoute-Session": D.token } });
    if (!r.ok) return null;
    const list = (await r.json()).requests || [];
    const t = list.find((x) => x.phase === "IN_TRANSIT") || list.find((x) => x.phase === "OPEN");
    if (!t) return null;
    const full = await realFetch("/api/requests/" + t.id, { headers: { "X-WarmRoute-Session": D.token } });
    return full.ok ? full.json() : null;
  }

  async function simulateDrive(btn, note) {
    const r = await currentTrip();
    if (!r || r.phase !== "IN_TRANSIT") { note.textContent = "Claim a ride, then press Start trip. Then drive."; return; }
    const dest = r.destination && r.destination.shelter;
    if (!dest || dest.lat == null) { note.textContent = "This shelter has no map location."; return; }
    btn.disabled = true;
    const here = { lat: pos.lat, lng: pos.lng };
    const pick = r.pickup && r.pickup.lat != null ? r.pickup : D.state.pickup;
    note.textContent = "Driving to the pickup…";
    animate(line(here, pick, 10), 900, () => {
      note.textContent = "Person picked up. Driving to " + dest.name + "…";
      animate(line(pick, dest, 24), 900, () => {
        note.textContent = "At the shelter. Press “We have arrived”.";
        btn.disabled = false;
      });
    });
  }

  // ---------------------------------------------------------------- ribbon in the frame
  const LABEL = { helper: "Helper", volunteer: "Volunteer", operator: "Shelter operator" };
  function ribbon() {
    const bar = document.createElement("div");
    bar.className = "demo-ribbon";
    bar.setAttribute("role", "note");
    const n = D.state && D.state.replayNight;
    const night = n ? " DUSIB data: the real count for the night of " +
      new Date(n + "T12:00:00+05:30").toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" }) + "." : "";
    let who = LABEL[D.who];
    if (D.who === "operator" && D.shelterName) who += " of " + D.shelterName;
    bar.innerHTML = "<span><strong>Demo</strong> · " + who + ". People and locations are simulated." + night + "</span>";
    if (D.who === "volunteer") {
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "demo-drive"; btn.textContent = "Simulate the drive";
      const note = document.createElement("span"); note.className = "demo-note";
      btn.onclick = () => simulateDrive(btn, note).catch(() => { btn.disabled = false; });
      bar.append(btn, note);
    }
    document.body.prepend(bar);
    document.body.classList.add("demo-frame");
  }

  // ---------------------------------------------------------------- sign in, then let app.js boot
  D.ready = (async () => {
    D.state = await getState();
    const out = await post("/api/demo/session", { who: D.who });
    D.token = out.token;
    if (D.who === "helper") { pos.lat = D.state.pickup.lat; pos.lng = D.state.pickup.lng; }
    else { pos.lat = D.state.volunteerBase.lat; pos.lng = D.state.volunteerBase.lng; }
    if (D.who === "operator") {
      const cur = D.state.currentShelter;
      D.shelterId = cur ? cur.id : null;
      D.shelterName = cur ? cur.name : null;
      if (!cur) {
        const me = await realFetch("/api/me", { headers: { "X-WarmRoute-Session": D.token } });
        if (me.ok) { const m = await me.json(); if (m.shelter) { D.shelterId = m.shelter.id; D.shelterName = m.shelter.name; } }
      }
      // Follow the request: when it is passed to another shelter, become that shelter's operator.
      setInterval(async () => {
        try {
          const st = await getState();
          const id = st.currentShelter && st.currentShelter.id;
          if (id && id !== D.shelterId) location.reload();
        } catch (e) { /* try again next tick */ }
      }, 2500);
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ribbon);
    else ribbon();
  })().catch(() => {
    document.addEventListener("DOMContentLoaded", () => {
      document.body.insertAdjacentHTML("afterbegin", '<div class="demo-ribbon bad">Demo sign-in failed. Is the server running with DEMO_MODE=true?</div>');
    });
  });
})();

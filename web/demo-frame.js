/* Demo mode, inside one app frame (/app?demo=helper1|helper2|operator).
   Loaded before app.js and does nothing unless the page was opened with ?demo=.
   - Signs this frame in with its own session, kept in memory and sent as a header, so the
     three frames of /demo can be three different people in one browser.
   - Replaces the phone's GPS with a simulated position: Helper 1 stands at the pickup;
     Helper 2, who offered rides, waits near Tis Hazari and can "drive" to the pickup and on to the shelter.
   - The shelter-operator frame follows the request: when it moves to another shelter, the
     frame signs in again as that shelter's operator. */
(function () {
  "use strict";
  const who = new URLSearchParams(location.search).get("demo");
  if (!["helper1", "helper2", "operator"].includes(who)) return;

  const D = { who, token: null, state: null, shelterId: null, followed: false };
  window.WRDemo = D;
  // This page was reloaded to follow the request to the next shelter: the request it was just sent
  // counts as new, so it still gets its toast and sound.
  try { D.followed = sessionStorage.getItem("wr-follow-" + who) === "1"; sessionStorage.removeItem("wr-follow-" + who); } catch (e) { /* storage off */ }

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
  // No live stream in demo frames: a browser allows only 6 open connections to one site, and
  // three frames (plus any extra tabs) each holding a stream would stall every other request.
  // The app polls every 2 seconds instead (see startPolling in app.js).
  try { window.EventSource = undefined; } catch (e) { /* keep it */ }
  D.restart = () => { location.href = "/app?demo=" + D.who + "&r=" + Date.now() + "#/"; };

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

  async function currentTrip() {
    const r = await realFetch("/api/requests?scope=trips", { headers: { "X-WarmRoute-Session": D.token } });
    if (!r.ok) return null;
    const list = (await r.json()).requests || [];
    const t = list.find((x) => x.phase === "IN_TRANSIT") || list.find((x) => x.phase === "OPEN" && x.transportState === "ASSIGNED");
    if (!t) return null;
    const full = await realFetch("/api/requests/" + t.id, { headers: { "X-WarmRoute-Session": D.token } });
    return full.ok ? full.json() : null;
  }

  // Points every ~50 m along a route, so the drive moves smoothly and the app sends each fix.
  function resample(path, stepM) {
    const out = [];
    const R = 6371000, RAD = Math.PI / 180;
    const d = (a, b) => 2 * R * Math.asin(Math.sqrt(Math.sin((b[0] - a[0]) * RAD / 2) ** 2 +
      Math.cos(a[0] * RAD) * Math.cos(b[0] * RAD) * Math.sin((b[1] - a[1]) * RAD / 2) ** 2));
    let carry = 0;
    for (let i = 0; i < path.length - 1; i += 1) {
      const a = path[i], b = path[i + 1], len = d(a, b);
      let t = stepM - carry;
      while (t <= len) {
        const f = t / len;
        out.push([a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f]);
        t += stepM;
      }
      carry = len - (t - stepM);
    }
    out.push(path[path.length - 1]);
    return out;
  }

  async function simulateDrive(btn, note) {
    const r = await currentTrip();
    if (!r) { note.textContent = "Open a ride request and press “I’ll drive them” first."; return; }
    const to = r.phase === "IN_TRANSIT" ? "shelter" : "pickup";
    const nav = window.WRNav && window.WRNav.current && window.WRNav.current.active();
    const mode = nav ? nav.mode : "car";
    btn.disabled = true;
    note.textContent = to === "pickup" ? "Driving to the pickup point…" : "Driving to the shelter…";
    let path;
    try {
      const res = await realFetch("/api/requests/" + r.id + "/directions?mode=" + mode + "&to=" + to +
        "&lat=" + pos.lat.toFixed(6) + "&lng=" + pos.lng.toFixed(6), { headers: { "X-WarmRoute-Session": D.token } });
      if (!res.ok) throw new Error("HTTP " + res.status);
      path = (await res.json()).path;
    } catch (e) {
      const dest = to === "pickup" ? r.pickup : (r.destination && r.destination.shelter);
      if (!dest || dest.lat == null) { note.textContent = "No destination yet."; btn.disabled = false; return; }
      path = [[pos.lat, pos.lng], [dest.lat, dest.lng]];
    }
    const pts = resample(path, 50);
    // About 10 seconds a leg, however long the route, so the demo keeps moving.
    animate(pts, Math.max(150, Math.min(600, Math.round(10000 / pts.length))), () => {
      note.textContent = to === "pickup" ? "At the pickup. Press “Start the trip”, then simulate the drive again." : "At the shelter. Press “We have arrived”.";
      btn.disabled = false;
    });
  }

  // ---------------------------------------------------------------- ribbon in the frame
  const LABEL = { helper1: "Helper 1 (Asha), reporting", helper2: "Helper 2 (Rahul), nearby with an e-rickshaw", operator: "Shelter operator" };
  function ribbon() {
    const bar = document.createElement("div");
    bar.className = "demo-ribbon";
    bar.setAttribute("role", "note");
    const n = D.state && D.state.replayNight;
    const night = n ? " DUSIB data: the real count for the night of " +
      new Date(n + "T12:00:00+05:30").toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" }) + "." : "";
    let who = LABEL[D.who];
    if (D.who === "operator" && D.shelterName) who += " of " + D.shelterName;
    bar.innerHTML = "<span><strong>Demo:</strong> " + who + ". People and locations are simulated." + night + "</span>";
    if (D.who === "helper2") {   // only the helper who offered rides drives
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
    if (D.who === "helper1") { pos.lat = D.state.pickup.lat; pos.lng = D.state.pickup.lng; }
    else { pos.lat = D.state.helper2Base.lat; pos.lng = D.state.helper2Base.lng; }
    D.epoch = D.state.epoch;
    if (D.who === "operator") {
      const cur = D.state.currentShelter;
      D.shelterId = cur ? cur.id : null;
      D.shelterName = cur ? cur.name : null;
      if (!cur) {
        const me = await realFetch("/api/me", { headers: { "X-WarmRoute-Session": D.token } });
        if (me.ok) { const m = await me.json(); if (m.shelter) { D.shelterId = m.shelter.id; D.shelterName = m.shelter.name; } }
      }
    }
    // After "Reset demo" (from any tab) every frame starts again from the home page. The operator
    // frame also follows the request: when it is passed to another shelter, it becomes that shelter's operator.
    setInterval(async () => {
      try {
        const st = await getState();
        // Inside /demo the page itself brings back its intro and unloads the frames; a frame opened
        // in its own tab starts again on its own.
        if (st.epoch !== D.epoch) { if (window.parent === window) D.restart(); return; }
        const id = st.currentShelter && st.currentShelter.id;
        if (D.who === "operator" && id && id !== D.shelterId) {
          try { sessionStorage.setItem("wr-follow-operator", "1"); } catch (e) { /* storage off */ }
          location.reload();
        }
      } catch (e) { /* try again next tick */ }
    }, 1500);
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ribbon);
    else ribbon();
  })().catch(() => {
    document.addEventListener("DOMContentLoaded", () => {
      document.body.insertAdjacentHTML("afterbegin", '<div class="demo-ribbon bad">Demo sign-in failed. Is the server running with DEMO_MODE=true?</div>');
    });
  });
})();

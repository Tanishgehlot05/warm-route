/* WarmRoute app (no build step). Hash routes, one view at a time, live updates over SSE. */
(function () {
  "use strict";
  const M = window.WRMap;
  const esc = M.esc;
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const S = {
    me: null, cfg: null, view: null, es: null, poll: null, lastNote: 0, notes: [],
    shelters: null, sheltersAt: 0, interacted: false,
  };

  // ------------------------------------------------------------------ API
  class ApiError extends Error {
    constructor(status, body) {
      super((body && body.message) || "Request failed (" + status + ")");
      this.status = status;
      this.code = body && body.error;
    }
  }

  async function api(method, path, body, rawType) {
    const opts = { method, credentials: "same-origin", headers: {} };
    if (method !== "GET") opts.headers["X-Requested-With"] = "WarmRoute";
    if (body instanceof Blob) {
      opts.body = body;
      opts.headers["Content-Type"] = rawType || body.type;
    } else if (body !== undefined) {
      opts.body = JSON.stringify(body);
      opts.headers["Content-Type"] = "application/json";
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      setOffline(true);
      throw new ApiError(0, { message: "No connection to WarmRoute. Check your internet and try again." });
    }
    setOffline(false);
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      if (res.status === 401 && S.me) { S.me = null; go("#/login"); }
      throw new ApiError(res.status, data);
    }
    return data;
  }

  function setOffline(off) { $("#offline").hidden = !off; }

  // ------------------------------------------------------------------ small UI helpers
  function toast(title, body, opts) {
    opts = opts || {};
    const el = document.createElement("div");
    el.className = "toast" + (opts.bad ? " bad" : "");
    el.dataset.key = opts.key || title;
    $$("#toasts .toast").forEach((t) => { if (t.dataset.key === el.dataset.key) t.remove(); });   // the newest replaces the same kind
    el.innerHTML = "<strong>" + esc(title) + "</strong>" + (body ? esc(body) : "") +
      (opts.href ? ' <a href="' + esc(opts.href) + '">Open</a>' : "");
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), opts.ms || 6000);
  }

  function fail(e) {
    toast(e.status === 409 ? "Already changed" : "Could not do that", e.message, { bad: true, ms: 8000 });
  }

  function go(hash) {
    if (location.hash === hash) render();
    else location.hash = hash;
  }

  function busy(btn, on) {
    if (!btn) return;
    btn.disabled = on;
    if (on) { btn.dataset.label = btn.textContent; btn.textContent = btn.dataset.busyText || "Please wait…"; }
    else if (btn.dataset.label) btn.textContent = btn.dataset.label;
  }

  async function act(btn, fn) {
    busy(btn, true);
    try { return await fn(); } catch (e) { fail(e); return null; } finally { busy(btn, false); }
  }

  function setView(html) {
    const v = $("#view");
    v.innerHTML = html;
    const auth = v.querySelector(".auth");
    if (auth) auth.insertAdjacentHTML("afterbegin",
      '<a class="auth-home" href="' + (S.cfg && S.cfg.demoMode ? "/home" : "/") + '"><span aria-hidden="true">←</span> WarmRoute home</a>');
    return v;
  }

  function sheet(html, onSubmit) {
    const dlg = $("#sheet");
    const form = $("#sheet-form");
    form.innerHTML = html;
    const handler = async (ev) => {
      const submitter = ev.submitter;
      if (!submitter || submitter.value === "cancel") return;
      ev.preventDefault();
      const ok = await onSubmit(new FormData(form), submitter, form);
      if (ok !== false) dlg.close();
    };
    form.onsubmit = handler;
    dlg.showModal();
    const first = form.querySelector("input, select, textarea");
    if (first) first.focus();
    return dlg;
  }

  // Clearing asks first, says exactly what goes, and reports what happened.
  function confirmClear(title, text, cta, run) {
    sheet("<h2>" + esc(title) + '</h2><p class="hint">' + text + '</p><div id="serr"></div>' +
      '<div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Keep it</button>' +
      '<button class="btn btn-danger" value="ok">' + esc(cta) + "</button></div>",
    async (fd, btn, form) => {
      try { busy(btn, true); await run(); return true; }
      catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
      finally { busy(btn, false); }
    });
  }
  function clearNotes() {
    confirmClear("Clear all notifications?",
      "Every notification in your list is deleted. Rescues are not affected, and new updates still reach you.",
      "Clear notifications", async () => {
        const out = await api("POST", "/api/notifications/clear", {});
        S.notes = [];
        drawNotes();
        toast(out.cleared ? out.cleared + " notification" + (out.cleared === 1 ? "" : "s") + " cleared" : "No notifications to clear", "", { key: "clear" });
      });
  }
  function clearHistory() {
    confirmClear("Clear finished rescues from your lists?",
      "Rescues that were handed over or cancelled disappear from your lists. Rescues still in progress stay. " +
      "Nothing is deleted for anyone else: the people involved keep their record, and DUSIB keeps the audit log.",
      "Clear finished rescues", async () => {
        const out = await api("POST", "/api/me/clear-history", {});
        toast(out.cleared ? out.cleared + " finished rescue" + (out.cleared === 1 ? "" : "s") + " cleared from your lists" : "No finished rescues to clear", "", { key: "clear" });
      });
  }

  const STATUS = {
    REQUEST_CREATED: ["Finding a shelter", ""],
    OPERATOR_PENDING: ["Waiting for the shelter", "s-wait"],
    SHELTER_PENDING: ["Waiting for the shelter", "s-wait"],
    TRANSPORT_REQUIRED: ["Looking for a driver", ""],
    TRANSPORT_ASSIGNED: ["Bed confirmed, driver assigned", "s-ok"],
    SHELTER_ACCEPTED: ["Bed confirmed", "s-ok"],
    IN_TRANSIT: ["On the way", ""],
    REROUTING: ["Asking another shelter", ""],
    ARRIVED: ["Arrived, awaiting handover", "s-ok"],
    COMPLETED: ["Safely inside", "s-done"],
    CANCELLED: ["Cancelled", "s-done"],
    ESCALATED: ["Administrator needed", "s-bad"],
  };
  const ROUTE_LABEL = { "aws-location": "Amazon Location Service", "google-routes": "Google Maps" };
  function plate(status, small) {
    const s = STATUS[status] || [status, ""];
    return '<span class="plate ' + s[1] + (small ? " small" : "") + '" title="' + esc(status) + '">' + esc(s[0]) + "</span>";
  }

  // ------------------------------------------------------------------ live updates
  function connectStream() {
    if (S.es || !window.EventSource || !S.me) return;
    const es = new EventSource("/api/stream");
    S.es = es;
    es.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "notification") onNotification(msg.notification, true);
      else if (msg.type === "request") { if (S.view && S.view.onRequest) S.view.onRequest(msg.id); }
      else if (msg.type === "shelters") { S.shelters = null; if (S.view && S.view.onShelters) S.view.onShelters(); }
    };
    es.onopen = () => setOffline(false);
  }

  function stopStream() {
    if (S.es) { S.es.close(); S.es = null; }
  }

  // Polling backs up the stream: catches anything missed while the phone slept.
  function startPolling() {
    clearInterval(S.poll);
    S.poll = setInterval(async () => {
      if (!S.me) return;
      await loadNotes(false);
      if (S.view && S.view.refresh) S.view.refresh();
    }, window.WRDemo ? 2000 : 20000);  // demo frames have no live stream, so they poll quickly
  }

  async function loadNotes(initial) {
    try {
      const out = await api("GET", "/api/notifications?after=" + (initial ? 0 : S.lastNote));
      const fresh = out.notifications.slice().reverse();
      const followed = initial && window.WRDemo && window.WRDemo.followed;   // see demo-frame.js
      fresh.forEach((n) => onNotification(n, !initial || (followed && !n.readAt && Date.now() - Date.parse(n.createdAt) < 30000)));
    } catch (e) { /* offline banner already shown */ }
  }

  function onNotification(n, live) {
    if (S.notes.some((x) => x.id === n.id)) return;
    S.notes.unshift(n);
    S.notes = S.notes.slice(0, 60);
    S.lastNote = Math.max(S.lastNote, n.id);
    drawNotes();
    if (!live) return;
    const href = n.requestId ? "#/r/" + n.requestId : (n.kind === "operator_application" ? "#/admin/operators" : null);
    toast(n.title, n.body, { href });
    if (S.interacted && window.WRSound) {
      window.WRSound.notify(n.kind);   // one sound per burst, only for live ones
      speakAlert(n);
    }
    if (document.hidden && window.Notification && Notification.permission === "granted") {
      try {
        const sys = new Notification(n.title, { body: n.body, tag: "wr-" + n.id });
        sys.onclick = () => { window.focus(); if (href) go(href); };
      } catch (e) { /* some browsers only allow this from a service worker */ }
    }
    if (S.view && S.view.onNotification) S.view.onNotification(n);
  }

  // After the chime, a short spoken alert in Hindi (Amazon Polly) for a new request or a ride offer.
  // The server builds the words from a fixed template; a short beep plays instead if the audio fails.
  function speakAlert(n) {
    const W = window.WRSound;
    if (!n.requestId || !["operator_request", "transport_offer"].includes(n.kind)) return;
    if (!(S.cfg && S.cfg.aws && S.cfg.aws.spokenAlerts) || !W || !W.speak) return;
    W.speak(() => fetch("/api/requests/" + encodeURIComponent(n.requestId) + "/alert-audio?lang=hi", { credentials: "same-origin" })
      .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.arrayBuffer(); }));
  }

  function drawNotes() {
    const unread = S.notes.filter((n) => !n.readAt).length;
    const b = $("#badge");
    b.hidden = unread === 0;
    b.textContent = unread > 99 ? "99+" : String(unread);
    $("#notes").innerHTML = S.notes.length ? S.notes.map((n) =>
      '<li class="' + (n.readAt ? "" : "unread") + '"><a href="' + (n.requestId ? "#/r/" + esc(n.requestId) : (n.kind === "operator_application" ? "#/admin/operators" : "#/")) + '"><strong>' +
      esc(n.title) + "</strong>" + esc(n.body) + "<br><time>" + esc(M.fmtTime(n.createdAt)) + "</time></a></li>").join("")
      : '<li class="empty" style="padding:1rem">Nothing yet. Updates about your rescues appear here.</li>';
  }

  // ------------------------------------------------------------------ sound
  // Browsers keep audio off until the person uses the page. In the /demo page each phone is a frame,
  // so the page sends a message from its own "Start" click; a tap inside the frame also works.
  function soundHint(show) {
    let el = $("#sound-hint");
    if (!show) { if (el) el.hidden = true; return; }
    if (!el) {
      el = document.createElement("button");
      el.type = "button"; el.id = "sound-hint"; el.className = "sound-hint";
      el.textContent = "Tap to enable sound";
      el.addEventListener("click", () => { S.interacted = true; window.WRSound.unlock().then((st) => soundHint(st !== "running")); });
      document.body.append(el);
    }
    el.hidden = false;
  }
  function initSound() {
    const W = window.WRSound;
    if (!W) return;
    W.onBlocked = () => soundHint(true);
    // Inside /demo: the page's "Start" click switched sound on for this tab (kept in sessionStorage,
    // which the page and its frames share), so a frame that reloads keeps it.
    if (window.parent !== window) {
      let pref = null;
      try { pref = sessionStorage.getItem("wr-demo-sound"); } catch (e) { /* storage off */ }
      if (pref) { S.interacted = true; W.muted = pref === "off"; if (!W.muted) W.unlock(); }
    }
    const unlock = () => { S.interacted = true; W.unlock().then((st) => { if (st === "running") soundHint(false); }); };
    ["pointerdown", "keydown"].forEach((t) => document.addEventListener(t, unlock, { capture: true }));
    window.addEventListener("message", (e) => {
      if (e.origin !== location.origin || e.source !== window.parent || window.parent === window) return;
      const m = e.data || {};
      if (m.type === "warmroute-sound") {
        W.muted = !!m.muted;
        if (m.unlock) unlock();
      }
    });
  }
  initSound();

  // ------------------------------------------------------------------ location sharing during a trip
  const Track = {
    rid: null, watch: null, last: null, lastSent: 0, lock: null,
    start(rid) {
      if (this.rid === rid && this.watch !== null) return;
      this.stop();
      if (!navigator.geolocation) { toast("Location unavailable", "This browser cannot share location during the trip.", { bad: true }); return; }
      this.rid = rid;
      $("#sharing").hidden = false;
      this.watch = navigator.geolocation.watchPosition((p) => this.onFix(p), (err) => {
        if (err.code === 1) {
          toast("Location sharing is blocked", "Allow location for this site so the shelter can see you are on the way. Rerouting uses your latest position.", { bad: true, ms: 10000 });
          this.stop();
        }
      }, { enableHighAccuracy: true, maximumAge: 5000, timeout: 30000 });
      if (navigator.wakeLock) navigator.wakeLock.request("screen").then((l) => { this.lock = l; }).catch(() => {});
    },
    async onFix(p) {
      const c = p.coords;
      const now = Date.now();
      const moved = this.last ? haversine(this.last, c) : Infinity;
      if (now - this.lastSent < 8000 && moved < 30) return;
      this.last = { latitude: c.latitude, longitude: c.longitude };
      this.lastSent = now;
      const rid = this.rid;
      try {
        await api("POST", "/api/requests/" + rid + "/location", {
          lat: c.latitude, lng: c.longitude, accuracy: Math.round(c.accuracy), at: new Date(p.timestamp || now).toISOString(),
        });
      } catch (e) {
        if (e.code === "tracking_stopped" || e.status === 403 || e.status === 404) this.stop();
      }
    },
    stop() {
      if (this.watch !== null && navigator.geolocation) navigator.geolocation.clearWatch(this.watch);
      this.watch = null; this.rid = null; this.last = null; this.lastSent = 0;
      if (this.lock) { this.lock.release().catch(() => {}); this.lock = null; }
      $("#sharing").hidden = true;
    },
    sync(r) {
      const moving = r.allowed && r.allowed.shareLocation && r.phase === "IN_TRANSIT";
      if (moving) this.start(r.id);
      else if (this.rid === r.id) this.stop();
    },
  };

  function haversine(a, c) {
    const R = 6371000, p = Math.PI / 180;
    const x = Math.sin((c.latitude - a.latitude) * p / 2) ** 2 +
      Math.cos(a.latitude * p) * Math.cos(c.latitude * p) * Math.sin((c.longitude - a.longitude) * p / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(x));
  }

  // Opted-in helpers: keep their position fresh while the app is open, so nearby rescues reach them.
  const Helper = {
    timer: null,
    enabled() { return localStorage.getItem("wr-helper-live") === "1"; },
    set(on) { localStorage.setItem("wr-helper-live", on ? "1" : "0"); this.sync(); },
    sync() {
      clearInterval(this.timer); this.timer = null;
      if (!(S.me && S.me.role === "volunteer" && S.me.transportOptIn && this.enabled() && navigator.geolocation)) return;
      const send = () => navigator.geolocation.getCurrentPosition((p) => {
        api("POST", "/api/me/location", { lat: p.coords.latitude, lng: p.coords.longitude, accuracy: Math.round(p.coords.accuracy) }).catch(() => {});
      }, () => {}, { enableHighAccuracy: false, maximumAge: 120000, timeout: 20000 });
      send();
      this.timer = setInterval(send, 180000);
    },
  };

  // ------------------------------------------------------------------ data helpers
  async function shelters(force) {
    if (!force && S.shelters && Date.now() - S.sheltersAt < 120000) return S.shelters;
    const out = await api("GET", "/api/shelters");
    S.shelters = out;
    S.sheltersAt = Date.now();
    return out;
  }

  function availabilityLine(a, src) {
    if (!a) return "";
    if (src && src.stale) return '<span class="warn-text">Bed count unverified: ' + esc(src.staleReason) + ".</span> The operator confirms directly.";
    if (a.status === "unknown") return esc(a.reason || "No current count from DUSIB") + ". The operator confirms directly.";
    let s = "DUSIB, night of " + esc(M.fmtNight(a.night)) + ": " + esc(a.occupancy) + " of " + esc(a.capacity) + " beds used, " +
      "<strong>" + esc(Math.max(0, a.reportedFree)) + " reported free</strong>";
    if (a.committedTonight) s += "; " + esc(a.committedTonight) + " already sent or being asked tonight via WarmRoute";
    return s + ". This is an estimate; only the operator’s answer reserves a bed.";
  }

  function itemHtml(r) {
    const dest = r.destination ? r.destination.shelter.name : (r.status === "ESCALATED" ? "No shelter confirmed" : "Searching…");
    const cls = r.status === "ESCALATED" ? "alarm" : (["OPERATOR_PENDING", "SHELTER_PENDING", "TRANSPORT_REQUIRED"].includes(r.status) ? "urgent" : "");
    if (r.access === "offer") {
      return '<li><a class="item urgent" href="#/r/' + esc(r.id) + '"><span>' + plate(r.status, true) + '</span><span><span class="title">' +
        esc(r.partyText) + "</span><br><span class=\"meta\">" + esc(M.fmtDist(r.distanceM)) + " from you · " + esc(M.ago(r.createdAt)) +
        '</span></span><span class="meta">Open</span></a></li>';
    }
    if (r.access === "past") {
      const d = r.yourDecision || {};
      return '<li><a class="item" href="#/r/' + esc(r.id) + '"><span class="chip">' + esc(d.decision || "asked") + '</span><span><span class="title">' +
        esc(r.partyText) + '</span><br><span class="meta">' + esc(d.reasonText || "") + " " + esc(M.fmtTime(d.decidedAt || d.askedAt)) +
        "</span></span><span></span></a></li>";
    }
    return '<li><a class="item ' + cls + '" href="#/r/' + esc(r.id) + '"><span>' + plate(r.status, true) + '</span><span><span class="title">' +
      esc(r.partyText) + '</span><br><span class="meta">' + esc(dest) + " · " + esc(M.ago(r.createdAt)) + "</span></span>" +
      '<span class="meta">' + (r.offerExpiresAt && r.shelterState === "PENDING" ? '<span class="countdown" data-until="' + esc(r.offerExpiresAt) + '"></span>' : "") +
      "</span></a></li>";
  }

  function tickCountdowns() {
    $$("[data-until]").forEach((el) => {
      const s = Math.max(0, Math.round((new Date(el.dataset.until).getTime() - Date.now()) / 1000));
      el.textContent = s > 0 ? Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0") + " left" : "moving on…";
    });
  }
  setInterval(tickCountdowns, 1000);

  async function signOut() {
    try { await api("POST", "/api/auth/logout", {}); } catch (e) { /* signed out anyway */ }
    Track.stop(); Helper.set(false); stopStream(); clearInterval(S.poll);
    S.me = null; drawChrome(); go("#/login");
    toast("Signed out", "");
  }

  // ------------------------------------------------------------------ profiles
  // Two public profiles: a Helper reports people and, if they switched rides on, also drives
  // them (account role 'volunteer' = helper account); a Shelter operator answers for one shelter.
  // DUSIB staff sign in as Administrator. Each profile gets its own colours and home page.
  const PROFILES = {
    helper: { label: "Helper", line: "You report people who need shelter, and can offer rides" },
    operator: { label: "Shelter operator", line: "You answer bed requests for your shelter" },
    admin: { label: "Administrator", line: "DUSIB: operators, shelters and escalations" },
  };
  function profileOf(me) {
    if (!me) return null;
    if (me.role === "volunteer") return "helper";
    return me.role;
  }

  // ------------------------------------------------------------------ chrome
  function drawChrome() {
    const signedIn = !!S.me;
    $("#appbar").hidden = !signedIn;
    const tabs = $("#tabs");
    const prof = profileOf(S.me);
    if (prof) document.body.dataset.role = prof; else delete document.body.dataset.role;
    if (!signedIn) { tabs.hidden = true; return; }
    $("#who").textContent = S.me.name;
    $("#who").title = S.me.role === "operator" && S.me.shelter ? "Operator of " + S.me.shelter.name + " (NS " + S.me.shelter.id + ")" : "Your profile";
    const chip = $("#role-chip");
    if (chip) { chip.textContent = PROFILES[prof].label; chip.title = PROFILES[prof].line; }
    let items = [];
    if (prof === "helper") items = [["#/", "Home"], ["#/new", "Report someone"], ["#/profile", "Profile"]];
    if (prof === "operator") items = [["#/", "My shelter"], ["#/profile", "Profile"]];
    if (prof === "admin") {
      items = [["#/admin/requests", "Rescues"], ["#/admin/operators", "Operators"], ["#/admin/shelters", "Shelters"],
        ["#/admin/source", "DUSIB data"], ["#/admin/users", "Helpers"], ["#/admin/audit", "Audit log"], ["#/profile", "Profile"]];
    }
    tabs.hidden = false;
    const cur = location.hash || "#/";
    tabs.innerHTML = items.map(([h, t]) => '<a href="' + h + '"' + ((cur === h || (h !== "#/" && cur.startsWith(h))) ? ' aria-current="page"' : "") + ">" + esc(t) + "</a>").join("");
  }

  // ------------------------------------------------------------------ router
  const ROUTES = [
    [/^#\/login$/, () => viewLogin("helper"), true],
    [/^#\/login\/(helper|operator|admin)$/, viewLogin, true],
    // Older links from when volunteers had their own sign-in: they are helpers now.
    [/^#\/login\/(?:driver|coordinator|volunteer)$/, () => { location.replace("#/login/helper"); }, true],
    [/^#\/register\/helper$/, viewRegister, true],
    [/^#\/register\/(?:driver|volunteer)$/, () => { location.replace("#/register/helper"); }, true],
    [/^#\/operator-access$/, viewOperatorApply, true],
    [/^#\/register$/, () => viewRegister(), true],
    [/^#\/setup\/([\w-]+)$/, viewSetup, true],
    [/^#\/new$/, viewNew, false],
    [/^#\/r\/([\w-]+)$/, viewRequest, false],
    [/^#\/profile$/, viewProfile, false],
    [/^#\/admin\/(\w+)$/, viewAdmin, false],
    [/^#\/?$/, viewHome, false],
  ];

  function render() {
    if (S.view && S.view.destroy) { try { S.view.destroy(); } catch (e) { /* ignore */ } }
    S.view = null;
    const hash = location.hash || "#/";
    for (const [rx, fn, isPublic] of ROUTES) {
      const m = hash.match(rx);
      if (!m) continue;
      if (!isPublic && !S.me) {
        sessionStorage.setItem("wr-next", hash);
        location.hash = "#/login";
        return;
      }
      drawChrome();
      S.view = fn.apply(null, m.slice(1)) || null;
      $("#view").focus({ preventScroll: true });
      window.scrollTo(0, 0);
      return;
    }
    location.hash = "#/";
  }

  async function signedIn(me) {
    S.me = me;
    S.notes = []; S.lastNote = 0;
    drawNotes();
    connectStream();
    startPolling();
    loadNotes(true);
    Helper.sync();
    resumeTracking();
    const next = sessionStorage.getItem("wr-next");
    sessionStorage.removeItem("wr-next");
    go(next && !next.startsWith("#/login") && !next.startsWith("#/setup") ? next : (me.role === "admin" ? "#/admin/requests" : "#/"));
  }

  async function resumeTracking() {
    if (!S.me || S.me.role !== "volunteer") return;
    try {
      const out = await api("GET", "/api/requests?scope=mine");
      const moving = out.requests.find((r) => r.allowed && r.allowed.shareLocation && r.phase === "IN_TRANSIT");
      if (moving) Track.start(moving.id);
    } catch (e) { /* ignore */ }
  }

  // ------------------------------------------------------------------ auth views
  const LOGIN_ROLES = {
    helper: { tab: "Helper", title: "Helper sign in",
      lead: "Report someone who needs shelter tonight and follow the rescue live. If you offered rides, you also get alerts when someone near you needs one.",
      foot: 'New here? <a href="#/register/helper">Become a helper</a>.' },
    operator: { tab: "Shelter operator", title: "Shelter operator sign in",
      lead: "Answer bed requests for your shelter, watch each person arrive and confirm the handover.",
      foot: 'No operator account yet? <a href="#/operator-access">Request operator access for your shelter</a>. A DUSIB administrator checks every request before you can sign in. If an administrator sent you a set-up link, open that link instead.' },
    admin: { tab: "DUSIB admin", hidden: true, title: "DUSIB administrator sign in",   // staff only: not in the public tabs
      lead: "For DUSIB staff who approve operators, manage shelters and act on escalated rescues.",
      foot: "Administrator accounts are created by another administrator. The first one is set up with the link printed when the server starts." },
  };

  function viewLogin(role) {
    if (S.me) { go("#/"); return; }
    const r = LOGIN_ROLES[role] || LOGIN_ROLES.helper;
    document.body.dataset.role = role in LOGIN_ROLES ? role : "helper";
    const tabs = Object.keys(LOGIN_ROLES).filter((k) => !LOGIN_ROLES[k].hidden).map((k) =>
      '<a href="#/login/' + k + '"' + (k === role ? ' aria-current="page"' : "") + ">" + esc(LOGIN_ROLES[k].tab) + "</a>").join("");
    const fromReport = sessionStorage.getItem("wr-next") === "#/new";
    const v = setView('<div class="auth"><nav class="role-switch two" aria-label="Who is signing in">' + tabs + "</nav>" +
      (fromReport ? '<div class="notice">Sign in to report someone. No account yet? <a href="#/register/helper">Create a helper account</a>; it takes a minute.</div>' : "") +
      "<h1>" + esc(r.title) + '</h1><p class="lead">' + esc(r.lead) + '</p><form class="form" id="f">' +
      '<label class="field"><span>Mobile number</span><input type="tel" name="phone" autocomplete="tel" inputmode="tel" required></label>' +
      '<label class="field"><span>Password</span><input type="password" name="password" autocomplete="current-password" required></label>' +
      '<div id="err"></div><button class="btn btn-primary btn-block">Sign in</button></form>' +
      '<p class="switch">' + r.foot + "</p>" +
      "</div>");
    $("#f", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      try {
        // Signing in never changes the account: ride alerts stay as the helper set them in Profile.
        const me = await api("POST", "/api/auth/login", { phone: f.get("phone"), password: f.get("password") });
        const want = role === "helper" ? "volunteer" : role;   // role 'volunteer' = helper account
        if (me.role !== want) {
          const name = PROFILES[profileOf(me)].label.toLowerCase();
          toast("Signed in as " + (/^[aeiou]/.test(name) ? "an " : "a ") + name, "This number belongs to that account, so you are seeing its pages.");
        }
        signedIn(me);
      } catch (e) {
        const pending = e.code === "operator_pending" || e.code === "operator_rejected";
        $("#err", v).innerHTML = '<div class="' + (pending ? "notice" : "error") + '">' + esc(e.message) + "</div>";
      }
    };
  }

  function viewOperatorApply() {
    if (S.me) { go("#/"); return; }
    const v = setView('<div class="auth">' +
      "<h1>Request operator access</h1>" +
      '<p class="lead">For staff of a DUSIB night shelter. Once a DUSIB administrator approves, you sign in with this number and password and answer bed requests for your shelter.</p>' +
      '<form class="form" id="f">' +
      '<label class="field"><span>Your shelter</span><input type="search" name="shelter" list="apply-sl" required autocomplete="off" placeholder="Type the shelter name, area or NS code"><datalist id="apply-sl"></datalist>' +
      '<small class="hint" id="sl-hint">Loading the DUSIB shelter list…</small></label>' +
      '<label class="field"><span>Your name</span><input type="text" name="name" autocomplete="name" required minlength="2" maxlength="80"></label>' +
      '<label class="field"><span>Your role at the shelter (optional)</span><input type="text" name="designation" maxlength="60" placeholder="e.g. caretaker, shelter manager"></label>' +
      '<label class="field"><span>Mobile number</span><input type="tel" name="phone" autocomplete="tel" inputmode="tel" required placeholder="10-digit number"></label>' +
      '<label class="field"><span>Password</span><input type="password" name="password" autocomplete="new-password" required minlength="8"><small class="hint">At least 8 characters. You will use it to sign in after approval.</small></label>' +
      '<label class="field"><span>Note for the administrator (optional)</span><textarea name="note" rows="2" maxlength="300" placeholder="e.g. how the administrator can confirm you work at this shelter"></textarea></label>' +
      '<div id="err"></div><button class="btn btn-primary btn-block">Send request</button></form>' +
      '<p class="switch">Only one operator account is allowed per shelter. Shelters that already have one are not listed. Already approved? <a href="#/login/operator">Sign in as a shelter operator</a>.</p></div>');
    let list = [];
    shelters(true).then((d) => {
      list = d.shelters.filter((s) => !s.hasOperator);
      $("#apply-sl", v).innerHTML = list.map((s) => '<option value="NS ' + esc(s.id) + " · " + esc(s.name) + '">').join("");
      $("#sl-hint", v).textContent = list.length + " shelters without an operator.";
    }).catch(() => { $("#sl-hint", v).textContent = "Could not load the shelter list. Type the NS code, for example NS 032."; });
    const sidFrom = (txt) => { const m = /NS\s*(\w+)/i.exec(txt || "") || /^\s*(\d{3})\s*$/.exec(txt || ""); return m ? m[1] : null; };
    $("#f", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      const sid = sidFrom(f.get("shelter"));
      if (!sid) { $("#err", v).innerHTML = '<div class="error">Choose your shelter from the list.</div>'; return; }
      try {
        const out = await api("POST", "/api/auth/operator-apply", {
          shelterId: sid, name: f.get("name"), designation: f.get("designation"),
          phone: f.get("phone"), password: f.get("password"), note: f.get("note"),
        });
        const a = out.application;
        $(".auth", v).innerHTML = "<h1>Request sent</h1>" +
          '<div class="okbox"><p>' + esc(a.name) + ", your request to operate <strong>" + esc(a.shelterName) + " (NS " + esc(a.shelterId) + ")</strong> is with the DUSIB administrators.</p></div>" +
          '<p class="lead">When it is approved, sign in as a shelter operator with the mobile number and password you just chose. Until then, signing in shows the status of your request.</p>' +
          '<p><a class="btn btn-primary" href="#/login/operator">Go to operator sign in</a></p>';
      } catch (e) { $("#err", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
  }

  function viewRegister() {
    if (S.me) { go("#/"); return; }
    document.body.dataset.role = "helper";
    const km = esc((S.cfg && S.cfg.transportRadiusKm) || 3);
    const v = setView('<div class="auth">' +
      "<h1>Become a helper</h1>" +
      '<p class="lead">Report someone who needs shelter. WarmRoute asks the nearest shelter, and either you take them or a helper who offered rides does.</p>' +
      '<form class="form" id="f">' +
      '<label class="field"><span>Your name</span><input type="text" name="name" autocomplete="name" required minlength="2" maxlength="80"></label>' +
      '<label class="field"><span>Mobile number</span><input type="tel" name="phone" autocomplete="tel" inputmode="tel" required placeholder="10-digit number"></label>' +
      '<label class="field"><span>Password</span><input type="password" name="password" autocomplete="new-password" required minlength="8"><small class="hint">At least 8 characters.</small></label>' +
      '<label class="check"><input type="checkbox" name="rides" id="rides" aria-controls="vehicle-field"><span>I have a vehicle and can give rides to a shelter<br>' +
      '<small class="hint">Optional. You get an alert, with directions, when someone within ' + km + ' km needs a ride. You can change this later in Profile.</small></span></label>' +
      '<label class="field" id="vehicle-field" hidden><span>Vehicle (optional)</span><input type="text" name="vehicle" maxlength="60" placeholder="e.g. auto-rickshaw, car, e-rickshaw, DUSIB van"></label>' +
      '<div id="err"></div><button class="btn btn-primary btn-block">Create account</button></form>' +
      '<p class="switch">Already have an account? <a href="#/login/helper">Sign in</a></p></div>');
    $("#rides", v).onchange = (ev) => { $("#vehicle-field", v).hidden = !ev.target.checked; };
    $("#f", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      const rides = f.get("rides") === "on";
      try {
        const me = await api("POST", "/api/auth/register", {
          name: f.get("name"), phone: f.get("phone"), password: f.get("password"),
          transportOptIn: rides, vehicle: rides ? f.get("vehicle") : "",
        });
        signedIn(me);
      } catch (e) { $("#err", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
  }

  function viewSetup(token) {
    const v = setView('<div class="auth"><p class="hint">Checking your link…</p></div>');
    api("GET", "/api/setup/" + token).then((info) => {
      const boot = info.purpose === "bootstrap";
      const who = boot ? "" : "<p class=\"lead\">" + esc(info.name) + ", " +
        (info.role === "operator" && info.shelter ? "operator of " + esc(info.shelter.name) + " (NS " + esc(info.shelter.id) + ")" : "DUSIB administrator") +
        ". Your account uses the mobile number ending " + esc(info.phone.slice(-4)) + ".</p>";
      $(".auth", v).innerHTML = "<h1>" + (boot ? "Set up the first administrator" : (info.purpose === "reset" ? "Choose a new password" : "Finish your account")) + "</h1>" + who +
        (boot ? '<p class="lead">This DUSIB administrator account approves shelter operators and can invite other administrators. The link stops working once used.</p>' : "") +
        '<form class="form" id="f">' +
        (boot ? '<label class="field"><span>Your name</span><input type="text" name="name" required minlength="2"></label>' +
          '<label class="field"><span>Mobile number</span><input type="tel" name="phone" inputmode="tel" required></label>' : "") +
        '<label class="field"><span>Password</span><input type="password" name="password" autocomplete="new-password" required minlength="8"><small class="hint">At least 8 characters.</small></label>' +
        '<div id="err"></div><button class="btn btn-primary btn-block">Save and sign in</button></form>';
      $("#f", v).onsubmit = async (ev) => {
        ev.preventDefault();
        const f = new FormData(ev.target);
        const body = { password: f.get("password") };
        if (boot) { body.name = f.get("name"); body.phone = f.get("phone"); }
        try { signedIn(await api("POST", "/api/setup/" + token, body)); }
        catch (e) { $("#err", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
      };
    }).catch((e) => {
      $(".auth", v).innerHTML = "<h1>Link not valid</h1><div class=\"error\">" + esc(e.message) + '</div><p><a href="#/login">Go to sign in</a></p>';
    });
  }

  // ------------------------------------------------------------------ home
  function viewHome() {
    if (S.me.role === "admin") { go("#/admin/requests"); return null; }
    if (S.me.role === "operator") return viewOperatorHome();
    return viewHelperHome();
  }

  function alertsBanner(v, text) {
    if (window.Notification && Notification.permission === "default") {
      $("#alerts", v).innerHTML = '<div class="notice">' + text + ' <button class="btn btn-ghost" id="allow">Turn on alerts</button></div>';
      $("#allow", v).onclick = () => Notification.requestPermission().then(() => { $("#alerts", v).innerHTML = ""; });
    }
  }

  // One home for every helper. Helpers who offered rides also see the rides needed near them.
  function viewHelperHome() {
    const me = S.me;
    const rides = !!me.transportOptIn;
    const km = esc(S.cfg.transportRadiusKm);
    const v = setView('<section class="role-hero helper-hero"><div><p class="role-kicker">Helper</p><h1 class="page-title">Seen someone out in the cold?</h1>' +
      '<p class="lead">Mark where they are. WarmRoute asks the nearest shelter, and you or a helper who offered rides takes them once a bed is confirmed.</p>' +
      '<p class="hint">If someone is unconscious, injured or in danger, call <a href="tel:112">112</a> first.</p></div>' +
      '<a class="btn btn-primary btn-big shift-action" href="#/new">Report someone who needs shelter</a></section>' +
      '<div id="alerts"></div>' +
      (rides ? '<section class="rides" aria-labelledby="rides-title"><div class="rides-head"><div><h2 class="section-title" id="rides-title">Rides needed near you</h2>' +
        '<p class="hint">You offered rides within ' + km + ' km. Keep this page open; alerts arrive with a sound.</p></div>' +
        '<div class="driver-status" id="dstatus"></div></div>' +
        '<ul class="list" id="offers"><li class="empty">Loading…</li></ul>' +
        '<h3 class="section-title">Your trips</h3><ul class="list" id="trips"><li class="empty">Loading…</li></ul></section>' : "") +
      '<h2 class="section-title">People you reported</h2><ul class="list" id="mine"><li class="empty">Loading…</li></ul>' +
      (rides ? "" : '<section class="offer-rides" id="offer-rides"><h2 class="section-title">Offer rides</h2><p class="hint">Have a vehicle? Get an alert when someone within ' +
        km + ' km of you needs a ride to a shelter. You can switch it off any time in Profile.</p><button class="btn" id="optin">Offer rides</button></section>'));
    const status = () => {
      if (!rides) return;
      const live = Helper.enabled();
      const base = me.baseLocation;
      $("#dstatus", v).innerHTML = '<dl class="figures"><div><dt>Rides</dt><dd>On</dd></div>' +
        "<div><dt>Location used</dt><dd>" + (live ? "Live" : (base ? "Usual area" : "Not set")) + "</dd></div>" +
        "<div><dt>Vehicle</dt><dd>" + esc(me.vehicle || "–") + "</dd></div></dl>" +
        (!live && !base ? '<p class="warn-text">Set your usual area or turn on live location in <a href="#/profile">Profile</a>, or you will not hear about nearby rescues.</p>' :
          '<p class="hint"><label class="check"><input type="checkbox" id="live"' + (live ? " checked" : "") + "><span>Use my live location while WarmRoute is open</span></label></p>");
      const box = $("#live", v);
      if (box) box.onchange = (ev) => { Helper.set(ev.target.checked); status(); };
    };
    const list = (out, empty) => out.requests.length ? out.requests.map(itemHtml).join("") : '<li class="empty">' + empty + "</li>";
    const draw = async () => {
      try {
        const [mine, offers, trips] = await Promise.all([
          api("GET", "/api/requests?scope=" + (rides ? "reports" : "mine")),
          rides ? api("GET", "/api/requests?scope=offers") : null,
          rides ? api("GET", "/api/requests?scope=trips") : null,
        ]);
        if (!$("#mine", v)) return;   // the person moved to another page while this loaded
        $("#mine", v).innerHTML = list(mine, "No rescues yet. When you see someone sleeping out in the cold, report them here.");
        if (rides) {
          $("#offers", v).innerHTML = list(offers, "No one near you needs a ride right now. Keep this page open; new requests arrive with a sound.");
          $("#trips", v).innerHTML = list(trips, "No trips yet.");
        }
        tickCountdowns();
      } catch (e) { if ($("#mine", v)) $("#mine", v).innerHTML = '<li class="error">' + esc(e.message) + "</li>"; }
    };
    if (!rides) {
      $("#optin", v).onclick = (ev) => act(ev.target, async () => {
        S.me = await api("PATCH", "/api/me", { transportOptIn: true });
        Helper.sync();
        drawChrome();
        toast("Rides offered", "You will hear about people within " + S.cfg.transportRadiusKm + " km who need a ride. Set your usual area in Profile.");
        render();   // the same page, now with "Rides needed near you"
      });
    }
    status();
    alertsBanner(v, rides ? "Turn on alerts so ride requests and updates on your rescues reach you while this tab is in the background."
      : "Get an alert when your rescue changes, even with this tab in the background.");
    draw();
    return { refresh: draw, onRequest: draw, onNotification: draw };
  }

  function viewOperatorHome() {
    const me = S.me;
    const v = setView('<div id="shelter"><p class="hint">Loading your shelter…</p></div>' +
      '<div id="alerts"></div>' +
      '<h2 class="section-title">Requests for your shelter</h2><ul class="list" id="reqs"><li class="empty">Loading…</li></ul>' +
      '<h2 class="section-title">Earlier requests you answered</h2><ul class="list" id="past"></ul>');
    if (window.Notification && Notification.permission === "default") {
      $("#alerts", v).innerHTML = '<div class="notice">Turn on alerts so new requests reach you while this tab is in the background. Keep this page open during the night shift. <button class="btn btn-ghost" id="allow">Turn on alerts</button></div>';
      $("#allow", v).onclick = () => Notification.requestPermission().then(() => { $("#alerts", v).innerHTML = ""; });
    }
    const drawShelter = async () => {
      try {
        const out = await api("GET", "/api/operator/shelter");
        const s = out.shelter, a = s.availability, src = out.source;
        const nights = out.recentNights.map((n) => "<tr><td>" + esc(M.fmtNight(n.night)) + "</td><td>" + esc(n.night_count == null ? "not reported" : n.night_count) +
          "</td><td>" + esc(n.capacity) + "</td></tr>").join("");
        $("#shelter", v).innerHTML = '<div class="shelter-head"><div><h1 class="page-title">' + esc(s.name) + '</h1><p class="hint">NS ' + esc(s.id) + ", " +
          esc((s.type || "").toLowerCase()) + (s.purpose ? ", for " + esc(s.purpose) : "") + (s.agency ? ". Run by " + esc(s.agency) : "") + "</p></div>" +
          '<div class="beds">' + (a.occupancy == null ? '<p class="beds-line">' + esc(s.capacity) + " beds. No count from DUSIB for the latest night.</p>" :
            '<p class="beds-line"><strong>' + esc(Math.max(0, s.capacity - a.occupancy)) + "</strong> of " + esc(s.capacity) + " beds free by DUSIB’s last count</p>" +
            '<div class="beds-bar" role="img" aria-label="' + esc(a.occupancy) + " of " + esc(s.capacity) + ' beds used"><span style="width:' + Math.min(100, Math.round(100 * a.occupancy / Math.max(1, s.capacity))) + '%"></span></div>') +
          '<p class="hint">Sent here tonight through WarmRoute: ' + esc(a.admittedTonight) + ". Being asked now: " + esc(a.heldTonight) + ".</p></div></div>" +
          '<p class="hint">' + (src.stale ? '<span class="warn-text">DUSIB data unverified: ' + esc(src.staleReason) + ".</span>" :
            "DUSIB report for the night of " + esc(M.fmtNight(src.latestNight)) + ", read " + esc(M.ago(src.lastSuccessAt)) + ".") +
          " You decide every admission; the report is only a guide.</p>" +
          (nights ? '<details><summary class="hint">Last nights’ counts</summary><div class="tablewrap"><table class="data"><tr><th>Night</th><th>Counted</th><th>Beds</th></tr>' + nights + "</table></div></details>" : "");
      } catch (e) { $("#shelter", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
    const drawReqs = async () => {
      try {
        const out = await api("GET", "/api/requests?scope=shelter");
        if (!$("#reqs", v)) return;   // the person moved to another page while this loaded
        const cur = out.requests.filter((r) => r.access === "full");
        const past = out.requests.filter((r) => r.access === "past");
        cur.sort((a, b) => (b.shelterState === "PENDING") - (a.shelterState === "PENDING"));
        $("#reqs", v).innerHTML = cur.length ? cur.map(itemHtml).join("") : '<li class="empty">No requests right now. New ones appear here instantly with a sound.</li>';
        $("#past", v).innerHTML = past.length ? past.map(itemHtml).join("") : '<li class="empty">None yet.</li>';
        tickCountdowns();
      } catch (e) { $("#reqs", v).innerHTML = '<li class="error">' + esc(e.message) + "</li>"; }
    };
    drawShelter(); drawReqs();
    void me;
    return { refresh: () => { drawShelter(); drawReqs(); }, onRequest: drawReqs, onNotification: drawReqs, onShelters: drawShelter };
  }

  // ------------------------------------------------------------------ new rescue
  function viewNew() {
    if (S.me.role !== "volunteer") {
      setView('<h1 class="page-title">Report someone</h1><p class="lead">Reports are made from helper accounts. Shelter operators and administrators act on them.</p>');
      return null;
    }
    const v = setView('<div class="request-intro"><h1 class="page-title">Request shelter</h1><p class="lead">Mark the pickup point and tell the shelter who needs space.</p></div>' +
      '<form id="f" class="new-grid" novalidate>' +
      '<div><fieldset><legend><span class="form-index" aria-hidden="true">1</span> Pickup point</legend>' +
      '<div class="gps-line" id="gps"><span class="gps-dot"></span><span>Finding your location…</span></div>' +
      '<div class="pickmap" id="pickmap"></div>' +
      '<p class="hint">Drag the pin or tap the map to put it exactly where the person is.</p>' +
      '<details class="manual" id="manual"><summary>Enter the location another way</summary>' +
      '<label class="field"><span>Jump to a nearby shelter or area</span><input type="search" id="jump" list="jumplist" placeholder="Type a shelter name or area"><datalist id="jumplist"></datalist></label>' +
      '<label class="field"><span>Or paste coordinates or a Google Maps link</span><input type="text" id="coords" placeholder="28.6448, 77.2167"></label>' +
      '<button type="button" class="btn btn-ghost" id="retry-gps">Try GPS again</button></details>' +
      "</fieldset></div>" +
      '<div class="form form-wide">' +
      '<fieldset><legend><span class="form-index" aria-hidden="true">2</span> Who needs shelter?</legend><div class="stepper">' +
      ["men", "women", "children"].map((k) => '<label><span class="label">' + k[0].toUpperCase() + k.slice(1) + '</span><span class="ctl"><button type="button" data-step="-1" data-k="' + k +
        '" aria-label="Fewer ' + k + '">−</button><input type="number" min="0" max="20" name="' + k + '" value="' + (k === "men" ? 1 : 0) +
        '" inputmode="numeric"><button type="button" data-step="1" data-k="' + k + '" aria-label="More ' + k + '">+</button></span></label>').join("") +
      '</div><label class="field" style="margin-top:.7rem"><span>Special need</span><select name="special"><option value="">None</option>' +
      '<option value="recovery">Unwell, needs a recovery shelter</option><option value="disabled">Person with a disability</option>' +
      '<option value="drug-recovery">Needs a drug rehabilitation shelter</option></select></label></fieldset>' +
      '<fieldset><legend>Photo (optional)</legend><div class="photo-box" id="photo"></div></fieldset>' +
      '<label class="field"><span>Notes for the shelter (optional)</span><textarea name="notes" maxlength="500" placeholder="Landmark, what they are wearing, any health concern"></textarea></label>' +
      '<fieldset><legend><span class="form-index" aria-hidden="true">3</span> Transport</legend><div class="radios">' +
      '<label class="radio"><input type="radio" name="transport" value="self" checked><span>I will take them<small>You drive or walk them to the shelter.</small></span></label>' +
      '<label class="radio"><input type="radio" name="transport" value="help"><span>I can’t transport them<small>Helpers who offered rides within ' + esc(S.cfg.transportRadiusKm) + ' km are asked. The first to accept drives.</small></span></label>' +
      '<label class="radio"><input type="radio" name="transport" value=""><span>Decide later<small>The shelter is asked now; choose transport once it answers.</small></span></label>' +
      "</div></fieldset>" +
      '<div id="err"></div><div class="sticky-submit"><button class="btn btn-primary btn-block big-cta" id="send">Send to the nearest shelter</button></div>' +
      "</div></form>");

    const st = { point: null, gps: null, source: null, photo: null, photoUrl: null };
    const map = M.makeMap($("#pickmap", v), S.cfg, { zoom: 12, zoomAnimation: false });
    let marker = null, circle = null;

    function place(lat, lng, source) {
      st.point = { lat, lng };
      st.source = source;
      if (!marker) {
        marker = L.marker([lat, lng], { draggable: true, icon: M.pinIcon("pickup"), autoPan: true }).addTo(map);
        marker.on("dragend", () => {
          const p = marker.getLatLng();
          st.point = { lat: p.lat, lng: p.lng };
          st.source = st.gps ? "gps-adjusted" : "manual";
          gpsLine(st.gps ? "good" : "", st.gps ? "Pin moved from your GPS position. The shelter will use the pin." : "Pin placed by hand.");
        });
      } else marker.setLatLng([lat, lng]);
    }
    map.on("click", (e) => {
      place(e.latlng.lat, e.latlng.lng, st.gps ? "gps-adjusted" : "manual");
      gpsLine(st.gps ? "good" : "", st.gps ? "Pin moved from your GPS position." : "Pin placed by hand.");
    });

    function gpsLine(kind, text) {
      $("#gps", v).innerHTML = '<span class="gps-dot ' + kind + '"></span><span>' + text + "</span>";
    }

    function locate() {
      if (!navigator.geolocation) {
        gpsLine("bad", "This browser cannot use GPS. Tap the map where the person is, or use the options below.");
        $("#manual", v).open = true;
        return;
      }
      if (!window.isSecureContext) {
        gpsLine("bad", "GPS needs a secure (https) connection. Tap the map where the person is, or use the options below.");
        $("#manual", v).open = true;
        return;
      }
      gpsLine("", "Finding your location…");
      navigator.geolocation.getCurrentPosition((p) => {
        const c = p.coords;
        st.gps = { lat: c.latitude, lng: c.longitude, accuracy: Math.round(c.accuracy), at: new Date(p.timestamp || Date.now()).toISOString() };
        place(c.latitude, c.longitude, "gps");
        if (circle) circle.remove();
        circle = L.circle([c.latitude, c.longitude], { radius: c.accuracy, color: "#9cc4e4", weight: 1, fillOpacity: 0.12 }).addTo(map);
        map.setView([c.latitude, c.longitude], c.accuracy > 300 ? 15 : 17, { animate: false });
        if (c.accuracy <= 50) gpsLine("good", "Located within " + Math.round(c.accuracy) + " m. Check the pin is where the person is.");
        else if (c.accuracy <= 300) gpsLine("rough", "Location is approximate (within " + Math.round(c.accuracy) + " m). Drag the pin to the exact spot.");
        else gpsLine("bad", "Location is very rough (within " + Math.round(c.accuracy) + " m). Move the pin to the exact spot before sending.");
      }, (err) => {
        const msg = err.code === 1 ? "Location permission is off. Tap the map where the person is, or use the options below."
          : err.code === 3 ? "GPS took too long. Tap the map where the person is, or try again."
            : "Your phone could not get a GPS fix. Tap the map where the person is, or try again outdoors.";
        gpsLine("bad", msg);
        $("#manual", v).open = true;
      }, { enableHighAccuracy: true, timeout: 15000, maximumAge: 30000 });
    }
    locate();
    $("#retry-gps", v).onclick = locate;

    shelters().then((d) => {
      $("#jumplist", v).innerHTML = d.shelters.filter((s) => s.lat != null).map((s) => '<option value="' + esc(s.name + " (NS " + s.id + ")") + '">').join("");
      $("#jump", v).onchange = (ev) => {
        const m = /\(NS (\w+)\)$/.exec(ev.target.value);
        const s = m && d.shelters.find((x) => x.id === m[1]);
        if (s) { map.setView([s.lat, s.lng], 16); gpsLine("", "Now tap the map exactly where the person is."); }
      };
    }).catch(() => {});

    $("#coords", v).onchange = (ev) => {
      const t = ev.target.value;
      const m = /(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)/.exec(t) || /@(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)/.exec(t);
      if (!m) { gpsLine("bad", "Could not read coordinates from that text."); return; }
      const lat = parseFloat(m[1]), lng = parseFloat(m[2]);
      place(lat, lng, "manual");
      map.setView([lat, lng], 17);
      gpsLine("", "Pin placed from the coordinates you pasted. Check it on the map.");
    };

    $$("[data-step]", v).forEach((b) => b.onclick = () => {
      const inp = $('input[name="' + b.dataset.k + '"]', v);
      inp.value = Math.max(0, Math.min(20, (parseInt(inp.value, 10) || 0) + parseInt(b.dataset.step, 10)));
    });

    // Photo: camera or gallery, preview, remove or replace, consent. Re-encoded on the phone.
    function drawPhoto() {
      const box = $("#photo", v);
      if (!st.photo) {
        box.innerHTML = '<p class="hint">Helps the driver and shelter find the right person. Only take one if the person agrees.</p>' +
          '<div class="actions-row"><label class="btn filebtn">Take photo<input type="file" accept="image/jpeg,image/png,image/webp" capture="environment" id="cam"></label>' +
          '<label class="btn btn-ghost filebtn">Choose from gallery<input type="file" accept="image/jpeg,image/png,image/webp" id="gal"></label></div><div id="photo-err"></div>';
        $("#cam", v).onchange = pick; $("#gal", v).onchange = pick;
        return;
      }
      box.innerHTML = '<div class="photo-preview"><img alt="Photo preview" src="' + st.photoUrl + '"></div>' +
        '<p class="hint">' + Math.round(st.photo.size / 1024) + " KB after shrinking. Seen only by the shelter operator, the driver who accepts, and DUSIB administrators.</p>" +
        '<label class="check"><input type="checkbox" id="consent"><span>The person agreed to this photo</span></label>' +
        '<div class="actions-row"><label class="btn btn-ghost filebtn">Replace<input type="file" accept="image/jpeg,image/png,image/webp" id="gal"></label>' +
        '<button type="button" class="btn btn-danger" id="rm">Remove photo</button></div>';
      $("#gal", v).onchange = pick;
      $("#rm", v).onclick = () => { URL.revokeObjectURL(st.photoUrl); st.photo = null; st.photoUrl = null; drawPhoto(); };
    }
    async function pick(ev) {
      const file = ev.target.files && ev.target.files[0];
      if (!file) return;
      try {
        const blob = await compressPhoto(file, S.cfg.photoMaxBytes);
        if (st.photoUrl) URL.revokeObjectURL(st.photoUrl);
        st.photo = blob;
        st.photoUrl = URL.createObjectURL(blob);
        drawPhoto();
      } catch (e) {
        drawPhoto();
        $("#photo-err", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>";
      }
    }
    drawPhoto();

    $("#f", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      const err = $("#err", v);
      err.innerHTML = "";
      if (!st.point) { err.innerHTML = '<div class="error">Put the pin where the person is first.</div>'; return; }
      const party = { men: +f.get("men") || 0, women: +f.get("women") || 0, children: +f.get("children") || 0, special: f.get("special") || null };
      if (party.men + party.women + party.children === 0) { err.innerHTML = '<div class="error">Add at least one person.</div>'; return; }
      if (st.photo && !($("#consent", v) && $("#consent", v).checked)) {
        err.innerHTML = '<div class="error">Confirm the person agreed to the photo, or remove it.</div>'; return;
      }
      const btn = $("#send", v);
      btn.dataset.busyText = "Submitting request…";
      await act(btn, async () => {
        let photoId = null;
        if (st.photo) {
          const up = await api("POST", "/api/uploads", st.photo, "image/jpeg");
          // The photo check could not see a person. Nothing is blocked: the helper decides.
          if (up.noPersonSeen && !window.confirm("We can’t see a person in this photo. Send anyway?")) {
            err.innerHTML = '<div class="error">Not sent. Retake the photo or remove it, then send again.</div>';
            return;
          }
          photoId = up.photoId;
        }
        const pickup = { lat: st.point.lat, lng: st.point.lng, source: st.source || "manual",
          accuracy: st.source === "manual" ? null : (st.gps && st.gps.accuracy), at: (st.gps && st.source !== "manual") ? st.gps.at : new Date().toISOString() };
        const r = await api("POST", "/api/requests", {
          pickup, party, notes: f.get("notes"), transport: f.get("transport") || undefined,
          photoId: photoId || undefined, photoConsent: photoId ? true : undefined,
        });
        sessionStorage.setItem("wr-submitted", r.id);
        go("#/r/" + r.id);
      });
    };
    return { destroy: () => { map.remove(); if (st.photoUrl) URL.revokeObjectURL(st.photoUrl); } };
  }

  async function compressPhoto(file, maxBytes) {
    const ok = ["image/jpeg", "image/png", "image/webp"];
    if (file.type && !ok.includes(file.type)) throw new Error("Use a JPG, PNG or WebP photo.");
    if (file.size > 30 * 1024 * 1024) throw new Error("That photo is over 30 MB. Choose a smaller one.");
    let img;
    try {
      img = await createImageBitmap(file, { imageOrientation: "from-image" });
    } catch (e) {
      img = await new Promise((resolve, reject) => {
        const i = new Image();
        i.onload = () => resolve(i);
        i.onerror = () => reject(new Error("That file could not be read as a photo."));
        i.src = URL.createObjectURL(file);
      });
    }
    const w0 = img.width, h0 = img.height;
    for (const [max, q] of [[1600, 0.82], [1280, 0.72], [960, 0.62]]) {
      const scale = Math.min(1, max / Math.max(w0, h0));
      const c = document.createElement("canvas");
      c.width = Math.round(w0 * scale); c.height = Math.round(h0 * scale);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      const blob = await new Promise((res) => c.toBlob(res, "image/jpeg", q));
      if (blob && blob.size <= maxBytes) return blob;
    }
    throw new Error("The photo is still too large after shrinking. Try another one.");
  }

  // ------------------------------------------------------------------ request detail
  function viewRequest(rid) {
    const v = setView('<div id="req"><p class="hint">Loading…</p></div>');
    const st = { r: null, map: null, layers: null, fitted: false, loading: false, again: false };

    async function load() {
      if (st.loading) { st.again = true; return; }
      st.loading = true;
      try {
        const r = await api("GET", "/api/requests/" + rid);
        st.r = r;
        draw(r);
        Track.sync(r);
      } catch (e) {
        $("#req", v).innerHTML = '<div class="error">' + esc(e.message) + '</div><p><a href="#/">Back</a></p>';
      } finally {
        st.loading = false;
        if (st.again) { st.again = false; load(); }
      }
    }

    function ensureMap() {
      const el = $("#rmap", v);
      if (!el) return null;
      if (st.map && st.map.getContainer() === el) return st.map;
      if (st.map) st.map.remove();
      st.map = M.makeMap(el, S.cfg, { zoom: 13, zoomAnimation: false });
      st.layers = L.layerGroup().addTo(st.map);
      st.fitted = false;
      return st.map;
    }

    function drawMap(r) {
      const map = ensureMap();
      if (!map) return;
      st.layers.clearLayers();
      const pts = [];
      if (r.access === "offer") {
        L.circle([r.area.lat, r.area.lng], { radius: r.area.radiusM, color: "#f2a33a", weight: 2, fillOpacity: 0.12, dashArray: "6 6" }).addTo(st.layers)
          .bindPopup("The exact spot is shared once you accept.");
        pts.push([r.area.lat, r.area.lng]);
      } else {
        const p = r.pickup;
        L.marker([p.lat, p.lng], { icon: M.pinIcon("pickup") }).addTo(st.layers).bindPopup("Pickup point" + (p.accuracy ? " (±" + Math.round(p.accuracy) + " m)" : ""));
        if (p.accuracy) L.circle([p.lat, p.lng], { radius: p.accuracy, color: "#f2a33a", weight: 1, fillOpacity: 0.08 }).addTo(st.layers);
        pts.push([p.lat, p.lng]);
        if (r.destination && r.destination.shelter.lat != null) {
          const s = r.destination.shelter;
          L.marker([s.lat, s.lng], { icon: M.pinIcon(r.destination.confirmed ? "shelter" : "pending") }).addTo(st.layers)
            .bindPopup(esc(s.name) + (r.destination.confirmed ? " (confirmed)" : " (waiting for the operator)"));
          pts.push([s.lat, s.lng]);
        }
        if (r.route && r.route.polyline && r.destination && r.route.shelterId === r.destination.shelter.id && !(r.allowed && r.allowed.directions)) {
          const line = M.decodePolyline(r.route.polyline);
          L.polyline(line, { color: "#111a26", weight: 9, opacity: 0.7 }).addTo(st.layers);
          L.polyline(line, { color: r.destination.confirmed ? "#6cc3a0" : "#f2a33a", weight: 5 }).addTo(st.layers);
          line.forEach((x) => pts.push(x));
        }
        if (r.tracker) {
          L.marker([r.tracker.lat, r.tracker.lng], { icon: M.pinIcon("driver"), zIndexOffset: 1000 }).addTo(st.layers)
            .bindPopup("Driver, " + esc(M.ago(r.tracker.at)));
          pts.push([r.tracker.lat, r.tracker.lng]);
        }
      }
      if (!st.fitted && pts.length) {
        if (pts.length === 1) map.setView(pts[0], 15, { animate: false }); else map.fitBounds(pts, { padding: [36, 36], maxZoom: 16, animate: false });
        st.fitted = true;
      }
    }

    function explain(r) {
      const me = S.me;
      if (r.access === "offer") {
        return esc(r.partyText) + " need" + (r.partySize === 1 ? "s" : "") + " a ride, about " + esc(M.fmtDist(r.distanceM)) + " from you. " +
          (r.destinationConfirmed ? "A shelter has confirmed a bed." : "A shelter is being asked now.") +
          " The exact pickup point and the shelter are shown once you accept.";
      }
      const d = r.destination, name = d ? esc(d.shelter.name) : "";
      const isOp = me.role === "operator";
      const lastNo = (r.attempts || []).filter((a) => ["rejected", "withdrawn", "timeout"].includes(a.decision)).slice(-1)[0];
      switch (r.status) {
        case "REQUEST_CREATED": return "Looking for the nearest suitable shelter by road…";
        case "OPERATOR_PENDING":
        case "SHELTER_PENDING":
          if (isOp) return "Answer now: accept if you have a bed for " + esc(r.partyText) + ", or decline with a reason so the next shelter is asked.";
          return "Asked " + name + (d.attempt ? ", " + esc(M.fmtDist(d.attempt.distanceM)) + (d.attempt.durationS ? " / " + esc(M.fmtDur(d.attempt.durationS)) + " by road" : "") : "") +
            ". If the operator doesn’t answer in time, the next shelter is asked automatically.";
        case "TRANSPORT_REQUIRED":
          return "Asking helpers who offered rides within " + esc(r.transport.radiusKm) + " km." +
            (r.transport.offers ? " " + esc(r.transport.offers.open) + " notified so far." : "") + (d ? " " + name + (d.confirmed ? " has confirmed a bed." : " is being asked meanwhile.") : "");
        case "TRANSPORT_ASSIGNED": return "Bed confirmed at " + name + ". " + esc(r.transport.driver ? r.transport.driver.name : "The driver") + " is driving.";
        case "SHELTER_ACCEPTED": return "Bed confirmed at " + name + ". Start the trip when you set off; your location is shared with the shelter until you arrive.";
        case "IN_TRANSIT": return d && !d.confirmed
          ? "On the way to " + name + ", which has not confirmed a bed yet. If it declines, the next shelter is asked from the driver’s position."
          : "On the way to " + name + ". The driver’s location is shared with the shelter.";
        case "REROUTING": return (lastNo ? esc(lastNo.name) + (lastNo.decision === "timeout" ? " did not answer" : " declined" + (lastNo.reasonText ? " (" + esc(lastNo.reasonText) + ")" : "")) + ". " : "") +
          (d ? "Now asking " + name + (r.phase === "IN_TRANSIT" ? ", measured from the driver’s current position." : ".") : "Finding the next shelter…");
        case "ARRIVED": return isOp ? "They are at your gate. Confirm once they are inside." : "Arrived at " + name + ". Waiting for the operator to confirm the handover.";
        case "COMPLETED": return "Handed over at " + name + " " + esc(M.fmtTime(r.closedAt)) + ". Thank you.";
        case "CANCELLED": return "Cancelled: " + esc(r.closeReasonText || r.closeReason || "") + ".";
        case "ESCALATED": return "No shelter has confirmed after " + esc(r.excludedCount) + " tried. DUSIB administrators have been alerted. Keep the person warm; in an emergency call 112.";
        default: return "";
      }
    }

    function navLink(r) {
      const me = S.me;
      if (r.allowed && r.allowed.directions) return "";  // the directions panel above has its own Google Maps link
      const isDriver = r.transport && r.transport.driver && r.transport.driver.id === me.id || (r.transportState === "SELF" && r.createdBy && r.createdBy.id === me.id);
      if (!isDriver) return "";
      if (r.transportState === "ASSIGNED" && r.phase === "OPEN") {
        return '<a class="btn btn-ghost" target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&destination=' + r.pickup.lat + "," + r.pickup.lng + '&travelmode=driving">Navigate to the pickup point</a>';
      }
      if (r.destination && r.destination.shelter.lat != null && ["OPEN", "IN_TRANSIT"].includes(r.phase)) {
        const s = r.destination.shelter;
        return '<a class="btn btn-ghost" target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&destination=' + s.lat + "," + s.lng + '&travelmode=driving">Navigate to ' + esc(s.name) + " in Google Maps</a>";
      }
      return "";
    }

    function actionsHtml(r) {
      const a = r.allowed || {};
      const out = [];
      if (a.claim) out.push('<button class="btn btn-primary" data-act="claim">I’ll drive them</button><p class="hint">You will see the exact spot, notes and photo once you accept. If someone else accepted first, you will be told.</p>');
      if (a.decide) out.push('<div class="row2"><button class="btn btn-ok" data-act="accept">Accept: we have a bed</button><button class="btn btn-danger" data-act="reject">Decline</button></div>' +
        (r.offerExpiresAt ? '<p class="hint">Answer within <span class="countdown" data-until="' + esc(r.offerExpiresAt) + '"></span>, or the next shelter is asked.</p>' : ""));
      if (a.complete) out.push('<button class="btn btn-ok" data-act="complete">Confirm they are inside</button>');
      if (a.transportSelf && a.transportHelp) out.push('<div class="row2"><button class="btn btn-primary" data-act="self">I will take them</button><button class="btn" data-act="help">Ask helpers nearby</button></div>');
      else if (a.transportSelf) out.push('<button class="btn" data-act="self">I will take them myself instead</button>');
      else if (a.transportHelp) out.push('<button class="btn" data-act="help">I can’t take them: ask helpers nearby</button>');
      // Offer only circles wider than the one already searched, starting with the next one up.
      const nowKm = (r.transport && r.transport.radiusKm) || 0;
      const wider = [3, 5, 8, 12, 15].filter((k) => k > nowKm);
      const radii = wider.length ? wider : [15];
      if (a.rebroadcast) out.push('<div class="row2"><select id="radius" aria-label="Search radius">' + radii.map((k, i) => '<option value="' + k + '"' + (i === 0 ? " selected" : "") + ">Within " + k + " km</option>").join("") +
        '</select><button class="btn" data-act="rebroadcast">Ask more helpers</button></div>');
      if (a.start) out.push('<button class="btn btn-primary" data-act="start">Start the trip</button>' +
        (r.shelterState !== "ACCEPTED" ? '<p class="hint warn-text">The shelter hasn’t confirmed yet. Start only if waiting is unsafe; if it declines, you will be rerouted from where you are.</p>' : ""));
      if (a.arrive) out.push('<button class="btn btn-ok" data-act="arrive">We have arrived</button>');
      const nav = navLink(r);
      if (nav) out.push(nav);
      if (a.reroute && r.phase === "IN_TRANSIT") out.push('<button class="btn btn-ghost" data-act="reroute">Recalculate route from my position</button>');
      if (a.withdraw) out.push('<button class="btn btn-danger" data-act="withdraw">We can no longer take them</button>');
      if (a.release) out.push('<button class="btn btn-danger" data-act="release">I can no longer drive</button>');
      if (a.retry) out.push('<div class="row2"><button class="btn btn-primary" data-act="widen">Search wider (40 km)</button><button class="btn" data-act="pick">Ask a specific shelter</button></div>');
      if (a.cancel) out.push('<button class="btn btn-ghost" data-act="cancel">Cancel this rescue</button>');
      return out.join("");
    }

    function reasonSheet(title, cta, cb) {
      sheet("<h2>" + esc(title) + '</h2><div class="radios">' +
        [["no_beds", "No available beds"], ["temporarily_unavailable", "Shelter temporarily unavailable"], ["other", "Other operational reason"]]
          .map(([k, t], i) => '<label class="radio"><input type="radio" name="reason" value="' + k + '"' + (i === 0 ? " checked" : "") + "><span>" + esc(t) + "</span></label>").join("") +
        '</div><label class="field"><span>Note (required for other reasons)</span><textarea name="note" maxlength="300"></textarea></label><div id="serr"></div>' +
        '<div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Back</button><button class="btn btn-danger" value="ok">' + esc(cta) + "</button></div>",
      async (fd, btn, form) => {
        try { busy(btn, true); await cb(fd.get("reason"), fd.get("note")); return true; }
        catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
        finally { busy(btn, false); }
      });
    }

    async function doAct(name, btn) {
      const r = st.r;
      const post = (path, body) => api("POST", "/api/requests/" + rid + path, body || {});
      const done = (x) => { if (x && x.id) { st.r = x; draw(x); Track.sync(x); } else load(); };
      switch (name) {
        case "claim": {
          const x = await act(btn, () => post("/transport/claim"));
          if (x) { toast("You’re driving", "The helper and the shelter have been told."); done(x); } else load();
          return;
        }
        case "accept": return done(await act(btn, () => post("/decision", { decision: "accept" })));
        case "reject": return reasonSheet("Why can’t you take them?", "Decline", async (reason, note) => done(await post("/decision", { decision: "reject", reason, note })));
        case "withdraw": return reasonSheet("Why can’t you take them now?", "Withdraw acceptance", async (reason, note) => done(await post("/withdraw", { reason, note })));
        case "complete": return done(await act(btn, () => post("/complete", {})));
        case "self": return done(await act(btn, () => post("/transport", { mode: "self" })));
        case "help": return done(await act(btn, () => post("/transport", { mode: "help" })));
        case "rebroadcast": {
          const out = await act(btn, () => post("/transport/rebroadcast", { radiusKm: +$("#radius", v).value }));
          const km = $("#radius", v) ? $("#radius", v).value : "";
          if (out) {
            toast(out.notified ? out.notified + " more helper" + (out.notified > 1 ? "s" : "") + " asked within " + km + " km" : "No new helpers within " + km + " km",
              out.notified ? "" : " Everyone in that area has already been asked. Try a wider circle, or take them yourself.", { key: "rebroadcast" });
            done(out.request);
          }
          return;
        }
        case "release": return done(await act(btn, () => post("/transport/release")));
        case "start": {
          const x = await act(btn, () => post("/start"));
          if (x) { done(x); Track.start(rid); }
          return;
        }
        case "arrive": {
          const x = await act(btn, () => post("/arrived"));
          if (x) { Track.stop(); done(x); }
          return;
        }
        case "reroute": return done(await act(btn, () => post("/reroute")));
        case "cancel":
          return sheet('<h2>Cancel this rescue?</h2><div class="radios">' +
            [["person_declined", "The person did not want to go"], ["person_left", "The person left before pickup"], ["duplicate", "Duplicate request"], ["other", "Other reason"]]
              .map(([k, t], i) => '<label class="radio"><input type="radio" name="reason" value="' + k + '"' + (i === 0 ? " checked" : "") + "><span>" + esc(t) + "</span></label>").join("") +
            '</div><label class="field"><span>Note (optional)</span><textarea name="note" maxlength="300"></textarea></label><div id="serr"></div>' +
            '<div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Keep it open</button><button class="btn btn-danger" value="ok">Cancel rescue</button></div>',
          async (fd, b, form) => {
            try { busy(b, true); done(await post("/cancel", { reason: fd.get("reason"), note: fd.get("note") })); return true; }
            catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
            finally { busy(b, false); }
          });
        case "widen": return done(await act(btn, () => post("/retry", {})));
        case "pick": {
          const data = await shelters(true);
          const excluded = new Set((r.attempts || []).map((x) => x.shelterId));
          const opts = data.shelters.filter((s) => s.hasOperator && s.lat != null && !excluded.has(s.id))
            .map((s) => '<option value="' + esc(s.id) + '">NS ' + esc(s.id) + " · " + esc(s.name) + " · " + esc((s.availability || {}).reason || "") + "</option>").join("");
          return sheet('<h2>Ask a specific shelter</h2><p class="hint">Shelters that already declined are not listed.</p><label class="field"><span>Shelter</span><select name="sid" required>' + opts +
            '</select></label><div id="serr"></div><div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Back</button><button class="btn btn-primary" value="ok">Ask this shelter</button></div>',
          async (fd, b, form) => {
            try { busy(b, true); done(await post("/retry", { shelterId: fd.get("sid") })); return true; }
            catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
            finally { busy(b, false); }
          });
        }
        default: return null;
      }
    }

    function draw(r) {
      const root = $("#req", v);
      if (r.access === "past") {
        const d = r.yourDecision || {};
        root.innerHTML = '<h1 class="page-title">Request for ' + esc(r.partyText) + '</h1><p class="lead">Your shelter was asked ' + esc(M.fmtTime(d.askedAt)) +
          " and " + esc(d.decision === "rejected" ? "declined (" + (d.reasonText || "") + ")" : d.decision === "timeout" ? "did not answer in time" : d.decision || "was asked") +
          ". Another shelter is handling it now, so details are no longer shown to you.</p><p><a href=\"#/\">Back to your shelter</a></p>";
        return;
      }
      const isNew = !$("#rmap", v);
      if (isNew) {
        root.innerHTML = '<div id="head"></div><div id="primary"></div><section class="nav" id="navbox" aria-label="Directions" hidden></section><div id="track"></div><div class="req-grid"><div class="reqmap" id="rmap" role="region" aria-label="Map of this rescue"></div><div id="side"></div></div>' +
          '<div id="below"></div>';
      }
      const head = $("#head", root);
      if (sessionStorage.getItem("wr-submitted") === r.id) { st.justSent = true; sessionStorage.removeItem("wr-submitted"); }
      const justSent = !!st.justSent;
      const headHtml = (justSent ? '<div class="submitted" role="status"><strong>Request submitted</strong><span>' +
          (r.destination ? esc(r.destination.shelter.name) + " has been asked for a bed." : "WarmRoute is asking the nearest shelter now.") +
          " This page updates by itself; you will also get a notification at each step.</span></div>" : "") +
        '<p class="status-line ' + esc((STATUS[r.status] || ["", ""])[1]) + '"><span class="dot" aria-hidden="true"></span>' +
          esc(r.status === "IN_TRANSIT" && r.destination && !r.destination.confirmed ? "On the way, bed not confirmed yet" : (STATUS[r.status] || [r.status])[0]) +
          (r.tracker && ["OPEN", "IN_TRANSIT"].includes(r.phase) ? '<span class="seen">driver seen ' + esc(M.ago(r.tracker.at)) + "</span>" : "") + "</p>" +
        '<h1 class="rescue-title">' + esc(headline(r)) + "</h1>" +
        '<p class="explain">' + explain(r) + "</p>";
      if (st.headHtml !== headHtml || isNew) {
        head.innerHTML = headHtml;
        st.headHtml = headHtml;
      }
      const acts = actionsHtml(r);
      // The page refreshes every few seconds. Redraw a part only when it changed, and keep what the person
      // was doing there: an open dropdown, the radius they picked, a section they opened.
      st.parts = st.parts || {};
      const put = (sel, html) => {
        const el = $(sel, root);
        if (!isNew && st.parts[sel] === html) return;
        const radius = $("#radius", el), picked = radius && radius.dataset.touched ? radius.value : null;
        const open = new Set($$("details[open] > summary", el).map((x) => x.textContent));
        el.innerHTML = html;
        st.parts[sel] = html;
        const again = $("#radius", el);
        if (again && picked && [...again.options].some((o) => o.value === picked)) { again.value = picked; again.dataset.touched = "1"; }
        $$("details > summary", el).forEach((x) => { if (open.has(x.textContent)) x.parentElement.open = true; });
      };
      put("#primary", acts ? '<div class="primary-actions">' + acts + "</div>" :
        (r.access === "offer" ? '<p class="hint">' + (r.offer && r.offer.outcome === "fulfilled" ? "Another helper is driving. Thank you." : "This request no longer needs a driver.") + "</p>" : ""));
      put("#track", tracker(r));
      put("#side", side(r));
      put("#below", below(r));
      const rad = $("#radius", root);
      if (rad) rad.onchange = () => { rad.dataset.touched = "1"; };
      $$("[data-act]", root).forEach((b) => b.onclick = () => doAct(b.dataset.act, b));
      drawMap(r);
      if (isNew || !st.nav) {
        if (st.nav) st.nav.destroy();
        st.nav = window.WRNav.create({ rid, container: $("#navbox", root), getMap: () => st.map, api, me: S.me });
      }
      st.nav.sync(r);
      tickCountdowns();
    }

    // The page's headline says, in words, who this is about and what is true now.
    function headline(r) {
      const who = (r.partyText || "Someone").replace(/^./, (c) => c.toUpperCase());
      const many = (r.partySize || 1) > 1;
      if (r.status === "COMPLETED") return who + (many ? " are" : " is") + " safely inside";
      if (r.status === "CANCELLED") return "Rescue cancelled";
      if (r.phase === "ARRIVED") return who + (many ? " are" : " is") + " at the shelter gate";
      if (r.phase === "IN_TRANSIT") return who + (many ? " are" : " is") + " on the way to " + (r.destination && r.destination.confirmed ? "a bed" : "a shelter");
      if (r.access === "offer") return who + (many ? " need" : " needs") + " a ride";
      const driving = r.transport && r.transport.driver && S.me && r.transport.driver.id === S.me.id;
      if (driving && r.phase === "OPEN") return "Pick up " + (r.partyText || "them");
      return who + (many ? " need" : " needs") + " a bed tonight";
    }

    // How far the rescue has got: every stage with a tick and its time, and a percentage.
    function tracker(r) {
      if (r.access === "offer") return "";
      const evAt = (...types) => { const e = (r.events || []).find((x) => types.includes(x.type)); return e ? e.at : null; };
      const done = r.status === "COMPLETED";
      const inTransit = ["IN_TRANSIT", "ARRIVED"].includes(r.phase) || done;
      const arrived = r.phase === "ARRIVED" || r.status === "ARRIVED" || done;
      // Only an operator's yes confirms a bed. Setting off early does not; arriving is only allowed after a yes.
      const confirmed = !!(r.destination && r.destination.confirmed) || arrived;
      const asked = (r.attempts || []).length > 0 || confirmed;
      const declined = (r.attempts || []).filter((a) => ["rejected", "timeout", "withdrawn"].includes(a.decision)).length;
      const self = r.transportState === "SELF";
      const driverOk = ["SELF", "ASSIGNED"].includes(r.transportState) || inTransit;
      const dest = r.destination ? r.destination.shelter.name : "";
      const steps = [
        { name: "Request submitted", ok: true, at: r.createdAt, detail: esc(r.partyText || "") },
        { name: "Shelter asked", ok: asked, at: evAt("shelter_asked"),
          detail: asked ? (declined ? esc(declined) + " declined, now asking " + esc(dest) : esc(dest)) : "Finding the nearest shelter" },
        { name: "Bed confirmed", ok: confirmed, at: evAt("shelter_accepted"), detail: confirmed ? esc(dest) : "Waiting for the shelter’s answer" },
        { name: self ? "Helper is taking them" : "Driver assigned", ok: driverOk, at: evAt("transport_assigned", "transport_self"),
          detail: driverOk ? (self ? "You or the helper" : esc(r.transport && r.transport.driver ? r.transport.driver.name + (r.transport.driver.vehicle ? " (" + r.transport.driver.vehicle + ")" : "") : "A helper"))
            : (r.transportState === "REQUIRED" ? "Asking helpers who offered rides" : "Choose who takes them") },
        { name: "On the way", ok: inTransit, at: evAt("trip_started"),
          detail: inTransit ? "To " + esc(dest) + (confirmed ? "" : ", bed not confirmed yet") : "" },
        { name: "Arrived at the shelter", ok: arrived, at: evAt("arrived"), detail: "" },
        { name: "Safely inside", ok: done, at: evAt("completed"), detail: done ? "Handover confirmed" : "" },
      ];
      if (["CANCELLED", "ESCALATED"].includes(r.status)) {
        return '<div class="tracker stopped"><p class="tracker-head"><strong>' + (r.status === "CANCELLED" ? "Rescue cancelled" : "Needs an administrator") + "</strong></p></div>";
      }
      const n = steps.filter((s) => s.ok).length;
      const pct = Math.round((n / steps.length) * 100);
      const cur = steps.findIndex((s) => !s.ok);
      return '<div class="tracker" role="group" aria-label="Rescue progress">' +
        '<p class="tracker-head"><strong>' + pct + "% complete</strong><span>" + n + " of " + steps.length + " stages done</span></p>" +
        '<div class="tracker-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + pct + '"><span style="width:' + pct + '%"></span></div>' +
        '<ol class="tracker-steps">' + steps.map((s, i) =>
          '<li class="' + (s.ok ? "ok" : i === cur ? "now" : "") + '"' + (i === cur ? ' aria-current="step"' : "") + '><span class="dot" aria-hidden="true">' + (s.ok ? "✓" : "") + "</span>" +
          '<div><strong>' + esc(s.name) + "</strong>" + (s.at && s.ok ? '<time>' + esc(M.fmtTime(s.at)) + "</time>" : "") +
          (s.detail ? "<small>" + s.detail + "</small>" : "") + "</div></li>").join("") + "</ol></div>";
    }

    function chips(r) {
      if (r.access === "offer") return "";
      const c = [];
      c.push('<span class="chip' + (r.shelterState === "ACCEPTED" ? " on" : r.shelterState === "EXHAUSTED" ? " warn" : "") + '">Shelter: ' +
        esc({ SEARCHING: "searching", PENDING: "waiting for answer", ACCEPTED: "confirmed", EXHAUSTED: "none left" }[r.shelterState]) + "</span>");
      c.push('<span class="chip' + (["SELF", "ASSIGNED"].includes(r.transportState) ? " on" : "") + '">Transport: ' +
        esc({ UNDECIDED: "not decided", SELF: "the helper", REQUIRED: "looking for a driver", ASSIGNED: "driver assigned" }[r.transportState]) + "</span>");
      if (r.excludedCount) c.push('<span class="chip warn">' + esc(r.excludedCount) + " shelter" + (r.excludedCount > 1 ? "s" : "") + " declined</span>");
      if (r.tracker && ["IN_TRANSIT", "OPEN"].includes(r.phase)) c.push('<span class="chip">Driver seen ' + esc(M.ago(r.tracker.at)) + "</span>");
      return '<div class="chips">' + c.join("") + "</div>";
    }

    function side(r) {
      const me = S.me;
      if (r.access === "offer") {
        return '<section class="sheet-sec"><h2>The ride</h2><dl class="kv"><dt>Distance</dt><dd>' + esc(M.fmtDist(r.distanceM)) + " from you</dd>" +
          "<dt>Reported</dt><dd>" + esc(M.ago(r.createdAt)) + "</dd><dt>Shelter</dt><dd>" + (r.destinationConfirmed ? "Bed confirmed" : "Being confirmed") + "</dd></dl></section>";
      }
      const parts = [];
      const d = r.destination;
      if (d) {
        const s = d.shelter, at = d.attempt || {};
        const leg = r.route && r.route.shelterId === s.id ? r.route : null;
        parts.push('<section class="sheet-sec"><h2>' + (d.confirmed ? "Shelter, bed confirmed" : "Shelter being asked") + '</h2><p class="sheet-name">' + esc(s.name) + "</p>" +
          '<p class="hint">NS ' + esc(s.id) + ", " + esc(s.capacity) + " beds" + (s.purpose ? ", for " + esc(s.purpose) : "") + "</p>" +
          '<dl class="kv">' +
          (leg ? "<dt>By road</dt><dd>" + esc(M.fmtDist(leg.distanceM)) + ", about " + esc(M.fmtDur(leg.durationS)) + " from the " + (leg.originKind === "driver" ? "driver’s position" : "pickup point") + "</dd>" :
            at.distanceM != null ? "<dt>Distance</dt><dd>" + esc(M.fmtDist(at.distanceM)) + (at.routing === "straight-line" ? ' <span class="hint">as the crow flies</span>' : "") + "</dd>" : "") +
          (d.operator ? "<dt>Operator</dt><dd>" + esc(d.operator.name) + (d.operator.phone && me.role !== "operator" ? ' <a class="tel" href="tel:' + esc(d.operator.phone) + '">' + esc(d.operator.phone) + "</a>" : "") + "</dd>" : "") +
          '</dl><p class="hint">' + availabilityLine(d.availability, d.source) + "</p></section>");
      }
      const p = r.pickup;
      parts.push('<section class="sheet-sec"><h2>Who and where</h2><dl class="kv"><dt>Group</dt><dd>' + esc(r.partyText) + "</dd>" +
        (r.notes ? "<dt>Notes</dt><dd>" + esc(r.notes) + "</dd>" : "") +
        "<dt>Pickup</dt><dd>" + esc({ gps: "Phone GPS", "gps-adjusted": "Phone GPS, pin moved by hand", manual: "Pin placed by hand" }[p.source] || p.source) +
        (p.accuracy ? ", within " + esc(Math.round(p.accuracy)) + " m" : "") + '<br><span class="hint">' + esc(p.lat.toFixed(5) + ", " + p.lng.toFixed(5)) + "</span></dd>" +
        "<dt>Reported by</dt><dd>" + esc(r.createdBy ? r.createdBy.name : "") + (r.createdBy && r.createdBy.phone && r.createdBy.id !== me.id ? ' <a class="tel" href="tel:' + esc(r.createdBy.phone) + '">' + esc(r.createdBy.phone) + "</a>" : "") + "</dd>" +
        (r.transport.driver ? "<dt>Driver</dt><dd>" + esc(r.transport.driver.name) + (r.transport.driver.vehicle ? ", " + esc(r.transport.driver.vehicle) : "") +
          (r.transport.driver.phone && r.transport.driver.id !== me.id ? ' <a class="tel" href="tel:' + esc(r.transport.driver.phone) + '">' + esc(r.transport.driver.phone) + "</a>" : "") + "</dd>" : "") +
        "</dl>" + (r.photo ? '<img class="reqphoto" alt="Photo of the person, shared with consent" src="' + esc(r.photo.url) + '" loading="lazy">' : "") + "</section>");
      if (r.routingNote && !(r.allowed && r.allowed.directions)) parts.push('<p class="hint sheet-foot">' + esc(r.routingNote) + ".</p>");
      const via = r.route && r.route.provider && ROUTE_LABEL[r.route.provider];
      if (via && !(r.allowed && r.allowed.directions)) parts.push('<p class="hint sheet-foot">Routes: ' + esc(via) + ".</p>");
      return parts.join("");
    }

    function below(r) {
      if (r.access === "offer") return "";
      const atts = (r.attempts || []).map((a) => "<tr><td>" + esc(a.seq) + "</td><td>" + esc(a.name) + "<br><span class=\"hint\">NS " + esc(a.shelterId) + "</span></td><td>" +
        esc(M.fmtDist(a.distanceM)) + (a.durationS ? " / " + esc(M.fmtDur(a.durationS)) : "") + "<br><span class=\"hint\">from " + esc(a.originKind === "driver" ? "driver" : "pickup") +
        (a.routing === "straight-line" ? ", straight line" : "") + "</span></td><td>" +
        esc({ accepted: "Accepted", rejected: "Declined", withdrawn: "Withdrew", timeout: "No answer", cancelled: "Cancelled" }[a.decision] || "Waiting") +
        (a.reasonText ? "<br><span class=\"hint\">" + esc(a.reasonText) + (a.note ? ": " + esc(a.note) : "") + "</span>" : "") + "</td></tr>").join("");
      const ev = (r.events || []).map((e) => {
        const cls = /accepted|completed|assigned|arrived/.test(e.type) ? "t-good" : /rejected|withdrawn|timeout|escalated|cancelled/.test(e.type) ? "t-bad" : /asked|started/.test(e.type) ? "t-key" : "";
        return '<li class="' + cls + '"><time>' + esc(M.fmtTime(e.at)) + (e.actor ? ", " + esc(e.actor) : "") + "</time>" + esc(e.message) + "</li>";
      }).join("");
      const n = (r.events || []).length, na = (r.attempts || []).length;
      return (atts ? '<details class="fold"><summary>Shelters asked <span>' + na + "</span></summary>" +
          '<div class="tablewrap"><table class="data"><tr><th>#</th><th>Shelter</th><th>Distance</th><th>Answer</th></tr>' + atts + "</table></div></details>" : "") +
        (ev ? '<details class="fold"><summary>Everything that happened <span>' + n + '</span></summary><ol class="timeline">' + ev + "</ol></details>" : "");
    }

    load();
    return {
      refresh: load,
      onRequest: (id) => { if (id === rid) load(); },
      onNotification: (n) => { if (n.requestId === rid) load(); },
      destroy: () => { if (st.nav) st.nav.destroy(); if (st.map) { try { st.map.stop(); st.map.remove(); } catch (e) { /* map already gone */ } } },
    };
  }

  // ------------------------------------------------------------------ profile
  function viewProfile() {
    const me = S.me;
    const isVol = me.role === "volunteer";
    const v = setView('<p class="role-kicker">' + esc(PROFILES[profileOf(me)].label) + '</p><h1 class="page-title">Profile</h1>' +
      '<form class="form" id="pf"><label class="field"><span>Name</span><input type="text" name="name" value="' + esc(me.name) + '" required minlength="2"></label>' +
      '<p class="hint">Mobile: ' + esc(me.phone) + (me.role === "operator" && me.shelter ? "<br>Operator of " + esc(me.shelter.name) + " (NS " + esc(me.shelter.id) + "). Only a DUSIB administrator can change your shelter." : "") + "</p>" +
      (isVol ? '<label class="check"><input type="checkbox" name="optin"' + (me.transportOptIn ? " checked" : "") + '><span>I can give rides to a shelter<br><small class="hint">Get an alert when someone within ' + esc(S.cfg.transportRadiusKm) + " km of you needs a ride. Switch off to only report people.</small></span></label>" +
        '<label class="field"><span>Vehicle</span><input type="text" name="vehicle" maxlength="60" value="' + esc(me.vehicle || "") + '"></label>' : "") +
      (S.cfg.aws && S.cfg.aws.texts && (me.role === "operator" || (isVol && me.transportOptIn))
        ? '<label class="check"><input type="checkbox" name="sms"' + (me.smsOptIn ? " checked" : "") + '><span>Also text me for urgent requests<br><small class="hint">' +
          (me.role === "operator" ? "A text when a request is waiting for your shelter." : "A text when someone near you needs a ride.") +
          " Texts can be late or not arrive, so keep the app open as well.</small></span></label>" : "") +
      '<button class="btn btn-primary">Save</button></form>' +
      (S.cfg.aws && S.cfg.aws.spokenAlerts && me.role !== "admin" && window.WRSound
        ? '<h2 class="section-title">Spoken alerts</h2><label class="check"><input type="checkbox" id="voice"' + (window.WRSound.voiceOff ? "" : " checked") +
          '><span>Read new ' + (me.role === "operator" ? "requests" : "ride requests") + ' aloud in Hindi after the chime<br><small class="hint">Number of people and rough distance only. Plays when sound is on.</small></span></label>' : "") +
      (isVol && me.transportOptIn ? '<h2 class="section-title">Where you usually are</h2><p class="hint">Used to tell you about nearby rescues when your live location isn’t on. Tap the map to set it.</p>' +
        '<div class="pickmap" id="basemap"></div><p id="baseline" class="hint"></p>' +
        '<label class="check" style="margin-top:1rem"><input type="checkbox" id="live"' + (Helper.enabled() ? " checked" : "") + "><span>Use my live location while WarmRoute is open<br><small class=\"hint\">Updated every 3 minutes. Never shown to other helpers.</small></span></label>" : "") +
      '<h2 class="section-title">Password</h2><form class="form" id="pw"><label class="field"><span>Current password</span><input type="password" name="current" autocomplete="current-password" required></label>' +
      '<label class="field"><span>New password</span><input type="password" name="new" autocomplete="new-password" minlength="8" required></label><div id="pwerr"></div><button class="btn">Change password</button></form>' +
      '<h2 class="section-title">Clear history</h2><p class="hint">Tidy up what you see. Rescues still in progress are never cleared.</p>' +
      '<div class="clear-row"><button class="btn btn-ghost" id="clear-notes-2">Clear all notifications</button>' +
      (me.role !== "admin" ? '<button class="btn btn-ghost" id="clear-history">Clear finished rescues</button>' : "") + "</div>" +
      '<h2 class="section-title">Sign out</h2><button class="btn btn-ghost" id="logout">Sign out of WarmRoute</button>');
    $("#clear-notes-2", v).onclick = clearNotes;
    if ($("#voice", v)) $("#voice", v).onchange = (ev) => window.WRSound.setVoice(ev.target.checked);
    if ($("#clear-history", v)) $("#clear-history", v).onclick = clearHistory;
    $("#pf", v).onsubmit = (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      const body = { name: f.get("name") };
      if (isVol) { body.transportOptIn = f.get("optin") === "on"; body.vehicle = f.get("vehicle"); }
      if ($("input[name=sms]", v)) body.smsOptIn = f.get("sms") === "on";
      act(ev.submitter, async () => {
        S.me = await api("PATCH", "/api/me", body);
        Helper.sync();
        toast("Saved", "");
        drawChrome();
        if (isVol && body.transportOptIn !== me.transportOptIn) render();
      });
    };
    let map = null;
    if (isVol && me.transportOptIn) {
      map = M.makeMap($("#basemap", v), S.cfg, { zoom: 11 });
      let mk = null;
      const show = (b) => {
        if (!b) { $("#baseline", v).textContent = "Not set."; return; }
        if (!mk) mk = L.marker([b.lat, b.lng], { icon: M.pinIcon("driver") }).addTo(map); else mk.setLatLng([b.lat, b.lng]);
        $("#baseline", v).textContent = "Set to " + b.lat.toFixed(4) + ", " + b.lng.toFixed(4) + ".";
      };
      show(me.baseLocation);
      if (me.baseLocation) map.setView([me.baseLocation.lat, me.baseLocation.lng], 14);
      map.on("click", async (e) => {
        try {
          S.me = await api("PATCH", "/api/me", { baseLocation: { lat: e.latlng.lat, lng: e.latlng.lng } });
          show(S.me.baseLocation);
        } catch (err) { fail(err); }
      });
      $("#live", v).onchange = (ev) => Helper.set(ev.target.checked);
    }
    $("#pw", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      try { await api("POST", "/api/me/password", { current: f.get("current"), new: f.get("new") }); ev.target.reset(); toast("Password changed", "Other devices were signed out."); }
      catch (e) { $("#pwerr", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
    $("#logout", v).onclick = signOut;
    return { destroy: () => { if (map) map.remove(); } };
  }

  // ------------------------------------------------------------------ admin
  function viewAdmin(tab) {
    if (S.me.role !== "admin") { go("#/"); return null; }
    const fn = { requests: adminRequests, operators: adminOperators, shelters: adminShelters, source: adminSource, users: adminUsers, audit: adminAudit }[tab];
    if (!fn) { go("#/admin/requests"); return null; }
    return fn();
  }

  function adminRequests() {
    const v = setView('<h1 class="page-title">Rescues</h1><div id="esc"></div><h2 class="section-title">Active</h2><ul class="list" id="active"></ul><h2 class="section-title">Finished</h2><ul class="list" id="done"></ul>');
    const draw = async () => {
      try {
        const out = await api("GET", "/api/requests?scope=all");
        const esc_ = out.requests.filter((r) => r.status === "ESCALATED");
        const active = out.requests.filter((r) => !["COMPLETED", "CANCELLED", "ESCALATED"].includes(r.status));
        const done = out.requests.filter((r) => ["COMPLETED", "CANCELLED"].includes(r.status));
        $("#esc", v).innerHTML = esc_.length ? '<h2 class="section-title warn-text">Needs an administrator now</h2><ul class="list">' + esc_.map(itemHtml).join("") + "</ul>" : "";
        $("#active", v).innerHTML = active.length ? active.map(itemHtml).join("") : '<li class="empty">No active rescues.</li>';
        $("#done", v).innerHTML = done.length ? done.slice(0, 40).map(itemHtml).join("") : '<li class="empty">None yet.</li>';
        tickCountdowns();
      } catch (e) { $("#active", v).innerHTML = '<li class="error">' + esc(e.message) + "</li>"; }
    };
    draw();
    return { refresh: draw, onRequest: draw, onNotification: draw };
  }

  function linkBox(link, note) {
    return '<div class="okbox"><p>' + esc(note) + '</p><div class="linkbox"><input type="text" readonly value="' + esc(link) + '"><button type="button" class="btn" data-copy="' + esc(link) + '">Copy</button></div></div>';
  }
  function wireCopy(root) {
    $$("[data-copy]", root).forEach((b) => b.onclick = async () => {
      try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; }
      catch (e) { const i = b.previousElementSibling; i.select(); document.execCommand("copy"); b.textContent = "Copied"; }
    });
  }

  function adminOperators() {
    const v = setView('<h1 class="page-title">Shelter operators</h1><p class="lead">Each shelter has one operator account, bound to it until you move it. Shelter staff can request access themselves, or you can add an operator and send them a one-time link.</p>' +
      '<section class="applications"><h2 class="section-title">Access requests</h2><ul class="list" id="apps"><li class="empty">Loading…</li></ul></section>' +
      '<form class="form" id="op"><h2 class="section-title">Add an operator</h2>' +
      '<label class="field"><span>Shelter</span><input type="search" name="shelter" list="sl" required placeholder="Type the shelter name or NS code"><datalist id="sl"></datalist></label>' +
      '<label class="field"><span>Operator’s name</span><input type="text" name="name" required minlength="2"></label>' +
      '<label class="field"><span>Operator’s mobile number</span><input type="tel" name="phone" inputmode="tel" required></label>' +
      '<div id="operr"></div><button class="btn btn-primary">Create operator and get link</button></form>' +
      '<h2 class="section-title">Operators</h2><div class="tablewrap"><table class="data" id="ops"></table></div>' +
      '<form class="form" id="ad"><h2 class="section-title">Invite another administrator</h2>' +
      '<label class="field"><span>Name</span><input type="text" name="name" required minlength="2"></label>' +
      '<label class="field"><span>Mobile number</span><input type="tel" name="phone" inputmode="tel" required></label><div id="aderr"></div>' +
      '<button class="btn">Create administrator and get link</button></form>');
    let shelterList = [];
    shelters(true).then((d) => {
      shelterList = d.shelters;
      $("#sl", v).innerHTML = d.shelters.filter((s) => !s.hasOperator).map((s) => '<option value="NS ' + esc(s.id) + " · " + esc(s.name) + '">').join("");
    });
    const sidFrom = (txt) => { const m = /NS\s*(\w+)/i.exec(txt || "") || /^\s*(\d{3})\s*$/.exec(txt || ""); return m ? m[1] : null; };
    const draw = async () => {
      const out = await api("GET", "/api/admin/users?role=operator");
      $("#ops", v).innerHTML = "<tr><th>Operator</th><th>Shelter</th><th>Status</th><th></th></tr>" + (out.users.length ? out.users.map((u) =>
        "<tr><td>" + esc(u.name) + '<br><span class="hint">' + esc(u.phone) + "</span></td><td>NS " + esc(u.shelterId) + "<br><span class=\"hint\">" + esc(u.shelterName || "") + "</span></td><td>" +
        esc({ invited: "Link sent, not set up", active: "Active", suspended: "Suspended" }[u.status]) + '</td><td><div class="actions-row">' +
        '<button class="btn btn-ghost" data-u="' + esc(u.id) + '" data-do="link">New link</button>' +
        '<button class="btn btn-ghost" data-u="' + esc(u.id) + '" data-do="move">Move</button>' +
        (u.status === "suspended" ? '<button class="btn" data-u="' + esc(u.id) + '" data-do="activate">Reactivate</button>' :
          '<button class="btn btn-danger" data-u="' + esc(u.id) + '" data-do="suspend">Suspend</button>') + "</div></td></tr>").join("") :
        '<tr><td colspan="4" class="empty">No operators yet. Add one for each shelter that will take requests.</td></tr>');
      $$("[data-do]", v).forEach((b) => b.onclick = () => opAction(b));
    };
    const drawApps = async () => {
      const out = await api("GET", "/api/admin/operator-applications?status=pending");
      $("#apps", v).innerHTML = out.applications.length ? out.applications.map((a) =>
        '<li class="application"><div><strong>' + esc(a.name) + "</strong>" + (a.designation ? ", " + esc(a.designation) : "") +
        '<br><span class="hint">' + esc(a.phone) + " · asked " + esc(M.ago(a.createdAt)) + "</span>" +
        "<p>Wants to operate <strong>" + esc(a.shelterName || "") + " (NS " + esc(a.shelterId) + ")</strong></p>" +
        (a.note ? '<p class="hint">“' + esc(a.note) + '”</p>' : "") +
        (a.shelterHasOperator ? '<p class="warn-text">This shelter already has an operator. Move or suspend that account before approving.</p>' : "") +
        '</div><div class="actions-row"><button class="btn btn-primary" data-app="' + esc(a.id) + '" data-dec="approve"' + (a.shelterHasOperator ? " disabled" : "") + ">Approve</button>" +
        '<button class="btn btn-ghost" data-app="' + esc(a.id) + '" data-dec="reject">Decline</button></div></li>').join("") :
        '<li class="empty">No requests waiting. Shelter staff can ask for access from the operator sign-in page.</li>';
      $$("[data-app]", v).forEach((b) => b.onclick = () => decideApp(b));
    };
    async function decideApp(b) {
      const aid = b.dataset.app;
      if (b.dataset.dec === "approve") {
        const out = await act(b, () => api("POST", "/api/admin/operator-applications/" + aid + "/approve", {}));
        if (out) { toast("Operator approved", out.application.name + " can now sign in as operator of NS " + out.application.shelterId + "."); drawApps(); draw(); shelters(true); }
        return;
      }
      sheet('<h2>Decline this request?</h2><label class="field"><span>Reason (shown to the applicant when they try to sign in)</span><textarea name="note" rows="2" maxlength="300" placeholder="e.g. could not confirm you work at this shelter"></textarea></label>' +
        '<div id="rerr"></div><div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Back</button><button class="btn btn-danger" value="ok">Decline</button></div>',
      async (fd, btn, form) => {
        try { await api("POST", "/api/admin/operator-applications/" + aid + "/reject", { note: fd.get("note") }); drawApps(); return true; }
        catch (e) { $("#rerr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
      });
    }
    drawApps().catch((e) => { $("#apps", v).innerHTML = '<li class="error">' + esc(e.message) + "</li>"; });
    async function opAction(b) {
      const uid = b.dataset.u;
      if (b.dataset.do === "link") {
        const out = await act(b, () => api("POST", "/api/admin/users/" + uid + "/invite", {}));
        if (out) { b.closest("td").innerHTML = linkBox(out.inviteLink, "Send this privately. It works once, for " + out.inviteExpiresHours + " hours."); wireCopy(v); }
      } else if (b.dataset.do === "move") {
        sheet('<h2>Move operator to another shelter</h2><p class="hint">Allowed when their current shelter has no active rescue.</p><label class="field"><span>New shelter</span><input type="search" name="s" list="sl2" required><datalist id="sl2">' +
          shelterList.filter((s) => !s.hasOperator).map((s) => '<option value="NS ' + esc(s.id) + " · " + esc(s.name) + '">').join("") +
          '</datalist></label><div id="serr"></div><div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Back</button><button class="btn btn-primary" value="ok">Move</button></div>',
        async (fd, btn, form) => {
          try { await api("POST", "/api/admin/users/" + uid + "/reassign", { shelterId: sidFrom(fd.get("s")) }); draw(); shelters(true); return true; }
          catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
        });
      } else {
        const out = await act(b, () => api("POST", "/api/admin/users/" + uid + "/status", { status: b.dataset.do === "suspend" ? "suspended" : "active" }));
        if (out) draw();
      }
    }
    $("#op", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      const sid = sidFrom(f.get("shelter"));
      if (!sid) { $("#operr", v).innerHTML = '<div class="error">Choose a shelter from the list.</div>'; return; }
      try {
        const out = await api("POST", "/api/admin/operators", { shelterId: sid, name: f.get("name"), phone: f.get("phone") });
        $("#operr", v).innerHTML = linkBox(out.inviteLink, out.user.name + " can now set a password with this link. Send it privately; it works once, for " + out.inviteExpiresHours + " hours.");
        wireCopy(v); ev.target.reset(); draw(); shelters(true);
      } catch (e) { $("#operr", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
    $("#ad", v).onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(ev.target);
      try {
        const out = await api("POST", "/api/admin/admins", { name: f.get("name"), phone: f.get("phone") });
        $("#aderr", v).innerHTML = linkBox(out.inviteLink, "Send this privately. It works once, for " + out.inviteExpiresHours + " hours.");
        wireCopy(v); ev.target.reset();
      } catch (e) { $("#aderr", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
    draw().catch((e) => { $("#ops", v).innerHTML = '<tr><td class="error">' + esc(e.message) + "</td></tr>"; });
    const both = () => { draw().catch(() => {}); drawApps().catch(() => {}); };
    return { refresh: both, onNotification: (n) => { if (n.kind === "operator_application") both(); } };
  }

  function adminShelters() {
    const v = setView('<h1 class="page-title">Shelters</h1><p class="lead">From the DUSIB list. Only shelters with a map location and an operator receive requests.</p>' +
      '<div class="actions-row"><input type="search" id="q" placeholder="Search name, NS code or area" style="max-width:24rem">' +
      '<label class="check"><input type="checkbox" id="nolo"><span>Only shelters missing a location</span></label></div>' +
      '<p class="hint" id="count"></p><div class="tablewrap"><table class="data" id="tbl"></table></div>');
    let data = null;
    const draw = () => {
      if (!data) return;
      const q = ($("#q", v).value || "").toLowerCase();
      const nolo = $("#nolo", v).checked;
      const rows = data.shelters.filter((s) => (!q || (s.id + " " + s.name + " " + (s.district || "")).toLowerCase().includes(q)) && (!nolo || s.lat == null));
      $("#count", v).textContent = rows.length + " of " + data.shelters.length + " shelters";
      $("#tbl", v).innerHTML = "<tr><th>NS</th><th>Shelter</th><th>Last night (DUSIB)</th><th>Operator</th><th>Location</th><th></th></tr>" + rows.slice(0, 200).map((s) => {
        const a = s.availability || {};
        return "<tr><td>" + esc(s.id) + "</td><td>" + esc(s.name) + '<br><span class="hint">' + esc(s.capacity) + " beds · " + esc(s.purpose || s.type || "") + "</span></td><td>" +
          esc(a.reason || a.status) + "</td><td>" + (s.hasOperator ? '<span class="ok-text">Yes</span>' : '<span class="hint">None</span>') + "</td><td>" +
          (s.lat != null ? esc(s.lat.toFixed(4) + ", " + s.lng.toFixed(4)) : '<span class="warn-text">Missing</span>') + '</td><td><div class="actions-row">' +
          '<button class="btn btn-ghost" data-loc="' + esc(s.id) + '">Set location</button>' +
          '<button class="btn btn-ghost" data-act="' + esc(s.id) + '">' + (s.active ? "Pause" : "Resume") + "</button></div></td></tr>";
      }).join("");
      $$("[data-loc]", v).forEach((b) => b.onclick = () => setLoc(data.shelters.find((s) => s.id === b.dataset.loc)));
      $$("[data-act]", v).forEach((b) => b.onclick = async () => {
        const s = data.shelters.find((x) => x.id === b.dataset.act);
        if (await act(b, () => api("PATCH", "/api/admin/shelters/" + s.id, { active: !s.active }))) load();
      });
    };
    function setLoc(s) {
      let pt = s.lat != null ? { lat: s.lat, lng: s.lng } : null;
      sheet("<h2>Location of " + esc(s.name) + '</h2><p class="hint">Tap the map at the shelter’s entrance.</p><div class="pickmap" id="lm"></div><p class="hint" id="lmt"></p><div id="serr"></div>' +
        '<div class="row2 actions"><button class="btn btn-ghost" value="cancel" formnovalidate>Back</button><button class="btn btn-primary" value="ok">Save location</button></div>',
      async (fd, btn, form) => {
        if (!pt) { $("#serr", form).innerHTML = '<div class="error">Tap the map first.</div>'; return false; }
        try { await api("PATCH", "/api/admin/shelters/" + s.id, pt); load(); return true; }
        catch (e) { $("#serr", form).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; return false; }
      });
      setTimeout(() => {
        const m = M.makeMap($("#lm"), S.cfg, { center: pt ? [pt.lat, pt.lng] : M.DELHI, zoom: pt ? 16 : 11 });
        let mk = pt ? L.marker([pt.lat, pt.lng], { icon: M.pinIcon("shelter") }).addTo(m) : null;
        m.on("click", (e) => {
          pt = { lat: e.latlng.lat, lng: e.latlng.lng };
          if (mk) mk.setLatLng(e.latlng); else mk = L.marker(e.latlng, { icon: M.pinIcon("shelter") }).addTo(m);
          $("#lmt").textContent = pt.lat.toFixed(5) + ", " + pt.lng.toFixed(5);
        });
        $("#sheet").addEventListener("close", () => m.remove(), { once: true });
      }, 50);
    }
    const load = async () => { data = await shelters(true); draw(); };
    $("#q", v).oninput = draw;
    $("#nolo", v).onchange = draw;
    load().catch((e) => { $("#tbl", v).innerHTML = '<tr><td class="error">' + esc(e.message) + "</td></tr>"; });
    return { onShelters: load };
  }

  function adminSource() {
    const v = setView('<h1 class="page-title">DUSIB occupancy data</h1><div id="src"></div>');
    const draw = async () => {
      try {
        const out = await api("GET", "/api/admin/source");
        const s = out.source;
        $("#src", v).innerHTML = (s.stale ? '<div class="error"><strong>Bed counts are not being used.</strong> ' + esc(s.staleReason) + ". Helpers and operators see “unverified” and shelters are asked by distance only.</div>"
          : '<div class="okbox">The report is current. Free-bed estimates are shown and used to choose which shelter to ask first.</div>') +
          '<dl class="kv"><dt>Source</dt><dd><a href="' + esc(s.url) + '" rel="noopener" target="_blank">' + esc(s.source) + "</a></dd>" +
          "<dt>Last read</dt><dd>" + esc(s.lastSuccessAt ? M.fmtTime(s.lastSuccessAt) + " (" + M.ago(s.lastSuccessAt) + ")" : "never") + "</dd>" +
          "<dt>Last attempt</dt><dd>" + esc(s.lastAttemptAt ? M.fmtTime(s.lastAttemptAt) : "never") + "</dd>" +
          (s.lastError ? "<dt>Last error</dt><dd class=\"warn-text\">" + esc(s.lastError) + " (" + esc(s.consecutiveFailures) + " failures in a row)</dd>" : "") +
          "<dt>Newest night counted</dt><dd>" + esc(M.fmtNight(s.latestNight)) + "</dd>" +
          "<dt>Report says</dt><dd>" + esc(s.sourceUpdatedText ? "Last updated on " + s.sourceUpdatedText : "–") + "</dd>" +
          "<dt>Shelters in report</dt><dd>" + esc(s.sheltersInReport == null ? "–" : s.sheltersInReport) + "</dd>" +
          "<dt>Refresh</dt><dd>every " + esc(s.refreshMinutes) + " minutes</dd></dl>" +
          '<p style="margin-top:1rem"><button class="btn btn-primary" id="now">Read the report now</button></p>' +
          (out.recent.length ? '<h2 class="section-title">Recent reads</h2><ol class="timeline">' + out.recent.map((e) => "<li><time>" + esc(M.fmtTime(e.at)) + "</time>" + esc(e.message) + "</li>").join("") + "</ol>" : "");
        $("#now", v).onclick = (ev) => act(ev.target, async () => {
          const r = await api("POST", "/api/admin/source/refresh", {});
          toast(r.ok ? "Report read" : "Could not read the report", r.ok ? r.shelters + " shelters, newest night " + r.latestNight : r.error, { bad: !r.ok });
          draw();
        });
      } catch (e) { $("#src", v).innerHTML = '<div class="error">' + esc(e.message) + "</div>"; }
    };
    draw();
    return { onShelters: draw };
  }

  function adminUsers() {
    const v = setView('<h1 class="page-title">Helpers</h1><div class="tablewrap"><table class="data" id="tbl"></table></div>');
    const draw = async () => {
      const out = await api("GET", "/api/admin/users?role=volunteer");
      $("#tbl", v).innerHTML = "<tr><th>Name</th><th>Mobile</th><th>Gives rides</th><th>Joined</th><th>Status</th><th></th></tr>" + (out.users.length ? out.users.map((u) =>
        "<tr><td>" + esc(u.name) + "</td><td>" + esc(u.phone) + "</td><td>" + (u.transportOptIn ? "Yes" + (u.vehicle ? ", " + esc(u.vehicle) : "") : "No") + "</td><td>" + esc(M.fmtTime(u.createdAt)) + "</td><td>" +
        esc(u.status) + '</td><td><button class="btn btn-ghost" data-u="' + esc(u.id) + '" data-s="' + (u.status === "suspended" ? "active" : "suspended") + '">' +
        (u.status === "suspended" ? "Reactivate" : "Suspend") + "</button></td></tr>").join("") : '<tr><td colspan="6" class="empty">No helpers yet.</td></tr>');
      $$("[data-u]", v).forEach((b) => b.onclick = async () => { if (await act(b, () => api("POST", "/api/admin/users/" + b.dataset.u + "/status", { status: b.dataset.s }))) draw(); });
    };
    draw().catch((e) => { $("#tbl", v).innerHTML = '<tr><td class="error">' + esc(e.message) + "</td></tr>"; });
    return null;
  }

  function adminAudit() {
    const v = setView('<h1 class="page-title">Audit log</h1><p class="lead">Every account change, operator decision and rescue event, newest first.</p><ol class="timeline" id="log"></ol>');
    api("GET", "/api/admin/audit").then((out) => {
      $("#log", v).innerHTML = out.events.map((e) => "<li><time>" + esc(M.fmtTime(e.at)) + " · " + esc(e.actor || e.actor_role) +
        (e.request_id ? ' · <a href="#/r/' + esc(e.request_id) + '">rescue</a>' : "") + "</time>" + esc(e.message) + "</li>").join("");
    }).catch((e) => { $("#log", v).innerHTML = '<li class="error">' + esc(e.message) + "</li>"; });
    return null;
  }

  // ------------------------------------------------------------------ boot
  function wireChrome() {
    const drawer = $("#drawer");
    $("#signout").onclick = signOut;
    $("#bell").onclick = () => { drawer.hidden = !drawer.hidden; if (!drawer.hidden) $("#drawer-close").focus(); };
    $("#drawer-close").onclick = () => { drawer.hidden = true; $("#bell").focus(); };
    $("#notes").onclick = (ev) => { if (ev.target.closest("a")) drawer.hidden = true; };
    $("#clear-notes").onclick = clearNotes;
    $("#mark-read").onclick = async () => {
      try { await api("POST", "/api/notifications/read", {}); S.notes.forEach((n) => { n.readAt = n.readAt || new Date().toISOString(); }); drawNotes(); }
      catch (e) { fail(e); }
    };
    document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && !drawer.hidden) drawer.hidden = true; });
    window.addEventListener("hashchange", render);
    document.addEventListener("visibilitychange", () => { if (!document.hidden && S.me) { loadNotes(false); if (S.view && S.view.refresh) S.view.refresh(); } });
  }

  async function boot() {
    if (window.WRDemo && window.WRDemo.ready) { try { await window.WRDemo.ready; } catch (e) { /* the ribbon says why */ } }
    wireChrome();
    try { S.cfg = await api("GET", "/api/config"); } catch (e) { S.cfg = { transportRadiusKm: 3, photoMaxBytes: 6 * 1024 * 1024 }; }
    try {
      S.me = await api("GET", "/api/me");
    } catch (e) { S.me = null; }
    if (S.me) {
      connectStream(); startPolling(); loadNotes(true); Helper.sync(); resumeTracking();
    }
    render();
  }

  boot();
})();

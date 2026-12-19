/* /demo: an intro that introduces the cast, then three app frames side by side.
   The frames load only after "Start the demo", so nothing signs in or polls while the intro shows.
   "Reset demo" (here or in another tab) clears the rescue and brings the intro back. */
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const frames = () => Array.from(document.querySelectorAll(".demo-grid iframe"));
  const SND = window.WRSound;
  const SHOW = 6;  // operators in the table before "Show all"
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");

  let cast = null, started = false, epoch = null, poll = null, showAll = false;

  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function fmtNight(iso) {
    if (!iso) return "the saved report";
    const d = new Date(iso + "T12:00:00+05:30");
    return d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" }).replace(/,/g, "");
  }
  function fmtKm(m) {
    if (m == null) return "unknown";
    return m < 1000 ? Math.round(m / 10) * 10 + " m" : (m / 1000).toFixed(1) + " km";
  }
  function beds(o) {
    if (o.freeStatus === "unverified") return '<span class="beds-unknown">unverified</span>';
    if (o.freeStatus !== "known" || o.reportedFree == null) return '<span class="beds-unknown">not reported</span>';
    if (o.reportedFree <= 0) return '<span class="beds-full">none (full last night)</span>';
    return "<strong>" + esc(o.reportedFree) + "</strong>";
  }

  async function getJSON(path) {
    const r = await fetch(path, { credentials: "same-origin", cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  // ---------------------------------------------------------------- the intro
  function drawTable() {
    const ops = cast.operators;
    const rows = showAll ? ops : ops.slice(0, SHOW);
    $("#ops-body").innerHTML = rows.length ? rows.map((o) =>
      "<tr><th scope=\"row\" data-label=\"Operator\">" + esc(o.name) + "</th>" +
      "<td data-label=\"Shelter\"><span class=\"ns\">NS " + esc(o.shelterId) + "</span> " + esc(o.shelterName) + "</td>" +
      "<td data-label=\"Distance from helper\">" + esc(fmtKm(o.distanceM)) + " <span class=\"straight\">straight line</span></td>" +
      "<td data-label=\"Beds reported free\">" + beds(o) + "</td></tr>").join("")
      : '<tr><td colspan="4">No shelter near the pickup has a demo operator. Restart the server with DEMO_MODE=true.</td></tr>';
    const btn = $("#ops-all");
    btn.hidden = ops.length <= SHOW;
    btn.textContent = showAll ? "Show the nearest " + SHOW + " only" : "Show all " + ops.length + " operators";
    btn.setAttribute("aria-expanded", String(showAll));
    $("#ops-scroll").classList.toggle("all", showAll);
  }

  function drawCast() {
    const c = cast;
    $("#cast-night").textContent = fmtNight(c.replayNight);
    $("#c-helper-name").textContent = c.helper.name;
    $("#c-helper-place").textContent = c.helper.place;
    $("#c-vol-name").textContent = c.volunteer.name;
    $("#c-vol-vehicle").textContent = c.volunteer.vehicle;
    $("#c-vol-place").textContent = c.volunteer.place;
    $("#c-vol-dist").textContent = fmtKm(c.volunteer.distanceFromPickupM);
    $("#c-vol-radius").textContent = "Gets alerts for requests within " + c.transportRadiusKm + " km.";
    const n = c.operators.length;
    $("#c-op-count").textContent = n + (n === 1 ? " operator" : " operators");
    drawTable();
    const near = c.operators[0];
    $("#op-shelter").textContent = near ? "NS " + near.shelterId + ", " + near.shelterName : "the shelter being asked";
    $("#cast").setAttribute("aria-busy", "false");
  }

  async function loadCast() {
    const start = $("#start");
    start.disabled = true;
    $("#start-note").textContent = "Loading the cast…";
    $("#cast-error").hidden = true;
    try {
      cast = await getJSON("/api/demo/cast");
      drawCast();
      start.disabled = false;
      $("#start-note").textContent = "Press Enter or tap to begin. Sound turns on.";
    } catch (e) {
      cast = null;
      const err = $("#cast-error");
      err.textContent = "The demo cast could not be loaded (" + e.message + "). Check that the server is running with DEMO_MODE=true, then reload this page.";
      err.hidden = false;
      $("#start-note").textContent = "Start is off until the cast loads.";
    }
  }

  function showIntro() {
    started = false;
    remember();
    clearInterval(poll); poll = null;
    unloadFrames();
    showAll = false;
    $("#stage").hidden = true;
    const intro = $("#intro");
    intro.hidden = false;
    intro.classList.remove("leaving");
    window.scrollTo(0, 0);
    intro.scrollTop = 0;
    return loadCast().then(() => { if (!$("#start").disabled) $("#start").focus(); });
  }

  // ---------------------------------------------------------------- the three phones
  function unloadFrames() {
    frames().forEach((f) => {
      f.removeEventListener("load", onFrameLoad);
      f.setAttribute("src", "about:blank");
    });
  }

  // Every load (the first one, and when the operator phone moves to the next shelter) gets the sound switch.
  function onFrameLoad(ev) {
    const f = ev.currentTarget;
    if (!started || !f.contentWindow) return;
    try { f.contentWindow.postMessage({ type: "warmroute-sound", unlock: true, muted: SND.muted }, location.origin); } catch (e) { /* frame gone */ }
  }

  function remember() {
    try {
      if (started) sessionStorage.setItem("wr-demo-sound", SND.muted ? "off" : "on");
      else sessionStorage.removeItem("wr-demo-sound");
    } catch (e) { /* storage off: the message still works */ }
  }

  function sendSound() {
    remember();
    frames().forEach((f) => {
      try { f.contentWindow.postMessage({ type: "warmroute-sound", unlock: !SND.muted, muted: SND.muted }, location.origin); } catch (e) { /* not loaded */ }
    });
  }

  function loadFrames() {
    frames().forEach((f) => {
      f.addEventListener("load", onFrameLoad);
      f.setAttribute("src", f.dataset.src);
    });
  }

  async function start() {
    if (!cast || started) return;
    started = true;
    SND.muted = false;
    SND.unlock();          // inside the click: the page may now play sound, and so may its frames
    drawSound();
    remember();
    const intro = $("#intro");
    $("#stage").hidden = false;
    $("#demo-error").hidden = true;
    loadFrames();
    try { const st = await getJSON("/api/demo/state"); epoch = st.epoch; drawFacts(st); } catch (e) { epoch = null; }
    poll = setInterval(refresh, 3000);
    const done = () => { intro.hidden = true; intro.classList.remove("leaving"); $("#stage-title").focus(); };
    if (reduced.matches) done();
    else { intro.classList.add("leaving"); setTimeout(done, 280); }
  }

  function drawFacts(st) {
    $("#demo-facts").textContent = "Simulated people and locations. Shelters and bed counts are DUSIB’s real report for the night of " +
      fmtNight(st.replayNight) + ". " + st.operators + " nearby shelters have a demo operator.";
    if (st.currentShelter) $("#op-shelter").textContent = "NS " + st.currentShelter.id + ", " + st.currentShelter.name;
  }

  async function refresh() {
    if (!started) return;
    try {
      const st = await getJSON("/api/demo/state");
      if (epoch !== null && st.epoch !== epoch) { showIntro(); return; }   // reset from another tab
      epoch = st.epoch;
      drawFacts(st);
    } catch (e) { /* try again on the next tick */ }
  }

  async function reset(ev) {
    const btn = ev.currentTarget;
    const err = $("#demo-error");
    btn.disabled = true; btn.textContent = "Resetting…";
    err.hidden = true;
    try {
      const r = await fetch("/api/demo/reset", { method: "POST", credentials: "same-origin",
        headers: { "X-Requested-With": "WarmRoute", "Content-Type": "application/json" }, body: "{}" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      await showIntro();
    } catch (e) {
      err.textContent = "Reset failed (" + e.message + "). The demo was not cleared; try again.";
      err.hidden = false;
    } finally {
      btn.disabled = false; btn.textContent = "Reset demo";
    }
  }

  // ---------------------------------------------------------------- sound controls
  function drawSound() {
    const b = $("#sound-toggle");
    b.setAttribute("aria-pressed", String(!SND.muted));
    b.classList.toggle("muted", SND.muted);
    $("#sound-label").textContent = SND.muted ? "Sound off" : "Sound on";
    $("#sound-test").disabled = SND.muted;
  }

  $("#sound-toggle").addEventListener("click", () => {
    SND.muted = !SND.muted;
    if (!SND.muted) SND.unlock();
    drawSound();
    sendSound();
  });
  $("#sound-test").addEventListener("click", () => { SND.unlock().then(() => SND.play("offer")); });
  $("#start").addEventListener("click", start);
  $("#demo-reset").addEventListener("click", reset);
  $("#ops-all").addEventListener("click", () => { showAll = !showAll; drawTable(); });

  // A reload (F5) always begins at the intro: the frames have no src until Start.
  showIntro();
})();

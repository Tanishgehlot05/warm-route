/* /demo: three app frames side by side, a reset button and the replayed night. */
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const frames = () => Array.from(document.querySelectorAll(".demo-grid iframe"));

  async function state() {
    const r = await fetch("/api/demo/state");
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  function fmtNight(iso) {
    if (!iso) return "";
    const d = new Date(iso + "T12:00:00+05:30");
    return d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" });
  }

  async function refresh() {
    try {
      const st = await state();
      $("#demo-facts").textContent = "Simulated people and locations. Shelters and bed counts are DUSIB’s real report for the night of " +
        fmtNight(st.replayNight) + ". " + st.operators + " nearby shelters have a demo operator.";
      $("#op-shelter").textContent = st.currentShelter ? "NS " + st.currentShelter.id + ", " + st.currentShelter.name : "the shelter being asked";
    } catch (e) {
      $("#demo-facts").textContent = "Demo mode is off. Start the server with DEMO_MODE=true.";
    }
  }

  $("#demo-reset").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true; btn.textContent = "Resetting…";
    try {
      await fetch("/api/demo/reset", { method: "POST", headers: { "X-Requested-With": "WarmRoute", "Content-Type": "application/json" }, body: "{}" });
      // A new query string forces a real reload; changing only the #hash would keep the old screen.
      frames().forEach((f) => { f.src = f.getAttribute("src").split("?")[0] + "?demo=" + f.dataset.who + "&r=" + Date.now() + "#/"; });
      await refresh();
    } finally {
      btn.disabled = false; btn.textContent = "Reset demo";
    }
  });

  refresh();
  setInterval(refresh, 3000);
})();

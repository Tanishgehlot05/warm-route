// Rain Basera web app: volunteer, shelter operator and coordinator screens.
// Plain JS, no build step. Everything goes through /api (Lambda on AWS, devserver locally).
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const PILOT = [28.6400, 77.2405];       // Delhi Gate
const PILOT_RADIUS_KM = 3.5;
const STATUS_TEXT = {
  SEARCHING: "Looking for a shelter",
  AWAITING_OPERATOR: "Waiting for the shelter to confirm",
  CONFIRMED: "Confirmed: go now",
  ARRIVED: "Arrived safely",
  NEEDS_COORDINATOR: "Coordinator is handling this",
};

async function api(method, path, body) {
  const r = await fetch(path, { method, headers: { "content-type": "application/json" },
    body: body ? JSON.stringify(body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}
const fmtTime = (iso) => iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
const km = (a, b) => { const R = 6371, t = Math.PI / 180, dLat = (b[0] - a[0]) * t, dLng = (b[1] - a[1]) * t;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * t) * Math.cos(b[0] * t) * Math.sin(dLng / 2) ** 2; return 2 * R * Math.asin(Math.sqrt(h)); };
const partyText = (p) => [p.men && `${p.men} ${p.men > 1 ? "men" : "man"}`,
  p.women && `${p.women} ${p.women > 1 ? "women" : "woman"}`, p.children && `${p.children} ${p.children > 1 ? "children" : "child"}`]
  .filter(Boolean).join(", ") + (p.special ? ` · needs ${p.special.replace("-", " ")}` : "");
const tiles = () => L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png",
  { maxZoom: 19, attribution: "© OpenStreetMap contributors © CARTO" });

let META = { landmarks: {} };
let timers = [];
const every = (fn, ms) => { fn(); const id = setInterval(fn, ms); timers.push(id); };
const stopTimers = () => { timers.forEach(clearInterval); timers = []; };

// ---------- roles ----------
function showRole(role) {
  stopTimers();
  $$(".roles button").forEach((b) => b.setAttribute("aria-selected", b.dataset.role === role));
  $$(".role").forEach((s) => (s.hidden = s.id !== role));
  history.replaceState(null, "", `#${role}`);
  ({ volunteer: initVolunteer, operator: initOperator, coordinator: initCoordinator })[role]();
}
$$(".roles button").forEach((b) => b.addEventListener("click", () => showRole(b.dataset.role)));

// ---------- volunteer ----------
let vMap, vPin, vWhere = null, vCurrent = sessionStorage.getItem("rb-request");

function initVolunteer() {
  if (!vMap) {
    vMap = L.map("v-map", { zoomControl: false }).setView(PILOT, 14);
    tiles().addTo(vMap);
    vMap.on("click", (e) => setWhere({ lat: e.latlng.lat, lng: e.latlng.lng, label: "Pinned spot" }));
    const sel = $("#v-landmark");
    sel.innerHTML = Object.keys(META.landmarks).map((n) => `<option>${esc(n)}</option>`).join("") + `<option value="">Pinned on map</option>`;
    sel.addEventListener("change", () => sel.value && setWhere({ landmark: sel.value }));
    setWhere({ landmark: sel.value });
    const name = new URLSearchParams(location.search).get("as") || localStorage.getItem("rb-name") || "";
    $("#v-name").value = name;
  }
  setTimeout(() => vMap.invalidateSize(), 50);
  if (vCurrent) trackRequest(vCurrent);
}

function setWhere(w) {
  if (w.landmark) { const [lat, lng] = META.landmarks[w.landmark]; w = { ...w, lat, lng }; }
  else $("#v-landmark").value = "";
  vWhere = w;
  if (vPin) vPin.setLatLng([w.lat, w.lng]); else vPin = L.circleMarker([w.lat, w.lng], { radius: 9, color: "#ffb547", fillOpacity: .9 }).addTo(vMap);
  vMap.panTo([w.lat, w.lng]);
}

$$(".stepper").forEach((st) => st.addEventListener("click", (e) => {
  const d = +e.target.dataset.d; if (!d) return;
  const o = $("output", st); o.textContent = Math.max(0, Math.min(15, +o.textContent + d));
}));
const party = () => Object.fromEntries([...$$(".stepper").map((s) => [s.dataset.k, +$("output", s).textContent]),
  ["special", $("#v-special").value || null]]);
const whereBody = () => vWhere.landmark ? { landmark: vWhere.landmark } : { lat: vWhere.lat, lng: vWhere.lng };

$("#v-find").addEventListener("click", async () => {
  const p = party();
  if (p.men + p.women + p.children < 1) return alert("Add at least one person.");
  localStorage.setItem("rb-name", $("#v-name").value.trim());
  const res = await api("POST", "/api/shortlist", { ...whereBody(), party: p });
  $("#v-unloc")?.remove();
  $("#v-cands").innerHTML = res.candidates.length ? res.candidates.map(candHtml).join("")
    : `<li class="empty">No suitable shelter within reach. Ask shelters to confirm anyway and the coordinator will take over.</li>`;
  if (res.unlocated) $("#v-cands").insertAdjacentHTML("afterend", `<p class="hint" id="v-unloc">${res.unlocated} shelters (mostly winter tents) have no published location and cannot be ranked. A coordinator can still call them.</p>`);
  const ex = $("#v-excl");
  ex.hidden = !res.excluded.length;
  $("summary", ex).textContent = `Not suggested nearby (${res.excluded.length})`;
  $("ul", ex).innerHTML = res.excluded.sort((a, b) => (a.distanceKm ?? 99) - (b.distanceKm ?? 99)).slice(0, 12)
    .map((x) => `<li><b>${esc(x.name)}</b>: ${esc(x.why)}</li>`).join("");
  $("#v-form").hidden = true; $("#v-results").hidden = false;
});

function candHtml(c) {
  const rep = c.report;
  const repTxt = rep ? `Report ${rep.date}${rep.occupancy != null ? ` · ${rep.occupancy}/${rep.capacity} at night` : ""}` : "No report on file";
  return `<li><div class="name">${esc(c.name)}</div>
    <div class="meta">NS ${esc(c.shelterId)} · ${c.distanceKm} km · ${esc(repTxt)}${c.openSpaces != null ? ` · ${c.openSpaces} spaces declared tonight <span class="tag demo">demo</span>` : ""}</div>
    <ul class="why">${c.reasons.map((r) => `<li class="ok">${esc(r)}</li>`).join("")}${c.warnings.map((w) => `<li class="warn">${esc(w)}</li>`).join("")}</ul></li>`;
}

$("#v-back").addEventListener("click", () => { $("#v-results").hidden = true; $("#v-form").hidden = false; });
$("#v-ask").addEventListener("click", async (e) => {
  e.target.disabled = true;
  try {
    const req = await api("POST", "/api/requests", { ...whereBody(), party: party(), volunteer: $("#v-name").value.trim() || "Volunteer" });
    vCurrent = req.id; sessionStorage.setItem("rb-request", req.id);
    trackRequest(req.id);
  } catch (err) { alert(err.message); } finally { e.target.disabled = false; }
});
$("#v-new").addEventListener("click", () => {
  stopTimers(); vCurrent = null; sessionStorage.removeItem("rb-request");
  $("#v-status").hidden = true; $("#v-results").hidden = true; $("#v-form").hidden = false;
});

function trackRequest(id) {
  $("#v-form").hidden = true; $("#v-results").hidden = true; $("#v-status").hidden = false;
  stopTimers();
  every(async () => {
    let r; try { r = await api("GET", `/api/requests/${id}`); } catch { return; }
    renderVolunteerStatus(r);
  }, 1500);
}

function renderVolunteerStatus(r) {
  const box = $("#v-state");
  box.className = `card status s-${r.status}`;
  const cand = (r.candidates || []).find((c) => c.shelterId === (r.confirmedShelter || r.currentShelter));
  let html = `<div class="hint">Request ${esc(r.id)} · ${esc(partyText(r.party))}</div>`;
  if (r.status === "AWAITING_OPERATOR" || r.status === "SEARCHING") {
    const left = r.offerExpiresAt ? Math.max(0, Math.round(r.offerExpiresAt - Date.now() / 1000)) : null;
    html += `<div class="big"><span class="pulse"></span> ${STATUS_TEXT[r.status]}</div>`;
    if (r.currentShelterName && r.status === "AWAITING_OPERATOR")
      html += `<div class="where">${esc(r.currentShelterName)}</div>
        <div>Space is held for you while they answer${left != null ? ` · <span class="timer">${left}s</span>` : ""}</div>
        ${r.callRequested ? `<p><span class="tag call">Operator asked the coordinator to call</span></p>` : ""}
        <p class="hint">Stay where you are. If they say no, we try the next shelter automatically.</p>`;
  } else if (r.status === "CONFIRMED" || r.status === "ARRIVED") {
    html += `<div class="big">${STATUS_TEXT[r.status]}</div><div class="where">${esc(cand?.name || r.confirmedShelter)}</div>`;
    if (cand) html += `<div class="hint">${cand.distanceKm} km · NS ${esc(cand.shelterId)}</div>`;
    if (r.status === "CONFIRMED") {
      const sh = SHELTERS.find((s) => s.id === r.confirmedShelter);
      if (sh?.lat) html += `<p><a target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&destination=${sh.lat},${sh.lng}">Open directions</a></p>`;
      html += `<button class="primary" id="v-arrived">We have arrived</button>`;
    }
  } else if (r.status === "NEEDS_COORDINATOR") {
    html += `<div class="big">${STATUS_TEXT[r.status]}</div><p>No shortlisted shelter could take this group. The coordinator has been alerted and will call you.</p>`;
  }
  box.innerHTML = html;
  $("#v-arrived")?.addEventListener("click", async () => { await api("POST", `/api/requests/${r.id}/arrived`, { by: r.volunteer }); });
  $("#v-history").innerHTML = (r.history || []).map((h) => `<li><time>${fmtTime(h.t)}</time>${esc(h.event)}</li>`).join("");
}

// ---------- shelters (shared) ----------
let SHELTERS = [];
async function loadShelters() { SHELTERS = (await api("GET", "/api/shelters")).shelters; return SHELTERS; }
const pilotShelters = () => SHELTERS.filter((s) => s.openSpaces != null || (s.lat && km(PILOT, [s.lat, s.lng]) <= PILOT_RADIUS_KM))
  .sort((a, b) => (a.lat ? km(PILOT, [a.lat, a.lng]) : 99) - (b.lat ? km(PILOT, [b.lat, b.lng]) : 99));

// ---------- operator ----------
let oInit = false;
async function initOperator() {
  await loadShelters();
  const sel = $("#o-shelter");
  if (!oInit) {
    oInit = true;
    const list = pilotShelters();
    sel.innerHTML = list.map((s) => `<option value="${esc(s.id)}">${esc(s.id)} · ${esc(s.name)}${s.openSpaces != null ? " ★" : ""}</option>`).join("");
    const want = new URLSearchParams(location.search).get("shelter") || localStorage.getItem("rb-op");
    const firstDeclared = list.find((s) => s.openSpaces != null);
    sel.value = list.some((s) => s.id === want) ? want : firstDeclared?.id || list[0]?.id;
    sel.addEventListener("change", () => { localStorage.setItem("rb-op", sel.value); renderOpInfo(true); });
    $("#o-minus").onclick = () => ($("#o-spaces").textContent = Math.max(0, +$("#o-spaces").textContent - 1));
    $("#o-plus").onclick = () => ($("#o-spaces").textContent = +$("#o-spaces").textContent + 1);
    $("#o-save").onclick = async () => { await api("POST", `/api/shelters/${sel.value}/spaces`, { spaces: +$("#o-spaces").textContent, by: "operator", demo: true }); await loadShelters(); renderOpInfo(true); };
  }
  renderOpInfo(true);
  every(async () => { await loadShelters(); renderOpInfo(false); }, 4000);
  every(renderPending, 1500);
}

function renderOpInfo(resetSpaces) {
  const s = SHELTERS.find((x) => x.id === $("#o-shelter").value); if (!s) return;
  const r = s.latestReport;
  $("#o-info").innerHTML = `${esc(s.type || "")} · ${esc(s.purpose || "purpose not recorded")} · capacity ${s.capacity ?? "?"} · ${esc(s.agency || "")}<br>
    ${r ? `Last DUSIB report: ${r.occupancy}/${r.capacity} on the night of ${r.date}` : "No DUSIB report on file"}`;
  if (resetSpaces) $("#o-spaces").textContent = s.openSpaces ?? 0;
  $("#o-tally").innerHTML = s.openSpaces == null ? "You have not declared spaces tonight." :
    `Open ${s.openSpaces} · held for groups on the way ${s.heldSpaces || 0} · confirmed ${s.confirmedSpaces || 0} ${s.tonightDemo ? '<span class="tag demo">demo</span>' : ""}`;
}

async function renderPending() {
  const sid = $("#o-shelter").value; if (!sid) return;
  let res; try { res = await api("GET", `/api/operator/${sid}`); } catch { return; }
  const box = $("#o-pending");
  if (!res.pending.length) { box.innerHTML = `<div class="card empty">No groups waiting. New requests appear here.</div>`; return; }
  box.innerHTML = res.pending.map((r) => {
    const left = r.offerExpiresAt ? Math.max(0, Math.round(r.offerExpiresAt - Date.now() / 1000)) : "";
    return `<div class="offer" data-id="${esc(r.id)}">
      <div class="line1"><b>${r.partySize} people</b> · ${esc(partyText(r.party))} <span class="tag demo">demo</span></div>
      <div class="hint">From ${esc(r.landmark || "a pinned spot")} · volunteer ${esc(r.volunteer)} · answer within <span class="timer">${left}s</span></div>
      <div class="grid">
        <button class="b-accept" data-d="accept">Can receive this group</button>
        <button class="b-full" data-d="full">We are full</button>
        <button class="b-decline" data-d="decline">Can't take this group</button>
        ${r.callRequested ? "" : `<button class="b-call" data-d="call">Call me first</button>`}
      </div></div>`;
  }).join("");
  $$(".offer button", box).forEach((b) => b.addEventListener("click", async () => {
    const id = b.closest(".offer").dataset.id;
    $$("button", b.closest(".offer")).forEach((x) => (x.disabled = true));
    try { await api("POST", `/api/requests/${id}/respond`, { shelterId: sid, decision: b.dataset.d, by: `NS ${sid}` }); }
    catch (e) { alert(e.message); }
    renderPending(); loadShelters().then(() => renderOpInfo(false));
  }));
}

// ---------- coordinator ----------
let cMap, cLayer;
function initCoordinator() {
  if (!cMap) {
    cMap = L.map("c-map").setView(PILOT, 13); tiles().addTo(cMap); cLayer = L.layerGroup().addTo(cMap);
    $("#c-reset").onclick = async () => { const r = await api("POST", "/api/demo/reset"); $("#c-demo-out").textContent = `Reset: ${r.removedRequests} requests cleared, demo spaces set.`; };
    $("#c-race").onclick = async () => {
      const body = (v) => ({ landmark: "Delhi Gate", party: { men: 1, women: 1, children: 1 }, volunteer: v });
      const [a, b] = await Promise.all([api("POST", "/api/requests", body("Asha")), api("POST", "/api/requests", body("Ravi"))]);
      $("#c-demo-out").textContent = `Sent at the same moment: ${a.id} (Asha) and ${b.id} (Ravi). Watch who gets the last spaces.`;
    };
    $("#c-timeout").onclick = async () => {
      const r = await api("POST", "/api/requests", { landmark: "Jama Masjid", party: { men: 2 }, volunteer: "Imran", timeoutSeconds: 20 });
      $("#c-demo-out").textContent = `Request ${r.id}: if nobody answers in 20 s, it moves to the next shelter on its own.`;
    };
  }
  setTimeout(() => cMap.invalidateSize(), 50);
  every(renderRequests, 2000);
  every(async () => { await loadShelters(); renderShelters(); }, 5000);
}

async function renderRequests() {
  let res; try { res = await api("GET", "/api/requests"); } catch { return; }
  const rs = res.requests;
  const n = (st) => rs.filter((r) => st.includes(r.status)).length;
  $("#c-counts").innerHTML = [["Waiting", n(["SEARCHING", "AWAITING_OPERATOR"])], ["Confirmed", n(["CONFIRMED"])],
    ["Arrived", n(["ARRIVED"])], ["Need you", n(["NEEDS_COORDINATOR"])]].map(([k, v]) => `<div><b>${v}</b><span>${k}</span></div>`).join("");
  const open = new Set($$("#c-requests details[open]").map((d) => d.dataset.id));
  $("#c-requests").innerHTML = rs.length ? rs.map((r) => `<div class="req">
    <div class="line1"><b>${esc(r.id)}</b><span class="tag ${r.status}">${STATUS_TEXT[r.status]}</span>
      ${r.callRequested && r.status === "AWAITING_OPERATOR" ? '<span class="tag call">Operator wants a call</span>' : ""}${r.demo ? '<span class="tag demo">demo</span>' : ""}</div>
    <div class="line2">${esc(r.volunteer)} · ${esc(partyText(r.party))} · ${esc(r.landmark || "pinned spot")} · ${fmtTime(r.createdAt)}
      ${r.currentShelterName ? ` · at <b>${esc(r.currentShelterName)}</b>` : ""}</div>
    <details data-id="${esc(r.id)}" ${open.has(r.id) ? "open" : ""}><summary>Timeline (${(r.history || []).length})</summary>
      <ol class="history">${(r.history || []).map((h) => `<li><time>${fmtTime(h.t)}</time>${esc(h.event)}</li>`).join("")}</ol></details>
  </div>`).join("") : `<div class="empty">No requests yet tonight.</div>`;
}

function renderShelters() {
  const list = pilotShelters();
  cLayer.clearLayers();
  list.forEach((s) => {
    if (!s.lat) return;
    const r = s.latestReport, over = r && r.occupancy != null && r.capacity && r.occupancy > r.capacity;
    const color = s.openSpaces > 0 ? "#3ccf8e" : s.openSpaces === 0 ? "#ff6b6b" : "#7c8db5";
    L.circleMarker([s.lat, s.lng], { radius: 7, color, fillOpacity: .85 }).addTo(cLayer)
      .bindPopup(`<b>${esc(s.name)}</b><br>NS ${esc(s.id)} · ${esc(s.purpose || "?")}<br>${r ? `${r.occupancy}/${r.capacity} on ${r.date}` : "no report"}${over ? " (over capacity)" : ""}<br>Tonight: ${s.openSpaces ?? "not declared"}`);
  });
  $("#c-shelters").innerHTML = `<table class="sh"><tr><th>NS</th><th>Shelter</th><th>For</th><th>Last report</th><th>Tonight</th></tr>${list.slice(0, 25).map((s) => {
    const r = s.latestReport, over = r && r.occupancy != null && r.capacity && r.occupancy > r.capacity;
    return `<tr><td>${esc(s.id)}</td><td>${esc(s.name)}</td><td>${esc(s.purpose || "not recorded")}</td>
      <td class="${over ? "over" : ""}">${r ? `${r.occupancy}/${r.capacity} · ${r.date.slice(5)}` : "missing"}</td>
      <td>${s.openSpaces == null ? "—" : `${s.openSpaces} open · ${s.heldSpaces || 0} held · ${s.confirmedSpaces || 0} in`}</td></tr>`;
  }).join("")}</table>`;
}

// ---------- start ----------
(async function start() {
  META = await api("GET", "/api/meta");
  if (META.today) $("#replay").textContent = ` Replaying the night of ${META.today}.`;
  await loadShelters();
  showRole((location.hash || "#volunteer").slice(1).split("?")[0] || "volunteer");
})();

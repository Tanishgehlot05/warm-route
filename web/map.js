/* Shared map helpers for the public page and the app (Leaflet). */
(function () {
  "use strict";
  const DELHI = [28.6139, 77.209];

  function makeMap(el, cfg, opts) {
    opts = opts || {};
    const map = L.map(el, {
      center: opts.center || DELHI,
      zoom: opts.zoom || 11,
      zoomControl: opts.zoomControl !== false,
      scrollWheelZoom: opts.scrollWheelZoom !== false,
      attributionControl: true,
      preferCanvas: false,
      zoomAnimation: opts.zoomAnimation !== undefined ? opts.zoomAnimation : !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
    });
    el.classList.add("night-map");
    const tiles = (cfg && cfg.tiles) || { url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", attribution: "&copy; OpenStreetMap contributors" };
    // OpenStreetMap refuses tile requests without a Referer; send only this site's origin.
    L.tileLayer(tiles.url, { maxZoom: 19, attribution: tiles.attribution, referrerPolicy: "strict-origin-when-cross-origin" }).addTo(map);
    map.attributionControl.setPrefix(false);
    return map;
  }

  function lampIcon(status, size) {
    const s = size || 14;
    return L.divIcon({ className: "", html: '<div class="lamp ' + (status || "") + '"></div>', iconSize: [s, s], iconAnchor: [s / 2, s / 2] });
  }

  function pinIcon(kind) {
    // kind: pickup | shelter | driver
    const colors = { pickup: "#f2a33a", shelter: "#6cc3a0", driver: "#9cc4e4", pending: "#d6dee6" };
    const c = colors[kind] || "#d6dee6";
    const svg = kind === "driver"
      ? '<svg width="26" height="26" viewBox="0 0 26 26"><circle cx="13" cy="13" r="9" fill="' + c + '" stroke="#111a26" stroke-width="3"/><circle cx="13" cy="13" r="3" fill="#111a26"/></svg>'
      : '<svg width="30" height="40" viewBox="0 0 30 40"><path d="M15 39C15 39 28 23.5 28 14A13 13 0 0 0 2 14c0 9.5 13 25 13 25z" fill="' + c + '" stroke="#111a26" stroke-width="2.5"/>' +
        (kind === "shelter" ? '<path d="M8.5 16.5 15 10l6.5 6.5V22h-13z" fill="#111a26"/>' : '<circle cx="15" cy="14" r="4.5" fill="#111a26"/>') + "</svg>";
    const size = kind === "driver" ? [26, 26] : [30, 40];
    const anchor = kind === "driver" ? [13, 13] : [15, 39];
    return L.divIcon({ className: "", html: svg, iconSize: size, iconAnchor: anchor, popupAnchor: [0, -34] });
  }

  // Google encoded polyline -> [[lat, lng], ...]
  function decodePolyline(str) {
    let index = 0, lat = 0, lng = 0;
    const out = [];
    while (index < str.length) {
      let b, shift = 0, result = 0;
      do { b = str.charCodeAt(index++) - 63; result |= (b & 0x1f) << shift; shift += 5; } while (b >= 0x20);
      lat += (result & 1) ? ~(result >> 1) : (result >> 1);
      shift = 0; result = 0;
      do { b = str.charCodeAt(index++) - 63; result |= (b & 0x1f) << shift; shift += 5; } while (b >= 0x20);
      lng += (result & 1) ? ~(result >> 1) : (result >> 1);
      out.push([lat / 1e5, lng / 1e5]);
    }
    return out;
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function fmtDist(m) {
    if (m == null) return "";
    return m >= 1000 ? (m / 1000).toFixed(1) + " km" : Math.round(m) + " m";
  }

  function fmtDur(s) {
    if (s == null) return "";
    const m = Math.max(1, Math.round(s / 60));
    return m >= 60 ? Math.floor(m / 60) + " h " + (m % 60) + " min" : m + " min";
  }

  function fmtNight(iso) {
    if (!iso) return "unknown";
    const d = new Date(iso + "T12:00:00+05:30");
    return d.toLocaleDateString("en-IN", { day: "numeric", month: "short", timeZone: "Asia/Kolkata" });
  }

  function fmtTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    return d.toLocaleString("en-IN", { hour: "numeric", minute: "2-digit", day: "numeric", month: "short", timeZone: "Asia/Kolkata" });
  }

  function ago(iso) {
    if (!iso) return "never";
    const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " days ago";
  }

  window.WRMap = { DELHI, makeMap, lampIcon, pinIcon, decodePolyline, esc, fmtDist, fmtDur, fmtNight, fmtTime, ago };
})();

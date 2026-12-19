/* Gateway: when DEMO_URL is set, "Try demo without login" goes there instead of this server's /demo. */
(function () {
  "use strict";
  fetch("/api/config", { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : null)).then((cfg) => {
    if (cfg && cfg.demoUrl) document.getElementById("gate-demo").href = cfg.demoUrl;
  }).catch(() => { /* keep /demo */ });
})();

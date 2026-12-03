(function () {
  "use strict";
  // Homescreen-Apps werden oft aus dem Cache bzw. Hintergrund fortgesetzt: neuen Stand einmalig nachladen.
  var meta = document.querySelector('meta[name="briefing-version"]');
  if (!meta || !window.fetch) return;
  var current = meta.getAttribute("content");
  var KEY = "briefing-reload-target";
  var lastCheck = 0;

  function check() {
    var now = Date.now();
    if (now - lastCheck < 30000) return;
    lastCheck = now;
    fetch("version.json?t=" + now, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        var latest = data && data.version;
        if (typeof latest !== "string" || latest <= current) return;
        var attempted = null;
        try { attempted = sessionStorage.getItem(KEY); } catch (e) { return; }
        if (attempted === latest) return;
        try { sessionStorage.setItem(KEY, latest); } catch (e) { return; }
        // Neue URL umgeht den HTTP-Cache von GitHub Pages (max-age=600).
        location.replace("./?v=" + encodeURIComponent(latest));
      })
      .catch(function () {});
  }

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) { lastCheck = 0; check(); }
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") check();
  });
  check();
})();

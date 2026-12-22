(function () {
  "use strict";
  // Feedback nur lokal (localStorage); gesendet wird nichts – Export bzw. Issue-Link erst nach Klick.
  var KEY = "briefing-feedback";
  var MAX_ENTRIES = 300;
  var MAX_ISSUE_LINES = 60;
  var bar = document.getElementById("feedback-bar");
  if (!bar) return;
  var data = {};
  try { data = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { data = {}; }

  function save() {
    var keys = Object.keys(data);
    if (keys.length > MAX_ENTRIES) {
      keys.sort(function (a, b) { return (data[a].d || "") < (data[b].d || "") ? -1 : 1; });
      keys.slice(0, keys.length - MAX_ENTRIES).forEach(function (k) { delete data[k]; });
    }
    try { localStorage.setItem(KEY, JSON.stringify(data)); } catch (e) {}
    update();
  }

  function clean(value, limit) {
    return String(value || "").replace(/[|\r\n]+/g, " ").trim().slice(0, limit);
  }

  function update() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-vote]"), function (button) {
      var holder = button.closest("[data-key]");
      var entry = holder && data[holder.getAttribute("data-key")];
      button.setAttribute("aria-pressed", entry && String(entry.v) === button.getAttribute("data-vote") ? "true" : "false");
    });
    var count = document.getElementById("feedback-count");
    if (count) count.textContent = bar.getAttribute("data-count").replace("{n}", Object.keys(data).length);
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("[data-vote]") : null;
    if (!button) return;
    event.preventDefault();
    var holder = button.closest("[data-key]");
    if (!holder) return;
    var key = holder.getAttribute("data-key");
    var vote = Number(button.getAttribute("data-vote"));
    if (data[key] && data[key].v === vote) {
      delete data[key];
    } else {
      data[key] = {
        v: vote,
        t: clean(holder.getAttribute("data-title"), 140),
        s: clean(holder.getAttribute("data-source"), 80),
        c: clean(holder.getAttribute("data-category"), 80),
        d: holder.getAttribute("data-date") || ""
      };
    }
    save();
  });

  function lines() {
    return Object.keys(data)
      .map(function (k) { return { k: clean(k, 40), e: data[k] }; })
      .sort(function (a, b) { return (a.e.d || "") < (b.e.d || "") ? 1 : -1; })
      .map(function (row) {
        var e = row.e;
        return (e.v > 0 ? "+1" : "-1") + " | " + row.k + " | " + clean(e.s, 80) + " | " + clean(e.c, 80) + " | " + clean(e.t, 140);
      });
  }

  var exportButton = document.getElementById("feedback-export");
  if (exportButton) exportButton.addEventListener("click", function () {
    var blob = new Blob([JSON.stringify(data, null, 1)], { type: "application/json" });
    var link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "briefing-feedback.json";
    document.body.appendChild(link);
    link.click();
    setTimeout(function () { URL.revokeObjectURL(link.href); link.remove(); }, 1000);
  });

  var issueButton = document.getElementById("feedback-issue");
  var issueUrl = bar.getAttribute("data-issue-url");
  if (issueButton && /^https:\/\/github\.com\/[^\/]+\/[^\/]+\/issues\/new$/.test(issueUrl)) {
    issueButton.addEventListener("click", function () {
      var body = "\u003c!-- briefing-feedback v2 --\u003e\n" + lines().slice(0, MAX_ISSUE_LINES).join("\n") + "\n";
      var title = "Feedback " + bar.getAttribute("data-site") + " " + new Date().toISOString().slice(0, 10);
      window.open(issueUrl + "?labels=feedback&title=" + encodeURIComponent(title) +
        "&body=" + encodeURIComponent(body), "_blank", "noopener");
    });
  }

  var clearButton = document.getElementById("feedback-clear");
  if (clearButton) clearButton.addEventListener("click", function () {
    data = {};
    try { localStorage.removeItem(KEY); } catch (e) {}
    update();
  });
  update();
})();

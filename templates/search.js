(function () {
  "use strict";
  // Volltextsuche im Browser über search-index.json (gleiche Herkunft); Treffer nur per textContent, nie als HTML.
  var MAX_HITS = 50;
  var input = document.getElementById("search");
  var list = document.getElementById("hits");
  var status = document.getElementById("hits-status");
  if (!input || !list || !status || !window.fetch) return;
  var items = null;
  var loading = null;
  var timer = null;

  function fold(value) {
    var text = String(value || "").toLowerCase();
    return text.normalize ? text.normalize("NFKD").replace(/[\u0300-\u036f]/g, "") : text;
  }

  function load() {
    if (!loading) {
      loading = fetch(input.getAttribute("data-index"), { cache: "no-cache" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (doc) {
          items = (doc && doc.items || []).map(function (row) {
            row.h = fold([row.t, row.s, row.c, row.z, row.d].join(" "));
            return row;
          });
        });
    }
    return loading;
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function show(query) {
    var terms = fold(query).split(/\s+/).filter(Boolean);
    list.textContent = "";
    if (!terms.length) { status.textContent = ""; return; }
    var hits = items.filter(function (row) {
      return terms.every(function (term) { return row.h.indexOf(term) !== -1; });
    });
    hits.slice(0, MAX_HITS).forEach(function (row) {
      var li = element("li");
      var link = element("a", "", row.t);
      if (/^https?:\/\//i.test(row.u)) { link.href = row.u; link.rel = "noreferrer"; }
      li.appendChild(link);
      var meta = element("span", "muted", " ");
      var day = element("a", "", row.d);
      day.href = row.d + ".html";
      meta.appendChild(day);
      meta.appendChild(document.createTextNode(" · " + row.s + (row.c ? " · " + row.c : "")));
      if (row.th && /^[a-z0-9-]+$/.test(row.th)) {
        meta.appendChild(document.createTextNode(" · "));
        var topic = element("a", "", "#" + row.th);
        topic.href = "../thema/" + row.th + ".html";
        meta.appendChild(topic);
      }
      li.appendChild(meta);
      if (row.z) li.appendChild(element("span", "cluster-summary", row.z));
      list.appendChild(li);
    });
    var template = hits.length > MAX_HITS ? input.getAttribute("data-capped")
      : hits.length ? input.getAttribute("data-hits") : input.getAttribute("data-empty");
    status.textContent = template.replace("{n}", hits.length).replace("{max}", MAX_HITS);
  }

  input.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(function () {
      load().then(function () { show(input.value); }, function () {
        status.textContent = input.getAttribute("data-error");
      });
    }, 150);
  });
  input.addEventListener("focus", function () { load().catch(function () {}); }, { once: true });
})();

(function () {
  "use strict";
  // Volltext- und Facettensuche im Browser über search-index.json (gleiche Herkunft); Treffer nur per textContent, nie als HTML.
  var MAX_HITS = 50;
  var input = document.getElementById("search");
  var list = document.getElementById("hits");
  var status = document.getElementById("hits-status");
  var facets = document.getElementById("search-facets");
  if (!input || !list || !status || !window.fetch) return;
  var items = null;
  var loading = null;
  var timer = null;
  var activeCat = "";
  var activeTag = "";

  function fold(value) {
    var text = String(value || "").toLowerCase();
    return text.normalize ? text.normalize("NFKD").replace(/[\u0300-\u036f]/g, "") : text;
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function sortedCounts(map) {
    return Object.keys(map).sort(function (a, b) {
      return map[b] - map[a] || (a < b ? -1 : a > b ? 1 : 0);
    });
  }

  function syncFacetButtons() {
    if (!facets) return;
    Array.prototype.forEach.call(facets.querySelectorAll("button[data-facet]"), function (btn) {
      var kind = btn.getAttribute("data-facet");
      var val = btn.getAttribute("data-value");
      var active = (kind === "cat" && activeCat === val) || (kind === "tag" && activeTag === val);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    var resetBtn = facets.querySelector("button[data-reset]");
    if (resetBtn) resetBtn.hidden = !(activeCat || activeTag);
  }

  function buildFacets() {
    if (!facets || !items) return;
    facets.textContent = "";
    var cats = {};
    var tags = {};
    items.forEach(function (row) {
      if (row.c) cats[row.c] = (cats[row.c] || 0) + 1;
      if (Array.isArray(row.g)) {
        row.g.forEach(function (tag) {
          if (tag) tags[tag] = (tags[tag] || 0) + 1;
        });
      }
    });

    function addGroup(kind, label, counts) {
      var names = sortedCounts(counts);
      if (!names.length) return;
      var group = element("div", "facet-group");
      group.appendChild(element("span", "facet-label", label));
      names.forEach(function (name) {
        var btn = element("button", "facet-chip");
        btn.type = "button";
        btn.setAttribute("data-facet", kind);
        btn.setAttribute("data-value", name);
        btn.setAttribute("aria-pressed", "false");
        btn.appendChild(document.createTextNode(name + " "));
        btn.appendChild(element("span", "", String(counts[name])));
        btn.addEventListener("click", function () {
          if (kind === "cat") activeCat = activeCat === name ? "" : name;
          else activeTag = activeTag === name ? "" : name;
          syncFacetButtons();
          show(input.value);
        });
        group.appendChild(btn);
      });
      facets.appendChild(group);
    }

    addGroup("cat", facets.getAttribute("data-categories") || "Categories", cats);
    addGroup("tag", facets.getAttribute("data-tags") || "Tags", tags);
    if (facets.childNodes.length) {
      var reset = element("button", "facet-chip facet-reset", facets.getAttribute("data-reset") || "Reset");
      reset.type = "button";
      reset.setAttribute("data-reset", "1");
      reset.hidden = true;
      reset.addEventListener("click", function () {
        activeCat = "";
        activeTag = "";
        syncFacetButtons();
        show(input.value);
      });
      facets.appendChild(reset);
    }
  }

  function load() {
    if (!loading) {
      loading = fetch(input.getAttribute("data-index"), { cache: "no-cache" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (doc) {
          items = (doc && doc.items || []).map(function (row) {
            var tagText = Array.isArray(row.g) ? row.g.join(" ") : "";
            row.h = fold([row.t, row.s, row.c, tagText, row.z, row.d].join(" "));
            return row;
          });
          buildFacets();
        });
    }
    return loading;
  }

  function show(query) {
    var terms = fold(query).split(/\s+/).filter(Boolean);
    list.textContent = "";
    if (!terms.length && !activeCat && !activeTag) { status.textContent = ""; return; }
    var hits = items.filter(function (row) {
      if (activeCat && row.c !== activeCat) return false;
      if (activeTag && (!Array.isArray(row.g) || row.g.indexOf(activeTag) === -1)) return false;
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
      if (Array.isArray(row.g) && row.g.length) {
        var tagsWrap = element("span", "tags");
        row.g.forEach(function (tag) { tagsWrap.appendChild(element("span", "tag", tag)); });
        li.appendChild(tagsWrap);
      }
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
  if (facets) load().catch(function () {});
})();

(function () {
  "use strict";
  // Lesekomfort: Filter (Top/Neu/Gemerkt), „Neu seit letztem Besuch“, Lesezeichen und klickbare Karten.
  // Alles bleibt in diesem Browser (localStorage); DOM nur über createElement/textContent/setAttribute.
  var main = document.getElementById("main");
  if (!main) return;
  var SEEN_KEY = "briefing-seen-ui";
  var SAVED_KEY = "briefing-saved";
  var MAX_SAVED = 200;
  var MAX_SEEN = 600;
  var SAFE_URL = /^https?:\/\/[^\s"<>]+$/i;
  var today = main.getAttribute("data-today") || "";
  var active = "";

  function read(key, fallback) {
    try {
      var value = JSON.parse(localStorage.getItem(key) || "null");
      return value === null ? fallback : value;
    } catch (e) { return fallback; }
  }
  function write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
  }
  function clean(value, limit) {
    return String(value == null ? "" : value).replace(/\s+/g, " ").trim().slice(0, limit);
  }
  function make(tag, className) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }
  function cards() {
    return Array.prototype.slice.call(main.querySelectorAll("article.card:not(.saved-card)"));
  }
  function keyed() {
    return cards().filter(function (card) { return card.hasAttribute("data-key"); });
  }
  var pageKeys = keyed().map(function (card) { return card.getAttribute("data-key"); });

  // Neu seit letztem Besuch: beim ersten Öffnen des Tages gilt alles als gesehen; spätere Läufe desselben
  // Tages (Carry-over) markieren nur die hinzugekommenen Karten.
  var tracking = /^\d{4}-\d{2}-\d{2}$/.test(today);
  var seen = read(SEEN_KEY, null);
  if (!seen || typeof seen !== "object" || typeof seen.date !== "string" || !Array.isArray(seen.keys)) seen = null;
  // Älterer Stand aus dem Cache: nichts markieren, nichts überschreiben.
  if (seen && seen.date > today) tracking = false;
  var unread = [];
  if (tracking && seen && seen.date === today) {
    var known = {};
    seen.keys.forEach(function (k) { known[k] = true; });
    unread = keyed().filter(function (card) { return !known[card.getAttribute("data-key")]; });
  } else if (tracking) {
    write(SEEN_KEY, { date: today, keys: pageKeys.slice(-MAX_SEEN) });
  }
  var newLabel = main.getAttribute("data-new-label") || "Neu";
  unread.forEach(function (card) {
    card.setAttribute("data-unread", "1");
    var byline = card.querySelector(".byline");
    if (byline) {
      var badge = make("span", "new-badge");
      badge.textContent = newLabel;
      byline.appendChild(badge);
    }
  });

  function commitSeen() {
    if (!tracking) return;
    var current = read(SEEN_KEY, null);
    if (current && typeof current.date === "string" && current.date > today) return;
    var keys = current && current.date === today && Array.isArray(current.keys) ? current.keys.slice() : [];
    var known = {};
    keys.forEach(function (k) { known[k] = true; });
    pageKeys.forEach(function (k) { if (!known[k]) { known[k] = true; keys.push(k); } });
    write(SEEN_KEY, { date: today, keys: keys.slice(-MAX_SEEN) });
  }
  window.addEventListener("pagehide", commitSeen);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") commitSeen();
  });

  function clearUnread() {
    commitSeen();
    unread.forEach(function (card) {
      card.removeAttribute("data-unread");
      var badge = card.querySelector(".new-badge");
      if (badge && badge.parentNode) badge.parentNode.removeChild(badge);
    });
    unread = [];
    if (active === "unread") active = "";
    render();
  }

  // Lesezeichen: neueste zuletzt, höchstens MAX_SAVED (älteste fallen weg).
  function loadSaved() {
    var list = read(SAVED_KEY, []);
    if (!Array.isArray(list)) return [];
    return list.filter(function (e) { return e && typeof e === "object" && typeof e.key === "string" && e.key; });
  }
  var saved = loadSaved();
  function savedKeys() {
    var keys = {};
    saved.forEach(function (e) { keys[e.key] = true; });
    return keys;
  }
  function storeSaved() {
    if (saved.length > MAX_SAVED) saved = saved.slice(saved.length - MAX_SAVED);
    write(SAVED_KEY, saved);
  }
  function removeSaved(key) {
    saved = loadSaved().filter(function (e) { return e.key !== key; });
    storeSaved();
  }
  function toggleSave(card) {
    var key = card.getAttribute("data-key");
    saved = loadSaved();
    if (savedKeys()[key]) {
      removeSaved(key);
    } else {
      var summary = card.querySelector(".summary");
      saved.push({
        key: key,
        title: clean(card.getAttribute("data-title"), 300),
        url: clean(card.getAttribute("data-url"), 2000),
        source: clean(card.getAttribute("data-source"), 120),
        category: clean(card.getAttribute("data-category"), 120),
        summary: clean(summary ? summary.textContent : "", 600),
        date: clean(card.getAttribute("data-date"), 10)
      });
      storeSaved();
    }
    render();
  }

  function archiveCard(entry, unsaveLabel) {
    var card = make("article", "card saved-card");
    var heading = make("h3");
    var title = clean(entry.title, 300) || clean(entry.url, 300);
    var url = String(entry.url || "");
    if (SAFE_URL.test(url)) {
      var link = make("a");
      link.setAttribute("href", url);
      link.setAttribute("rel", "noreferrer");
      link.textContent = title;
      heading.appendChild(link);
    } else {
      heading.textContent = title;
    }
    card.appendChild(heading);
    var byline = make("p", "byline");
    byline.textContent = [entry.source, entry.category, entry.date]
      .map(function (v) { return clean(v, 120); }).filter(Boolean).join(" · ");
    card.appendChild(byline);
    if (entry.summary) {
      var summary = make("p", "summary");
      summary.textContent = clean(entry.summary, 600);
      card.appendChild(summary);
    }
    var actions = make("p", "vote actions");
    var button = make("button", "save-btn");
    button.setAttribute("type", "button");
    button.setAttribute("data-unsave", entry.key);
    button.setAttribute("aria-pressed", "true");
    button.setAttribute("aria-label", unsaveLabel);
    button.setAttribute("title", unsaveLabel);
    button.textContent = "🔖";
    actions.appendChild(button);
    card.appendChild(actions);
    return card;
  }

  // Gemerkte Meldungen früherer Tage, die nicht auf der heutigen Seite stehen.
  function renderArchive() {
    var old = document.getElementById("saved-archive");
    if (old && old.parentNode) old.parentNode.removeChild(old);
    if (active !== "saved") return 0;
    var onPage = {};
    pageKeys.forEach(function (k) { onPage[k] = true; });
    var rows = saved.filter(function (e) { return !onPage[e.key]; }).reverse();
    if (!rows.length) return 0;
    var head = main.getAttribute("data-saved-head") || "";
    var unsaveLabel = main.getAttribute("data-unsave-label") || "";
    var section = make("section", "category");
    section.setAttribute("id", "saved-archive");
    section.setAttribute("aria-label", head);
    var title = make("h2");
    title.textContent = head;
    section.appendChild(title);
    rows.forEach(function (entry) { section.appendChild(archiveCard(entry, unsaveLabel)); });
    main.appendChild(section);
    return rows.length;
  }

  function matches(card, keys) {
    if (active === "top") return card.getAttribute("data-top") === "1";
    if (active === "unread") return card.getAttribute("data-unread") === "1";
    if (active === "saved") return !!keys[card.getAttribute("data-key")];
    return true;
  }

  function setCount(id, n) {
    var node = document.getElementById(id);
    if (node) node.textContent = String(n);
  }

  function render() {
    var keys = savedKeys();
    each(main.querySelectorAll("[data-save]"), function (button) {
      var card = button.closest("article.card[data-key]");
      button.setAttribute("aria-pressed", card && keys[card.getAttribute("data-key")] ? "true" : "false");
    });
    setCount("unread-count", unread.length);
    setCount("saved-count", saved.length);
    each(document.querySelectorAll("[data-filter]"), function (chip) {
      var name = chip.getAttribute("data-filter");
      if (name === "unread") chip.hidden = unread.length === 0;
      chip.setAttribute("aria-pressed", name === active ? "true" : "false");
    });
    var markRead = document.getElementById("mark-read");
    if (markRead) markRead.hidden = unread.length === 0;

    var visible = 0;
    cards().forEach(function (card) {
      var show = matches(card, keys);
      card.hidden = !show;
      if (show) visible += 1;
    });
    each(main.querySelectorAll("section.category"), function (section) {
      if (section.id === "saved-archive") return;
      var own = section.querySelectorAll("article.card");
      var any = false;
      each(own, function (card) { if (!card.hidden) any = true; });
      section.hidden = own.length > 0 && !any;
    });
    var archived = renderArchive();
    var empty = document.getElementById("filter-empty");
    if (empty) empty.hidden = !active || visible > 0 || archived > 0;
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var chip = target.closest("[data-filter]");
    if (chip) {
      var name = chip.getAttribute("data-filter");
      active = active === name ? "" : name;
      render();
      return;
    }
    if (target.closest("#mark-read")) { clearUnread(); return; }
    var save = target.closest("[data-save]");
    if (save) {
      var holder = save.closest("article.card[data-key]");
      if (holder) toggleSave(holder);
      return;
    }
    var unsave = target.closest("[data-unsave]");
    if (unsave) {
      removeSaved(unsave.getAttribute("data-unsave"));
      render();
      return;
    }
    // Ganze Karte klickbar, Text bleibt markier- und kopierbar.
    var card = target.closest("article.card");
    if (!card || !main.contains(card)) return;
    if (target.closest("a, button, summary, details, input, .cluster")) return;
    if (window.getSelection && window.getSelection().toString().trim() !== "") return;
    var link = card.querySelector("h3 a");
    if (link && SAFE_URL.test(link.getAttribute("href") || "")) link.click();
  });

  window.addEventListener("storage", function (event) {
    if (event.key === SAVED_KEY) { saved = loadSaved(); render(); }
  });
  render();
})();

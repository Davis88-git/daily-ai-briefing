(function () {
  "use strict";
  // Homescreen-Apps werden oft aus dem Cache bzw. Hintergrund fortgesetzt: neuen Stand einmalig nachladen.
  var meta = document.querySelector('meta[name="briefing-version"]');
  var players = Array.prototype.slice.call(document.querySelectorAll("audio"));
  var POS_KEY = "briefing-audio-pos";
  var RATE_KEY = "briefing-audio-rate";
  var MAX_POSITIONS = 10;
  var RATES = [1, 1.25, 1.5, 1.75, 2];
  var SKIP = 15;
  var current = null;

  function load(key, fallback) {
    try {
      var value = JSON.parse(localStorage.getItem(key) || "null");
      return value === null ? fallback : value;
    } catch (e) { return fallback; }
  }
  function store(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
  }
  function positions() {
    var value = load(POS_KEY, {});
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  }
  // Hörposition je Datei (höchstens MAX_POSITIONS, älteste fallen weg); null löscht sie.
  function remember(audio, time) {
    var src = audio.getAttribute("src");
    if (!src) return;
    var all = positions();
    if (time === null) delete all[src];
    else all[src] = { t: Math.floor(time), at: Date.now() };
    var names = Object.keys(all);
    if (names.length > MAX_POSITIONS) {
      names.sort(function (a, b) { return (Number(all[a] && all[a].at) || 0) - (Number(all[b] && all[b].at) || 0); });
      names.slice(0, names.length - MAX_POSITIONS).forEach(function (name) { delete all[name]; });
    }
    store(POS_KEY, all);
  }
  function restore(audio) {
    var entry = positions()[audio.getAttribute("src") || ""];
    var t = entry ? Number(entry.t) : 0;
    var d = audio.duration;
    if (t > 3 && (!isFinite(d) || t < d - 3)) {
      try { audio.currentTime = t; } catch (e) {}
    }
  }

  var rate = Number(load(RATE_KEY, 1));
  if (RATES.indexOf(rate) < 0) rate = 1;
  function rateLabel(value) { return String(value).replace(".", ",") + "×"; }
  function applyRate() {
    players.forEach(function (audio) { audio.defaultPlaybackRate = rate; audio.playbackRate = rate; });
    Array.prototype.forEach.call(document.querySelectorAll("[data-speed]"), function (button) {
      button.textContent = document.documentElement.lang === "de" ? rateLabel(rate) : String(rate) + "×";
    });
  }

  function skip(seconds) {
    var audio = current;
    if (!audio) return;
    var target = audio.currentTime + seconds;
    if (isFinite(audio.duration)) target = Math.min(target, audio.duration);
    audio.currentTime = Math.max(0, target);
  }
  // Vor/Zurück auf dem Sperrbildschirm: zur nächsten bzw. vorigen Transkript-Zeitmarke, sonst ±15 s.
  function marks(audio) {
    var box = audio.closest ? audio.closest(".listen") : null;
    if (!box) return [];
    return Array.prototype.map.call(box.querySelectorAll("[data-seek]"), function (b) {
      return Number(b.getAttribute("data-seek"));
    }).filter(isFinite).sort(function (a, b) { return a - b; });
  }
  function jump(direction) {
    var audio = current;
    if (!audio) return;
    var times = marks(audio);
    if (!times.length) { skip(direction * SKIP); return; }
    var now = audio.currentTime;
    var target = direction > 0
      ? times.filter(function (t) { return t > now + 1; })[0]
      : times.filter(function (t) { return t < now - 3; }).pop();
    if (target === undefined) { skip(direction * SKIP); return; }
    audio.currentTime = target;
  }
  if ("mediaSession" in navigator && navigator.mediaSession.setActionHandler) {
    [
      ["seekbackward", function (details) { skip(-((details && details.seekOffset) || SKIP)); }],
      ["seekforward", function (details) { skip((details && details.seekOffset) || SKIP); }],
      ["previoustrack", function () { jump(-1); }],
      ["nexttrack", function () { jump(1); }]
    ].forEach(function (pair) {
      // Nicht jeder Browser kennt jede Aktion.
      try { navigator.mediaSession.setActionHandler(pair[0], pair[1]); } catch (e) {}
    });
  }

  players.forEach(function (audio) {
    var lastSave = 0;
    if (audio.readyState >= 1) restore(audio);
    else audio.addEventListener("loadedmetadata", function () { restore(audio); }, { once: true });
    audio.addEventListener("timeupdate", function () {
      var now = Date.now();
      if (now - lastSave < 3000 || audio.currentTime < 1) return;
      lastSave = now;
      remember(audio, audio.currentTime);
    });
    audio.addEventListener("pause", function () {
      if (!audio.ended && audio.currentTime >= 1) remember(audio, audio.currentTime);
    });
    audio.addEventListener("ended", function () { remember(audio, null); });
    audio.addEventListener("play", function () {
      current = audio;
      audio.playbackRate = rate;
      // Immer nur eine Folge gleichzeitig.
      players.forEach(function (other) { if (other !== audio) other.pause(); });
      // Sperrbildschirm/Benachrichtigung: Titel und Icon statt der Dateiname.
      if ("mediaSession" in navigator && window.MediaMetadata) {
        navigator.mediaSession.metadata = new MediaMetadata({
          title: audio.getAttribute("data-title") || document.title,
          artist: document.title,
          artwork: [{ src: "icon-512.png", sizes: "512x512", type: "image/png" }]
        });
      }
    });
  });
  applyRate();

  if (document.addEventListener) document.addEventListener("click", function (event) {
    var target = event.target && event.target.closest ? event.target : null;
    if (!target) return;
    var speed = target.closest("[data-speed]");
    if (speed) {
      rate = RATES[(RATES.indexOf(rate) + 1) % RATES.length];
      store(RATE_KEY, rate);
      applyRate();
      return;
    }
    var seek = target.closest(".seek[data-seek]");
    if (!seek) return;
    var box = seek.closest(".listen");
    var audio = box ? box.querySelector("audio") : null;
    var time = Number(seek.getAttribute("data-seek"));
    if (!audio || !isFinite(time)) return;
    audio.currentTime = Math.max(0, time);
    var started = audio.play();
    if (started && started.catch) started.catch(function () {});
  });

  var secure = location.protocol === "https:" || location.hostname === "localhost";
  if (secure && "serviceWorker" in navigator) {
    var register = function () { navigator.serviceWorker.register("sw.js").catch(function () {}); };
    if (document.readyState === "complete") register();
    else window.addEventListener("load", register);

    if ("caches" in window && window.fetch) {
      var cacheName = "briefing-audio-v1";
      Array.prototype.forEach.call(document.querySelectorAll("[data-offline-src]"), function (button) {
        var url = new URL(button.getAttribute("data-offline-src"), document.baseURI);
        if (url.origin !== location.origin || !url.pathname.endsWith(".mp3")) return;
        function saved() {
          button.textContent = button.getAttribute("data-offline-ready");
          button.disabled = true;
        }
        caches.match(url.href, { cacheName: cacheName }).then(function (entry) {
          if (entry) saved();
          button.hidden = false;
        }).catch(function () {});
        button.addEventListener("click", function () {
          button.disabled = true;
          caches.open(cacheName).then(function (cache) {
            return cache.match(url.href).then(function (entry) {
              if (entry) return;
              return fetch(url.href, { mode: "same-origin" }).then(function (response) {
                if (response.status !== 200) throw new Error("Incomplete audio response");
                return cache.put(url.href, response);
              }).then(function () {
                return cache.keys();
              }).then(function (keys) {
                return Promise.all(keys.slice(0, Math.max(0, keys.length - 2)).map(function (key) {
                  return cache.delete(key);
                }));
              });
            });
          }).then(saved).catch(function () {
            button.textContent = button.getAttribute("data-offline-error");
            button.disabled = false;
          });
        });
      });
    }
  }
  function playing() {
    return players.some(function (audio) { return !audio.paused; });
  }
  if (!meta || !window.fetch) return;
  var version = meta.getAttribute("content");
  var KEY = "briefing-reload-target";
  var lastCheck = 0;

  function check() {
    var now = Date.now();
    // Kein Neuladen, solange eine Folge abgespielt wird.
    if (now - lastCheck < 30000 || playing()) return;
    lastCheck = now;
    fetch("version.json?t=" + now, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        var latest = data && data.version;
        if (typeof latest !== "string" || latest <= version) return;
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

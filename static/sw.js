"use strict";

const SHELL = "briefing-shell-v1";
const PAGES = "briefing-pages-v1";
const AUDIO = "briefing-audio-v1";
const SCOPE = self.registration.scope;
const HOME = new URL("./", SCOPE).href;
const SEARCH = new URL("search-index.json", SCOPE).href;
const CORE = [HOME, ...["manifest.webmanifest", "icon.svg", "icon-192.png", "icon-512.png"]
  .map((name) => new URL(name, SCOPE).href)];
const STATIC = new Set([...CORE.slice(1), ...["apple-touch-icon.png", "icon-maskable-512.png"]
  .map((name) => new URL(name, SCOPE).href)]);

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(SHELL);
    await cache.addAll(CORE.map((url) => new Request(url, { cache: "reload" })));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((key) => /^briefing-(shell|pages|audio)-v\d+$/.test(key) &&
      ![SHELL, PAGES, AUDIO].includes(key)).map((key) => caches.delete(key)));
    await self.clients.claim();
  })());
});

async function cap(cache, limit) {
  const keys = await cache.keys();
  await Promise.all(keys.slice(0, Math.max(0, keys.length - limit)).map((key) => cache.delete(key)));
}

async function offlinePage(key) {
  const cache = await caches.open(PAGES);
  return await cache.match(key) || (key === HOME && await caches.match(HOME, { cacheName: SHELL }));
}

async function networkFirst(request, key) {
  let response;
  try { response = await fetch(request); }
  catch (error) {
    const offline = await offlinePage(key).catch(() => null);
    if (offline) return offline;
    throw error;
  }
  if (response.status >= 500) return await offlinePage(key).catch(() => null) || response;
  if (response.ok) {
    try {
      const cache = await caches.open(PAGES);
      await cache.put(key, response.clone());
      await cap(cache, 35);
    } catch (error) {
      // A full or unavailable cache must not block the online response.
    }
  }
  return response;
}

async function cacheFirst(request, key) {
  const cache = await caches.open(SHELL).catch(() => null);
  const cached = cache && await cache.match(key).catch(() => null);
  if (cached) return cached;
  const response = await fetch(request);
  if (cache && response.ok) await cache.put(key, response.clone()).catch(() => {});
  return response;
}

async function savedAudio(request) {
  const cached = await caches.match(request.url, { cacheName: AUDIO }).catch(() => null);
  if (!cached) return fetch(request);
  const range = request.headers.get("range");
  if (!range) return cached;
  const match = /^bytes=(\d*)-(\d*)$/i.exec(range);
  if (!match || (!match[1] && !match[2])) return fetch(request);
  const blob = await cached.blob();
  const start = match[1] ? Number(match[1]) : Math.max(0, blob.size - Number(match[2]));
  const end = Math.min(blob.size - 1, match[1] && match[2] ? Number(match[2]) : blob.size - 1);
  if (start > end) return new Response(null, {
    status: 416, headers: { "Content-Range": `bytes */${blob.size}` }
  });
  return new Response(blob.slice(start, end + 1), {
    status: 206,
    headers: {
      "Accept-Ranges": "bytes",
      "Content-Type": cached.headers.get("Content-Type") || "audio/mpeg",
      "Content-Length": String(end - start + 1),
      "Content-Range": `bytes ${start}-${end}/${blob.size}`
    }
  });
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin || !url.href.startsWith(SCOPE)) return;
  if (url.pathname.endsWith("/version.json")) return;
  if (url.pathname.endsWith(".mp3")) {
    event.respondWith(savedAudio(request));
    return;
  }
  if (request.headers.has("range")) return;
  const key = url.origin + url.pathname;
  const navigatesHTML = request.mode === "navigate" && (!/\.[^/]+$/.test(url.pathname) || /\.html$/.test(url.pathname));
  if (STATIC.has(key)) {
    event.respondWith(cacheFirst(request, key));
  } else if (navigatesHTML || key === SEARCH) {
    event.respondWith(networkFirst(request, request.mode === "navigate" ? key.replace(/\/index\.html$/, "/") : key));
  }
});

self.addEventListener("message", (event) => {
  const { type, url } = event.data || {};
  if (!["CACHE_AUDIO", "UNCACHE_AUDIO"].includes(type) || typeof url !== "string" || !url.trim()) return;
  let target;
  try { target = new URL(url, SCOPE); } catch (error) { return; }
  if (!target.href.startsWith(SCOPE) || !target.pathname.endsWith(".mp3")) return;
  target.hash = "";
  event.waitUntil((async () => {
    const cache = await caches.open(AUDIO);
    const save = type === "CACHE_AUDIO";
    if (save) {
      if (!await cache.match(target.href)) {
        const response = await fetch(target.href, { mode: "same-origin" });
        if (response.status !== 200) throw new Error("Incomplete audio response");
        await cache.put(target.href, response);
        await cap(cache, 2);
      }
    } else {
      await cache.delete(target.href);
    }
    if (event.source) event.source.postMessage({ type: save ? "AUDIO_CACHED" : "AUDIO_UNCACHED", url });
  })().catch(() => {
    if (event.source) event.source.postMessage({ type: "AUDIO_CACHE_FAILED", url });
  }));
});

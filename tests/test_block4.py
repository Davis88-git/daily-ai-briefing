from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from briefing import __main__ as cli
from briefing.archive import ArchiveStore, Thread, TimelineEntry
from briefing.article_feed import ARTICLE_FEED_FILE, ATOM, TOP_FEED_FILE, build_article_feed
from briefing.audio import AudioEpisode
from briefing.config import Archive, ArticleFeeds, Cluster, FeedbackConfig, Pages
from briefing.feeds import FeedResult
from briefing.llm import Assessment
from briefing.pages import render_archive, render_status, render_weekly
from briefing.render import PodcastItem, RunInfo, make_env, render_site
from test_briefing import ROOT, make_article, make_config, make_item

NOW = datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc)
BASE = "https://example.com/briefing/"
NS = {"a": ATOM}


def day(days_ago: int = 0) -> str:
    return (NOW.date() - timedelta(days=days_ago)).isoformat()


def article(key: str, **fields) -> dict:
    return dict({
        "key": key, "title": f"Title {key}", "url": f"https://example.org/{key}", "source": "Source",
        "date": day(), "score": 8, "category": "Modelle", "summary": "Summary",
    }, **fields)


def ids(root: ET.Element) -> list[str]:
    return [node.text.removeprefix("urn:daily-ai-briefing:") for node in root.findall("a:entry/a:id", NS)]


class ArticleFeedTests(unittest.TestCase):
    def test_strict_config_defaults_and_limits(self):
        self.assertEqual(make_config().article_feeds.model_dump(), {
            "enabled": True, "top_min_score": 8, "max_days": 14, "max_entries": 100,
        })
        for overrides in ({"top_min_score": 11}, {"max_days": 0}, {"max_entries": 9}, {"unexpected": True}):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                ArticleFeeds(**overrides)

    def test_valid_atom_dates_sorting_content_and_relationships(self):
        cfg = make_config()
        entries = [
            article("older", date=day(13), published="invalid"),
            article("too-old", date=day(14)),
            article("future", date=day(-1)),
            article("weak", score=7),
            article("lower", score=8, published="2026-12-22T08:00:00Z", thread_id="unpublished"),
            article("higher", score=10, published="2026-12-22T10:00:00+02:00", thread_id="published",
                    thread_title="Known & linked", title="News <Research>", summary="A & B <C>\x01",
                    url="https://example.org/item?a=1&b=2", source="A & B"),
            article("higher", date=day(1), title="Duplicate"),
            article("latest", score=8, published="2026-12-22T08:01:00Z"),
            article("unsafe", url="javascript:alert(1)"),
            article("malformed", url="https://["),
            article("invalid-port", url="https://example.org:100000/"),
            article("no-portable-time", date="yesterday"),
        ]
        payload = build_article_feed(cfg, entries, BASE, NOW, feed_file=TOP_FEED_FILE, title_suffix=" · Top",
                                     min_score=8, topic_ids={"published"})
        root = ET.fromstring(payload)
        self.assertEqual(root.tag, f"{{{ATOM}}}feed")
        self.assertEqual(root.findtext("a:id", namespaces=NS), BASE + "top.xml")
        self.assertEqual(root.findtext("a:title", namespaces=NS), cfg.site.title + " · Top")
        self.assertEqual(root.findtext("a:subtitle", namespaces=NS), cfg.site.description)
        self.assertEqual(root.findtext("a:updated", namespaces=NS), "2026-12-22T09:30:00Z")
        self.assertEqual(root.findtext("a:icon", namespaces=NS), BASE + "icon-192.png")
        self.assertEqual(root.find("a:link[@rel='self']", NS).attrib,
                         {"href": BASE + "top.xml", "rel": "self", "type": "application/atom+xml"})
        self.assertEqual(root.find("a:link[@rel='alternate']", NS).get("href"), BASE)
        self.assertEqual(ids(root), ["latest", "higher", "lower", "older"])
        _, higher, lower, older = root.findall("a:entry", NS)
        self.assertIsNone(lower.find("a:link[@rel='related']", NS))
        self.assertEqual(higher.find("a:link[@rel='related']", NS).attrib, {
            "href": BASE + "thema/published.html", "rel": "related", "type": "text/html", "title": "Known & linked",
        })
        self.assertEqual(higher.findtext("a:title", namespaces=NS), "News <Research>")
        self.assertEqual(higher.findtext("a:author/a:name", namespaces=NS), "A & B")
        self.assertEqual(higher.find("a:category", NS).get("term"), "Modelle")
        self.assertEqual(higher.find("a:summary", NS).attrib, {"type": "text"})
        self.assertEqual(higher.findtext("a:summary", namespaces=NS), "A & B <C> [A & B · Score 10/10]")
        self.assertEqual(higher.find("a:link[@rel='alternate']", NS).get("href"), "https://example.org/item?a=1&b=2")
        self.assertEqual(higher.findtext("a:published", namespaces=NS), "2026-12-22T08:00:00Z")
        self.assertEqual(higher.findtext("a:updated", namespaces=NS), "2026-12-22T08:00:00Z")
        self.assertEqual(older.findtext("a:published", namespaces=NS), "2026-12-08T23:00:00Z")

    def test_caps_unique_entries_and_has_author_when_empty(self):
        cfg = make_config().model_copy(update={"article_feeds": ArticleFeeds(max_entries=10, max_days=1)})
        entries = [article(str(i), published=f"2026-12-22T00:{i:02d}:00Z") for i in range(15)]
        entries += [entries[-1], article("old", date=day(1))]
        root = ET.fromstring(build_article_feed(cfg, entries, BASE, NOW, feed_file=ARTICLE_FEED_FILE))
        self.assertEqual(ids(root), list(map(str, range(14, 4, -1))))
        empty = ET.fromstring(build_article_feed(cfg, [], BASE, NOW, feed_file=ARTICLE_FEED_FILE))
        self.assertTrue(empty.findtext("a:author/a:name", namespaces=NS))

    def test_cli_uses_archive_or_todays_items_and_removes_disabled_feeds(self):
        cfg = make_config()
        incoming = replace(make_article(4), published=NOW)
        verdict = Assessment(7, "Modelle", "Fresh summary")
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            out = Path(tmp) / "out"
            args = cli.parse_args(["--dry-run", "--archive", str(Path(tmp) / "archive.json"),
                                   "--seen", str(Path(tmp) / "seen.json"), "--out", str(out)])
            ArchiveStore(args.archive, days={day(1): [article("history", score=9, date=day(1))]}).save()
            with patch.object(cli, "load_config") as load, patch.object(cli, "datetime", wraps=datetime) as clock, \
                    patch.object(cli, "fetch_all", return_value=[FeedResult(cfg.feeds[0], "Test", ok=True, articles=[incoming])]), \
                    patch.object(cli, "mock_assess", return_value={incoming.key: verdict}):
                clock.now.return_value = NOW
                for config, base, all_ids, top_ids in (
                    (cfg.model_copy(update={"archive": Archive()}), BASE, [incoming.key, "history"], ["history"]),
                    (cfg, BASE, [incoming.key], []),
                    (cfg.model_copy(update={"article_feeds": ArticleFeeds(enabled=False)}), BASE, None, None),
                    (cfg, BASE, [incoming.key], []),
                    (cfg, "", None, None),
                ):
                    with self.subTest(base=base, all_ids=all_ids), patch.dict(os.environ, SITE_BASE_URL=base):
                        load.return_value = config
                        self.assertEqual(cli.run(args), cli.EXIT_OK)
                        self.assertFalse((out / "podcast.xml").exists())
                        html = (out / "index.html").read_text(encoding="utf-8")
                        self.assertEqual(html.count('rel="alternate" type="application/atom+xml"'),
                                         2 if all_ids is not None else 0)
                        for filename, expected in [(ARTICLE_FEED_FILE, all_ids), (TOP_FEED_FILE, top_ids)]:
                            feed_path = out / filename
                            if expected is None:
                                self.assertFalse(feed_path.exists())
                            else:
                                self.assertEqual(ids(ET.parse(feed_path).getroot()), expected)
                                self.assertIn(f'href="{filename}" type="application/atom+xml"', html)


def assert_csp(test: unittest.TestCase, html: str) -> None:
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    for tag in ("script", "style"):
        blocks = re.findall(fr"<{tag}>(.*?)</{tag}>", html, re.S)
        actual = re.search(fr"{tag}-src ([^;]+)", policy).group(1).split()
        expected = ["'sha256-" + base64.b64encode(hashlib.sha256(block.encode()).digest()).decode() + "'"
                    for block in blocks]
        test.assertEqual(actual, expected or ["'none'"])
    test.assertNotRegex(html, r"<[^>]+\s(?:style|onclick)\s*=")
    test.assertNotIn("innerHTML", html)


def thread(name: str, offsets: list[int]) -> Thread:
    timeline = [TimelineEntry(day(n), f"Headline {n}", f"https://example.org/{n}", "Some Source", f"key{n}")
                for n in sorted(offsets, reverse=True)]
    return Thread(name, name.replace("-", " ").title(), timeline[0].date, timeline[-1].date, "Progress", timeline)


class GeneratedPageTests(unittest.TestCase):
    def test_radar_limits_sort_order_boundaries_bars_and_disabled_topics(self):
        cfg = make_config().model_copy(update={"pages": Pages()})
        threads = dict((name, thread(name, offsets)) for name, offsets in {
            "old": [31, 30], "only-one": [0], "newer-tie": [29, 6, 0], "older-tie": [28, 6, 1],
            "higher-month": [29, 28, 6, 1], "higher-recent": [6, 1, 0], "edge": [29, 7],
            "spare-a": [29, 8], "spare-b": [29, 9],
        }.items())
        archive = ArchiveStore(Path("unused.json"), threads, {
            day(): [article(f"a{i}") for i in range(4)],
            day(29): [article("b", category="Sonstiges")],
            day(30): [article("excluded", category="No radar")],
        })
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            out = Path(tmp)
            render_archive(cfg, archive, out_dir=out, template_dir=ROOT / "templates", now=NOW)
            path = out / "archiv" / "index.html"
            html = path.read_text(encoding="utf-8")
            radar = re.search(r'<div class="spark">(.*?)</div>', html, re.S).group(1)
            self.assertEqual(re.findall(r'href="../thema/(.*?)\.html"', radar),
                             ["higher-recent", "higher-month", "newer-tie", "older-tie", "edge", "spare-a"])
            self.assertEqual(re.findall(r'class="radar-count">([^<]+)', radar)[:5],
                             [f"{counts} · 7d / 30d" for counts in ("3 / 3", "2 / 4", "2 / 3", "2 / 3", "0 / 2")])
            self.assertEqual(len(re.findall(r'points="([\d., ]+)"', radar)[0].split()), 30)
            self.assertEqual(re.findall(r'<rect x="0" y="0" width="(\d+)"', html), ["160", "40"])
            for name in re.findall(r'href="../thema/(.*?)\.html"', radar):
                self.assertTrue((out / "thema" / f"{name}.html").exists())
            no_topics = cfg.model_copy(update={"pages": Pages(topic_pages=False, search=False)})
            render_archive(no_topics, archive, out_dir=out, template_dir=ROOT / "templates", now=NOW)
            html = path.read_text(encoding="utf-8")
            self.assertNotIn('<div class="spark">', html)
            self.assertIn('class="bar-svg"', html)
            assert_csp(self, html)
            render_archive(cfg, ArchiveStore(Path("unused.json")), out_dir=out, template_dir=ROOT / "templates", now=NOW)
            self.assertNotIn('class="bar-svg"', path.read_text(encoding="utf-8"))

    def test_rendered_buttons_pwa_assets_and_exact_csp_for_every_page(self):
        cfg = make_config().model_copy(update={"cluster": Cluster(), "feedback": FeedbackConfig()})
        template_dir = ROOT / "templates"
        news = [replace(make_item(i), thread_id="some-topic", score=score) for i, score in [(1, 9), (2, 7)]]
        digest = PodcastItem("Podcast title", "https://example.com/episode", "A podcast", NOW, 10, 8, "Digest", ("Point",))
        audio = AudioEpisode("briefing-test.mp3", "Daily audio", 30, (), b"audio")
        review = {
            "week": "2026-W52", "start": day(6), "end": day(), "intro": "Weekly intro",
            "themes": [{"title": "Theme", "text": "Review", "links": [
                {"title": "Source link", "source": "Source", "date": day(), "url": "https://example.org/"}]}],
            "developments": [], "takeaways": ["Takeaway"],
        }
        archive = ArchiveStore(Path("unused.json"), {"some-topic": thread("some-topic", [1, 0])},
                               {day(): [article("key0")]})
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            out = Path(tmp)
            topics = render_archive(cfg, archive, out_dir=out, template_dir=template_dir, now=NOW, weeks=[review])
            render_weekly(cfg, [review], out_dir=out, template_dir=template_dir, now=NOW, topics=topics)
            render_status(cfg, [], [], out_dir=out, template_dir=template_dir, now=NOW)
            render_site(cfg, news, RunInfo(NOW, 1), out_dir=out, template_dir=template_dir, static_dir=ROOT / "static",
                        podcasts=[digest], audio=audio, article_feed_files=("feed.xml", "top.xml"))
            for path in out.rglob("*.html"):
                with self.subTest(path=path.relative_to(out)):
                    assert_csp(self, path.read_text(encoding="utf-8"))
            html = (out / "index.html").read_text(encoding="utf-8")
            for mode in ("briefing", "top"):
                self.assertIn(f'data-copy-md="{mode}"', html)
            self.assertIn('data-offline-src="briefing-test.mp3"', html)
            self.assertIn("worker-src 'self';", html)
            self.assertEqual((out / "sw.js").read_bytes(), (ROOT / "static" / "sw.js").read_bytes())
            topic = (out / "thema" / "some-topic.html").read_text(encoding="utf-8")
            self.assertIn('data-copy-md="topic"', topic)
            self.assertIn("data-md-status>Progress", topic)
            weekly = (out / "woche" / "2026-W52.html").read_text(encoding="utf-8")
            self.assertIn('data-copy-md="weekly"', weekly)
            self.assertIn("data-md-intro>Weekly intro", weekly)

            multi = make_env(template_dir).get_template("page.html.j2").render(
                lang="de", title="Multi", heading="Multi", site=cfg.site, root="", subtitle="", stamp="",
                scripts=("search.js", "copy-md.js"), copy_mode="", ui={"back": "Back"},
            )
            assert_csp(self, multi)
            self.assertEqual(multi.count("<script>"), 2)


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to exercise the browser scripts")
class BrowserScriptTests(unittest.TestCase):
    def run_js(self, source: str) -> None:
        result = subprocess.run(["node", "-"], cwd=ROOT, input=source, encoding="utf-8", capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_markdown_four_modes_marker_fallback_and_clipboard_fallback(self):
        self.run_js(r"""
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const script = readFileSync("templates/copy-md.js", "utf8");
const absolute = "https://example.com/";
const el = (textContent, map = {}, extras = {}) => ({
  textContent, querySelectorAll: (s) => [map[s] || []].flat(),
  querySelector: (s) => el("", map).querySelectorAll(s)[0] || null,
  hasAttribute: () => false, ...extras
});
const link = (label, url = absolute) => el(label, {}, { href: url });
function card(i, extra = {}) {
  return el("", {
    "h3 a": link(`Title [${i}]`, `${absolute}a(${i})`), "[data-md-source]": el("S · Tech"),
    ".summary": el("A *small*  summary"), ...extra
  });
}
async function copy(mode, dom, options = {}) {
  let result, timer, focused = false;
  const button = el("Copy", {}, {
    addEventListener(_, fn) { this.click = fn; },
    getAttribute(name) {
      return { "data-copy-md": mode, "data-copied": "✓ Copied!", "data-copy-error": "Copy error" }[name];
    },
    focus() { focused = true; }
  });
  const document = el("", { "button[data-copy-md]": [button], ...dom }, {
    body: {
      appendChild(field) { this.buffer = field; },
      removeChild() { this.buffer = null; }
    },
    createElement() { return { select() {}, setSelectionRange() {} }; },
    execCommand(name) {
      assert.equal(name, "copy");
      assert.equal(this.body.buffer.className, "clipboard-buffer");
      result = this.body.buffer.value;
      return true;
    }
  });
  const navigator = { clipboard: { writeText: async (value) => {
    if (options.fallback) throw Error("permission denied");
    result = value;
  } } };
  vm.runInNewContext(script, { document, navigator, clearTimeout() {}, setTimeout(fn, duration) {
    assert.equal(duration, 2000);
    timer = fn;
  } });
  button.click();
  await Promise.resolve();
  assert.equal(button.textContent, "✓ Copied!");
  timer();
  assert.equal(button.textContent, "Copy");
  assert.equal(document.body.buffer == null, true);
  assert.equal(focused, Boolean(options.fallback));
  return result;
}
(async () => {
  const cluster = el("", { a: link("Alternative"), "[data-md-source]": el("Cluster s"),
    ".cluster-summary": el("Context") });
  const episode = card(7, { "h3 a": link("Podcast"), ".points li": [el("Key point")] });
  const stories = [1, 2, 3, 4, 5, 6].map((i) => i === 2 ? card(i, {".cluster li": [cluster]}) : card(i));
  const briefingDom = (items) => ({
    ".masthead h1": el("KI-Briefing"), ".masthead .kicker": el("22. Dezember"),
    "main .category .card": [...items, episode],
    "main .category": [el("", { h2: el("Modelle"), ".card": items }),
      el("", { h2: el("🎧 Aus Podcasts"), ".card": [episode] })]
  });
  let md = await copy("briefing", briefingDom(stories), { fallback: true });
  assert.ok(md.startsWith("# KI-Briefing · 22. Dezember\n\n## Modelle\n\n"));
  assert.ok(md.includes("- **[Title \\[1\\]](https://example.com/a%281%29)** *(S · Tech)* — A \\*small\\* summary"));
  assert.ok(md.includes("  - **[Alternative](https://example.com/)** *(Cluster s)* — Context"));
  assert.ok(md.includes("## 🎧 Aus Podcasts\n\n- **[Podcast](https://example.com/)**"));
  assert.ok(md.includes("\n  - Key point\n"));
  md = await copy("top", briefingDom([stories[0], card(2, { ".badge": el("Top") })]));
  assert.ok(md.includes("Title \\[2\\]"));
  assert.ok(!md.includes("Title \\[1\\]"));
  md = await copy("top", briefingDom(stories));
  assert.equal(md.split("\n").filter((l) => l.startsWith("- ")).length, 5);
  assert.ok(!md.includes("Title \\[6\\]"));

  const source = el("", { a: link("Paper", `${absolute}paper`), ".muted": el("Source · Yesterday") });
  const section = (title, map) => el("", { h2: el(title), ...map });
  md = await copy("weekly", { ".masthead h1": el("Wochenrückblick"), ".masthead .meta": el("KW 52"),
    "[data-md-intro]": el("Introduction"), "[data-md-section]": [
      section("Themen der Woche", { ".card": el("", { h3: el("Theme"), ".summary": el("Analysis"), li: [source] }) }),
      section("Entwicklungslinien", { ".card": el("", { "h3 a": link("Thread"), li: [source] }) }),
      section("Takeaways", { li: [el("Result")] })
    ] });
  assert.ok(md.startsWith("# Wochenrückblick (KW 52)\n\nIntroduction\n\n## Themen der Woche\n\n### Theme\n\nAnalysis"));
  assert.equal(md.split("[Paper](https://example.com/paper)").length, 3);
  assert.ok(md.includes("## Entwicklungslinien\n\n### [Thread](https://example.com/)"));
  assert.ok(md.endsWith("## Takeaways\n\n- Result\n"));
  md = await copy("topic", { ".masthead h1": el("Thread"), "[data-md-status]": el("Progress"),
    ".timeline li": [el("", { ".byline": el("Date · Source"), ".plain a": link("Headline"), ".muted": el("Point") }),
      el("", { ".byline": el("Date · Other"), ".plain": el("Without link") })] });
  assert.equal(md, "# Thread\n\n> Progress\n\n## Timeline\n\n- **Date · Source:** [Headline](https://example.com/) — Point\n- **Date · Other:** Without link\n");
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_service_worker_caching_lifecycle_ranges_and_bypass(self):
        self.run_js(r"""
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const origin = "https://example.com";
const scope = `${origin}/briefing/`;
const absolute = (input) => input.url || input;
const stores = new Map(), handlers = {}, fetches = [];
let online = true, revision = 0, skipped = false, claimed = false, serverError = false;
const fetch = async (input) => {
  const url = absolute(input);
  fetches.push(url);
  if (!online) throw Error("offline");
  if (serverError) return new Response("unavailable", { status: 503 });
  if (url.endsWith(".mp3")) return new Response("0123456789", { headers: { "Content-Type": "audio/mpeg" } });
  return new Response(`revision ${revision}: ${url}`);
};
const caches = {
  async open(name) {
    if (!stores.has(name)) stores.set(name, new Map());
    const store = stores.get(name);
    return {
      addAll: async (list) => { for (const key of list) store.set(absolute(key), await fetch(key)); },
      keys: async () => [...store.keys()],
      match: async (key) => store.get(absolute(key))?.clone(),
      put: async (key, response) => store.set(absolute(key), response),
      delete: async (key) => store.delete(absolute(key))
    };
  },
  async match(key, options) { return stores.get(options.cacheName)?.get(absolute(key))?.clone(); },
  async keys() { return [...stores.keys()]; },
  async delete(key) { return stores.delete(key); }
};
const self = {
  registration: { scope }, location: { origin }, clients: { async claim() { claimed = true; } },
  async skipWaiting() { skipped = true; },
  addEventListener(type, handler) { handlers[type] = handler; }
};
vm.runInNewContext(readFileSync("static/sw.js", "utf8"), { self, caches, fetch, Response, Request, URL });
function event(type, data = {}, source = null) {
  let pending;
  handlers[type]({ ...data, source, waitUntil(promise) { pending = promise; } });
  return pending;
}
function request(url, { mode = "navigate", method = "GET", range } = {}) {
  let response;
  handlers.fetch({ request: { url, mode, method, headers: new Headers(range ? { range } : {}) },
    respondWith(promise) { response = promise; } });
  return response;
}
(async () => {
  await caches.open("briefing-pages-v0");
  await caches.open("another-app");
  await event("install");
  await event("activate");
  assert.ok(skipped && claimed);
  assert.deepEqual([...stores.keys()], ["another-app", "briefing-shell-v1"]);
  assert.deepEqual([...stores.get("briefing-shell-v1").keys()], ["", "manifest.webmanifest", "icon.svg",
    "icon-192.png", "icon-512.png"].map(s => scope + s));
  assert.equal(request(scope + "version.json?t=2"), undefined);
  assert.equal(request("https://othersite.com/version.json"), undefined);
  assert.equal(request(scope + "index.html", { method: "POST" }), undefined);
  assert.equal(request(scope + "transcript.txt", { range: "bytes=1-2" }), undefined);
  assert.equal(request(scope + "feed.xml"), undefined);
  assert.equal(request(origin + "/other/index.html"), undefined);

  online = false;
  assert.equal(await (await request(scope + "index.html?v=offline")).text(), `revision 0: ${scope}`);
  online = true;
  revision = 1;
  assert.equal(await (await request(scope + "icon.svg", { mode: "same-origin" })).text(), `revision 0: ${scope}icon.svg`);
  const topic = scope + "thema/foo.html";
  await request(topic);
  revision = 2;
  assert.equal(await (await request(topic)).text(), `revision 2: ${topic}`);
  serverError = true;
  assert.equal(await (await request(topic)).text(), `revision 2: ${topic}`);
  serverError = false;
  const search = scope + "search-index.json";
  await request(search, { mode: "same-origin" });
  online = false;
  assert.equal(await (await request(topic + "?v=test")).text(), `revision 2: ${topic}`);
  assert.equal(await (await request(search, { mode: "same-origin" })).text(), `revision 2: ${search}`);
  online = true;
  for (let i = 0; i < 38; i++) await request(scope + i + ".html");
  assert.equal(stores.get("briefing-pages-v1").size, 35);
  assert.equal(stores.get("briefing-pages-v1").has(topic), false);

  const streamed = scope + "streamed.mp3";
  assert.equal(await (await request(streamed, { range: "bytes=0-1", mode: "same-origin" })).text(), "0123456789");
  assert.equal(fetches.at(-1), streamed);
  assert.equal(stores.has("briefing-audio-v1"), false);
  const replies = [];
  const client = { postMessage(message) { replies.push([message.type, message.url]); } };
  for (const url of ["one.mp3", "two.mp3", "three.mp3"]) await event("message", { data: { type: "CACHE_AUDIO", url } }, client);
  assert.deepEqual(replies, ["one.mp3", "two.mp3", "three.mp3"].map(url => ["AUDIO_CACHED", url]));
  assert.deepEqual([...stores.get("briefing-audio-v1").keys()], [scope + "two.mp3", scope + "three.mp3"]);
  assert.equal(event("message", { data: { type: "CACHE_AUDIO", url: "https://other.example/video.mp3" } }, client), undefined);
  online = false;
  const offline = scope + "two.mp3";
  assert.equal(await (await request(offline, { mode: "same-origin" })).text(), "0123456789");
  const partial = await request(offline, { range: "bytes=1-3", mode: "same-origin" });
  assert.equal(partial.status, 206);
  assert.equal(partial.headers.get("Content-Range"), "bytes 1-3/10");
  assert.equal(partial.headers.get("Content-Length"), "3");
  assert.equal(await partial.text(), "123");
  assert.equal(await (await request(offline, { range: "bytes=-2", mode: "same-origin" })).text(), "89");
  assert.equal((await request(offline, { range: "bytes=10-", mode: "same-origin" })).status, 416);
  await event("message", { data: { type: "UNCACHE_AUDIO", url: offline } }, client);
  assert.deepEqual(replies.at(-1), ["AUDIO_UNCACHED", offline]);
  await assert.rejects(request(offline, { mode: "same-origin" }), /offline/);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_offline_button_uses_cache_without_waiting_for_service_worker(self):
        self.run_js(r"""
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const source = readFileSync("templates/update-check.js", "utf8");
const base = "https://example.com/briefing/";
const episode = base + "current.mp3";
const wait = () => new Promise(resolve => setImmediate(resolve));
const store = new Map([[base + "old.mp3", {}], [base + "last.mp3", {}]]);
let networkStatus = 206;
const cache = { async match(url) { return store.get(url); }, async put(url, data) { store.set(url, data); },
  async keys() { return [...store.keys()]; }, async delete(url) { return store.delete(url); } };
const checkCache = (name) => assert.equal(name, "briefing-audio-v1");
const caches = { async match(url, opts) { checkCache(opts.cacheName); return cache.match(url); },
  async open(name) { checkCache(name); return cache; } };
const fetch = async (url) => {
  assert.equal(url, episode);
  return {status: networkStatus};
};
let registered;
const navigator = { serviceWorker: { register(path) { registered = path; return new Promise(() => {}); } } };
const button = { disabled: false, hidden: true, textContent: "Save",
  getAttribute(name) {
    return { "data-offline-src": "current.mp3", "data-offline-ready": "✓ Offline verfügbar",
      "data-offline-error": "Try again" }[name];
  },
  addEventListener(type, fn) { this[type] = fn; }
};
let load;
const window = { caches, fetch, addEventListener(name, fn) { if (name === "load") load = fn; } };
const document = {
  baseURI: base, readyState: "loading", querySelector() { return null; },
  querySelectorAll(selector) { return selector === "[data-offline-src]" ? [button] : []; }
};
const start = (location) => vm.runInNewContext(source, { document, window, location, navigator, caches, fetch, URL });
(async () => {
  start(new URL("http://example.org/"));
  assert.equal(load, undefined);
  assert.equal(button.click, undefined);
  const location = new URL(base);
  start(location);
  assert.equal(registered, undefined);
  load();
  assert.equal(registered, "sw.js");
  await wait();
  assert.equal(button.hidden, false);
  button.click();
  await wait();
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, "Try again");
  assert.equal(store.has(episode), false);
  networkStatus = 200;
  button.click();
  await wait();
  assert.equal(button.textContent, "✓ Offline verfügbar");
  assert.equal(button.disabled, true);
  assert.deepEqual([...store.keys()], [base + "last.mp3", episode]);
  button.hidden = true;
  button.textContent = "Save";
  start(location);
  await wait();
  assert.equal(button.hidden, false);
  assert.equal(button.textContent, "✓ Offline verfügbar");
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

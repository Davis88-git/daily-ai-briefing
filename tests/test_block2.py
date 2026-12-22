"""Block 2: Lese- und Hör-UX (Top-3, Filter, Neu-Badge, Lesezeichen, Player, Shownotes, Vortag-Link)."""

import json
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_briefing import (
    NOW, ROOT, FixedClock, assert_wellformed, full_config, make_article, make_config, make_entry, make_item,
)

import briefing.__main__ as briefing_main
from briefing.archive import ArchiveStore, HistoryEntry
from briefing.audio import AudioEpisode, Turn, assign_timestamps, mock_episode
from briefing.config import Deepdive, FeedbackConfig, Pages
from briefing.deepdive import DeepDivePlan, mock_deepdive
from briefing.episodes import (
    EpisodeIndex, clean_links, entry_for, transcript_text, transcript_timed_turns, transcript_turns,
)
from briefing.feeds import FeedResult
from briefing.llm import Assessment
from briefing.pages import nav_links, render_archive
from briefing.podcast_feed import CONTENT, build_feed, item_link
from briefing.render import RunInfo, csp_hash, first_sentence, pick_highlights, render_site
from briefing.weekly import mock_weekly_audio

TURNS = (Turn("Alex", "a" * 100), Turn("Mia", "b" * 300), Turn("Alex", "c" * 600))


def render(cfg, items, **kwargs) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        render_site(cfg, items, RunInfo(generated_at=NOW, feeds_total=1), out_dir=out,
                    template_dir=ROOT / "templates", static_dir=ROOT / "static", **kwargs)
        return (out / "index.html").read_text(encoding="utf-8")


def scripts_of(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, re.S)


class TimestampTests(unittest.TestCase):
    def test_assign_timestamps_is_proportional_and_keeps_positional_turns(self):
        self.assertEqual(Turn("A", "x"), Turn("A", "x", 0))
        timed = assign_timestamps(TURNS, 100)
        self.assertEqual([t.start_seconds for t in timed], [0, 10, 40])
        self.assertEqual([(t.speaker, t.text) for t in timed], [(t.speaker, t.text) for t in TURNS])
        self.assertEqual(assign_timestamps([], 50), ())
        self.assertEqual([t.start_seconds for t in assign_timestamps(TURNS, 0)], [0, 0, 0])

    def test_generated_episodes_carry_timestamps(self):
        cfg = full_config()
        items = [make_item(n) for n in range(1, 5)]
        plan = DeepDivePlan("thema-x", "Thema X", tuple(items[:2]), tuple(
            HistoryEntry(f"2026-12-0{n}", 3 - n, "Src", f"Schlagzeile {n}", "Punkt", f"https://example.com/h/{n}")
            for n in (1, 2)))
        for episode in (mock_episode(items, [], cfg, "v"), mock_deepdive(plan, cfg, "v"),
                        mock_weekly_audio("Woche", list(TURNS), cfg, "v")):
            starts = [t.start_seconds for t in episode.turns]
            self.assertEqual(starts, sorted(starts), episode.kind)
            self.assertEqual(starts[0], 0)
            self.assertGreater(starts[-1], 0, episode.kind)
            self.assertLess(starts[-1], episode.seconds + 1)

    def test_transcript_roundtrip_with_and_without_timestamps(self):
        timed = assign_timestamps(TURNS, 100)
        text = transcript_text(timed)
        self.assertTrue(text.startswith("[00:00] Alex: aaa"))
        self.assertIn("[00:40] Alex: ccc", text)
        self.assertEqual(transcript_turns(text), [(t.speaker, t.text) for t in TURNS])
        self.assertEqual(transcript_timed_turns(text), [(t.speaker, t.text, t.start_seconds) for t in timed])
        legacy = transcript_text(TURNS)
        self.assertEqual(legacy, "\n\n".join(f"{t.speaker}: {t.text}" for t in TURNS) + "\n")
        self.assertEqual(transcript_timed_turns(legacy), [(t.speaker, t.text, 0) for t in TURNS])
        self.assertEqual(transcript_timed_turns("[75:05] Mia: Lang: mit Doppelpunkt\n\nohne Sprecher"),
                         [("Mia", "Lang: mit Doppelpunkt", 4505)])

    def test_reused_episode_keeps_timestamps(self):
        episode = AudioEpisode("briefing-v.mp3", "Heute", 100, assign_timestamps(TURNS, 100), b"ID3")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "briefing-v.mp3").write_bytes(b"ID3")
            (out / "briefing-v.txt").write_text(transcript_text(episode.turns), encoding="utf-8")
            entry = entry_for(episode, NOW.date(), NOW, "x")
            again = briefing_main.reuse_episode(entry, out)
        self.assertEqual(again.turns, episode.turns)


class PlayerTests(unittest.TestCase):
    def test_transcript_seek_buttons_and_speed_toggle(self):
        timed = AudioEpisode("briefing-x.mp3", "T", 100, assign_timestamps(TURNS, 100), b"ID3")
        html = render(make_config(), [], audio=timed)
        assert_wellformed(self, html)
        self.assertEqual(re.findall(r'class="seek" data-seek="(\d+)"[^>]*>([\d:]+)<', html),
                         [("0", "00:00"), ("10", "00:10"), ("40", "00:40")])
        self.assertIn('<button type="button" class="speed-btn" data-speed', html)
        script = scripts_of(html)[0]
        for needle in ("briefing-audio-pos", "briefing-audio-rate", "seekbackward", "seekforward",
                       "previoustrack", "nexttrack", "setActionHandler"):
            self.assertIn(needle, script)
        untimed = render(make_config(), [], audio=replace(timed, turns=TURNS))
        self.assertNotIn("data-seek=", untimed)
        self.assertIn("data-speed", untimed)


class HighlightTests(unittest.TestCase):
    def test_pick_highlights_prefers_high_scores_one_per_thread(self):
        items = [replace(make_item(n, score=s), thread_id=t) for n, s, t in
                 ((1, 6, None), (2, 9, "a"), (3, 10, "a"), (4, 8, None), (5, 7, "b"), (6, 7, "b"))]
        self.assertEqual([i.title for i in pick_highlights(items)], ["Titel 3", "Titel 4", "Titel 5"])
        self.assertEqual(pick_highlights(items[:5]), [])
        self.assertEqual(first_sentence("Erster Satz! Zweiter Satz."), "Erster Satz!")
        self.assertEqual(first_sentence(""), "")

    def test_tldr_links_to_card_anchors_above_chips(self):
        items = [make_item(n, score=9 if n < 3 else 7, summary=f"Lead {n}. Rest.") for n in range(1, 8)]
        html = render(make_config(), items)
        assert_wellformed(self, html)
        tldr = re.search(r'<section class="tldr wrap" aria-label="⚡ In 30 Sekunden">(.*?)</section>', html, re.S)
        self.assertIsNotNone(tldr)
        self.assertLess(html.index('class="tldr wrap"'), html.index('class="chips"'))
        anchors = re.findall(r'href="#item-([0-9a-f]+)"', tldr.group(1))
        self.assertEqual(len(anchors), 3)
        for key in anchors:
            self.assertIn(f'id="item-{key}"', html)
        self.assertIn("Lead 1.", tldr.group(1))
        self.assertNotIn("Rest.", tldr.group(1))
        self.assertNotIn('class="tldr', render(make_config(), items[:5]))
        english = render(make_config().model_copy(update={"language": "en"}), items)
        self.assertIn("⚡ In 30 seconds", english)


class CardTests(unittest.TestCase):
    def test_cards_have_anchor_attributes_filters_and_bookmark_without_feedback(self):
        items = [make_item(1, score=9), make_item(2)]
        html = render(make_config(), items)
        assert_wellformed(self, html)
        for item, top in ((items[0], "1"), (items[1], "0")):
            card = re.search(rf'<article class="card" id="item-{item.key}"([^>]*)>', html).group(1)
            for attr in (f'data-key="{item.key}"', f'data-url="{item.url}"', 'data-source="Test"',
                         'data-category="Modelle"', 'data-date="2026-12-03"', f'data-top="{top}"'):
                self.assertIn(attr, card)
        self.assertEqual(html.count('data-save="1"'), 2)
        self.assertNotIn("data-vote", html)
        self.assertIn('data-filter="top" aria-pressed="false">★ Top <span>1</span>', html)
        self.assertRegex(html, r'data-filter="unread" aria-pressed="false" hidden>🆕 Neu <span id="unread-count">0')
        self.assertIn('data-filter="saved" aria-pressed="false">🔖 Gemerkt <span id="saved-count">0', html)
        self.assertLess(html.index('data-filter="top"'), html.index('href="#k1"'))
        self.assertIn('data-today="2026-12-03"', html)
        self.assertIn('id="filter-empty" role="status" hidden', html)

    def test_bookmark_coexists_with_feedback_votes(self):
        cfg = make_config().model_copy(update={"feedback": FeedbackConfig()})
        html = render(cfg, [make_item(1)])
        assert_wellformed(self, html)
        actions = re.search(r'<p class="vote actions lift">(.*?)</p>', html).group(1)
        self.assertEqual(re.findall(r'data-(vote|save)="', actions), ["vote", "vote", "save"])
        self.assertEqual(len(scripts_of(html)), 2)

    def test_scripts_and_styles_are_csp_hashed_and_dom_safe(self):
        for feedback in (False, True):
            cfg = make_config().model_copy(update={"feedback": FeedbackConfig(enabled=feedback)})
            html = render(cfg, [make_item(n) for n in range(1, 8)])
            csp = re.search(r'Content-Security-Policy" content="([^"]*)"', html).group(1)
            self.assertNotIn("unsafe-inline", csp)
            for body in scripts_of(html) + re.findall(r"<style>(.*?)</style>", html, re.S):
                self.assertIn(str(csp_hash(body)), csp)
            for script in scripts_of(html):
                self.assertNotIn("innerHTML", script)
            self.assertNotRegex(html, r'<[^>]+\s(style|onclick)=')
        ui_js = (ROOT / "templates" / "ui.js").read_text(encoding="utf-8")
        self.assertIn(ui_js.strip()[:200], scripts_of(html)[0])
        for needle in ("briefing-seen-ui", "briefing-saved", "MAX_SAVED = 200", "pagehide", "visibilitychange",
                       "getSelection().toString().trim()", "a, button, summary, details, input, .cluster",
                       '"id", "saved-archive"', "^https?:"):
            self.assertIn(needle, ui_js)

    def test_card_text_is_selectable(self):
        css = (ROOT / "templates" / "style.css").read_text(encoding="utf-8")
        self.assertNotIn("h3 a::after", css)
        self.assertIn("[hidden] { display: none !important; }", css)


class ShownotesTests(unittest.TestCase):
    def test_links_are_validated_capped_and_persisted(self):
        raw = [{"title": "Gut", "url": "https://example.com/1", "source": "S"},
               {"title": "Böse", "url": "javascript:alert(1)"}, {"url": "ftp://x"}, "kaputt",
               {"title": "Dublette", "url": "https://example.com/1"}]
        raw += [{"title": f"T{n}", "url": f"http://example.org/{n}"} for n in range(40)]
        links = clean_links(raw)
        self.assertEqual(len(links), 25)
        self.assertEqual(links[0], {"title": "Gut", "url": "https://example.com/1", "source": "S"})
        self.assertTrue(all(link["url"].startswith(("http://", "https://")) for link in links))
        episode = AudioEpisode("briefing-v.mp3", "Heute", 10, TURNS, b"ID3")
        entry = entry_for(episode, NOW.date(), NOW, "Beschreibung", links=raw)
        self.assertEqual(entry.links, links)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episodes.json"
            EpisodeIndex(path, [entry, make_entry(1, "2026-12-02")]).save()
            loaded = EpisodeIndex.load(path)
            self.assertEqual({e.id: e.links for e in loaded.episodes},
                             {entry.id: links, make_entry(1, "2026-12-02").id: []})
            legacy = {k: v for k, v in make_entry(2, "2026-12-02").__dict__.items() if k != "links"}
            path.write_text(json.dumps({"version": 1, "episodes": [legacy]}), encoding="utf-8")
            self.assertEqual(EpisodeIndex.load(path).episodes[0].links, [])

    def test_feed_has_content_encoded_and_item_links(self):
        cfg = make_config().model_copy(update={"pages": Pages()})
        base = "https://example.com/site/"
        briefing = replace(make_entry(1, "2026-12-03"), description="Heute <wichtig>",
                           links=[{"title": "A & B", "url": "https://example.com/a?x=1&y=2", "source": "Q"}])
        deepdive = make_entry(2, "2026-12-03", "deepdive")
        weekly = make_entry(3, "2026-12-03", "weekly")
        xml = build_feed(cfg, [briefing, deepdive, weekly], base, NOW)
        self.assertIn(b'xmlns:content="http://purl.org/rss/1.0/modules/content/"', xml)
        items = {i.findtext("guid"): i for i in ET.fromstring(xml).find("channel").findall("item")}
        encoded = items[briefing.id].findtext(f"{{{CONTENT}}}encoded")
        self.assertEqual(encoded, '<p>Heute &lt;wichtig&gt;</p><ul><li><a href="https://example.com/a?x=1&amp;y=2">'
                                  'A &amp; B</a> (Q)</li></ul>')
        self.assertIsNone(items[deepdive.id].find(f"{{{CONTENT}}}encoded"))
        self.assertEqual(items[briefing.id].findtext("link"), base + "archiv/2026-12-03.html")
        self.assertEqual(items[deepdive.id].findtext("link"), base + "thema/eu-ai-act.html")
        self.assertEqual(items[weekly.id].findtext("link"), base)
        self.assertEqual(item_link(briefing, make_config(), base), base)
        self.assertEqual(item_link(briefing, cfg, base, days=set()), base)
        self.assertEqual(item_link(deepdive, cfg, base, topics={"anderes"}), base)


class NavigationTests(unittest.TestCase):
    def test_prev_day_link_in_header_navigation(self):
        cfg = make_config()
        self.assertEqual(nav_links(cfg, archive=True, week=None, status=False)[0]["href"], "archiv/index.html")
        links = nav_links(cfg, archive=True, week=None, status=True, prev_day="2026-12-02")
        self.assertEqual(links[0], {"href": "archiv/2026-12-02.html", "label": "← Vortag (02.12.)"})
        english = nav_links(cfg.model_copy(update={"language": "en"}), archive=True, week=None, status=False,
                            prev_day="2026-12-02")
        self.assertEqual(english[0]["label"], "← Previous (Dec 2)")
        self.assertEqual(nav_links(cfg, archive=False, week=None, status=False, prev_day="2026-12-02"), [])
        self.assertEqual(len(nav_links(cfg, archive=True, week=None, status=False, prev_day="../x")), 1)

    def test_archive_day_has_top_pager(self):
        store = ArchiveStore(Path("unused.json"), days={
            day: [{"key": f"k{day}", "title": f"T {day}", "url": f"https://example.com/{day}", "source": "S",
                   "score": 8, "category": "Modelle", "summary": "x"}]
            for day in ("2026-12-01", "2026-12-02", "2026-12-03")})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            render_archive(make_config().model_copy(update={"pages": Pages()}), store, out_dir=out,
                           template_dir=ROOT / "templates", now=NOW)
            middle = (out / "archiv" / "2026-12-02.html").read_text(encoding="utf-8")
            first = (out / "archiv" / "2026-12-01.html").read_text(encoding="utf-8")
        assert_wellformed(self, middle)
        top = re.search(r'<nav class="pager pager-top" aria-label="Tage">(.*?)</nav>', middle, re.S).group(1)
        self.assertIn('href="2026-12-01.html"', top)
        self.assertIn('href="2026-12-03.html"', top)
        self.assertLess(middle.index("pager-top"), middle.index('class="category"'))
        self.assertIn("pager-top", first)

    def test_link_helpers(self):
        items = [make_item(1), replace(make_item(2), url="javascript:alert(1)")]
        self.assertEqual([link["url"] for link in briefing_main.briefing_links(items, [])], [items[0].url])
        plan = DeepDivePlan("t", "Story", (make_item(3),), (
            HistoryEntry("2026-12-01", 2, "Alt", "Früher", "p", "https://example.com/old"),
            HistoryEntry("2026-12-03", 0, "Test", "Titel 3", "p", make_item(3).url)))
        self.assertEqual([link["title"] for link in briefing_main.deepdive_links(plan)], ["Titel 3", "Früher"])
        review = {"themes": [{"links": [{"title": "W", "url": "https://example.com/w", "source": "S", "date": "x"}]}]}
        self.assertEqual(briefing_main.weekly_links(review),
                         [{"title": "W", "url": "https://example.com/w", "source": "S"}])
        store = ArchiveStore(Path("unused.json"), days={"2026-12-01": [], "2026-12-02": [], "2026-12-03": []})
        self.assertEqual(briefing_main.previous_day(store, NOW.date()), "2026-12-02")
        self.assertIsNone(briefing_main.previous_day(None, NOW.date()))


class RunBlock2Tests(unittest.TestCase):
    def test_run_persists_shownotes_and_links_previous_day(self):
        cfg = full_config().model_copy(update={"pages": Pages(), "deepdive": Deepdive(enabled=False)})
        articles = [make_article(1), make_article(2)]
        verdicts = {a.key: Assessment(8, "Modelle", "Kurz.") for a in articles}
        briefing = AudioEpisode("briefing-v.mp3", "Heute", 300, assign_timestamps(TURNS, 300), b"ID3b")
        FixedClock.current = NOW
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            earlier = (NOW.date() - timedelta(days=2)).isoformat()
            ArchiveStore(tmp / "archive.json", days={earlier: [
                {"key": "k0", "title": "Alt", "url": "https://example.com/alt", "source": "S", "score": 8,
                 "category": "Modelle", "summary": "x"}]}).save()
            with patch("briefing.__main__.datetime", FixedClock), \
                    patch("briefing.__main__.load_config", return_value=cfg), \
                    patch("briefing.__main__.make_client", return_value=object()), \
                    patch("briefing.__main__.fetch_all",
                          return_value=[FeedResult(cfg.feeds[0], "Test", ok=True, articles=articles)]), \
                    patch("briefing.__main__.assess", return_value=(verdicts, ["m"])), \
                    patch("briefing.__main__.make_episode", return_value=(briefing, ["m"])), \
                    patch.dict(os.environ, {"SITE_BASE_URL": "https://example.com/site"}):
                args = SimpleNamespace(config=None, seen=tmp / "seen.json", archive=tmp / "archive.json",
                                       episodes=tmp / "episodes.json", out=tmp / "out", dry_run=False)
                self.assertEqual(briefing_main.run(args), briefing_main.EXIT_OK)
            (entry,) = EpisodeIndex.load(tmp / "episodes.json").episodes
            self.assertEqual([link["url"] for link in entry.links], [a.url for a in articles])
            item = ET.parse(tmp / "out" / "podcast.xml").getroot().find("channel/item")
            self.assertIn(articles[0].url, item.findtext(f"{{{CONTENT}}}encoded"))
            self.assertEqual(item.findtext("link"), f"https://example.com/site/archiv/{NOW.date().isoformat()}.html")
            html = (tmp / "out" / "index.html").read_text(encoding="utf-8")
            self.assertIn(f'<a href="archiv/{earlier}.html">← Vortag (', html)
            self.assertIn('data-seek="', html)
            self.assertTrue((tmp / "out" / "briefing-v.txt").read_text(encoding="utf-8").startswith("[00:00] Alex:"))


if __name__ == "__main__":
    unittest.main()

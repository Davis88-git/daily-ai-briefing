import base64
import gzip
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from google.genai import errors

import briefing.__main__ as briefing_main
from briefing.audio import (
    SAMPLE_RATE, AudioEpisode, Turn, cap_turns, encode_mp3, extract_audio, parse_script, split_turns, synthesize,
)
from briefing.config import Audio, Config, Feed, Podcasts
from briefing.feeds import Article, FeedResult, _download, article_key, normalize_url, select_candidates
from briefing.guard import decide, published_today
from briefing.llm import Assessment, LLMError, assess, parse_assessments, split_chunks
from briefing.podcasts import Episode, ShowResult, episode_key, parse_show, transcript_to_text
from briefing.render import RunInfo, build_items, csp_hash, render_site
from briefing.seen import SeenStore

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, 4, 23, tzinfo=timezone.utc)


def make_config(**filter_overrides) -> Config:
    return Config.model_validate(
        {
            "models": {"primary": "primary-model", "fallback": "fallback-model", "retry_backoff_seconds": [0]},
            "interests": ["KI"],
            "categories": ["Modelle", "Sonstiges"],
            "feeds": [{"name": "Test", "url": "https://example.com/feed"}],
            "filter": filter_overrides,
        }
    )


def make_article(n: int, source: str = "Test") -> Article:
    url = f"https://example.com/a/{n}"
    return Article(article_key(url), f"Titel {n}", url, source, NOW - timedelta(hours=1), f"Text {n}")


class FakeModels:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []

    def generate_content(self, *, model, contents, config):
        self.calls.append(model)
        return self.handler(model, contents)


def answer_all(model, contents):
    ids = re.findall(r'"id": "(a\d+)"', contents)
    items = [{"id": i, "relevance_score": 8, "category": "Modelle", "summary": "Kurz."} for i in ids]
    return SimpleNamespace(text=json.dumps({"items": items}), usage_metadata=None, candidates=[])


def api_error(code: int, status: str) -> errors.ClientError:
    return errors.ClientError(code, {"error": {"code": code, "message": status, "status": status}})


class FeedTests(unittest.TestCase):
    def test_normalize_url_drops_tracking_fragment_and_www(self):
        self.assertEqual(
            normalize_url("HTTP://WWW.Example.com/News/Item/?utm_source=rss&b=2&a=1&fbclid=x#top"),
            "https://example.com/News/Item?a=1&b=2",
        )
        self.assertEqual(
            article_key("https://example.com/News/Item?b=2&a=1"),
            article_key("http://www.example.com/News/Item/?a=1&b=2&utm_medium=feed"),
        )

    def test_download_unpacks_gzip_even_without_content_encoding(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = gzip.compress(b"<rss></rss>")
        response.headers = {}
        with patch("briefing.feeds.urllib.request.urlopen", return_value=response):
            self.assertEqual(_download("https://example.com/feed", make_config()), b"<rss></rss>")

    def test_select_candidates_skips_seen_dedupes_caps_and_interleaves(self):
        cfg = make_config(max_items_per_feed=2, max_candidates=3, max_articles_per_request=2)
        a1, a2, a3, a4 = (make_article(n, "A") for n in range(1, 5))
        same_url_other_feed = Article(a2.key, "Gleiche URL", a2.url, "B", NOW, "")
        b5 = make_article(5, "B")
        feed = cfg.feeds[0]
        results = [
            FeedResult(feed, "A", ok=True, articles=[a1, a2, a3, a4]),
            FeedResult(feed, "B", ok=True, articles=[same_url_other_feed, b5]),
            FeedResult(feed, "C", ok=False, error="HTTP 404"),
        ]
        selected = select_candidates(results, {a1.key}, cfg)
        self.assertEqual([a.key for a in selected], [a2.key, b5.key, a3.key])


class SeenStoreTests(unittest.TestCase):
    def test_prune_add_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seen.json"
            store = SeenStore(path, {"old": "2026-11-18T04:00:00Z", "recent": "2026-11-25T04:00:00Z"})
            self.assertEqual(store.prune(NOW, 14), 1)
            self.assertEqual(store.add(["recent", "new"], NOW), 1)
            store.save()
            self.assertEqual(
                SeenStore.load(path).items,
                {"recent": "2026-11-25T04:00:00Z", "new": "2026-12-03T04:23:00Z"},
            )


class LlmTests(unittest.TestCase):
    def test_split_into_at_most_two_chunks(self):
        self.assertEqual(len(split_chunks(list(range(80)), 80)), 1)
        self.assertEqual([len(c) for c in split_chunks(list(range(81)), 80)], [41, 40])
        with self.assertRaises(ValueError):
            split_chunks(list(range(161)), 80)

    def test_parse_tolerates_unknown_duplicate_and_out_of_range_values(self):
        text = json.dumps(
            {
                "items": [
                    {"id": "a1", "relevance_score": 15, "category": "modelle", "summary": "  Zwei   Sätze. "},
                    {"id": "a1", "relevance_score": 2, "category": "Modelle", "summary": "Duplikat"},
                    {"id": "a9", "relevance_score": 9, "category": "Modelle", "summary": "Unbekannte ID"},
                    {"id": "a2", "relevance_score": 0, "category": "Erfunden", "summary": ""},
                ]
            }
        )
        result = parse_assessments(text, {"a1", "a2", "a3"}, ["Modelle", "Sonstiges"])
        self.assertEqual(
            result, {"a1": Assessment(10, "Modelle", "Zwei Sätze."), "a2": Assessment(1, "Sonstiges", "")}
        )

    def test_rate_limited_primary_falls_back_after_retries(self):
        def handler(model, contents):
            if model == "primary-model":
                raise api_error(429, "RESOURCE_EXHAUSTED")
            return answer_all(model, contents)

        client = SimpleNamespace(models=FakeModels(handler))
        sleeps: list[float] = []
        candidates = [make_article(n) for n in range(1, 4)]
        results, models = assess(candidates, make_config(), client=client, sleep=sleeps.append)
        self.assertEqual(models, ["fallback-model"])
        self.assertEqual(client.models.calls, ["primary-model"] * 3 + ["fallback-model"])
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(set(results), {a.key for a in candidates})

    def test_non_retryable_error_on_all_models_raises(self):
        def handler(model, contents):
            raise api_error(404, "NOT_FOUND")

        client = SimpleNamespace(models=FakeModels(handler))
        with self.assertRaises(LLMError):
            assess([make_article(1)], make_config(), client=client, sleep=lambda s: None)
        self.assertEqual(client.models.calls, ["primary-model", "fallback-model"])

    def test_more_candidates_than_request_limit_use_two_requests(self):
        cfg = make_config(max_articles_per_request=2, max_candidates=4)
        client = SimpleNamespace(models=FakeModels(answer_all))
        results, _ = assess([make_article(n) for n in range(1, 4)], cfg, client=client)
        self.assertEqual(len(client.models.calls), 2)
        self.assertEqual(len(results), 3)


class RenderTests(unittest.TestCase):
    def test_build_items_caps_items_per_source_keeping_best(self):
        cfg = make_config(max_items_per_source=2)
        a1, a2, a3 = (make_article(n, "A") for n in range(1, 4))
        b4 = make_article(4, "B")
        scores = {a1.key: 9, a2.key: 6, a3.key: 8, b4.key: 7}
        assessments = {k: Assessment(s, "Modelle", "x") for k, s in scores.items()}
        items = build_items([a1, a2, a3, b4], assessments, cfg)
        self.assertEqual([i.title for i in items], [a1.title, a3.title, b4.title])

    def test_feed_metadata_kept_llm_text_escaped_and_csp_matches(self):
        cfg = make_config()
        good, weak = make_article(1), make_article(2)
        assessments = {
            good.key: Assessment(9, "Modelle", '<script>alert("x")</script> Fazit.'),
            weak.key: Assessment(5, "Modelle", "unter dem Mindest-Score"),
        }
        items = build_items([good, weak], assessments, cfg)
        self.assertEqual([(i.title, i.url, i.source) for i in items], [(good.title, good.url, good.source)])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            info = RunInfo(generated_at=NOW, feeds_total=1, checked=2, models=["primary-model"])
            version = render_site(
                cfg, items, info, out_dir=out, template_dir=ROOT / "templates", static_dir=ROOT / "static"
            )
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("&lt;script&gt;alert", html)
            self.assertNotIn("<script>alert", html)
            script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
            style = re.search(r"<style>(.*?)</style>", html, re.S).group(1)
            self.assertIn(f"script-src {csp_hash(script)}", html)
            self.assertIn(f"style-src {csp_hash(style)}", html)
            version_doc = json.loads((out / "version.json").read_text())
            self.assertEqual(version_doc["version"], version)
            self.assertTrue(published_today(version_doc, NOW))
            self.assertEqual(json.loads((out / "manifest.webmanifest").read_text())["start_url"], "./")


PODCAST_RSS = b"""<?xml version="1.0"?>
<rss xmlns:podcast="https://podcastindex.org/namespace/1.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel><title>Show</title>
<item><title>Mit Transkript</title><link>https://example.com/ep1</link><pubDate>Thu, 03 Dec 2026 03:00:00 GMT</pubDate>
<itunes:duration>01:30:00</itunes:duration>
<podcast:transcript url="https://example.com/ep1.json" type="application/json"/>
<podcast:transcript url="https://example.com/ep1.vtt" type="text/vtt"/></item>
<item><title>Ohne Transkript</title><link>https://example.com/ep2</link><pubDate>Thu, 03 Dec 2026 02:00:00 GMT</pubDate></item>
<item><title>Zu alt</title><link>https://example.com/ep3</link><pubDate>Sun, 22 Nov 2026 02:00:00 GMT</pubDate>
<podcast:transcript url="https://example.com/ep3.vtt" type="text/vtt"/></item>
</channel></rss>"""


class PodcastTests(unittest.TestCase):
    def test_parse_show_keeps_recent_episodes_with_transcript_preferring_vtt(self):
        cfg = make_config()
        name, episodes = parse_show(Feed(url="https://example.com/feed"), PODCAST_RSS, cfg, NOW)
        self.assertEqual(name, "Show")
        self.assertEqual([(e.title, e.transcript_type, e.duration_minutes) for e in episodes],
                         [("Mit Transkript", "text/vtt", 90)])
        self.assertNotEqual(episodes[0].key, article_key(episodes[0].url))

    def test_transcript_to_text_strips_vtt_timing_and_json_speakers(self):
        vtt = "WEBVTT\n\nNOTE intern\nnicht zeigen\n\n1\n00:00:01.000 --> 00:00:02.000\n<v Anna>Hallo Welt.\n\n2\n00:00:02.000 --> 00:00:03.000\nHallo Welt.\nZweiter Satz."
        self.assertEqual(transcript_to_text(vtt, "text/vtt"), "Hallo Welt. Zweiter Satz.")
        raw = json.dumps({"segments": [{"speaker": "A", "body": "Eins."}, {"speaker": "A", "body": "Zwei."}, {"speaker": "B", "body": "Drei."}]})
        self.assertEqual(transcript_to_text(raw, "application/json"), "A: Eins. Zwei. B: Drei.")

    def test_podcast_failure_keeps_articles_and_leaves_episodes_unseen(self):
        cfg = make_config().model_copy(update={"podcasts": Podcasts(feeds=[Feed(url="https://example.com/pod")])})
        article = make_article(1)
        episode = Episode(episode_key("https://example.com/ep1"), "Folge", "https://example.com/ep1", "Show",
                          NOW, 30, "https://example.com/ep1.vtt", "text/vtt")
        with tempfile.TemporaryDirectory() as tmp, \
                patch("briefing.__main__.load_config", return_value=cfg), \
                patch("briefing.__main__.make_client", return_value=object()), \
                patch("briefing.__main__.fetch_all", return_value=[FeedResult(cfg.feeds[0], "Test", ok=True, articles=[article])]), \
                patch("briefing.__main__.assess", return_value=({article.key: Assessment(8, "Modelle", "Kurz.")}, ["m"])), \
                patch("briefing.__main__.fetch_shows", return_value=[ShowResult(cfg.podcasts.feeds[0], "Show", ok=True, episodes=[episode])]), \
                patch("briefing.__main__.load_transcripts", return_value=[(episode, "x" * 600)]), \
                patch("briefing.__main__.digest_podcasts", side_effect=LLMError("503")):
            args = SimpleNamespace(config=None, seen=Path(tmp) / "seen.json", out=Path(tmp) / "out", dry_run=False)
            self.assertEqual(briefing_main.run(args), briefing_main.EXIT_OK)
            html = (Path(tmp) / "out" / "index.html").read_text(encoding="utf-8")
            self.assertIn(article.title, html)
            self.assertIn("Podcasts konnten heute nicht ausgewertet werden", html)
            self.assertEqual(set(SeenStore.load(Path(tmp) / "seen.json").items), {article.key})


class AudioTests(unittest.TestCase):
    HOSTS = ["Alex", "Mia"]

    def test_cap_keeps_outro_and_split_respects_word_limit(self):
        turns = [Turn("Alex", "eins zwei drei"), Turn("Mia", "vier fünf"), Turn("Alex", "sechs sieben acht"), Turn("Mia", "Tschüss")]
        self.assertEqual([t.text for t in cap_turns(turns, 6)], ["eins zwei drei", "vier fünf", "Tschüss"])
        self.assertEqual([len(c) for c in split_turns(turns, 5)], [2, 2])

    def test_parse_script_drops_unknown_speakers(self):
        text = json.dumps({"title": "T", "turns": [{"speaker": "alex", "text": " Hi  there "}, {"speaker": "Bob", "text": "x"}, {"speaker": "Mia", "text": "Hello"}]})
        title, turns = parse_script(text, self.HOSTS, 100)
        self.assertEqual((title, turns), ("T", [Turn("Alex", "Hi there"), Turn("Mia", "Hello")]))

    def test_extract_audio_from_steps(self):
        data = base64.b64encode(b"abc").decode()
        interaction = {"steps": [{"type": "model_output", "content": [{"type": "audio", "data": data}, {"type": "text", "text": "x"}]}]}
        self.assertEqual(extract_audio(interaction), b"abc")

    def test_synthesize_falls_back_after_rate_limit_and_joins_chunks(self):
        cfg = make_config().model_copy(update={"audio": Audio().model_copy(update={"max_words_per_request": 2})})
        pcm = base64.b64encode(b"\x01\x00" * SAMPLE_RATE).decode()
        calls: list[str] = []

        class RateLimited(Exception):
            status_code = 429

        def create(**kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == cfg.audio.tts_model:
                raise RateLimited("busy")
            self.assertEqual([s["speaker"] for s in kwargs["generation_config"]["speech_config"]["speakers"]], self.HOSTS)
            return {"steps": [{"content": [{"type": "audio", "data": pcm}]}]}

        client = SimpleNamespace(interactions=SimpleNamespace(create=create))
        turns = [Turn("Alex", "eins zwei"), Turn("Mia", "drei vier")]
        out = synthesize(turns, cfg, client=client, sleep=lambda s: None)
        self.assertEqual(calls, [cfg.audio.tts_model, cfg.audio.tts_model, cfg.audio.tts_fallback] * 2)
        self.assertEqual(len(out), 2 * 2 * SAMPLE_RATE + 2 * int(SAMPLE_RATE * 0.3))
        mp3 = encode_mp3(out, 48)
        self.assertGreater(len(mp3), 1000)
        self.assertEqual(mp3[0], 0xFF)  # MP3-Frame-Sync

    def test_player_is_rendered_with_versioned_file_and_media_csp(self):
        cfg = make_config()
        episode = AudioEpisode("briefing-x.mp3", "<b>Titel</b>", 125, (Turn("Alex", "Hallo <i>Welt</i>"),), b"ID3data")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "briefing-alt.mp3").write_bytes(b"old")
            info = RunInfo(generated_at=NOW, feeds_total=1)
            render_site(cfg, [], info, out_dir=out, template_dir=ROOT / "templates", static_dir=ROOT / "static", audio=episode)
            html = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn('src="briefing-x.mp3"', html)
            self.assertIn("media-src 'self'", html)
            self.assertIn("&lt;b&gt;Titel&lt;/b&gt;", html)
            self.assertIn("Hallo &lt;i&gt;Welt&lt;/i&gt;", html)
            self.assertEqual(sorted(p.name for p in out.glob("*.mp3")), ["briefing-x.mp3"])


class GuardTests(unittest.TestCase):
    NOW = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)  # 06:00 in Berlin

    @staticmethod
    def serve(doc: dict) -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(json.dumps(doc).encode())
        return response

    def test_published_today_compares_dates_with_page_offset(self):
        doc = {"generated_local": "2026-12-04T00:30:00+01:00"}
        self.assertTrue(published_today(doc, self.NOW))
        self.assertFalse(published_today({"generated_local": "2026-12-03T23:30:00+01:00"}, self.NOW))

    def test_decide_skips_only_automatic_runs_and_fails_open(self):
        today = {"generated_at": "2026-12-04T04:20:00Z", "generated_local": "2026-12-04T05:20:00+01:00"}
        with patch("briefing.guard.urllib.request.urlopen", return_value=self.serve(today)) as urlopen:
            self.assertFalse(decide(False, "https://example.com/site/", self.NOW)[0])
            self.assertTrue(urlopen.call_args.args[0].startswith("https://example.com/site/version.json?t="))
            self.assertTrue(decide(True, "https://example.com/site", self.NOW)[0])
        old_format = {"generated_at": "2026-12-04T04:20:00Z"}
        with patch("briefing.guard.urllib.request.urlopen", return_value=self.serve(old_format)):
            self.assertTrue(decide(False, "https://example.com/site", self.NOW)[0])
        with patch("briefing.guard.urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertTrue(decide(False, "https://example.com/site", self.NOW)[0])


if __name__ == "__main__":
    unittest.main()

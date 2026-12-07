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

from briefing.config import Config
from briefing.feeds import Article, FeedResult, _download, article_key, normalize_url, select_candidates
from briefing.guard import decide, published_today
from briefing.llm import Assessment, LLMError, assess, parse_assessments, split_chunks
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

import json
import re
import unittest
import urllib.error
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import patch

from briefing.archive import slugify
from briefing.audio import build_script_instruction, build_script_prompt, target_words, write_script
from briefing.config import Archive, Audio, BriefingAudio, Cluster, Config, Feed
from briefing.feeds import Article, _PODCAST_UA, _download, fetch_all
from briefing.llm import Assessment, assess, build_system_instruction
from briefing.podcasts import Episode, fetch_shows, load_transcripts, parse_show
from briefing.render import BriefingItem, build_items, select_items

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)


def make_config(**updates) -> Config:
    cfg = Config.model_validate(
        {
            "models": {"primary": "primary-model", "fallback": "fallback-model", "retry_backoff_seconds": [0]},
            "interests": ["AI"],
            "categories": ["Modelle", "Sonstiges"],
            "feeds": [{"name": "Feed", "url": "https://example.com/feed.xml"}],
        }
    )
    return cfg.model_copy(update=updates) if updates else cfg


def make_article(n: int, source: str = "Source") -> Article:
    url = f"https://example.com/{n}"
    return Article(f"k{n}", f"Title {n}", url, source, NOW - timedelta(minutes=n), f"Snippet {n}")


def rss_with_item(title: str = "Item", url: str = "https://example.com/1") -> bytes:
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>'
        f"<item><title>{title}</title><link>{url}</link><pubDate>{format_datetime(NOW)}</pubDate>"
        f"<description>Short summary.</description></item></channel></rss>"
    ).encode()


def script_json(words: int, signoff: str = "Bye") -> str:
    body = " ".join(["word"] * max(1, words - 1))
    turns = [{"speaker": "Alex", "text": body}, {"speaker": "Mia", "text": signoff}]
    return json.dumps({"title": "T", "turns": turns})


class _FakeModels:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def generate_content(self, *, model, contents, config):
        self.calls.append(model)
        self.prompts.append(contents)
        answer = self.answers.pop(0)
        return SimpleNamespace(text=answer, usage_metadata=None, candidates=[])


class FeedAndPodcastFallbackTests(unittest.TestCase):
    def test_feed_validates_fallback_url(self):
        feed = Feed(url="https://a.example/feed", fallback_url="https://b.example/feed", inline_transcript=True)
        self.assertEqual(feed.fallback_url, "https://b.example/feed")
        with self.assertRaises(ValueError):
            Feed(url="https://a.example/feed", fallback_url="ftp://x")

    def test_download_uses_curl_after_403_and_ua_fallback(self):
        cfg = make_config()
        err = urllib.error.HTTPError("https://x", 403, "forbidden", {}, None)
        with patch("briefing.feeds.urllib.request.urlopen", side_effect=err), patch(
            "briefing.feeds._curl_download", side_effect=[RuntimeError("fail"), b"<rss/>"]
        ) as curl:
            data = _download("https://x", cfg, user_agent="Custom-UA")
        self.assertEqual(data, b"<rss/>")
        self.assertEqual(curl.call_args_list[0].args[2], "Custom-UA")
        self.assertEqual(curl.call_args_list[1].args[2], _PODCAST_UA)

    def test_fetch_all_uses_feed_user_agent_and_fallback_url(self):
        cfg = make_config(feeds=[])
        feed = Feed(url="https://primary.example/feed", fallback_url="https://fallback.example/feed", user_agent="UA-1")
        with patch("briefing.feeds._download") as dl:
            dl.side_effect = [OSError("blocked"), rss_with_item()]
            (result,) = fetch_all(cfg, NOW, feeds=[feed])
        self.assertTrue(result.ok)
        self.assertEqual(result.articles[0].title, "Item")
        self.assertEqual([c.kwargs["user_agent"] for c in dl.call_args_list], ["UA-1", "UA-1"])
        self.assertEqual([c.args[0] for c in dl.call_args_list], [feed.url, feed.fallback_url])

    def test_parse_show_builds_inline_transcript_episode(self):
        long_html = "<p>" + ("Hello world " * 200) + "</p>"
        rss = f"""<?xml version="1.0"?>
<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>Show</title>
<item><title>Episode 1</title><link>https://example.com/ep1</link>
<enclosure url="https://example.com/ep1.mp3" type="audio/mpeg"/>
<pubDate>{format_datetime(NOW)}</pubDate><content:encoded><![CDATA[{long_html}]]></content:encoded></item>
</channel></rss>""".encode()
        cfg = make_config(podcasts=make_config().podcasts.model_copy(update={"feeds": []}))
        feed = Feed(url="https://example.com/feed", inline_transcript=True, user_agent="UA-Podcast")
        name, episodes = parse_show(feed, rss, cfg, NOW)
        self.assertEqual(name, "Show")
        (episode,) = episodes
        self.assertEqual((episode.transcript_url, episode.transcript_type, episode.user_agent), ("", "text/html", "UA-Podcast"))
        self.assertGreater(len(episode.inline_text), 1500)

    def test_fetch_shows_uses_fallback_and_load_transcripts_skips_inline_download(self):
        cfg = make_config(
            podcasts=make_config().podcasts.model_copy(
                update={"feeds": [Feed(url="https://a.example/feed", fallback_url="https://b.example/feed", user_agent="UA")]}
            )
        )
        with patch("briefing.podcasts._download") as dl:
            dl.side_effect = [OSError("403"), rss_with_item("Ep", "https://example.com/ep")]
            (show,) = fetch_shows(cfg, NOW)
        self.assertTrue(show.ok)
        self.assertEqual([c.kwargs["user_agent"] for c in dl.call_args_list], ["UA", "UA"])

        inline = Episode("k1", "Inline", "https://example.com/inline", "Show", NOW, None, "", "text/html", "x " * 300, "UA")
        remote = Episode("k2", "Remote", "https://example.com/remote", "Show", NOW, None, "https://example.com/t.txt", "text/plain", "", "UA")
        with patch("briefing.podcasts._download", return_value=("y " * 300).encode()) as dl2:
            loaded = load_transcripts([inline, remote], cfg)
        self.assertEqual(len(loaded), 2)
        self.assertEqual(dl2.call_count, 1)
        self.assertEqual(dl2.call_args.kwargs["user_agent"], "UA")


class AudioBudgetAndExpansionTests(unittest.TestCase):
    def test_instruction_and_prompt_use_lead_and_brief_budgets(self):
        cfg = make_config(audio=Audio(briefing=BriefingAudio(lead_articles=3, words_per_article=90)))
        target, limit = target_words(cfg, 5, 1)
        text = build_script_instruction(cfg, target, limit, article_count=5, podcast_count=1)
        self.assertIn("cover 3 lead stories in depth", text)
        self.assertIn("summarize 2 brief mentions", text)

        items = [BriefingItem(f"T{i}", f"https://e/{i}", "S", NOW, "Modelle", score, "S", f"k{i}") for i, score in enumerate([8, 10, 7, 9, 6], 1)]
        prompt = build_script_prompt(items, [], lead_articles=3)
        data = json.loads(re.search(r"<items>\n(.*)\n</items>", prompt, re.S).group(1))
        tiers = {row["title"]: row["tier"] for row in data["articles"]}
        self.assertEqual({k for k, v in tiers.items() if v == "lead"}, {"T1", "T2", "T4"})

    def test_write_script_accepts_incremental_expansion_turns(self):
        cfg = make_config(audio=Audio(briefing=BriefingAudio(words_per_article=30), length_retries=1))
        base = script_json(80, "Original outro")
        expansion = json.dumps({"turns": [{"speaker": "Alex", "text": " ".join(["extra"] * 90)}]})
        models = _FakeModels([base, expansion])
        client = SimpleNamespace(models=models)
        result = write_script(
            [BriefingItem("A", "https://e/a", "S", NOW, "Modelle", 8, "S", "k1")], [], cfg, client=client, sleep=lambda s: None
        )
        self.assertEqual(result.retries, 1)
        self.assertGreater(result.words, 120)
        self.assertEqual(result.turns[-1].text, "Original outro")
        self.assertIn("<draft>", models.prompts[1])


class ClusterAndThreadingTests(unittest.TestCase):
    def test_duplicate_rule_switches_with_clustered_threads(self):
        plain = build_system_instruction(make_config(), with_threads=True)
        self.assertIn("and the others at most", plain)
        clustered_cfg = make_config(cluster=Cluster(enabled=True), archive=Archive(enabled=True))
        clustered = build_system_instruction(clustered_cfg, with_threads=True)
        self.assertIn("distinct facts, analysis, or primary-source details", clustered)
        self.assertIn("identical thread_id or new_thread_title", clustered)

    def test_select_items_counts_cards_not_members_when_clustering(self):
        cfg = make_config(
            filter=make_config().filter.model_copy(update={"max_items_on_page": 2, "max_items_per_source": 5}),
            cluster=Cluster(enabled=True, max_per_cluster=2),
            archive=Archive(enabled=True),
        )
        items = [
            BriefingItem("A1", "https://a/1", "A", NOW, "Modelle", 10, "x", "k1", "t1"),
            BriefingItem("A2", "https://b/2", "B", NOW, "Modelle", 9, "x", "k2", "t1"),
            BriefingItem("B1", "https://c/3", "C", NOW, "Modelle", 8, "x", "k3", "t2"),
            BriefingItem("Solo", "https://d/4", "D", NOW, "Modelle", 7, "x", "k4", None),
        ]
        selected = select_items(items, cfg)
        self.assertEqual([i.title for i in selected], ["A1", "A2", "B1"])

    def test_build_items_prepopulates_thread_id_for_clustering(self):
        cfg = make_config(cluster=Cluster(enabled=True), archive=Archive(enabled=True))
        article = make_article(1)
        verdict = Assessment(8, "Modelle", "x", new_thread_title="Agenten Protokoll MCP")
        (item,) = build_items([article], {article.key: verdict}, cfg)
        self.assertEqual(item.thread_id, slugify("Agenten Protokoll MCP"))


class ChunkCarryoverTests(unittest.TestCase):
    def test_assess_carries_new_threads_into_second_chunk(self):
        cfg = make_config(filter=make_config().filter.model_copy(update={"max_articles_per_request": 2}))
        candidates = [make_article(1), make_article(2), make_article(3)]
        prompts: list[str] = []

        def answer_for(prompt: str) -> str:
            prompts.append(prompt)
            ids = re.findall(r'"id": "(a\d+)"', prompt)
            if "a3" in ids:
                return json.dumps({"items": [{"id": "a3", "relevance_score": 8, "category": "Modelle", "summary": "Follow-up.", "thread_id": "shared-story"}]})
            return json.dumps({"items": [
                {"id": "a1", "relevance_score": 8, "category": "Modelle", "summary": "First sentence. More.", "new_thread_title": "Shared Story", "thread_id": None},
                {"id": "a2", "relevance_score": 5, "category": "Modelle", "summary": "", "thread_id": None, "new_thread_title": None},
            ]})

        class Models:
            def __init__(self):
                self.calls: list[str] = []

            def generate_content(self, *, model, contents, config):
                self.calls.append(model)
                return SimpleNamespace(text=answer_for(contents), usage_metadata=None, candidates=[])

        client = SimpleNamespace(models=Models())
        threads = [{"id": "existing", "title": "Existing", "status": "Known", "last_updated": "2026-12-21"}]
        verdicts, _ = assess(candidates, cfg, client=client, sleep=lambda s: None, threads=threads)
        self.assertEqual(verdicts[candidates[2].key].thread_id, "shared-story")
        self.assertIn('"id": "shared-story"', prompts[1])
        self.assertIn('"status": "First sentence."', prompts[1])

    def test_make_client_disables_hidden_sdk_retries(self):
        from briefing.llm import make_client
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            client = make_client(make_config())
        self.assertEqual(client.interactions.sdk_configuration.retry_config.max_retries, 0)


if __name__ == "__main__":
    unittest.main()

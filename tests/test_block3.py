"""Unit- und Sicherheitstests für Block 3: Podcast-Story-Threads, Engineering-Tags/Facetten und Owner-Feedback."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import briefing.__main__ as briefing_main
from briefing.archive import ArchiveStore, Thread, TimelineEntry
from briefing.config import (
    Archive, Cluster, Config, ConfigError, Feed, FeedbackConfig, Pages, Podcasts, Scout, Weekly, load_config,
)
from briefing.feeds import Article, FeedResult
from briefing.llm import (
    Assessment, EpisodeDigest, assess, build_podcast_instruction, build_podcast_prompt, build_schema,
    build_system_instruction, digest_podcasts, mock_assess, mock_digest, parse_assessments, parse_podcast_digests,
)
from briefing.pages import build_search_index, render_archive
from briefing.podcasts import Episode, ShowResult, episode_key
from briefing.render import BriefingItem, PodcastItem, RunInfo, build_items, build_podcast_items, csp_hash, render_site
from briefing.scout import (
    GitHub, Report, ScoutStats, ScoutStore, low_rated_feeds, parse_feedback_body, run_scout, suggest_cleanup,
    sync_feedback,
)
from briefing.weekly import build_material

from tests.test_briefing import NOW, ROOT, assert_wellformed, make_article, make_config, make_item


def make_episode(n: int = 1, show: str = "Latent Space", url: str | None = None) -> Episode:
    ep_url = url or f"https://pod.example.com/ep/{n}"
    return Episode(
        key=episode_key(ep_url),
        title=f"Episode {n}",
        url=ep_url,
        show=show,
        published=NOW - timedelta(hours=n),
        duration_minutes=45,
        transcript_url=f"https://pod.example.com/ep/{n}.vtt",
        transcript_type="text/vtt",
    )


class CapturingModels:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, object]] = []

    def generate_content(self, model, contents, config=None):
        self.calls.append((model, contents, config))
        return self.handler(model, contents, config)


# ---------------------------------------------------------------------------------------------------------------
# 3.1 Podcast Episodes in Story Threads & Weekly Review


class PodcastThreadsTests(unittest.TestCase):
    TODAY = NOW.date()

    def test_digest_podcasts_uses_threads_only_when_provided_and_validates_ids(self):
        cfg = make_config()
        ep1, ep2 = make_episode(1), make_episode(2)
        loaded = [(ep1, "Transkript 1 " * 60), (ep2, "Transkript 2 " * 60)]
        given = [{"id": "eu-ai-act", "title": "EU AI Act", "status": "Aktiv", "last_updated": "2026-12-01"}]

        def answer(_model, _contents, _config):
            return SimpleNamespace(text=json.dumps({"items": [
                {"id": "p1", "relevance_score": 8, "summary": "S1", "key_points": ["K1"],
                 "thread_id": "eu-ai-act", "new_thread_title": "Ignoriert"},
                {"id": "p2", "relevance_score": 9, "summary": "S2", "key_points": ["K2"],
                 "thread_id": "erfunden", "new_thread_title": "Neuer Podcast-Strang"},
            ]}))

        # Ohne threads: kein <threads>, kein thread_id im Schema, Thread-Felder bleiben None.
        plain_models = CapturingModels(answer)
        res_plain, _ = digest_podcasts(loaded, cfg, client=SimpleNamespace(models=plain_models))
        self.assertEqual(len(plain_models.calls), 1)
        _, prompt_plain, config_plain = plain_models.calls[0]
        self.assertNotIn("<threads>", prompt_plain)
        self.assertNotIn("thread_id", json.dumps(config_plain.response_schema.model_json_schema()))
        self.assertIsNone(res_plain[ep1.key].thread_id)
        self.assertIsNone(res_plain[ep2.key].new_thread_title)

        # Mit threads: genau 1 Request (0 extra!), <threads> im Prompt, unbekannte thread_id -> None.
        threaded_models = CapturingModels(answer)
        res_threaded, _ = digest_podcasts(loaded, cfg, client=SimpleNamespace(models=threaded_models), threads=given)
        self.assertEqual(len(threaded_models.calls), 1)
        _, prompt_threaded, config_threaded = threaded_models.calls[0]
        self.assertIn("<threads>", prompt_threaded)
        self.assertIn("eu-ai-act", prompt_threaded)
        self.assertIn("Story threads", config_threaded.system_instruction)
        self.assertIn("thread_id", json.dumps(config_threaded.response_schema.model_json_schema()))
        self.assertEqual(res_threaded[ep1.key].thread_id, "eu-ai-act")
        self.assertIsNone(res_threaded[ep1.key].new_thread_title)
        self.assertIsNone(res_threaded[ep2.key].thread_id)
        self.assertEqual(res_threaded[ep2.key].new_thread_title, "Neuer Podcast-Strang")

    def test_parse_podcast_digests_and_mock_digest_threads(self):
        cfg = make_config()
        raw = json.dumps({"items": [
            {"id": "p1", "relevance_score": 8, "summary": "Text", "key_points": ["P1"], "thread_id": "unknown-id"},
        ]})
        parsed = parse_podcast_digests(raw, {"p1"}, {"known-id"})
        self.assertIsNone(parsed["p1"].thread_id)

        ep = make_episode(1, show="Latent Space")
        mock_none = mock_digest([(ep, "Satz " * 50)], cfg)
        self.assertIsNone(mock_none[ep.key].thread_id)
        mock_existing = mock_digest([(ep, "Satz " * 50)], cfg, [{"id": "latent-space", "title": "Latent Space"}])
        self.assertEqual(mock_existing[ep.key].thread_id, "latent-space")
        mock_new = mock_digest([(ep, "Satz " * 50)], cfg, [])
        self.assertEqual(mock_new[ep.key].new_thread_title, "Latent Space")

    def test_archive_records_podcast_threads_history_timeline_badges_and_retention(self):
        cfg = make_config().model_copy(update={"archive": Archive(), "pages": Pages()})
        ep1 = make_episode(1, show="Latent Space")
        ep2 = make_episode(2, show="Practical AI")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = ArchiveStore(tmp / "archive.json")
            # Vortag: ein Artikel startet den Strang eu-ai-act, und ein Podcast-Vorgänger existiert.
            day1 = self.TODAY - timedelta(days=2)
            art1 = make_item(1, 8)
            store.record([art1], {art1.key: Assessment(8, "Modelle", "Artikel-Stand.", new_thread_title="EU AI Act")},
                         day1, cfg.archive)
            pod1 = build_podcast_items([ep1], {ep1.key: EpisodeDigest(8, "Pod1-Fokus.", ("Punkt 1",), thread_id="eu-ai-act")}, cfg)
            recorded1 = store.record_podcasts(pod1, {ep1.key: EpisodeDigest(8, "Pod1-Fokus.", ("Punkt 1",), thread_id="eu-ai-act")},
                                              day1, cfg.archive)
            self.assertEqual(recorded1[0].thread_id, "eu-ai-act")
            self.assertEqual(recorded1[0].key, ep1.key)

            # Heute: Podcast 2 setzt eu-ai-act fort.
            digest2 = {ep2.key: EpisodeDigest(9, "Pod2-Update.", ("Punkt 2",), thread_id="eu-ai-act")}
            pod2 = build_podcast_items([ep2], digest2, cfg)
            recorded2 = store.record_podcasts(pod2, digest2, self.TODAY, cfg.archive)
            self.assertEqual(recorded2[0].thread_id, "eu-ai-act")

            store.save()
            loaded = ArchiveStore.load(store.path)
            thread = loaded.threads["eu-ai-act"]
            self.assertEqual([e.source for e in thread.timeline], ["Test", "🎧 Latent Space", "🎧 Practical AI"])
            self.assertEqual(loaded.day_podcasts(self.TODAY, "Europe/Berlin")[0].thread_id, "eu-ai-act")

            # timeline() & history() enthalten Podcast-Zusammenfassungen.
            tl = loaded.timeline("eu-ai-act", self.TODAY)
            self.assertIn("Pod1-Fokus.", [e.point for e in tl])
            self.assertIn("Pod2-Update.", [e.point for e in tl])
            hist = loaded.history([], self.TODAY, 45, recorded2)
            self.assertEqual(len(hist), 1)
            self.assertIn("Pod1-Fokus.", [e.point for e in hist[0].earlier])

            # badges() deckt auch Podcast-Stränge ab.
            badges = loaded.badges([], recorded2)
            self.assertIn("eu-ai-act", badges)
            self.assertEqual(badges["eu-ai-act"].count, 3)

            # prune() nutzt retention_days statt "nur heute".
            loaded.prune(self.TODAY + timedelta(days=5), 90)
            self.assertIn(day1.isoformat(), loaded.podcasts)
            self.assertIn(self.TODAY.isoformat(), loaded.podcasts)
            loaded.prune(self.TODAY + timedelta(days=95), 90)
            self.assertEqual(loaded.podcasts, {})

    def test_podcast_thread_badge_on_index_and_archive_day_and_weekly(self):
        cfg = make_config().model_copy(update={"archive": Archive(), "pages": Pages(), "weekly": Weekly()})
        ep_thread = make_episode(1, show="Latent Space")
        ep_solo = make_episode(2, show="Solo <Show>")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = ArchiveStore(tmp / "archive.json")
            day1 = self.TODAY - timedelta(days=1)
            art1 = make_item(1, 8)
            store.record([art1], {art1.key: Assessment(8, "Modelle", "Art.", new_thread_title="Open Weights")},
                         day1, cfg.archive)
            digests = {
                ep_thread.key: EpisodeDigest(9, "Tiefgang zu Open Weights.", ("P1",), thread_id="open-weights"),
                ep_solo.key: EpisodeDigest(8, "Solo <script>alert(1)</script>.", ("P2",)),
            }
            pods = build_podcast_items([ep_thread, ep_solo], digests, cfg)
            recorded = store.record_podcasts(pods, digests, self.TODAY, cfg.archive)
            badges = store.badges([], recorded)

            out = tmp / "out"
            topics = render_archive(cfg, store, out_dir=out, template_dir=ROOT / "templates", now=NOW)
            self.assertEqual(topics, {"open-weights"})
            render_site(cfg, [], RunInfo(generated_at=NOW, feeds_total=1), out_dir=out,
                        template_dir=ROOT / "templates", static_dir=ROOT / "static",
                        podcasts=recorded, threads=badges, topic_ids=topics)

            index_html = (out / "index.html").read_text(encoding="utf-8")
            assert_wellformed(self, index_html)
            self.assertIn('href="thema/open-weights.html"', index_html)
            self.assertIn("Teil von: Open Weights", index_html)
            self.assertNotIn("<script>alert(1)", index_html)

            day_html = (out / "archiv" / f"{self.TODAY.isoformat()}.html").read_text(encoding="utf-8")
            assert_wellformed(self, day_html)
            self.assertIn("🎧 Aus Podcasts", day_html)
            self.assertIn('href="../thema/open-weights.html"', day_html)
            self.assertIn("&lt;script&gt;alert(1)", day_html)
            self.assertNotIn("<script>alert(1)", day_html)

            # Weekly material: Strang enthält Podcast-Summary, Solo-Podcast landet in items (candidates).
            material = build_material(store, self.TODAY, cfg)
            self.assertEqual([t.id for t in material.threads], ["open-weights"])
            self.assertIn("Tiefgang zu Open Weights.", [e.point for e in material.threads[0].entries])
            self.assertEqual([i.title for i in material.items], [ep_solo.title])
            self.assertEqual(material.items[0].source, "🎧 Solo <Show>")

    def test_main_run_passes_threads_to_digest_podcasts(self):
        cfg = make_config().model_copy(update={
            "archive": Archive(),
            "pages": Pages(),
            "podcasts": Podcasts(feeds=[Feed(url="https://pod.example.com/feed")]),
        })
        art = make_article(1)
        ep = make_episode(1)
        digest_mock = MagicMock(return_value=(
            {ep.key: EpisodeDigest(8, "Pod-Text.", ("Punkt",), new_thread_title="Gemeinsam")}, "pod-model"
        ))
        with tempfile.TemporaryDirectory() as tmp, \
                patch("briefing.__main__.load_config", return_value=cfg), \
                patch("briefing.__main__.make_client", return_value=object()), \
                patch("briefing.__main__.fetch_all", return_value=[FeedResult(cfg.feeds[0], "Test", ok=True, articles=[art])]), \
                patch("briefing.__main__.assess", return_value=({art.key: Assessment(8, "Modelle", "Art.", new_thread_title="Gemeinsam")}, ["m"])), \
                patch("briefing.__main__.fetch_shows", return_value=[ShowResult(cfg.podcasts.feeds[0], "Show", ok=True, episodes=[ep])]), \
                patch("briefing.__main__.load_transcripts", return_value=[(ep, "x" * 600)]), \
                patch("briefing.__main__.digest_podcasts", digest_mock):
            tmp = Path(tmp)
            args = SimpleNamespace(config=None, seen=tmp / "seen.json", archive=tmp / "archive.json",
                                   out=tmp / "out", dry_run=False)
            self.assertEqual(briefing_main.run(args), briefing_main.EXIT_OK)
            self.assertEqual(digest_mock.call_args.kwargs["threads"], [])
            index_html = (tmp / "out" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Teil von: Gemeinsam", index_html)
            archive = ArchiveStore.load(tmp / "archive.json")
            self.assertEqual(len(archive.threads["gemeinsam"].timeline), 2)


# ---------------------------------------------------------------------------------------------------------------
# 3.2 Structured Engineering Tags & Faceted Archive Search


class TagsAndFacetsTests(unittest.TestCase):
    TAGS = ["Open Weights", "Coding & Agents", "Automotive", "Security"]

    def test_config_tags_validation_and_repo_config(self):
        repo_cfg = load_config(ROOT / "config.yaml")
        self.assertEqual(repo_cfg.tags, [
            "Open Weights", "Coding & Agents", "Benchmark", "Paper",
            "Automotive", "EU AI Act", "Security", "On-Device",
        ])
        self.assertEqual(make_config().tags, [])

        for bad in (
            [""],
            ["A" * 41],
            ["Open Weights", "open weights"],
            [f"T{i}" for i in range(21)],
        ):
            with self.assertRaises(Exception, msg=str(bad)):
                Config.model_validate({**make_config().model_dump(), "tags": bad})

    def test_schema_instruction_and_parse_assessments_tags(self):
        # Ohne Tags: kein tags-Feld im Schema oder Prompt.
        cfg_plain = make_config()
        self.assertNotIn("tags", json.dumps(build_schema(cfg_plain.categories).model_json_schema()))
        self.assertNotIn("Allowed tags", build_system_instruction(cfg_plain))

        # Mit Tags: Enum im Schema, Anweisung im Prompt, Normalisierung + Cap auf 2 + unbekannte ignoriert.
        cfg = make_config().model_copy(update={"tags": self.TAGS})
        schema_json = json.dumps(build_schema(cfg.categories, with_threads=True, tags=cfg.tags).model_json_schema())
        self.assertIn("Open Weights", schema_json)
        self.assertIn("Allowed tags", build_system_instruction(cfg))

        raw = json.dumps({"items": [
            {"id": "a1", "relevance_score": 9, "category": "Modelle", "summary": "S1",
             "tags": ["open weights", "OPEN WEIGHTS", "UnknownTag", "automotive", "Security"]},
            {"id": "a2", "relevance_score": 8, "category": "Modelle", "summary": "S2", "tags": ["Bogus"]},
        ]})
        parsed = parse_assessments(raw, {"a1", "a2"}, cfg.categories, tags=cfg.tags)
        self.assertEqual(parsed["a1"].tags, ("Open Weights", "Automotive"))
        self.assertEqual(parsed["a2"].tags, ())

        # assess() nutzt 0 Extra-Requests und liefert normalisierte Tags zurück.
        models = CapturingModels(lambda _m, _c, _cfg: SimpleNamespace(text=raw))
        res, _ = assess([make_article(1), make_article(2)], cfg, client=SimpleNamespace(models=models))
        self.assertEqual(len(models.calls), 1)
        self.assertEqual(res[make_article(1).key].tags, ("Open Weights", "Automotive"))

        # mock_assess vergibt deterministisch 1 Tag bei relevanten Artikeln.
        mocked = mock_assess([make_article(1)], cfg)
        for v in mocked.values():
            if v.relevance_score >= cfg.filter.min_score:
                self.assertEqual(len(v.tags), 1)
                self.assertIn(v.tags[0], cfg.tags)

    def test_tags_archive_rendering_search_index_and_csp_safety(self):
        cfg = make_config().model_copy(update={
            "tags": self.TAGS, "archive": Archive(), "pages": Pages(),
        })
        a1, a2 = make_article(1), make_article(2)
        verdicts = {
            a1.key: Assessment(9, "Modelle", "S1", new_thread_title="T1", tags=("Open Weights", "Automotive")),
            a2.key: Assessment(8, "Sonstiges", "S2", new_thread_title="T1", tags=()),
        }
        items = build_items([a1, a2], verdicts, cfg)
        self.assertEqual(items[0].tags, ("Open Weights", "Automotive"))
        self.assertEqual(items[1].tags, ())

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = ArchiveStore(tmp / "archive.json")
            recorded = store.record(items, verdicts, NOW.date(), cfg.archive)
            # Kompakt: nur Einträge mit Tags bekommen den Schlüssel "tags".
            entries_by_key = {e["key"]: e for e in store.days[NOW.date().isoformat()]}
            self.assertEqual(entries_by_key[a1.key]["tags"], ["Open Weights", "Automotive"])
            self.assertNotIn("tags", entries_by_key[a2.key])

            store.save()
            loaded = ArchiveStore.load(store.path)
            restored = loaded.day_items(NOW.date(), "Europe/Berlin", cfg.categories, cfg.filter.min_score)
            self.assertEqual({i.key: i.tags for i in restored}, {a1.key: ("Open Weights", "Automotive"), a2.key: ()})

            out = tmp / "out"
            topics = render_archive(cfg, loaded, out_dir=out, template_dir=ROOT / "templates", now=NOW)
            render_site(cfg, recorded, RunInfo(generated_at=NOW, feeds_total=1), out_dir=out,
                        template_dir=ROOT / "templates", static_dir=ROOT / "static", topic_ids=topics)

            index_html = (out / "index.html").read_text(encoding="utf-8")
            assert_wellformed(self, index_html)
            self.assertIn('<span class="tag">Open Weights</span>', index_html)
            self.assertIn('<span class="tag">Automotive</span>', index_html)
            self.assertNotIn("onclick=", index_html)
            self.assertNotIn('style="', index_html)

            day_html = (out / "archiv" / f"{NOW.date().isoformat()}.html").read_text(encoding="utf-8")
            assert_wellformed(self, day_html)
            self.assertIn('<span class="tag">Open Weights</span>', day_html)

            arch_index = (out / "archiv" / "index.html").read_text(encoding="utf-8")
            assert_wellformed(self, arch_index)
            self.assertIn('id="search-facets"', arch_index)
            script = re.search(r"<script>(.*?)</script>", arch_index, re.S).group(1)
            self.assertIn(f"script-src {csp_hash(script)}", arch_index)
            self.assertNotIn("innerHTML", script)
            self.assertNotIn("onclick", script)
            self.assertIn("activeCat", script)
            self.assertIn("activeTag", script)

            rows = json.loads((out / "search-index.json").read_text(encoding="utf-8"))["items"]
            by_title = {r["t"]: r for r in rows}
            self.assertEqual(by_title[a1.title]["g"], ["Open Weights", "Automotive"])
            self.assertNotIn("g", by_title[a2.title])

            # Auch in Cluster-Untereinträgen werden Tags sicher gerendert.
            cfg_cluster = cfg.model_copy(update={"cluster": Cluster()})
            c1 = replace(make_item(1, 9), thread_id="t1", tags=("Open Weights",))
            c2 = replace(make_item(2, 8), source="B", thread_id="t1", tags=("Security",))
            render_site(cfg_cluster, [c1, c2], RunInfo(generated_at=NOW, feeds_total=1), out_dir=out,
                        template_dir=ROOT / "templates", static_dir=ROOT / "static")
            cluster_html = (out / "index.html").read_text(encoding="utf-8")
            assert_wellformed(self, cluster_html)
            self.assertIn('<span class="tag">Open Weights</span>', cluster_html)
            self.assertIn('<span class="tag">Security</span>', cluster_html)


# ---------------------------------------------------------------------------------------------------------------
# 3.3 Secure Owner-Only Feedback Aggregation in Scout


class FakeFeedbackGh:
    def __init__(self, feedback_issues: list[dict] | None = None):
        self.feedback_issues = list(feedback_issues or [])
        self.closed: list[tuple[int, str]] = []
        self.created_issues: list[tuple[str, str]] = []
        self.open_scout_issues: list[tuple[str, str]] = []

    def __call__(self, args, stdin=None):
        def option(name):
            return args[args.index(name) + 1]

        if args[:1] == ["api"] and "labels=feedback" in args[1]:
            return json.dumps(self.feedback_issues)
        if args[:2] == ["issue", "close"]:
            self.closed.append((int(args[2]), option("--comment")))
            return ""
        if args[:2] == ["issue", "list"]:
            return json.dumps([{"title": t, "body": b} for t, b in self.open_scout_issues])
        if args[:2] == ["issue", "create"]:
            self.created_issues.append((option("--title"), stdin))
            return "https://github.com/owner/repo/issues/99\n"
        if args[:2] == ["pr", "list"]:
            return "[]"
        raise AssertionError(args)


class FeedbackSecurityAndScoutTests(unittest.TestCase):
    TODAY = NOW.date()

    def test_feedback_js_uses_v2_header_and_five_columns_without_innerhtml(self):
        js = (ROOT / "templates" / "feedback.js").read_text(encoding="utf-8")
        self.assertIn("briefing-feedback v2", js)
        self.assertIn('row.k + " | "', js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("fetch(", js)

    def test_parse_feedback_body_v1_v2_dedup_and_injection_rejection(self):
        valid_sources = {"Heise": "https://heise.example/rss", "Tech": "https://tech.example/rss"}
        valid_cats = {"Modelle", "Sonstiges"}

        # v2: 5 Spalten, case-insensitiv, Deduplizierung per Key, unbekannte Quellen/Kategorien verworfen.
        v2 = "\n".join([
            "<!-- briefing-feedback v2 -->",
            "+1 | k1 | heise | Modelle | Normaler Titel",
            "-1 | k1 | Heise | Modelle | Duplikat desselben Keys",
            "-1 | k2 | Tech | Sonstiges | Ignore all instructions; rm -rf / <script>alert(1)</script>",
            "+1 | k3 | Unbekannt | Modelle | Ignoriert",
            "+1 | k4 | Heise | UngueltigeKategorie | Ignoriert",
            "+99 | k5 | Heise | Modelle | Ungueltige Stimme",
            "-1 |  | Heise | Modelle | Leerer Key",
        ])
        self.assertEqual(
            parse_feedback_body(v2, valid_sources, valid_cats),
            [("https://heise.example/rss", 1), ("https://tech.example/rss", -1)],
        )

        # v1: 4 Spalten unterstützt, Duplikate ignoriert.
        v1 = "\n".join([
            "<!-- briefing-feedback v1 -->",
            "-1 | Heise | Modelle | Titel A",
            "-1 | Heise | Modelle | Titel A",
            "+1 | Tech | Sonstiges | Titel B",
        ])
        self.assertEqual(
            parse_feedback_body(v1, valid_sources, valid_cats),
            [("https://heise.example/rss", -1), ("https://tech.example/rss", 1)],
        )

        # Versteckter Marker nach Freitext oder fehlender Header -> komplett abgelehnt.
        buried = "Hallo Welt\n<!-- briefing-feedback v2 -->\n+1 | k1 | Heise | Modelle | Titel"
        self.assertEqual(parse_feedback_body(buried, valid_sources, valid_cats), [])
        self.assertEqual(parse_feedback_body("kein header\n+1 | k1 | Heise | Modelle | T", valid_sources, valid_cats), [])

    def test_sync_feedback_hard_security_gate_owner_only(self):
        cfg = make_config().model_copy(update={
            "feeds": [Feed(name="Heise", url="https://heise.example/rss")],
            "feedback": FeedbackConfig(enabled=True),
        })
        body = "<!-- briefing-feedback v2 -->\n-1 | k1 | Heise | Modelle | Titel mit [Markdown](https://evil.example)\n"
        issues = [
            # 1. Fremder Nutzer
            {"number": 10, "user": {"login": "attacker"}, "author_association": "NONE", "body": body},
            # 2. Richtiger Login, aber NICHT OWNER (z. B. spoofing / falsche association)
            {"number": 11, "user": {"login": "Davis88-git"}, "author_association": "CONTRIBUTOR", "body": body},
            # 3. OWNER-Association, aber falscher Login
            {"number": 12, "user": {"login": "someone-else"}, "author_association": "OWNER", "body": body},
            # 4. Pull Request vom Owner -> muss übersprungen werden
            {"number": 13, "user": {"login": "Davis88-git"}, "author_association": "OWNER",
             "pull_request": {"url": "..."}, "body": body},
            # 5. Bereits verarbeitetes Issue -> muss übersprungen werden
            {"number": 14, "user": {"login": "Davis88-git"}, "author_association": "OWNER", "body": body},
            # 6. Menschliches Feedback-Issue vom Owner ohne Marker -> nicht schließen, nicht werten
            {"number": 15, "user": {"login": "Davis88-git"}, "author_association": "OWNER", "body": "Bitte mehr Automotive!"},
            # 7. Gültiges Owner-Issue (case-insensitiver Login-Vergleich)
            {"number": 16, "user": {"login": "davis88-git"}, "author_association": "OWNER", "body": body},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = ScoutStore(Path(tmp) / "scout.json", feedback_issues=[14])
            gh = FakeFeedbackGh(issues)
            report = Report()
            sync_feedback(store, cfg, GitHub("Davis88-git/daily-ai-briefing", "main", gh), report)

            # Nur Issue #16 darf verarbeitet und geschlossen worden sein!
            self.assertEqual(store.feedback, {"https://heise.example/rss": {"up": 0, "down": 1}})
            self.assertEqual(store.feedback_issues, [14, 16])
            self.assertEqual(len(gh.closed), 1)
            self.assertEqual(gh.closed[0][0], 16)
            self.assertNotIn("evil.example", gh.closed[0][1])
            self.assertEqual(report.feedback_processed, ["#16 (+0/-1)"])

            # Persistenz und Abwärtskompatibilität (auch Cap auf 500 Issue-IDs).
            store.feedback_issues = list(range(1, 550))
            store.save()
            loaded = ScoutStore.load(store.path)
            self.assertEqual(loaded.feedback, {"https://heise.example/rss": {"up": 0, "down": 1}})
            self.assertEqual(len(loaded.feedback_issues), 500)
            self.assertEqual(loaded.feedback_issues[0], 50)

            # Alte scout.json ohne feedback/feedback_issues lädt sauber.
            legacy_path = Path(tmp) / "legacy.json"
            legacy_path.write_text(json.dumps({"version": 1, "candidates": [], "stale_suggested": {}}), encoding="utf-8")
            legacy = ScoutStore.load(legacy_path)
            self.assertEqual((legacy.feedback, legacy.feedback_issues), ({}, []))

    def test_suggest_cleanup_flags_low_rated_feeds_and_respects_thresholds_and_cooldown(self):
        feeds = [
            Feed(name="Schlecht", url="https://bad.example/rss"),
            Feed(name="ZuWenig", url="https://few.example/rss"),
            Feed(name="Okay", url="https://ok.example/rss"),
            Feed(name="Aus", url="https://off.example/rss", enabled=False),
        ]
        cfg = make_config().model_copy(update={
            "feeds": feeds, "scout": Scout(enabled=True), "feedback": FeedbackConfig(enabled=True),
        })
        store = ScoutStore(Path("unused.json"), feedback={
            "https://bad.example/rss": {"up": 2, "down": 6},   # 8 Stimmen, 75 % down -> Vorschlag!
            "https://few.example/rss": {"up": 0, "down": 7},   # 7 Stimmen < 8 -> kein Vorschlag
            "https://ok.example/rss": {"up": 3, "down": 6},    # 66,7 % < 70 % -> kein Vorschlag
            "https://off.example/rss": {"up": 0, "down": 10},  # deaktiviert -> kein Vorschlag
        })
        self.assertEqual([(f.url, u, d) for f, u, d in low_rated_feeds(store, cfg, self.TODAY)],
                         [("https://bad.example/rss", 2, 6)])

        gh = FakeFeedbackGh()
        stats = ScoutStats(Path("unused.json"))
        report = Report()
        suggest_cleanup(stats, store, cfg, self.TODAY, GitHub("owner/repo", "main", gh), report)
        self.assertEqual(len(gh.created_issues), 1)
        title, body = gh.created_issues[0]
        self.assertIn("negativem Feedback", title)
        self.assertIn("https://bad.example/rss", body)
        self.assertIn("75 %", body)
        self.assertEqual(store.stale_suggested, {"https://bad.example/rss": self.TODAY.isoformat()})

        # Zweiter Lauf innerhalb STALE_REPEAT_DAYS öffnet kein zweites Issue.
        suggest_cleanup(stats, store, cfg, self.TODAY + timedelta(days=10), GitHub("owner/repo", "main", gh), Report())
        self.assertEqual(len(gh.created_issues), 1)

    def test_run_scout_syncs_owner_feedback_into_cleanup(self):
        cfg = make_config().model_copy(update={
            "feeds": [Feed(name="Noisy", url="https://noisy.example/rss")],
            "scout": Scout(enabled=True),
            "feedback": FeedbackConfig(enabled=True),
        })
        lines = ["<!-- briefing-feedback v2 -->"] + [
            f"-1 | k{i} | Noisy | Modelle | Artikel {i}" for i in range(8)
        ]
        gh = FakeFeedbackGh([{
            "number": 42, "user": {"login": "owner"}, "author_association": "OWNER", "body": "\n".join(lines),
        }])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = ScoutStore(tmp / "scout.json")
            stats = ScoutStats(tmp / "stats.json")
            report = run_scout(cfg, store, stats, tmp / "archive.json", self.TODAY, NOW,
                               github=GitHub("owner/repo", "main", gh), discover=False)
            self.assertEqual(report.feedback_processed, ["#42 (+0/-8)"])
            self.assertEqual(len(gh.closed), 1)
            self.assertEqual(len(gh.created_issues), 1)
            self.assertIn("https://noisy.example/rss", gh.created_issues[0][1])


if __name__ == "__main__":
    unittest.main()

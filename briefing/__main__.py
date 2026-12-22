"""CLI: python -m briefing [--dry-run] [--config PFAD] [--seen PFAD] [--archive PFAD] [--episodes PFAD]
[--scout PFAD] [--scout-stats PFAD] [--weekly PFAD] [--metrics PFAD] [--weekly-now] [--out PFAD] [-v]"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .archive import ArchiveStore, slugify
from .article_feed import ARTICLE_FEED_FILE, TOP_FEED_FILE, build_article_feed
from .audio import AudioEpisode, DeepDiveRef, Turn, length_line, make_episode, mock_episode
from .config import Config, ConfigError, load_config
from .deepdive import DeepDivePlan, choose_deepdives, make_deepdive, mock_deepdive
from .episodes import (
    MAX_LINKS, EpisodeEntry, EpisodeIndex, clean_links, entry_for, transcript_timed_turns, write_transcript,
)
from .feeds import fetch_all, select_candidates
from .llm import USAGE, LLMError, assess, digest_podcasts, make_client, mock_assess, mock_digest
from .metrics import MetricsStore, run_entry, warnings_for
from .pages import issue_url, nav_links, render_archive, render_status, render_weekly
from .podcast_feed import FEED_FILE, build_feed, resolve_base_url
from .podcasts import fetch_shows, load_transcripts, select_episodes
from .quality import fetch_fulltexts
from .render import (
    RunInfo, build_items, build_podcast_items, drop_covered, merge_podcasts, render_site, select_items, version_for,
)
from .scout import ScoutStats, ScoutStore, safe_download, select_shadow, shadow_budget
from .seen import SeenStore
from .weekly import (
    WeeklyStore, build_material, due_week, finish_review, make_weekly, make_weekly_audio, mock_weekly,
    mock_weekly_audio, week_id, week_label,
)

ROOT = Path(__file__).resolve().parent.parent
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_FEEDS_FAILED = 2
EXIT_LLM_FAILED = 3

log = logging.getLogger("briefing")


def load_dotenv(path: Path) -> None:
    """Minimaler .env-Loader für lokale Läufe; bereits gesetzte Variablen haben Vorrang."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip().strip("\"'")
        if key and value:
            os.environ.setdefault(key, value)


def annotate(level: str, message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level}::{escaped}", flush=True)


def write_step_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m briefing", description="Erzeugt das tägliche KI-News-Briefing als statische Seite."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--seen", type=Path, default=ROOT / "data" / "seen.json")
    parser.add_argument("--archive", type=Path, default=ROOT / "data" / "archive.json")
    parser.add_argument("--episodes", type=Path, default=ROOT / "data" / "episodes.json")
    parser.add_argument("--scout", type=Path, default=ROOT / "data" / "scout.json", help="nur lesend: Feeds im Schattenmodus")
    parser.add_argument("--scout-stats", type=Path, default=ROOT / "data" / "scout-stats.json")
    parser.add_argument("--weekly", type=Path, default=ROOT / "data" / "weekly.json", help="gespeicherte Wochenrückblicke")
    parser.add_argument("--metrics", type=Path, default=ROOT / "data" / "metrics.json", help="Betriebskennzahlen je Lauf")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="ohne Gemini/TTS (Platzhalter); schreibt nichts nach data/ (seen, archive, episodes, scout-stats, "
             "weekly, metrics bleiben unverändert)",
    )
    parser.add_argument(
        "--weekly-now", action="store_true",
        help="Wochenrückblick bis heute jetzt (neu) erzeugen, auch außerhalb des Stichtags (1 Gemini-Request)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def archive_failed(action: str, exc: Exception) -> None:
    # Optionaler Teil: der Lauf geht ohne Historie weiter.
    log.warning("Archiv %s fehlgeschlagen, weiter ohne Historie: %s", action, exc, exc_info=True)
    annotate("warning", f"Archiv {action} fehlgeschlagen: {exc}"[:500])


def episodes_failed(action: str, exc: Exception) -> None:
    # Optionaler Teil: Seite und Briefing erscheinen, nur Episodenarchiv/Feed fehlen in diesem Lauf.
    log.warning("Episodenarchiv %s fehlgeschlagen: %s", action, exc, exc_info=True)
    annotate("warning", f"Episodenarchiv {action} fehlgeschlagen: {exc}"[:500])


def scout_failed(action: str, exc: Exception) -> None:
    # Optionaler Teil: der Lauf geht ohne Schattenmodus weiter, nichts wird überschrieben.
    log.warning("Scout %s fehlgeschlagen: %s", action, exc, exc_info=True)
    annotate("warning", f"Scout {action} fehlgeschlagen: {exc}"[:500])


def part_failed(part: str, action: str, exc: Exception) -> None:
    # Optionale Teile aus Phase 4 (Wochenrückblick, Seiten, Kennzahlen, Volltext): Warnung, der Lauf geht weiter.
    log.warning("%s %s fehlgeschlagen: %s", part, action, exc, exc_info=not isinstance(exc, LLMError))
    annotate("warning", f"{part} {action} fehlgeschlagen: {exc}"[:500])


def weekly_step(
    args: argparse.Namespace, cfg: Config, archive: ArchiveStore, store: WeeklyStore, today: date, now: datetime,
    client: Any, models: list[str], with_audio: bool,
) -> tuple[AudioEpisode | None, dict | None, str]:
    """Fälliger Rückblick in 1 Request (nie doppelt je Kalenderwoche). Rückgabe: Folge, Rückblick, Zeile für die Summary."""
    force = bool(getattr(args, "weekly_now", False))
    end = due_week(today, cfg.weekly, force)
    if end is None:
        return None, None, "nicht fällig"
    week = week_id(end)
    existing = store.weeks.get(week)
    # Ein vorgezogener (--weekly-now) Rückblick wird am Stichtag einmal vervollständigt, sonst nie erneut angefragt.
    if existing and existing["end"] >= end.isoformat() and not force:
        log.info("Wochenrückblick %s liegt schon vor – kein Request", week)
        return None, None, f"{week} vorhanden"
    material = build_material(archive, end, cfg)
    if not material.threads and not material.items:
        log.info("Wochenrückblick %s: keine Meldungen im Archiv – entfällt", week)
        return None, None, f"{week}: keine Meldungen"
    if args.dry_run:
        raw, model = mock_weekly(material, cfg), "Dry-Run"
    else:
        raw, model = make_weekly(material, cfg, client=client)
        models.append(model)
    review = finish_review(raw, material, now, model)
    audio = None
    if with_audio and raw.get("script"):
        title, turns = raw["script"]
        try:
            if args.dry_run:
                audio = mock_weekly_audio(title, turns, cfg, version_for(now))
            else:
                audio = make_weekly_audio(title, turns, cfg, version_for(now), client=client)
                models.append(cfg.audio.tts_model)
            review["episode"] = audio.filename
        except Exception as exc:
            part_failed("Wochenrückblick-Audio", "erzeugen", exc)
    store.put(review)
    log.info("Wochenrückblick %s: %d Themen, %d Entwicklungslinien, %d Takeaways%s", week, len(review["themes"]),
             len(review["developments"]), len(review["takeaways"]), ", mit Audio" if audio else "")
    return audio, review, f"{week} neu ({len(review['themes'])} Themen{', Audio' if audio else ''})"


DESCRIPTIONS = {
    "de": ("Heute: ", "Deep Dive: {story} – {n} Meldungen seit {since}. Hintergrund, Chronologie, Einordnung und offene Fragen.",
           "Deep Dive: {story}. Hintergrund, Einordnung und offene Fragen."),
    "en": ("Today: ", "Deep dive: {story} – {n} stories since {since}. Background, timeline, analysis and open questions.",
           "Deep dive: {story}. Background, analysis and open questions."),
}


def describe_briefing(items: list, podcast_items: list, lang: str) -> str:
    titles = [i.title for i in items[:5]] or [p.title for p in podcast_items[:3]]
    return DESCRIPTIONS[lang][0] + " · ".join(titles) if titles else ""


def describe_deepdive(plan: DeepDivePlan, lang: str) -> str:
    if len(plan.timeline) < 2:
        return DESCRIPTIONS[lang][2].format(story=plan.story)
    since = plan.timeline[0].date if plan.timeline else ""
    return DESCRIPTIONS[lang][1].format(story=plan.story, n=len(plan.timeline), since=since)


def length_stats(episodes: list[AudioEpisode]) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Wörter, Ziel und Nachbesserungen je Art (briefing/deepdive) für metrics.json."""
    words: dict[str, int] = {}
    targets: dict[str, int] = {}
    retries: dict[str, int] = {}
    for episode in episodes:
        if not episode.target_words:
            continue
        words[episode.kind] = words.get(episode.kind, 0) + episode.script_words
        targets[episode.kind] = targets.get(episode.kind, 0) + episode.target_words
        retries[episode.kind] = retries.get(episode.kind, 0) + episode.length_retries
    return words, targets, retries


def describe_weekly(review: dict, lang: str) -> str:
    head = ("Wochenrückblick " if lang == "de" else "Weekly review ") + week_label(review["week"], lang)
    return head + ": " + " · ".join(t["title"] for t in review["themes"][:5])


def reuse_episode(entry: EpisodeEntry, out_dir: Path) -> AudioEpisode | None:
    """Folge eines früheren Laufs von heute für die Seite; ohne Daten, die Datei liegt bereits in out_dir."""
    if not (out_dir / entry.file).is_file():
        return None
    turns: tuple[Turn, ...] = ()
    if entry.transcript_file and (out_dir / entry.transcript_file).is_file():
        text = (out_dir / entry.transcript_file).read_text(encoding="utf-8")
        turns = tuple(Turn(speaker, said, start) for speaker, said, start in transcript_timed_turns(text))
    return AudioEpisode(entry.file, entry.title, entry.seconds, turns, b"", entry.kind, entry.thread_id)


def _link_list(rows: list[tuple[str, str, str]]) -> list[dict[str, str]]:
    return clean_links([{"title": t, "url": u, "source": s} for t, u, s in rows], MAX_LINKS)


def briefing_links(items: list, podcast_items: list) -> list[dict[str, str]]:
    """Shownotes der Briefing-Folge: Meldungen und Podcast-Folgen der Seite (max. 25, nur http(s))."""
    return _link_list([(i.title, i.url, i.source) for i in items] + [(p.title, p.url, p.show) for p in podcast_items])


def deepdive_links(plan: DeepDivePlan) -> list[dict[str, str]]:
    """Heutige Meldungen des Strangs, dann die Timeline (neueste zuerst)."""
    return _link_list([(i.title, i.url, i.source) for i in plan.items]
                      + [(e.headline, e.url, e.source) for e in reversed(plan.timeline) if e.url])


def weekly_links(review: dict) -> list[dict[str, str]]:
    return _link_list([(str(link.get("title") or ""), str(link.get("url") or ""), str(link.get("source") or ""))
                       for theme in review.get("themes") or [] for link in theme.get("links") or []])


def previous_day(archive: ArchiveStore | None, today: date) -> str | None:
    """Letzter archivierte Tag vor heute (für „← Vortag“)."""
    if archive is None:
        return None
    return max((d for d in archive.days if d < today.isoformat()), default=None)


def run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    now = datetime.now(timezone.utc)
    USAGE.clear()
    client = None if args.dry_run else make_client(cfg)

    seen = SeenStore.load(args.seen)
    pruned = seen.prune(now, cfg.filter.seen_retention_days)

    today = now.astimezone(ZoneInfo(cfg.site.timezone)).date()
    archive, open_threads = None, None
    if cfg.archive.enabled:
        try:
            archive = ArchiveStore.load(args.archive)
            threads_pruned, days_pruned = archive.prune(today, cfg.archive.retention_days)
            open_threads = archive.prompt_threads(today, cfg.archive)
            log.info("Archiv: %d Stränge (%d offen im Prompt), -%d Stränge / -%d Tage bereinigt",
                     len(archive.threads), len(open_threads), threads_pruned, days_pruned)
        except Exception as exc:
            archive_failed("laden", exc)
            archive, open_threads = None, None

    episode_index = None
    if cfg.episodes.enabled:
        try:
            episode_index = EpisodeIndex.load(args.episodes)
            log.info("Episodenarchiv: %d Folge(n), %.1f MB", len(episode_index.episodes), episode_index.total_bytes() / 1e6)
        except Exception as exc:
            # Unlesbarer Index wird nicht überschrieben (sonst gingen alle Folgen verloren).
            episodes_failed("laden", exc)

    # Unlesbare Dateien werden nicht überschrieben (load wirft); der Teil entfällt dann in diesem Lauf.
    weekly_store = None
    if cfg.weekly.enabled:
        try:
            weekly_store = WeeklyStore.load(args.weekly)
        except Exception as exc:
            part_failed("Wochenrückblick", "laden", exc)
    metrics_store = None
    if cfg.metrics.enabled:
        try:
            metrics_store = MetricsStore.load(args.metrics)
        except Exception as exc:
            part_failed("Kennzahlen", "laden", exc)

    results = fetch_all(cfg, now)
    failed = [f"{r.name} ({r.error})" for r in results if not r.ok]
    failed_names = [r.name for r in results if not r.ok]
    for result in results:
        if result.ok:
            log.info("Feed ok: %s – %d Artikel im Zeitfenster", result.name, len(result.articles))
        else:
            log.warning("Feed fehlgeschlagen: %s – %s", result.name, result.error)
            annotate("warning", f"Feed fehlgeschlagen: {result.name} – {result.error}")
    if len(failed) == len(results):
        message = f"Alle {len(results)} Feeds fehlgeschlagen – Abbruch, die bestehende Seite bleibt online"
        log.error(message)
        annotate("error", message)
        return EXIT_FEEDS_FAILED

    in_window = sum(len(r.articles) for r in results if r.ok)
    candidates = select_candidates(results, seen.keys(), cfg)
    log.info("%d Artikel im Zeitfenster, davon %d neue Kandidaten", in_window, len(candidates))

    # Schattenmodus: Probe-Feeds im selben Bewertungs-Request, nie auf der Seite, nie in seen.json.
    scout_stats, shadow, feed_of = None, [], {}
    if cfg.scout.enabled:
        try:
            shadow_feeds, _ = ScoutStore.load(args.scout).shadow_feeds(cfg)
            scout_stats = ScoutStats.load(args.scout_stats)
            budget = shadow_budget(len(candidates), cfg)
            if shadow_feeds and budget:
                shadow_results = fetch_all(cfg, now, feeds=shadow_feeds, download=safe_download)
                for result in shadow_results:
                    log.info("Schatten-Feed %s: %s", result.name,
                             f"{len(result.articles)} Artikel im Zeitfenster" if result.ok else result.error)
                exclude = seen.keys() | {c.key for c in candidates} | scout_stats.seen_keys()
                shadow = select_shadow(shadow_results, exclude, budget, cfg)
                for result in shadow_results:
                    for article in result.articles:
                        feed_of.setdefault(article.key, result.feed.url)
            log.info("Scout: %d Schatten-Feed(s), %d Artikel mitbewertet (Platz: %d)", len(shadow_feeds), len(shadow), budget)
        except Exception as exc:
            scout_failed("laden", exc)
            scout_stats, shadow, feed_of = None, [], {}
    trial = frozenset(a.key for a in shadow)

    models: list[str] = []
    if not candidates:
        assessments = {}
    elif args.dry_run:
        assessments = mock_assess(candidates + shadow, cfg, open_threads)
    else:
        assessments, models = assess(candidates + shadow, cfg, client=client, threads=open_threads, trial_keys=trial)
    checked = sum(1 for key in assessments if key not in trial)

    podcast_items, digested, notes, shows_total = [], {}, [], 0
    if cfg.podcasts.enabled_feeds:
        shows = fetch_shows(cfg, now)
        shows_total = len(shows)
        for show in shows:
            if show.ok:
                log.info("Podcast ok: %s – %d Folge(n) mit Transkript im Zeitfenster", show.name, len(show.episodes))
            else:
                failed.append(f"{show.name} ({show.error})")
                failed_names.append(show.name)
                log.warning("Podcast-Feed fehlgeschlagen: %s – %s", show.name, show.error)
                annotate("warning", f"Podcast-Feed fehlgeschlagen: {show.name} – {show.error}")
        new_episodes = select_episodes(shows, seen.keys(), cfg)
        loaded = load_transcripts(new_episodes, cfg)
        log.info("%d neue Podcast-Folge(n), %d Transkript(e) geladen", len(new_episodes), len(loaded))
        if loaded and args.dry_run:
            digested = mock_digest(loaded, cfg, open_threads)
        elif loaded:
            try:
                digested, podcast_model = digest_podcasts(loaded, cfg, client=client, threads=open_threads)
                models.append(podcast_model)
            except LLMError as exc:
                # Optionaler Teil: Artikel erscheinen trotzdem, Folgen werden beim nächsten Lauf nachgeholt.
                log.warning("Podcasts übersprungen: %s", exc)
                annotate("warning", f"Podcasts übersprungen: {exc}")
                notes.append("🎧 Podcasts konnten heute nicht ausgewertet werden und folgen beim nächsten Lauf.")
        podcast_items = build_podcast_items([e for e, _ in loaded], digested, cfg)

    items = drop_covered(build_items(candidates, assessments, cfg), podcast_items)
    new_podcasts = len(podcast_items)

    history, badges, carried = [], {}, 0
    if archive is not None:
        try:
            # Nur im Speicher; gespeichert wird erst nach erfolgreichem Rendering.
            merged, earlier = items, set()
            recorded_pods = archive.record_podcasts(podcast_items, digested, today, cfg.archive)
            day_podcasts = recorded_pods
            if cfg.archive.carry_over:
                # Tagesbriefing kumulativ: Meldungen/Folgen früherer Läufe desselben lokalen Tages bleiben auf der Seite.
                day_podcasts = merge_podcasts(
                    recorded_pods, archive.day_podcasts(today, cfg.site.timezone, [p.url for p in recorded_pods])
                )
                previous = archive.day_items(
                    today, cfg.site.timezone, cfg.categories, cfg.filter.min_score, {i.key for i in items}
                )
                earlier = {i.key for i in previous}
                merged = select_items(drop_covered(items + previous, day_podcasts), cfg)
            fresh = archive.record([i for i in merged if i.key not in earlier], assessments, today, cfg.archive)
            by_key = {i.key: i for i in fresh}
            items = [by_key.get(i.key, i) for i in merged]
            podcast_items = day_podcasts
            carried = sum(1 for i in items if i.key in earlier)
            if cfg.archive.carry_over:
                log.info("Tagesbriefing %s: %d neue + %d Meldung(en) aus früheren Läufen heute, %d Podcast-Folge(n) "
                         "(%d neu)", today, len(items) - carried, carried, len(podcast_items), new_podcasts)
            history = archive.history(items, today, cfg.archive.history_days, podcast_items)
            badges = archive.badges(items, podcast_items)
            log.info("Archiv: %d Meldung(en) mit Strang, %d Strang/Stränge mit Vorgeschichte",
                     sum(1 for i in items if i.thread_id), len(history))
        except Exception as exc:
            archive_failed("fortschreiben", exc)
            archive, history, badges = None, [], {}

    # Weiterer Lauf am selben Tag: vorhandene Briefing-Folge behalten, solange kaum Neues dazukam (schont die Quote).
    # Nur kumulativ (Carry-over aktiv) – sonst erhält jeder Lauf wie bisher eine eigene Folge.
    cumulative = archive is not None and cfg.archive.carry_over
    fresh_material = len(items) - carried + new_podcasts
    previous_entry = None
    if cumulative and episode_index is not None:
        previous_entry = (episode_index.on_day(today, "briefing") or [None])[0]
    previous_audio = reuse_episode(previous_entry, args.out) if previous_entry else None
    threshold = cfg.audio.regenerate_min_new_items
    keep_briefing = bool(previous_audio and threshold and fresh_material < threshold)

    # Volltext nur als Kontext für die Skripte (kein zusätzlicher Request, siehe quality.py).
    fulltexts = 0
    if cfg.quality.fulltext_top_n and cfg.audio.enabled and items and not keep_briefing:
        try:
            texts = fetch_fulltexts(items, cfg, safe_download)
            items = [replace(i, context=texts[i.key]) if i.key in texts else i for i in items]
            fulltexts = len(texts)
            log.info("Volltext: %d von %d Auszügen geladen", fulltexts, min(len(items), cfg.quality.fulltext_top_n))
        except Exception as exc:
            part_failed("Volltext", "laden", exc)

    # Deep Dives vor dem Briefing: es verweist nur auf tatsächlich erzeugte Folgen.
    deepdives: list[tuple[DeepDivePlan, AudioEpisode]] = []
    deepdive_skipped = ""
    if not cfg.deepdive.enabled:
        deepdive_skipped = "deaktiviert (deepdive.enabled: false)"
    elif archive is None or episode_index is None:
        deepdive_skipped = "Archiv bzw. Episodenarchiv nicht verfügbar"
    elif not items:
        deepdive_skipped = "keine Meldungen auf der Seite"
    else:
        try:
            # Tageslimit über alle Läufe des Tages; ein fehlgeschlagener Deep Dive steht nicht im Index und wird nachgeholt.
            done_today = frozenset(episode_index.deepdives_on(today))
            selection = choose_deepdives(items, archive, episode_index.deepdive_log, cfg, today, done_today)
            plans, deepdive_skipped = selection.plans, selection.skipped_reason
        except Exception as exc:
            log.warning("Deep-Dive-Auswahl fehlgeschlagen: %s", exc, exc_info=True)
            plans, deepdive_skipped = [], f"Auswahl fehlgeschlagen: {exc}"
        if plans:
            log.info("Deep Dive: %s", ", ".join(f"{p.thread_id}{' (Fallback)' if p.fallback else ''}" for p in plans))
        else:
            log.info("Deep Dive: keiner – %s", deepdive_skipped)
        failures = []
        for plan in plans:
            if args.dry_run:
                deepdives.append((plan, mock_deepdive(plan, cfg, version_for(now))))
                continue
            try:
                episode, dd_models = make_deepdive(plan, cfg, version_for(now), client=client, download=safe_download)
                deepdives.append((plan, episode))
                models.extend(dd_models)
            except Exception as exc:
                # Optionaler Teil: Briefing und Seite erscheinen trotzdem.
                log.warning("Deep Dive übersprungen (%s): %s", plan.thread_id, exc, exc_info=not isinstance(exc, LLMError))
                annotate("warning", f"Deep Dive übersprungen ({plan.thread_id}): {exc}"[:500])
                notes.append(f"🔎 Der Deep Dive zu „{plan.story}“ konnte heute nicht erzeugt werden.")
                failures.append(f"Erzeugung fehlgeschlagen ({plan.thread_id}): {exc}")
        if not deepdives and failures:
            deepdive_skipped = "; ".join(failures)
    refs = [DeepDiveRef(plan.thread_id, plan.story, tuple(i.key for i in plan.items) if plan.adhoc else ())
            for plan, _ in deepdives]
    # Deep Dives früherer Läufe von heute bleiben auf der Seite; das Briefing darf auf sie verweisen.
    earlier_deepdives: list[AudioEpisode] = []
    if cumulative and episode_index is not None:
        made = {plan.thread_id for plan, _ in deepdives}
        for entry in episode_index.on_day(today, "deepdive"):
            episode = reuse_episode(entry, args.out) if entry.thread_id not in made else None
            if episode is None:
                continue
            earlier_deepdives.append(episode)
            thread = archive.threads.get(entry.thread_id or "") if archive is not None else None
            keys = tuple(i.key for i in items if not i.thread_id and slugify(i.title) == entry.thread_id)
            refs.append(DeepDiveRef(entry.thread_id or entry.id, thread.title if thread else entry.title, keys))

    audio, audio_kept, audio_note = None, False, ""
    if cfg.audio.enabled and (items or podcast_items):
        if keep_briefing:
            audio, audio_kept = previous_audio, True
            audio_note = f"beibehalten aus früherem Lauf heute ({fresh_material} neu < regenerate_min_new_items {threshold})"
            log.info("Hörfassung: Folge %s bleibt – %s", previous_entry.id, audio_note)
        else:
            if len(items) < cfg.audio.briefing.min_articles:
                audio_note = (f"wenig Material: {len(items)} Meldung(en) < audio.briefing.min_articles "
                              f"{cfg.audio.briefing.min_articles}, Länge nach Material")
                log.info("Hörfassung: %s", audio_note)
            if args.dry_run:
                audio = mock_episode(items, podcast_items, cfg, version_for(now), history, refs)
            else:
                try:
                    audio, audio_models = make_episode(
                        items, podcast_items, cfg, version_for(now), client=client, history=history, deep_dives=refs
                    )
                    models.extend(audio_models)
                except Exception as exc:
                    # Optionaler Teil: die Seite erscheint auch ohne (neue) Hörfassung.
                    log.warning("Audio übersprungen: %s", exc, exc_info=not isinstance(exc, LLMError))
                    annotate("warning", f"Audio übersprungen: {exc}"[:500])
                    if previous_audio is not None:
                        audio, audio_kept = previous_audio, True
                        audio_note = "Neuvertonung fehlgeschlagen, Folge des früheren Laufs von heute bleibt"
                    else:
                        notes.append("🎧 Die Hörfassung konnte heute nicht erzeugt werden.")

    weekly_audio, weekly_review, weekly_line = None, None, "–"
    if weekly_store is not None:
        if archive is None:
            weekly_line = "ohne Archiv übersprungen"
        else:
            try:
                weekly_audio, weekly_review, weekly_line = weekly_step(
                    args, cfg, archive, weekly_store, today, now, client, models,
                    with_audio=cfg.weekly.audio and episode_index is not None,
                )
            except Exception as exc:
                # Optionaler Teil: nichts gespeichert, der nächste fällige Lauf (catch_up_days) versucht es erneut.
                part_failed("Wochenrückblick", "erzeugen", exc)
                weekly_line = "fehlgeschlagen"
        weekly_store.prune(today, cfg.weekly.retention_weeks)

    published = ([(audio, describe_briefing(items, podcast_items, cfg.audio.language))]
                 if audio and not audio_kept else []) + [
        (episode, describe_deepdive(plan, cfg.audio.language)) for plan, episode in deepdives
    ]
    if weekly_audio is not None and weekly_review is not None:
        published.append((weekly_audio, describe_weekly(weekly_review, cfg.audio.language)))
    # Shownotes (Quellenlinks) je neu veröffentlichter Folge.
    shownotes: dict[str, list[dict[str, str]]] = {}
    if audio and not audio_kept:
        shownotes[audio.filename] = briefing_links(items, podcast_items)
    for plan, episode in deepdives:
        shownotes[episode.filename] = deepdive_links(plan)
    if weekly_audio is not None and weekly_review is not None:
        shownotes[weekly_audio.filename] = weekly_links(weekly_review)
    page_weekly = weekly_audio
    if page_weekly is None and cumulative and episode_index is not None:
        page_weekly = next((ep for e in episode_index.on_day(today, "weekly") if (ep := reuse_episode(e, args.out))), None)
    today_files = {name for e, _ in published for name in (e.filename, e.filename.removesuffix(".mp3") + ".txt")}
    keep_files: set[str] = set()
    feed_url, feed_xml, feed_entries = None, None, None
    base_url = resolve_base_url(cfg) if cfg.article_feeds.enabled or episode_index is not None else None
    if episode_index is not None:
        try:
            for episode, description in published:
                episode_index.add(entry_for(episode, today, now, description, shownotes.get(episode.filename)),
                                  replace_day=cumulative)
            if audio_kept and previous_entry is not None:
                # Ältere Briefing-Folgen desselben Tages (z. B. aus früheren Versionen) fallen weg.
                episode_index.add(previous_entry, replace_day=True)
            for plan, _ in deepdives:
                episode_index.note_deepdive(plan.thread_id, today)
            removed = episode_index.prune(
                today, cfg.episodes.retention_days, cfg.episodes.max_total_mb * 1_000_000,
                cfg.deepdive.cooldown_days if cfg.deepdive.enabled else 0,
            )
            keep_files = episode_index.files()
            available = [e for e in episode_index.episodes if e.file in today_files or (args.out / e.file).is_file()]
            missing = len(episode_index.episodes) - len(available)
            log.info("Episodenarchiv: %d Folge(n) (%.1f MB), -%d bereinigt, %d Datei(en) fehlen",
                     len(episode_index.episodes), episode_index.total_bytes() / 1e6, len(removed), missing)
            if missing:
                annotate("warning", f"Episodenarchiv: {missing} MP3-Datei(en) fehlen in {args.out} – nicht im Feed")
            if base_url:
                # Der Feed selbst entsteht nach den Zusatzseiten (Links auf Themen- bzw. Tagesseiten).
                feed_entries = [
                    e if not e.transcript_file or e.transcript_file in today_files or (args.out / e.transcript_file).is_file()
                    else replace(e, transcript_file="")
                    for e in available
                ]
                feed_url = base_url + FEED_FILE
            else:
                log.info("Kein site.base_url/SITE_BASE_URL – %s entfällt", FEED_FILE)
        except Exception as exc:
            episodes_failed("fortschreiben", exc)
            episode_index, keep_files, feed_url, feed_entries = None, set(), None, None

    info = RunInfo(
        generated_at=now,
        feeds_total=len(results) + shows_total,
        feeds_failed=failed,
        checked=checked,
        models=models,
        dry_run=args.dry_run,
        notes=notes,
    )

    warnings: list[str] = []
    if metrics_store is not None:
        try:
            script_words, target_words, length_retries = length_stats([e for e, _ in published])
            metrics_store.add(run_entry(
                now=now, today=today, requests=USAGE["text"], tts_requests=USAGE["tts"], models=models,
                feeds=info.feeds_total, failed_feeds=failed_names, candidates=len(candidates), checked=checked,
                items=len(items), tts_seconds=sum(e.seconds for e, _ in published),
                episode_bytes=sum(len(e.data) for e, _ in published), dry_run=args.dry_run,
                script_words=script_words, target_words=target_words, length_retries=length_retries,
                deepdive_skipped_reason=deepdive_skipped if cfg.deepdive.enabled else "",
            ))
            metrics_store.prune(today, cfg.metrics.retention_days)
            warnings = warnings_for(metrics_store.runs, today, cfg.metrics)
        except Exception as exc:
            part_failed("Kennzahlen", "erfassen", exc)
            metrics_store = None
    for warning in warnings:
        log.warning("Betrieb: %s", warning)
        annotate("warning", warning)

    # Zusatzseiten vor index.html: verlinkt wird nur, was tatsächlich erzeugt wurde.
    template_dir = ROOT / "templates"
    weeks = sorted(weekly_store.weeks.values(), key=lambda w: w["week"], reverse=True) if weekly_store else []
    topics: set[str] = set()
    archive_ok = status_ok = False
    latest_week = None
    if cfg.pages.enabled and archive is not None:
        try:
            topics = render_archive(cfg, archive, out_dir=args.out, template_dir=template_dir, now=now, weeks=weeks)
            archive_ok = True
        except Exception as exc:
            part_failed("Archivseiten", "erzeugen", exc)
            topics = set()
    if weekly_store is not None and weeks:
        try:
            on_disk = {name for name in keep_files if (args.out / name).is_file()}
            render_weekly(cfg, weeks, out_dir=args.out, template_dir=template_dir, now=now,
                          available=on_disk | today_files, topics=topics)
            latest_week = weeks[0]["week"]
        except Exception as exc:
            part_failed("Wochenrückblick-Seiten", "erzeugen", exc)
    if metrics_store is not None and cfg.metrics.status_page:
        try:
            render_status(cfg, metrics_store.runs, warnings, out_dir=args.out, template_dir=template_dir, now=now)
            status_ok = True
        except Exception as exc:
            part_failed("Statusseite", "erzeugen", exc)

    if feed_entries is not None and base_url:
        try:
            days = (set(archive.days) | {d for d, ps in archive.podcasts.items() if ps}) if archive_ok and archive is not None else set()
            feed_xml = build_feed(cfg, feed_entries, base_url, now, topics=topics, days=days)
        except Exception as exc:
            episodes_failed("Feed erzeugen", exc)
            feed_url, feed_xml = None, None

    article_xml: dict[str, bytes] = {}
    if cfg.article_feeds.enabled and base_url:
        if archive is None:
            entries = [dict(vars(item), date=today.isoformat()) for item in items]
        else:
            entries = [
                dict(entry, date=day, thread_title=thread.title if (thread := archive.threads.get(
                    str(entry.get("thread_id") or ""))) else "")
                for day, day_items in archive.days.items() for entry in day_items
            ]
        article_xml = {
            ARTICLE_FEED_FILE: build_article_feed(cfg, entries, base_url, now, feed_file=ARTICLE_FEED_FILE,
                                                  topic_ids=topics),
            TOP_FEED_FILE: build_article_feed(cfg, entries, base_url, now, feed_file=TOP_FEED_FILE,
                                              title_suffix=" · Top", min_score=cfg.article_feeds.top_min_score,
                                              topic_ids=topics),
        }

    version = render_site(
        cfg, items, info, out_dir=args.out, template_dir=template_dir, static_dir=ROOT / "static",
        podcasts=podcast_items,
        audio=audio,
        threads=badges,
        deepdives=[episode for _, episode in deepdives] + earlier_deepdives,
        keep_files=keep_files,
        feed_url=feed_url,
        article_feed_files=tuple(article_xml),
        links=nav_links(cfg, archive=archive_ok, week=latest_week, status=status_ok,
                        prev_day=previous_day(archive, today) if archive_ok else None),
        topic_ids=topics,
        feedback_issue_url=issue_url(cfg) if cfg.feedback.enabled else None,
        weekly_audio=page_weekly,
    )
    if episode_index is not None:
        for episode, _ in published:
            write_transcript(args.out, episode)
    feed_path = args.out / FEED_FILE
    if feed_xml is not None:
        feed_path.write_bytes(feed_xml)
    elif feed_path.exists():
        feed_path.unlink()
    for filename in (ARTICLE_FEED_FILE, TOP_FEED_FILE):
        path = args.out / filename
        if filename in article_xml:
            path.write_bytes(article_xml[filename])
        else:
            path.unlink(missing_ok=True)
    log.info(
        "Seite erzeugt: %s (Version %s, %d Meldungen, %d Podcast-Folgen)",
        args.out / "index.html", version, len(items), len(podcast_items),
    )

    added = 0
    if args.dry_run:
        log.info("Dry-Run: nichts nach data/ geschrieben (seen, archive, episodes, scout-stats, weekly, metrics)")
    else:
        # Erst nach erfolgreicher Bewertung und Rendering fortschreiben.
        added = seen.add((c.key for c in candidates if c.key in assessments), now)
        added += seen.add(digested, now)
        seen.save()
        log.info("seen.json: +%d neu, -%d bereinigt, %d gesamt", added, pruned, len(seen.items))
        if archive is not None:
            try:
                archive.save()
                log.info("archive.json: %d Stränge, %d Tage", len(archive.threads), len(archive.days))
            except Exception as exc:
                archive_failed("speichern", exc)
        if episode_index is not None:
            try:
                episode_index.save()
                log.info("episodes.json: %d Folge(n)", len(episode_index.episodes))
            except Exception as exc:
                episodes_failed("speichern", exc)
        if scout_stats is not None:
            try:
                regular_feed: dict[str, str] = {}
                for result in results:
                    for article in result.articles:
                        regular_feed.setdefault(article.key, result.feed.url)
                scout_stats.record(
                    today, cfg, [(c, regular_feed[c.key]) for c in candidates if c.key in regular_feed],
                    [(a, feed_of[a.key]) for a in shadow], assessments,
                )
                scout_stats.prune(today, cfg.filter.seen_retention_days)
                scout_stats.save()
                log.info("scout-stats.json: %d Schatten-Feed(s), %d Feed(s) beobachtet",
                         len(scout_stats.shadow), len(scout_stats.feeds))
            except Exception as exc:
                scout_failed("speichern", exc)
        if weekly_store is not None:
            try:
                weekly_store.save()
                log.info("weekly.json: %d Rückblick(e)", len(weekly_store.weeks))
            except Exception as exc:
                part_failed("Wochenrückblick", "speichern", exc)
        if metrics_store is not None:
            try:
                metrics_store.save()
                log.info("metrics.json: %d Lauf/Läufe", len(metrics_store.runs))
            except Exception as exc:
                part_failed("Kennzahlen", "speichern", exc)

    wpm = cfg.audio.words_per_minute
    audio_cell = "–"
    if audio is not None:
        audio_cell = length_line(audio, wpm) + ("" if audio_kept else f", {len(audio.data) / 1e6:.1f} MB")
    if audio_note:
        audio_cell = f"{audio_cell} – {audio_note}" if audio is not None else audio_note
    deepdive_cell = "; ".join(f"{length_line(e, wpm)} {p.story}" for p, e in deepdives) or (
        f"– (kein Deep Dive: {deepdive_skipped})" if cfg.deepdive.enabled and deepdive_skipped else "–"
    )
    deepdive_cell = deepdive_cell.replace("|", "/")
    summary = [
        f"### {cfg.site.title} – Version {version}",
        "",
        "| Kennzahl | Wert |",
        "|---|---|",
        f"| Quellen erreichbar | {info.feeds_total - len(failed)}/{info.feeds_total} |",
        f"| Artikel im Zeitfenster | {in_window} |",
        f"| Neue Kandidaten | {len(candidates)} |",
        f"| Bewertet | {checked} |",
        f"| Auf der Seite (Score ≥ {cfg.filter.min_score}) | {len(items)}"
        f"{f' ({len(items) - carried} neu, {carried} aus früheren Läufen heute)' if cumulative else ''} |",
        f"| Podcast-Folgen ausgewertet / auf der Seite | {len(digested)} / {len(podcast_items)} |",
        f"| Hörfassung | {audio_cell.replace('|', '/')} |",
        f"| Deep Dive(s) | {deepdive_cell} |",
        f"| Modell(e) | {', '.join(dict.fromkeys(models)) or ('Dry-Run' if args.dry_run else '–')} |",
        f"| seen.json | +{added} / −{pruned} |",
    ]
    if cfg.archive.enabled:
        archive_line = f"{len(archive.threads)} Stränge, {len(history)} mit Vorgeschichte" if archive else "–"
        summary.append(f"| Archiv | {archive_line} |")
    if cfg.episodes.enabled:
        episodes_line = (f"{len(episode_index.episodes)} Folgen, {episode_index.total_bytes() / 1e6:.0f} MB"
                         f"{', Feed ' + feed_url if feed_url else ''}") if episode_index else "–"
        summary.append(f"| Episodenarchiv | {episodes_line} |")
    if cfg.scout.enabled:
        hits = sum(1 for a in shadow if (v := assessments.get(a.key)) and v.relevance_score >= cfg.filter.min_score)
        summary.append(f"| Scout (Schattenmodus) | {len(shadow)} Artikel mitbewertet, {hits} Treffer |")
    if cfg.weekly.enabled:
        summary.append(f"| Wochenrückblick | {weekly_line} |")
    if cfg.pages.enabled:
        pages_line = f"{len(archive.days)} Tage, {len(topics)} Themenseiten" if archive_ok and archive else "–"
        summary.append(f"| Archivseiten | {pages_line} |")
    if cfg.quality.fulltext_top_n:
        summary.append(f"| Volltext-Auszüge | {fulltexts} |")
    if cfg.metrics.enabled:
        summary.append(f"| Requests (Text / TTS, inkl. Wiederholungen) | {USAGE['text']} / {USAGE['tts']} |")
    if failed:
        summary += ["", "**Nicht erreichbar:** " + ", ".join(failed)]
    if warnings:
        summary += ["", "**Warnungen:**"] + [f"- ⚠️ {w}" for w in warnings]
    write_step_summary(summary)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)-7s %(message)s")
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "google_genai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    load_dotenv(ROOT / ".env")
    try:
        return run(args)
    except ConfigError as exc:
        log.error("Konfigurationsfehler: %s", exc)
        annotate("error", f"Konfigurationsfehler: {exc}")
        return EXIT_ERROR
    except LLMError as exc:
        message = f"Gemini fehlgeschlagen: {exc} – Abbruch, die bestehende Seite bleibt online"
        log.error(message)
        annotate("error", message)
        return EXIT_LLM_FAILED
    except Exception:
        log.exception("Unerwarteter Fehler")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())

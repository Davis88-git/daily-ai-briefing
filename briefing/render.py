from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from .audio import AudioEpisode
from .config import Config
from .episodes import EPISODE_FILE, time_label
from .feeds import Article, normalize_url
from .llm import Assessment, EpisodeDigest
from .podcasts import Episode
from .quality import is_primary

UI = {
    "de": {
        "weekdays": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
        "weekdays_short": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
        "months": ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
                   "September", "Oktober", "November", "Dezember"),
        "count": ("{n} Meldung", "{n} Meldungen"),
        "sources": ("aus {n} Quelle", "aus {n} Quellen"),
        "empty": "Heute keine neuen Meldungen mit Relevanz ≥ {min}.",
        "top": "Top",
        "categories": "Kategorien",
        "ai_note": "Auswahl und Zusammenfassungen KI-generiert ({models}). Angaben bitte in der Originalquelle prüfen.",
        "stats": "{checked} neue Artikel geprüft · {ok}/{total} Quellen erreichbar",
        "failed": "Nicht erreichbar",
        "dry_run": "Testlauf (Dry-Run): Bewertungen und Zusammenfassungen sind Platzhalter ohne KI.",
        "podcasts": "Aus Podcasts",
        "episodes": ("{n} Podcast-Folge", "{n} Podcast-Folgen"),
        "minutes": "{n} Min.",
        "listen": "Briefing anhören",
        "listen_note": "{language} · KI-generierte Stimmen",
        "language_names": {"de": "Deutsch", "en": "Englisch"},
        "transcript": "Transkript",
        "deepdive": "Deep Dive",
        "subscribe": "Podcast abonnieren",
        "subscribe_note": "RSS-Feed für Podcast-Apps mit Briefing und Deep Dives:",
        "news_feed": "📰 News-Feed (Atom)",
        "top_feed": "★ Top-Feed",
        "copy_md": "Als Markdown kopieren",
        "copy_top_md": "Top-Meldungen kopieren",
        "copied": "✓ Kopiert!",
        "copy_error": "Kopieren fehlgeschlagen",
        "offline_save": "Offline speichern",
        "offline_ready": "✓ Offline verfügbar",
        "offline_error": "Erneut versuchen",
        "thread": "Teil von: {title} · seit {since} · {count}",
        "primary": "Primärquelle",
        "cluster": "{n} Quellen berichten",
        "cluster_same": "{n} Meldungen dazu",
        "weekly": "Wochenrückblick",
        "vote_up": "Hilfreich",
        "vote_down": "Nicht hilfreich",
        "feedback_note": "👍/👎 werden nur in diesem Browser gespeichert (localStorage) – gesendet wird nichts, "
                         "außer du exportierst es selbst.",
        "feedback_count": "{n} Bewertung(en)",
        "feedback_export": "Feedback exportieren",
        "feedback_issue": "Als GitHub-Issue vorbereiten",
        "feedback_clear": "Löschen",
        "tldr": "⚡ In 30 Sekunden",
        "filters": "Filter",
        "filter_top": "★ Top",
        "filter_unread": "🆕 Neu",
        "filter_saved": "🔖 Gemerkt",
        "filter_empty": "Keine passenden Meldungen.",
        "mark_read": "✓ Als gelesen markieren",
        "new_badge": "Neu",
        "save": "Merken",
        "unsave": "Nicht mehr merken",
        "saved_archive": "🔖 Gemerkt an früheren Tagen",
        "speed": "Wiedergabegeschwindigkeit",
        "seek": "Springe zu {time}",
    },
    "en": {
        "weekdays": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        "weekdays_short": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        "months": ("January", "February", "March", "April", "May", "June", "July", "August",
                   "September", "October", "November", "December"),
        "count": ("{n} story", "{n} stories"),
        "sources": ("from {n} source", "from {n} sources"),
        "empty": "No new stories with relevance ≥ {min} today.",
        "top": "Top",
        "categories": "Categories",
        "ai_note": "Selection and summaries are AI-generated ({models}). Please verify details in the original source.",
        "stats": "{checked} new articles checked · {ok}/{total} sources reachable",
        "failed": "Unreachable",
        "dry_run": "Dry run: scores and summaries are placeholders, no AI involved.",
        "podcasts": "From podcasts",
        "episodes": ("{n} podcast episode", "{n} podcast episodes"),
        "minutes": "{n} min",
        "listen": "Listen to the briefing",
        "listen_note": "{language} · AI-generated voices",
        "language_names": {"de": "German", "en": "English"},
        "transcript": "Transcript",
        "deepdive": "Deep dive",
        "subscribe": "Subscribe to the podcast",
        "subscribe_note": "RSS feed for podcast apps with briefings and deep dives:",
        "news_feed": "📰 News feed (Atom)",
        "top_feed": "★ Top feed",
        "copy_md": "Copy as Markdown",
        "copy_top_md": "Copy top stories",
        "copied": "✓ Copied!",
        "copy_error": "Could not copy",
        "offline_save": "Save offline",
        "offline_ready": "✓ Available offline",
        "offline_error": "Try again",
        "thread": "Part of: {title} · since {since} · {count}",
        "primary": "Primary source",
        "cluster": "{n} sources report",
        "cluster_same": "{n} related stories",
        "weekly": "Weekly review",
        "vote_up": "Useful",
        "vote_down": "Not useful",
        "feedback_note": "👍/👎 are stored in this browser only (localStorage) – nothing is sent unless you export it.",
        "feedback_count": "{n} rating(s)",
        "feedback_export": "Export feedback",
        "feedback_issue": "Prepare GitHub issue",
        "feedback_clear": "Clear",
        "tldr": "⚡ In 30 seconds",
        "filters": "Filters",
        "filter_top": "★ Top",
        "filter_unread": "🆕 New",
        "filter_saved": "🔖 Saved",
        "filter_empty": "No matching stories.",
        "mark_read": "✓ Mark as read",
        "new_badge": "New",
        "save": "Save",
        "unsave": "Remove from saved",
        "saved_archive": "🔖 Saved on earlier days",
        "speed": "Playback speed",
        "seek": "Jump to {time}",
    },
}


@dataclass(frozen=True)
class BriefingItem:
    title: str
    url: str
    source: str
    published: datetime
    category: str
    score: int
    summary: str
    key: str = ""
    thread_id: str | None = None
    # Volltext-Auszug nur für die Podcast-Skripte (nie auf der Seite, nie im Archiv).
    context: str = ""
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class ThreadBadge:
    title: str
    first_seen: date
    count: int


@dataclass(frozen=True)
class PodcastItem:
    title: str
    url: str
    show: str
    published: datetime
    duration_minutes: int | None
    score: int
    summary: str
    key_points: tuple[str, ...]
    key: str = ""
    thread_id: str | None = None


@dataclass
class RunInfo:
    generated_at: datetime
    feeds_total: int
    feeds_failed: list[str] = field(default_factory=list)
    checked: int = 0
    models: list[str] = field(default_factory=list)
    dry_run: bool = False
    notes: list[str] = field(default_factory=list)


def build_podcast_items(
    episodes: list[Episode], digests: dict[str, EpisodeDigest], cfg: Config
) -> list[PodcastItem]:
    """Merge per ID: Titel, Link, Sendung, Datum und Dauer stammen ausschließlich aus dem Feed."""
    items = [
        PodcastItem(
            e.title, e.url, e.show, e.published, e.duration_minutes, d.relevance_score, d.summary, d.key_points,
            key=e.key,
        )
        for e in episodes
        if (d := digests.get(e.key)) is not None and d.relevance_score >= cfg.filter.min_score
    ]
    items.sort(key=lambda i: i.published, reverse=True)
    return items


def drop_covered(items: list[BriefingItem], podcasts: list[PodcastItem]) -> list[BriefingItem]:
    """Shownotes einer Folge nicht zusätzlich als Artikel zeigen."""
    covered = {normalize_url(p.url) for p in podcasts}
    return [i for i in items if normalize_url(i.url) not in covered]


def build_items(candidates: list[Article], assessments: dict[str, Assessment], cfg: Config) -> list[BriefingItem]:
    """Merge per ID: Titel, URL, Quelle und Zeitpunkt stammen ausschließlich aus dem Feed."""
    resolve_threads = cfg.cluster.enabled and cfg.archive.enabled
    slugify = None
    if resolve_threads:
        from .archive import slugify as _slugify
        slugify = _slugify
    items: list[BriefingItem] = []
    for article in candidates:
        verdict = assessments.get(article.key)
        if verdict is None or verdict.relevance_score < cfg.filter.min_score:
            continue
        thread_id = None
        if resolve_threads:
            thread_id = verdict.thread_id or (slugify(verdict.new_thread_title) if verdict.new_thread_title else None)
        items.append(BriefingItem(
            article.title, article.url, article.source, article.published, verdict.category,
            verdict.relevance_score, verdict.summary, article.key, thread_id, tags=verdict.tags,
        ))
    return select_items(items, cfg)


def select_items(items: Sequence[BriefingItem], cfg: Config) -> list[BriefingItem]:
    """Beste zuerst, höchstens max_items_per_source je Quelle und max_items_on_page insgesamt."""
    ranked = sorted(items, key=lambda i: (i.score, i.published), reverse=True)
    per_source: dict[str, int] = {}
    selected: list[BriefingItem] = []
    cards = 0
    per_cluster: dict[str, int] = {}
    for item in ranked:
        if per_source.get(item.source, 0) >= cfg.filter.max_items_per_source:
            continue
        if cfg.cluster.enabled and item.thread_id:
            count = per_cluster.get(item.thread_id, 0)
            if count >= cfg.cluster.max_per_cluster:
                continue
            if not count:
                if cards >= cfg.filter.max_items_on_page:
                    continue
                cards += 1
            per_cluster[item.thread_id] = count + 1
        else:
            if cards >= cfg.filter.max_items_on_page:
                continue
            cards += 1
        per_source[item.source] = per_source.get(item.source, 0) + 1
        selected.append(item)
    if cfg.cluster.enabled:
        return selected
    return selected[: cfg.filter.max_items_on_page]


def merge_podcasts(new: Sequence[PodcastItem], earlier: Sequence[PodcastItem]) -> list[PodcastItem]:
    """Podcast-Folgen dieses Laufs plus frühere des Tages (ohne Dubletten per URL), neueste zuerst."""
    known = {normalize_url(p.url) for p in new}
    merged = [*new, *(p for p in earlier if normalize_url(p.url) not in known)]
    merged.sort(key=lambda i: i.published, reverse=True)
    return merged


def csp_hash(value: str) -> Markup:
    digest = base64.b64encode(hashlib.sha256(str(value).encode("utf-8")).digest()).decode("ascii")
    return Markup(f"'sha256-{digest}'")


def _plural(forms: tuple[str, str], n: int) -> str:
    return (forms[0] if n == 1 else forms[1]).format(n=n)


def _long_date(local: datetime, lang: str) -> str:
    ui = UI[lang]
    weekday, month = ui["weekdays"][local.weekday()], ui["months"][local.month - 1]
    if lang == "de":
        return f"{weekday}, {local.day}. {month} {local.year}"
    return f"{weekday}, {month} {local.day}, {local.year}"


def _stamp(local: datetime, lang: str) -> str:
    if lang == "de":
        return f"Stand {local:%d.%m.%Y}, {local:%H:%M} Uhr"
    return f"Updated {UI['en']['months'][local.month - 1][:3]} {local.day}, {local.year}, {local:%H:%M}"


def _short(local: datetime, lang: str) -> str:
    weekday = UI[lang]["weekdays_short"][local.weekday()]
    if lang == "de":
        return f"{weekday} {local:%d.%m.} · {local:%H:%M}"
    return f"{weekday} {UI['en']['months'][local.month - 1][:3]} {local.day} · {local:%H:%M}"


def _item_view(
    item: BriefingItem, tz: ZoneInfo, lang: str, badge: ThreadBadge | None = None, *,
    primary_domains: Sequence[str] = (), topic_href: str = "",
) -> dict:
    thread = ""
    if badge:
        since = (f"{badge.first_seen:%d.%m.%Y}" if lang == "de"
                 else f"{UI['en']['months'][badge.first_seen.month - 1][:3]} {badge.first_seen.day}, {badge.first_seen.year}")
        thread = UI[lang]["thread"].format(title=badge.title, since=since, count=_plural(UI[lang]["count"], badge.count))
    return {
        "title": item.title,
        "url": item.url,
        "source": item.source,
        "summary": item.summary,
        "key": item.key,
        "category": item.category,
        "iso": item.published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "when": _short(item.published.astimezone(tz), lang),
        "top": item.score >= 9,
        "thread": thread,
        "thread_href": topic_href if thread and topic_href else "",
        "primary": bool(primary_domains) and is_primary(item.url, primary_domains),
        "tags": list(item.tags),
        "others": [],
        "cluster_head": "",
    }


def cluster_items(items: Sequence[BriefingItem]) -> list[list[BriefingItem]]:
    """Meldungen desselben Strangs als eine Gruppe; Reihenfolge wie items, die erste Meldung führt."""
    groups: list[list[BriefingItem]] = []
    by_thread: dict[str, list[BriefingItem]] = {}
    for item in items:
        if item.thread_id and item.thread_id in by_thread:
            by_thread[item.thread_id].append(item)
            continue
        group = [item]
        if item.thread_id:
            by_thread[item.thread_id] = group
        groups.append(group)
    return groups


def cluster_head(members: Sequence[BriefingItem], lang: str) -> str:
    sources = len({m.source for m in members})
    if sources >= 2:
        return UI[lang]["cluster"].format(n=sources)
    return UI[lang]["cluster_same"].format(n=len(members))


def _podcast_view(
    item: PodcastItem, tz: ZoneInfo, lang: str, badge: ThreadBadge | None = None, *, topic_href: str = ""
) -> dict:
    duration = UI[lang]["minutes"].format(n=item.duration_minutes) if item.duration_minutes else ""
    thread = ""
    if badge:
        since = (f"{badge.first_seen:%d.%m.%Y}" if lang == "de"
                 else f"{UI['en']['months'][badge.first_seen.month - 1][:3]} {badge.first_seen.day}, {badge.first_seen.year}")
        thread = UI[lang]["thread"].format(title=badge.title, since=since, count=_plural(UI[lang]["count"], badge.count))
    return {
        "title": item.title,
        "url": item.url,
        "show": item.show,
        "summary": item.summary,
        "points": list(item.key_points),
        "duration": duration,
        "iso": item.published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "when": _short(item.published.astimezone(tz), lang),
        "top": item.score >= 9,
        "thread": thread,
        "thread_href": topic_href if thread and topic_href else "",
    }


def version_for(generated_at: datetime) -> str:
    return generated_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _audio_view(audio: AudioEpisode, lang: str, audio_lang: str) -> dict:
    minutes = max(1, round(audio.seconds / 60))
    heads = {"deepdive": "🔎 " + UI[lang]["deepdive"], "weekly": "🗓 " + UI[lang]["weekly"]}
    # Zeitmarken nur, wenn die Folge welche trägt (ältere Transkripte haben keine).
    timed = any(t.start_seconds > 0 for t in audio.turns)
    return {
        "kind": audio.kind,
        "head": heads.get(audio.kind, "▶ " + UI[lang]["listen"]),
        "src": audio.filename,
        "title": audio.title,
        "duration": UI[lang]["minutes"].format(n=minutes),
        "note": UI[lang]["listen_note"].format(language=UI[lang]["language_names"][audio_lang]),
        "timed": timed,
        "turns": [{"speaker": t.speaker, "text": t.text, "start": max(0, t.start_seconds),
                   "time_label": time_label(t.start_seconds)} for t in audio.turns],
    }


MIN_CARDS_FOR_HIGHLIGHTS = 6
MAX_HIGHLIGHTS = 3
HIGHLIGHT_SCORE = 8
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def first_sentence(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    sentence = _SENTENCE_END.split(text, maxsplit=1)[0] if text else ""
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rsplit(" ", 1)[0] + "…"


def pick_highlights(leads: Sequence[BriefingItem]) -> list[BriefingItem]:
    """Bis zu 3 Kartenköpfe: Score ≥ 8 bevorzugt, sonst nach Score; höchstens einer je Strang."""
    if len(leads) < MIN_CARDS_FOR_HIGHLIGHTS:
        return []
    ranked = sorted((i for i in leads if i.key), key=lambda i: (i.score >= HIGHLIGHT_SCORE, i.score, i.published),
                    reverse=True)
    picked: list[BriefingItem] = []
    threads: set[str] = set()
    for item in ranked:
        if item.thread_id and item.thread_id in threads:
            continue
        if item.thread_id:
            threads.add(item.thread_id)
        picked.append(item)
        if len(picked) == MAX_HIGHLIGHTS:
            break
    return picked


def _highlight_view(item: BriefingItem) -> dict:
    return {"title": item.title, "key": item.key, "href": f"#item-{item.key}", "source": item.source,
            "category": item.category, "lead": first_sentence(item.summary)}


def _manifest(cfg: Config) -> dict:
    # Relative URLs: die Seite liegt als Project Site unter /<repo>/.
    return {
        "id": "./",
        "name": cfg.site.title,
        "short_name": cfg.site.short_name,
        "description": cfg.site.description,
        "lang": cfg.language,
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "background_color": "#f5f6fa",
        "theme_color": "#f5f6fa",
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
    }


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def make_env(template_dir: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["csp_hash"] = csp_hash
    return env


def render_site(
    cfg: Config,
    items: list[BriefingItem],
    info: RunInfo,
    *,
    out_dir: Path,
    template_dir: Path,
    static_dir: Path,
    podcasts: list[PodcastItem] | None = None,
    audio: AudioEpisode | None = None,
    threads: dict[str, ThreadBadge] | None = None,
    deepdives: list[AudioEpisode] | None = None,
    keep_files: set[str] | None = None,
    feed_url: str | None = None,
    article_feed_files: Sequence[str] = (),
    links: list[dict[str, str]] | None = None,
    topic_ids: set[str] | None = None,
    feedback_issue_url: str | None = None,
    weekly_audio: AudioEpisode | None = None,
) -> str:
    """Schreibt index.html, version.json, Manifest, statische Dateien (inkl. sw.js) und ggf. MP3s. Rückgabe: Version.

    keep_files: Folgen-Dateien aus dem Episodenarchiv, die in out_dir bleiben; alle anderen werden entfernt.
    links: zusätzliche Navigation (Archiv, Wochenrückblick, Status); topic_ids: Stränge mit eigener Themenseite.
    article_feed_files: Atom-Dateien, die der Lauf mit dieser Ausgabe veröffentlicht.
    weekly_audio: heute erzeugte Wochenrückblick-Folge (Player oben, Datei nach out_dir).
    """
    podcasts = podcasts or []
    deepdives = deepdives or []
    episodes = ([audio] if audio else []) + deepdives + ([weekly_audio] if weekly_audio else [])
    threads = threads or {}
    topic_ids = topic_ids or set()
    lang = cfg.language
    ui = UI[lang]
    tz = ZoneInfo(cfg.site.timezone)
    generated_utc = info.generated_at.astimezone(timezone.utc)
    version = version_for(generated_utc)
    local_now = generated_utc.astimezone(tz)
    primary = cfg.quality.primary_domains if cfg.quality.primary_badge else ()

    def view(item: BriefingItem) -> dict:
        tid = item.thread_id or ""
        return _item_view(item, tz, lang, threads.get(tid), primary_domains=primary,
                          topic_href=f"thema/{tid}.html" if tid in topic_ids else "")

    cards = cluster_items(items) if cfg.cluster.enabled else [[i] for i in items]
    groups = []
    leads: list[BriefingItem] = []
    for index, name in enumerate(cfg.categories, start=1):
        members = [c for c in cards if c[0].category == name]
        if members:
            entries = []
            for lead, *others in members:
                leads.append(lead)
                entry = view(lead)
                if others:
                    entry["others"] = [view(o) for o in others]
                    entry["cluster_head"] = cluster_head([lead, *others], lang)
                entries.append(entry)
            groups.append({
                "anchor": f"k{index}", "name": name, "entries": entries, "count": sum(len(c) for c in members),
            })

    items_line = _plural(ui["count"], len(items))
    if items:
        items_line += " " + _plural(ui["sources"], len({i.source for i in items}))
    if podcasts:
        items_line += " · " + _plural(ui["episodes"], len(podcasts))
    models = ", ".join(dict.fromkeys(info.models))

    env = make_env(template_dir)
    html = env.get_template("index.html.j2").render(
        lang=lang,
        ui=ui,
        site=cfg.site,
        version=version,
        date_long=_long_date(local_now, lang),
        stamp=_stamp(local_now, lang),
        items_line=items_line,
        groups=groups,
        highlights=[_highlight_view(i) for i in pick_highlights(leads)],
        top_count=sum(1 for g in groups for e in g["entries"] if e["top"]),
        podcasts=[
            _podcast_view(
                p, tz, lang, threads.get(p.thread_id or ""),
                topic_href=f"thema/{p.thread_id}.html" if (p.thread_id or "") in topic_ids else "",
            )
            for p in podcasts
        ],
        players=[_audio_view(a, lang, cfg.audio.language) for a in episodes],
        feed_url=feed_url,
        article_feed_links=[
            {"href": filename, "label": label}
            for filename, label in zip(article_feed_files, (ui["news_feed"], ui["top_feed"]))
        ],
        notes=info.notes,
        empty_text=ui["empty"].format(min=cfg.filter.min_score),
        ai_note=ui["ai_note"].format(models=models) if models else "",
        stats=ui["stats"].format(
            checked=info.checked, ok=info.feeds_total - len(info.feeds_failed), total=info.feeds_total
        ),
        failed=info.feeds_failed,
        dry_run=info.dry_run,
        links=links or [],
        feedback=cfg.feedback.enabled,
        feedback_issue_url=feedback_issue_url or "",
        today=local_now.date().isoformat(),
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    _write(out_dir / "index.html", html)
    version_doc = {
        "version": version,
        "generated_at": generated_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_local": local_now.isoformat(timespec="seconds"),
        "items": len(items),
        "podcasts": len(podcasts),
        "audio_seconds": audio.seconds if audio else 0,
        "deepdives": len(deepdives),
    }
    _write(out_dir / "version.json", json.dumps(version_doc) + "\n")
    _write(out_dir / "manifest.webmanifest", json.dumps(_manifest(cfg), ensure_ascii=False, indent=2) + "\n")
    keep = (keep_files or set()) | {
        name for e in episodes for name in (e.filename, e.filename.removesuffix(".mp3") + ".txt")
    }
    for old in out_dir.iterdir():
        if old.is_file() and EPISODE_FILE.match(old.name) and old.name not in keep:
            old.unlink()
    for episode in episodes:
        # Dateiname mit Version: umgeht den 10-Minuten-Cache von GitHub Pages. Ohne Daten: Folge eines früheren
        # Laufs von heute, die Datei liegt bereits in out_dir (keep_files).
        if episode.data:
            (out_dir / episode.filename).write_bytes(episode.data)
    for asset in sorted(static_dir.iterdir()):
        if asset.is_file():
            shutil.copy2(asset, out_dir / asset.name)
    return version

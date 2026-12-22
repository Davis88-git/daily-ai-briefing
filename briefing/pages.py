"""Statische Zusatzseiten ohne LLM – bei jedem Lauf komplett neu aus data/*.json (dist/ ist flüchtig).

archiv/<YYYY-MM-DD>.html und archiv/index.html (clientseitige Suche über search-index.json),
thema/<id>.html (Timeline eines Strangs), woche/<YYYY-Www>.html (Wochenrückblick), status.html (Betrieb).
Alle Texte laufen durch Jinja2-Autoescaping; Links nur http(s).
"""

from __future__ import annotations

import itertools
import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .archive import ArchiveStore
from .config import Config
from .feeds import truncate
from .metrics import daily_series, feed_outages, real_runs, sparkline
from .podcast_feed import resolve_base_url
from .quality import is_primary
from .render import UI, _long_date, _plural, _stamp, make_env
from .weekly import safe_url, week_label

ARCHIVE_DIR, TOPIC_DIR, WEEK_DIR = "archiv", "thema", "woche"
SEARCH_FILE = "search-index.json"
STATUS_FILE = "status.html"
SEARCH_VERSION = 1
MAX_TOPICS_ON_INDEX = 60
MAX_STATUS_ROWS = 30
THREAD_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
WEEK_FILE = re.compile(r"^\d{4}-W\d{2}\.html$")
DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.html$")
TOPIC_FILE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}\.html$")

PAGE_UI = {
    "de": {
        "back": "← Aktuelles Briefing",
        "prev_day": "← Vortag ({label})",
        "archive": "🗂 Archiv & Suche",
        "archive_title": "Archiv",
        "search": "Suche im Archiv",
        "search_placeholder": "Titel, Quelle, Kategorie, Thema …",
        "search_hits": "{n} Treffer",
        "search_capped": "{n} Treffer, die ersten {max} angezeigt",
        "search_empty": "Keine Treffer.",
        "search_error": "Suchindex nicht verfügbar.",
        "filter_categories": "Kategorien",
        "filter_tags": "Tags",
        "filter_reset": "Filter zurücksetzen",
        "days": "Tage",
        "topics": "Themenstränge",
        "radar": "Themenradar · 30 Tage",
        "distribution": "Kategorien · 30 Tage",
        "radar_counts": "{recent} / {month} · 7d / 30d",
        "weeks": "Wochenrückblicke",
        "weekly": "🗓 Wochenrückblick {label}",
        "weekly_title": "Wochenrückblick {label}",
        "themes": "Themen der Woche",
        "developments": "Entwicklungslinien",
        "takeaways": "Takeaways",
        "weekly_note": "Texte KI-generiert ({model}) aus den Meldungen der Woche; Titel und Links stammen aus den Quellen. "
                       "Angaben bitte in der Originalquelle prüfen.",
        "topic_meta": "seit {since} · {count} · zuletzt {last}",
        "topic_link": "Themenstrang",
        "status": "📊 Status",
        "status_title": "Betriebsübersicht",
        "status_note": "Kennzahlen je Lauf aus data/metrics.json (rollierend {days} Tage); Testläufe sind markiert.",
        "warnings": "Warnungen",
        "no_warnings": "Keine Warnungen.",
        "outages": "Feeds mit Ausfall in Folge",
        "runs": "Letzte Läufe",
        "no_runs": "Noch keine Läufe erfasst.",
        "series": {"requests": "Text-Requests/Tag", "tts_requests": "TTS-Requests/Tag", "items": "Meldungen",
                   "candidates": "Neue Kandidaten", "audio": "Audio-Minuten/Tag", "failed": "Feed-Ausfälle"},
        "columns": ("Lauf", "Text", "TTS", "Quellen", "Kand.", "Bewertet", "Meld.", "Audio", "Skript Ist/Ziel (Wörter)",
                    "Deep Dive", "Modelle", "Ausfälle"),
        "kinds": {"briefing": "Briefing", "deepdive": "Deep Dive"},
        "retries": "{n}× nachgebessert",
        "deepdive_ok": "erzeugt",
        "dry_run": "Testlauf",
        "transcript": "Transkript",
        "page_stamp": "Erzeugt: {stamp}",
    },
    "en": {
        "back": "← Current briefing",
        "prev_day": "← Previous ({label})",
        "archive": "🗂 Archive & search",
        "archive_title": "Archive",
        "search": "Search the archive",
        "search_placeholder": "Title, source, category, topic …",
        "search_hits": "{n} results",
        "search_capped": "{n} results, showing the first {max}",
        "search_empty": "No results.",
        "search_error": "Search index unavailable.",
        "filter_categories": "Categories",
        "filter_tags": "Tags",
        "filter_reset": "Reset filters",
        "days": "Days",
        "topics": "Story threads",
        "radar": "Topic radar · 30 days",
        "distribution": "Categories · 30 days",
        "radar_counts": "{recent} / {month} · 7d / 30d",
        "weeks": "Weekly reviews",
        "weekly": "🗓 Weekly review {label}",
        "weekly_title": "Weekly review {label}",
        "themes": "Topics of the week",
        "developments": "Developments",
        "takeaways": "Takeaways",
        "weekly_note": "Text AI-generated ({model}) from the week's stories; titles and links come from the sources. "
                       "Please verify details in the original source.",
        "topic_meta": "since {since} · {count} · last {last}",
        "topic_link": "Story thread",
        "status": "📊 Status",
        "status_title": "Operations",
        "status_note": "Per-run metrics from data/metrics.json (rolling {days} days); dry runs are marked.",
        "warnings": "Warnings",
        "no_warnings": "No warnings.",
        "outages": "Feeds failing in a row",
        "runs": "Recent runs",
        "no_runs": "No runs recorded yet.",
        "series": {"requests": "Text requests/day", "tts_requests": "TTS requests/day", "items": "Stories",
                   "candidates": "New candidates", "audio": "Audio minutes/day", "failed": "Feed failures"},
        "columns": ("Run", "Text", "TTS", "Sources", "Cand.", "Checked", "Stories", "Audio", "Script actual/target (words)",
                    "Deep dive", "Models", "Failures"),
        "kinds": {"briefing": "Briefing", "deepdive": "Deep dive"},
        "retries": "{n}× expanded",
        "deepdive_ok": "created",
        "dry_run": "dry run",
        "transcript": "Transcript",
        "page_stamp": "Generated: {stamp}",
    },
}


def _int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def short_date(value: date, lang: str) -> str:
    if lang == "de":
        return f"{value:%d.%m.%Y}"
    return f"{UI['en']['months'][value.month - 1][:3]} {value.day}, {value.year}"


def topic_ids(archive: ArchiveStore, limit: int) -> set[str]:
    """Stränge mit eigener Themenseite: gültige ID, mindestens zwei Meldungen, die zuletzt aktualisierten limit."""
    threads = [t for t in archive.threads.values() if THREAD_ID.match(t.id) and len(t.timeline) >= 2]
    threads.sort(key=lambda t: (t.last_updated, len(t.timeline), t.id), reverse=True)
    return {t.id for t in threads[:limit]}


def issue_url(cfg: Config) -> str | None:
    """Neues GitHub-Issue im eigenen Repo: feedback.repo, sonst aus <owner>.github.io/<repo>/ abgeleitet."""
    repo = cfg.feedback.repo
    if not repo:
        base = resolve_base_url(cfg)
        parts = urlsplit(base or "")
        host = (parts.hostname or "").lower()
        if not host.endswith(".github.io"):
            return None
        owner = host.removesuffix(".github.io")
        segment = parts.path.strip("/").split("/", 1)[0]
        repo = f"{owner}/{segment or host}"
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", repo):
        return None
    return f"https://github.com/{repo}/issues/new"


def nav_links(
    cfg: Config, *, archive: bool, week: str | None, status: bool, root: str = "", prev_day: str | None = None,
) -> list[dict[str, str]]:
    ui = PAGE_UI[cfg.language]
    links = []
    if archive and prev_day and DAY_FILE.match(f"{prev_day}.html"):
        day = date.fromisoformat(prev_day)
        label = (f"{day:%d.%m.}" if cfg.language == "de"
                 else f"{UI['en']['months'][day.month - 1][:3]} {day.day}")
        links.append({"href": f"{root}{ARCHIVE_DIR}/{prev_day}.html", "label": ui["prev_day"].format(label=label)})
    if archive:
        links.append({"href": f"{root}{ARCHIVE_DIR}/index.html", "label": ui["archive"]})
    if week:
        links.append({"href": f"{root}{WEEK_DIR}/{week}.html", "label": ui["weekly"].format(label=week_label(week, cfg.language))})
    if status:
        links.append({"href": f"{root}{STATUS_FILE}", "label": ui["status"]})
    return links


def _search_rows(archive: ArchiveStore, cfg: Config, topics: set[str]) -> Iterator[dict]:
    for day in sorted(archive.days, reverse=True):
        for entry in sorted(archive.days[day], key=lambda e: -_int(e.get("score"))):
            url = safe_url(entry.get("url"))
            if not url:
                continue
            row: dict[str, object] = {
                "d": day, "t": str(entry.get("title") or ""), "u": url,
                "s": str(entry.get("source") or ""), "c": str(entry.get("category") or ""),
            }
            if cfg.pages.summary_chars:
                row["z"] = truncate(" ".join(str(entry.get("summary") or "").split()), cfg.pages.summary_chars)
            if (thread_id := str(entry.get("thread_id") or "")) in topics:
                row["th"] = thread_id
            tags = [str(t).strip() for t in entry.get("tags") or [] if str(t).strip()]
            if tags:
                row["g"] = tags
            yield row


def build_search_index(archive: ArchiveStore, cfg: Config, topics: set[str]) -> str:
    """Neueste max_index_items Meldungen; < > & als Unicode-Escape (sicher auch bei falschem Content-Type)."""
    rows = list(itertools.islice(_search_rows(archive, cfg, topics), cfg.pages.max_index_items))
    text = json.dumps({"version": SEARCH_VERSION, "items": rows}, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") + "\n"


class _Writer:
    def __init__(self, cfg: Config, out_dir: Path, template_dir: Path, now: datetime) -> None:
        self.cfg, self.out_dir, self.lang = cfg, out_dir, cfg.language
        self.env = make_env(template_dir)
        self.local = now.astimezone(ZoneInfo(cfg.site.timezone))

    def write(self, relative: str, template: str, *, scripts: Sequence[str] = (), copy_mode: str = "", **context) -> None:
        root = "../" * relative.count("/")
        ui = {**UI[self.lang], **PAGE_UI[self.lang]}
        html = self.env.get_template(template).render(
            lang=self.lang, ui=ui, site=self.cfg.site, root=root, scripts=scripts, copy_mode=copy_mode,
            stamp=ui["page_stamp"].format(stamp=_stamp(self.local, self.lang)), **context,
        )
        path = self.out_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8", newline="\n")


def _prune_dir(directory: Path, pattern: re.Pattern[str], keep: set[str]) -> None:
    if directory.is_dir():
        for old in directory.iterdir():
            if old.is_file() and pattern.match(old.name) and old.name not in keep:
                old.unlink()


def _topic_radar(archive: ArchiveStore, topics: set[str], today: date) -> dict:
    days = [(today - timedelta(days=offset)).isoformat() for offset in range(29, -1, -1)]
    ranked = []
    for thread_id in topics:
        thread = archive.threads[thread_id]
        counts = Counter(e.date for e in thread.timeline)
        series = [counts[day] for day in days]
        if month := sum(series):
            recent = sum(series[-7:])
            rank = (-recent, -month, -date.fromisoformat(thread.last_updated).toordinal(), thread_id)
            ranked.append((rank, thread, series, recent, month))
    ranked.sort(key=lambda row: row[0])
    categories = Counter(str(e.get("category") or "–") for day in days for e in archive.days.get(day, ()))
    max_count = max(categories.values(), default=1)
    return {
        "threads": [
            {"href": f"../{TOPIC_DIR}/{thread.id}.html", "title": thread.title, "points": sparkline(series),
             "recent_count": recent, "month_count": month}
            for _, thread, series, recent, month in ranked[:6]
        ],
        "categories": [
            {"name": name, "count": count, "bar_width": max(1, round(160 * count / max_count))}
            for name, count in sorted(categories.items(), key=lambda row: (-row[1], row[0]))
        ],
    }


def render_archive(
    cfg: Config, archive: ArchiveStore, *, out_dir: Path, template_dir: Path, now: datetime,
    weeks: Sequence[dict] = (),
) -> set[str]:
    """Tagesseiten, Archivindex, Suchindex und Themenseiten. Rückgabe: Stränge mit Themenseite."""
    lang, writer = cfg.language, _Writer(cfg, out_dir, template_dir, now)
    topics = topic_ids(archive, cfg.pages.max_topic_pages) if cfg.pages.topic_pages else set()
    primary = cfg.quality.primary_domains if cfg.quality.primary_badge else ()
    order = {name: n for n, name in enumerate(cfg.categories)}
    days = sorted(set(archive.days) | {d for d, ps in archive.podcasts.items() if ps})
    day_set = set(days)

    def entry_view(entry: dict, root: str) -> dict | None:
        url = safe_url(entry.get("url"))
        if not url:
            return None
        thread = archive.threads.get(str(entry.get("thread_id") or ""))
        return {
            "title": str(entry.get("title") or url), "url": url, "source": str(entry.get("source") or ""),
            "summary": str(entry.get("summary") or ""), "top": _int(entry.get("score")) >= 9,
            "primary": bool(primary) and is_primary(url, primary),
            "tags": [str(t).strip() for t in entry.get("tags") or [] if str(t).strip()],
            "thread": thread.title if thread else "",
            "thread_href": f"{root}{TOPIC_DIR}/{thread.id}.html" if thread and thread.id in topics else "",
        }

    def podcast_view(entry: dict, root: str) -> dict | None:
        url = safe_url(entry.get("url"))
        if not url:
            return None
        thread = archive.threads.get(str(entry.get("thread_id") or ""))
        duration = _int(entry.get("duration"))
        return {
            "title": str(entry.get("title") or url), "url": url, "show": str(entry.get("show") or ""),
            "summary": str(entry.get("summary") or ""),
            "points": [str(p) for p in entry.get("points") or [] if str(p).strip()],
            "duration": UI[lang]["minutes"].format(n=duration) if duration else "",
            "thread": thread.title if thread else "",
            "thread_href": f"{root}{TOPIC_DIR}/{thread.id}.html" if thread and thread.id in topics else "",
        }

    written: set[str] = set()
    for n, day in enumerate(days):
        entries = sorted(
            archive.days.get(day, []),
            key=lambda e: (order.get(str(e.get("category")), len(order)), -_int(e.get("score"))),
        )
        groups: dict[str, list[dict]] = {}
        for entry in entries:
            if (view := entry_view(entry, "../")) is not None:
                groups.setdefault(str(entry.get("category") or "–"), []).append(view)
        day_podcasts = [v for e in archive.podcasts.get(day, []) if (v := podcast_view(e, "../")) is not None]
        when = date.fromisoformat(day)
        subtitle = _plural(UI[lang]["count"], sum(len(g) for g in groups.values()))
        if day_podcasts:
            subtitle += " · " + _plural(UI[lang]["episodes"], len(day_podcasts))
        writer.write(
            f"{ARCHIVE_DIR}/{day}.html", "archive_day.html.j2",
            title=_long_date(when, lang), heading=_long_date(when, lang),
            subtitle=subtitle,
            groups=[{"name": name, "entries": members} for name, members in groups.items()],
            podcasts=day_podcasts,
            archive_href="index.html",
            prev={"href": f"{days[n - 1]}.html", "label": short_date(date.fromisoformat(days[n - 1]), lang)} if n else None,
            next={"href": f"{days[n + 1]}.html", "label": short_date(date.fromisoformat(days[n + 1]), lang)}
            if n + 1 < len(days) else None,
        )
        written.add(f"{day}.html")

    threads = sorted((archive.threads[t] for t in topics), key=lambda t: (t.last_updated, len(t.timeline)), reverse=True)
    writer.write(
        f"{ARCHIVE_DIR}/index.html", "archive_index.html.j2",
        title=PAGE_UI[lang]["archive_title"], heading=PAGE_UI[lang]["archive_title"],
        subtitle=_plural(UI[lang]["count"], sum(len(archive.days.get(d, [])) for d in days)),
        search=cfg.pages.search,
        scripts=("search.js",) if cfg.pages.search else (),
        radar=_topic_radar(archive, topics, writer.local.date()) if days else None,
        days=[{"href": f"{d}.html", "label": _long_date(date.fromisoformat(d), lang),
               "count": _plural(UI[lang]["count"], len(archive.days.get(d, [])))} for d in reversed(days)],
        topics=[{"href": f"../{TOPIC_DIR}/{t.id}.html", "title": t.title, "meta": _topic_meta(t, lang)}
                for t in threads[:MAX_TOPICS_ON_INDEX]],
        weeks=[{"href": f"../{WEEK_DIR}/{w['week']}.html", "label": week_label(w["week"], lang),
                "range": _range(w, lang)} for w in weeks],
    )
    written.add("index.html")
    _prune_dir(out_dir / ARCHIVE_DIR, DAY_FILE, written)

    search_path = out_dir / SEARCH_FILE
    if cfg.pages.search:
        search_path.write_text(build_search_index(archive, cfg, topics), encoding="utf-8", newline="\n")
    elif search_path.exists():
        search_path.unlink()

    summaries = archive._summaries()
    for thread_id in topics:
        thread = archive.threads[thread_id]
        timeline = [
            {"date": short_date(date.fromisoformat(e.date), lang), "url": safe_url(e.url), "headline": e.headline,
             "source": e.source, "point": summaries.get((e.date, e.key), ""),
             "day_href": f"../{ARCHIVE_DIR}/{e.date}.html" if e.date in day_set else ""}
            for e in thread.timeline
        ]
        writer.write(
            f"{TOPIC_DIR}/{thread_id}.html", "topic.html.j2",
            title=thread.title, heading=thread.title, subtitle=_topic_meta(thread, lang),
            status=thread.status, timeline=timeline, archive_href=f"../{ARCHIVE_DIR}/index.html",
            scripts=("copy-md.js",), copy_mode="topic",
        )
    _prune_dir(out_dir / TOPIC_DIR, TOPIC_FILE, {f"{t}.html" for t in topics})
    return topics


def _topic_meta(thread, lang: str) -> str:
    return PAGE_UI[lang]["topic_meta"].format(
        since=short_date(date.fromisoformat(thread.first_seen), lang),
        count=_plural(UI[lang]["count"], len(thread.timeline)),
        last=short_date(date.fromisoformat(thread.last_updated), lang),
    )


def _range(review: dict, lang: str) -> str:
    return f"{short_date(date.fromisoformat(review['start']), lang)} – {short_date(date.fromisoformat(review['end']), lang)}"


def render_weekly(
    cfg: Config, weeks: Sequence[dict], *, out_dir: Path, template_dir: Path, now: datetime,
    available: set[str] = frozenset(), topics: set[str] = frozenset(),
) -> None:
    """Eine Seite je gespeichertem Rückblick (neueste zuerst in weeks). available: Folgen-Dateien in out_dir."""
    lang, ui, writer = cfg.language, PAGE_UI[cfg.language], _Writer(cfg, out_dir, template_dir, now)
    ordered = sorted(weeks, key=lambda w: w["week"])

    def links(raw: Sequence[dict]) -> list[dict]:
        result = []
        for link in raw:
            if url := safe_url(link.get("url")):
                try:
                    when = short_date(date.fromisoformat(link.get("date") or ""), lang)
                except ValueError:
                    when = ""
                result.append({**link, "url": url, "date": when})
        return result

    for n, review in enumerate(ordered):
        label = week_label(review["week"], lang)
        episode = review.get("episode") or ""
        transcript = episode.removesuffix(".mp3") + ".txt" if episode else ""
        writer.write(
            f"{WEEK_DIR}/{review['week']}.html", "weekly.html.j2",
            title=ui["weekly_title"].format(label=label), heading=ui["weekly_title"].format(label=label),
            subtitle=_range(review, lang), intro=review.get("intro") or "",
            themes=[{**t, "links": links(t["links"])} for t in review["themes"]],
            developments=[{**d, "timeline": links(d["timeline"]),
                           "href": f"../{TOPIC_DIR}/{d['thread_id']}.html" if d["thread_id"] in topics else ""}
                          for d in review["developments"]],
            takeaways=review["takeaways"],
            audio=f"../{episode}" if episode in available else "",
            transcript=f"../{transcript}" if transcript in available else "",
            note=ui["weekly_note"].format(model=review.get("model") or "–"),
            prev={"href": f"{ordered[n - 1]['week']}.html", "label": week_label(ordered[n - 1]["week"], lang)} if n else None,
            next={"href": f"{ordered[n + 1]['week']}.html", "label": week_label(ordered[n + 1]["week"], lang)}
            if n + 1 < len(ordered) else None,
            archive_href=f"../{ARCHIVE_DIR}/index.html" if cfg.pages.enabled else "",
            scripts=("copy-md.js",), copy_mode="weekly",
        )
    _prune_dir(out_dir / WEEK_DIR, WEEK_FILE, {f"{w['week']}.html" for w in ordered})


def _length_cell(run: dict, ui: dict) -> str:
    """„Briefing 1170/1200 (1× nachgebessert) · Deep Dive 2100/1800“ aus metrics.json (ältere Läufe: leer)."""
    words, targets, retries = (run.get(name) or {} for name in ("script_words", "target_words", "length_retries"))
    parts = []
    for kind, label in ui["kinds"].items():
        if kind in targets:
            extra = f" ({ui['retries'].format(n=retries[kind])})" if retries.get(kind) else ""
            parts.append(f"{label} {words.get(kind, 0)}/{targets[kind]}{extra}")
    return " · ".join(parts)


def _deepdive_cell(run: dict, ui: dict) -> str:
    if "deepdive" in (run.get("target_words") or {}):
        return ui["deepdive_ok"]
    return run.get("deepdive_skipped_reason") or ""


def render_status(
    cfg: Config, runs: Sequence[dict], warnings: Sequence[str], *, out_dir: Path, template_dir: Path, now: datetime,
) -> None:
    lang, ui = cfg.language, PAGE_UI[cfg.language]
    tz = ZoneInfo(cfg.site.timezone)
    real = real_runs(runs)
    failed_per_day: dict[str, int] = {}
    for run in real:
        failed_per_day[run["date"]] = len(run["failed_feeds"])
    raw_series = {
        "requests": daily_series(real, "requests", total=True),
        "tts_requests": daily_series(real, "tts_requests", total=True),
        "items": daily_series(real, "items", total=False),
        "candidates": daily_series(real, "candidates", total=False),
        "audio": [(d, round(v / 60)) for d, v in daily_series(real, "tts_seconds", total=True)],
        "failed": sorted(failed_per_day.items()),
    }
    series = [
        {"label": ui["series"][name], "points": sparkline([v for _, v in values]),
         "last": values[-1][1] if values else 0, "max": max((v for _, v in values), default=0),
         "since": short_date(date.fromisoformat(values[0][0]), lang) if values else ""}
        for name, values in raw_series.items()
    ]
    rows = []
    for run in sorted(runs, key=lambda r: r["at"], reverse=True)[:MAX_STATUS_ROWS]:
        local = datetime.fromisoformat(run["at"].replace("Z", "+00:00")).astimezone(tz)
        rows.append({
            "when": f"{short_date(local.date(), lang)} {local:%H:%M}", "dry_run": bool(run.get("dry_run")),
            "requests": run["requests"], "tts": run["tts_requests"],
            "feeds": f"{run['feeds'] - len(run['failed_feeds'])}/{run['feeds']}", "candidates": run["candidates"],
            "checked": run["checked"], "stories": run["items"], "audio": f"{run['tts_seconds'] // 60}:{run['tts_seconds'] % 60:02d}",
            "length": _length_cell(run, ui), "deepdive": _deepdive_cell(run, ui),
            "models": ", ".join(run["models"]), "failed": ", ".join(run["failed_feeds"]),
        })
    outages = sorted(feed_outages(real, cfg.metrics.feed_outage_days).items())
    writer = _Writer(cfg, out_dir, template_dir, now)
    writer.write(
        STATUS_FILE, "status.html.j2", title=ui["status_title"], heading=ui["status_title"],
        subtitle=ui["status_note"].format(days=cfg.metrics.retention_days), warnings=list(warnings),
        series=series if real else [], rows=rows, outages=outages,
        archive_href=f"{ARCHIVE_DIR}/index.html" if cfg.pages.enabled else "",
    )

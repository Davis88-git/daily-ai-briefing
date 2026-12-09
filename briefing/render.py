from __future__ import annotations

import base64
import hashlib
import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from .audio import AudioEpisode
from .config import Config
from .feeds import Article, normalize_url
from .llm import Assessment, EpisodeDigest
from .podcasts import Episode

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
        PodcastItem(e.title, e.url, e.show, e.published, e.duration_minutes, d.relevance_score, d.summary, d.key_points)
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
    items = [
        BriefingItem(a.title, a.url, a.source, a.published, v.category, v.relevance_score, v.summary)
        for a in candidates
        if (v := assessments.get(a.key)) is not None and v.relevance_score >= cfg.filter.min_score
    ]
    items.sort(key=lambda i: (i.score, i.published), reverse=True)
    per_source: dict[str, int] = {}
    selected: list[BriefingItem] = []
    for item in items:
        if per_source.get(item.source, 0) < cfg.filter.max_items_per_source:
            per_source[item.source] = per_source.get(item.source, 0) + 1
            selected.append(item)
    return selected[: cfg.filter.max_items_on_page]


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


def _item_view(item: BriefingItem, tz: ZoneInfo, lang: str) -> dict:
    return {
        "title": item.title,
        "url": item.url,
        "source": item.source,
        "summary": item.summary,
        "iso": item.published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "when": _short(item.published.astimezone(tz), lang),
        "top": item.score >= 9,
    }


def _podcast_view(item: PodcastItem, tz: ZoneInfo, lang: str) -> dict:
    duration = UI[lang]["minutes"].format(n=item.duration_minutes) if item.duration_minutes else ""
    return {
        "title": item.title,
        "url": item.url,
        "show": item.show,
        "summary": item.summary,
        "points": list(item.key_points),
        "duration": duration,
        "iso": item.published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "when": _short(item.published.astimezone(tz), lang),
    }


def version_for(generated_at: datetime) -> str:
    return generated_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _audio_view(audio: AudioEpisode, lang: str, audio_lang: str) -> dict:
    minutes = max(1, round(audio.seconds / 60))
    return {
        "src": audio.filename,
        "title": audio.title,
        "duration": UI[lang]["minutes"].format(n=minutes),
        "note": UI[lang]["listen_note"].format(language=UI[lang]["language_names"][audio_lang]),
        "turns": [{"speaker": t.speaker, "text": t.text} for t in audio.turns],
    }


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
) -> str:
    """Schreibt index.html, version.json, Manifest, Icons und ggf. MP3 nach out_dir. Rückgabe: Version."""
    podcasts = podcasts or []
    lang = cfg.language
    ui = UI[lang]
    tz = ZoneInfo(cfg.site.timezone)
    generated_utc = info.generated_at.astimezone(timezone.utc)
    version = version_for(generated_utc)
    local_now = generated_utc.astimezone(tz)

    groups = []
    for index, name in enumerate(cfg.categories, start=1):
        members = [i for i in items if i.category == name]
        if members:
            groups.append({"anchor": f"k{index}", "name": name, "entries": [_item_view(i, tz, lang) for i in members]})

    items_line = _plural(ui["count"], len(items))
    if items:
        items_line += " " + _plural(ui["sources"], len({i.source for i in items}))
    if podcasts:
        items_line += " · " + _plural(ui["episodes"], len(podcasts))
    models = ", ".join(dict.fromkeys(info.models))

    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["csp_hash"] = csp_hash
    html = env.get_template("index.html.j2").render(
        lang=lang,
        ui=ui,
        site=cfg.site,
        version=version,
        date_long=_long_date(local_now, lang),
        stamp=_stamp(local_now, lang),
        items_line=items_line,
        groups=groups,
        podcasts=[_podcast_view(p, tz, lang) for p in podcasts],
        audio=_audio_view(audio, lang, cfg.audio.language) if audio else None,
        notes=info.notes,
        empty_text=ui["empty"].format(min=cfg.filter.min_score),
        ai_note=ui["ai_note"].format(models=models) if models else "",
        stats=ui["stats"].format(
            checked=info.checked, ok=info.feeds_total - len(info.feeds_failed), total=info.feeds_total
        ),
        failed=info.feeds_failed,
        dry_run=info.dry_run,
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
    }
    _write(out_dir / "version.json", json.dumps(version_doc) + "\n")
    _write(out_dir / "manifest.webmanifest", json.dumps(_manifest(cfg), ensure_ascii=False, indent=2) + "\n")
    for old in out_dir.glob("briefing-*.mp3"):
        old.unlink()
    if audio:
        # Dateiname mit Version: umgeht den 10-Minuten-Cache von GitHub Pages.
        (out_dir / audio.filename).write_bytes(audio.data)
    for asset in sorted(static_dir.iterdir()):
        if asset.is_file():
            shutil.copy2(asset, out_dir / asset.name)
    return version

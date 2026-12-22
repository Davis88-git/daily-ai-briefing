"""Podcast-Feed (podcast.xml, RSS 2.0 + iTunes-Tags) mit Briefing-, Deep-Dive- und Wochenrückblick-Folgen."""

from __future__ import annotations

import logging
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Collection, Sequence
from datetime import date, datetime
from email.utils import format_datetime
from html import escape
from urllib.parse import quote

from .config import Config, normalize_base_url
from .episodes import EpisodeEntry, clean_links

log = logging.getLogger(__name__)

FEED_FILE = "podcast.xml"
ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
PODCAST = "https://podcastindex.org/namespace/1.0"
ATOM = "http://www.w3.org/2005/Atom"
CONTENT = "http://purl.org/rss/1.0/modules/content/"
MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
THREAD_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")

for _prefix, _uri in (("itunes", ITUNES), ("podcast", PODCAST), ("atom", ATOM), ("content", CONTENT)):
    ET.register_namespace(_prefix, _uri)


def resolve_base_url(cfg: Config) -> str | None:
    """site.base_url, sonst SITE_BASE_URL (im Workflow die Pages-URL); None = kein Feed."""
    if cfg.site.base_url:
        return cfg.site.base_url
    env = os.environ.get("SITE_BASE_URL", "").strip()
    if not env:
        return None
    try:
        return normalize_base_url(env)
    except ValueError as exc:
        log.warning("SITE_BASE_URL ignoriert: %s", exc)
        return None


def _date_label(day: str, lang: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%d.%m.%Y}" if lang == "de" else f"{MONTHS_EN[d.month - 1]} {d.day}, {d.year}"


def item_title(entry: EpisodeEntry, lang: str) -> str:
    if entry.kind == "deepdive":
        return f"Deep Dive: {entry.title}"
    if entry.kind == "weekly":
        label = f"{'Wochenrückblick' if lang == 'de' else 'Weekly review'} {_date_label(entry.date, lang)}"
        return f"{label}: {entry.title}" if entry.title else label
    label = f"Briefing {_date_label(entry.date, lang)}"
    return f"{label}: {entry.title}" if entry.title else label


def _duration(seconds: int) -> str:
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _published(entry: EpisodeEntry) -> datetime:
    return datetime.fromisoformat(entry.published.replace("Z", "+00:00"))


def item_link(
    entry: EpisodeEntry, cfg: Config, base_url: str, *,
    topics: Collection[str] | None = None, days: Collection[str] | None = None,
) -> str:
    """Themenseite (Deep Dive) bzw. Archivtag (Briefing), sonst die Startseite.

    topics/days: tatsächlich erzeugte Themen- bzw. Tagesseiten; None = nicht prüfen.
    """
    tid = entry.thread_id or ""
    if entry.kind == "deepdive" and THREAD_ID.match(tid) and (topics is None or tid in topics):
        return base_url + f"thema/{tid}.html"
    if entry.kind == "briefing" and cfg.pages.enabled and (days is None or entry.date in days):
        return base_url + f"archiv/{entry.date}.html"
    return base_url


def shownotes_html(description: str, links: Sequence[dict[str, str]]) -> str:
    """Beschreibung plus Quellenliste als HTML für content:encoded (alle Texte escaped, nur http(s)-Links)."""
    rows = [
        f'<li><a href="{escape(link["url"])}">{escape(link["title"])}</a>'
        + (f" ({escape(link['source'])})" if link.get("source") else "") + "</li>"
        for link in clean_links(list(links))
    ]
    body = f"<p>{escape(description)}</p>" if description else ""
    return body + (f"<ul>{''.join(rows)}</ul>" if rows else "")


def build_feed(
    cfg: Config, entries: Sequence[EpisodeEntry], base_url: str, now: datetime, *,
    topics: Collection[str] | None = None, days: Collection[str] | None = None,
) -> bytes:
    """RSS 2.0 mit iTunes- und Podcasting-2.0-Tags; ElementTree escaped alle Texte."""
    lang = cfg.audio.language
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    def sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
        element = ET.SubElement(parent, tag, attrs)
        if text is not None:
            element.text = text
        return element

    image_url = base_url + "icon-512.png"
    sub(channel, "title", cfg.site.title)
    sub(channel, "link", base_url)
    sub(channel, f"{{{ATOM}}}link", href=base_url + FEED_FILE, rel="self", type="application/rss+xml")
    sub(channel, "description", cfg.site.description)
    sub(channel, "language", lang)
    sub(channel, "lastBuildDate", format_datetime(now, usegmt=True))
    sub(channel, "generator", "daily-ai-briefing")
    image = sub(channel, "image")
    sub(image, "url", image_url)
    sub(image, "title", cfg.site.title)
    sub(image, "link", base_url)
    sub(channel, f"{{{ITUNES}}}image", href=image_url)
    sub(channel, f"{{{ITUNES}}}author", cfg.site.title)
    sub(channel, f"{{{ITUNES}}}summary", cfg.site.description)
    ET.SubElement(channel, f"{{{ITUNES}}}category", {"text": "Technology"})
    sub(channel, f"{{{ITUNES}}}explicit", "false")
    sub(channel, f"{{{ITUNES}}}type", "episodic")
    # Privater Feed: per URL abonnierbar, aber nicht für Podcast-Verzeichnisse gedacht (Seite ist noindex).
    sub(channel, f"{{{ITUNES}}}block", "Yes")

    for entry in sorted(entries, key=lambda e: (_published(e), e.id), reverse=True):
        item = sub(channel, "item")
        title = item_title(entry, lang)
        description = entry.description or entry.transcript or title
        sub(item, "title", title)
        sub(item, "description", description)
        if entry.links:
            sub(item, f"{{{CONTENT}}}encoded", shownotes_html(description, entry.links))
        sub(item, "link", item_link(entry, cfg, base_url, topics=topics, days=days))
        sub(item, "guid", entry.id, isPermaLink="false")
        sub(item, "pubDate", format_datetime(_published(entry), usegmt=True))
        sub(item, "enclosure", url=base_url + quote(entry.file), length=str(entry.bytes), type="audio/mpeg")
        sub(item, f"{{{ITUNES}}}title", title)
        sub(item, f"{{{ITUNES}}}duration", _duration(entry.seconds))
        sub(item, f"{{{ITUNES}}}episodeType", "full")
        sub(item, f"{{{ITUNES}}}explicit", "false")
        if entry.transcript_file:
            sub(item, f"{{{PODCAST}}}transcript", url=base_url + quote(entry.transcript_file), type="text/plain",
                language=lang)
    ET.indent(rss)
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True) + b"\n"

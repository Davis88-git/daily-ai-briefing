"""Atom 1.0 feeds for curated articles, independent of the podcast feed."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence, Set
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from .config import Config
from .feeds import article_key
from .weekly import safe_url

ARTICLE_FEED_FILE = "feed.xml"
TOP_FEED_FILE = "top.xml"
ATOM = "http://www.w3.org/2005/Atom"
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timestamp(value: object, zone: ZoneInfo) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def build_article_feed(
    cfg: Config, entries: Sequence[dict], base_url: str, now: datetime, *, feed_file: str,
    title_suffix: str = "", min_score: int = 1, topic_ids: Set[str] = frozenset(),
) -> bytes:
    """Build an Atom feed from article records with an optional local archive date."""
    zone = ZoneInfo(cfg.site.timezone)
    today = now.astimezone(zone).date()
    cutoff = today - timedelta(days=cfg.article_feeds.max_days - 1)
    selected = []
    for entry in entries:
        try:
            score = int(entry.get("score", 0))
            url = safe_url(entry.get("url"))
            if score < min_score or not url or not urlsplit(url).hostname or any(c.isspace() for c in url):
                continue
            fallback_key = article_key(url)
            key = str(entry.get("key") or fallback_key)
        except (TypeError, ValueError, OverflowError):
            continue
        archived = _timestamp(entry.get("date"), zone)
        published = _timestamp(entry.get("published"), zone) or archived
        if published is not None and cutoff <= (archived or published).astimezone(zone).date() <= today:
            selected.append((published.astimezone(timezone.utc), score, key, url, entry))
    selected.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)

    def sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
        child = ET.SubElement(parent, tag, {key: _INVALID_XML.sub("", value) for key, value in attrs.items()})
        if text is not None:
            child.text = _INVALID_XML.sub("", text)
        return child

    feed = ET.Element("feed", {"xmlns": ATOM, "xml:lang": cfg.language})
    self_url = base_url + feed_file
    sub(feed, "id", self_url)
    sub(feed, "title", cfg.site.title + title_suffix)
    sub(feed, "subtitle", cfg.site.description)
    sub(feed, "updated", _stamp(now))
    sub(feed, "link", href=base_url, rel="alternate")
    sub(feed, "link", href=self_url, rel="self", type="application/atom+xml")
    sub(feed, "icon", base_url + "icon-192.png")
    sub(sub(feed, "author"), "name", cfg.site.title)

    known: set[str] = set()
    for published, score, key, url, entry in selected:
        if key in known:
            continue
        if len(known) >= cfg.article_feeds.max_entries:
            break
        known.add(key)
        item = sub(feed, "entry")
        sub(item, "id", "urn:daily-ai-briefing:" + quote(key, safe=""))
        sub(item, "title", str(entry.get("title") or url))
        sub(item, "link", href=url, rel="alternate")
        thread_id = str(entry.get("thread_id") or "")
        if thread_id in topic_ids:
            label = "Themenstrang" if cfg.language == "de" else "Story thread"
            sub(item, "link", href=f"{base_url}thema/{quote(thread_id, safe='')}.html",
                rel="related", type="text/html", title=str(entry.get("thread_title") or label))
        sub(item, "published", _stamp(published))
        sub(item, "updated", _stamp(published))
        source = str(entry.get("source") or urlsplit(url).hostname)
        sub(sub(item, "author"), "name", source)
        sub(item, "category", term=str(entry.get("category") or cfg.categories[-1]))
        summary = str(entry.get("summary") or "")
        sub(item, "summary", f"{summary} [{source} · Score {score}/10]".lstrip(), type="text")
    ET.indent(feed)
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True) + b"\n"

"""Podcast-Folgen mit Transkript (Podcasting 2.0: <podcast:transcript>) einsammeln."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

from .config import Config, Feed
from .feeds import FUTURE_TOLERANCE, _describe, _download, html_to_text, normalize_url, truncate

log = logging.getLogger(__name__)

NS = {
    "podcast": "https://podcastindex.org/namespace/1.0",
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
}
TRANSCRIPT_TYPES = ("text/vtt", "application/x-subrip", "application/srt", "text/srt", "application/json", "text/plain", "text/html")
_CUE_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Episode:
    key: str
    title: str
    url: str
    show: str
    published: datetime
    duration_minutes: int | None
    transcript_url: str
    transcript_type: str
    inline_text: str = ""
    user_agent: str | None = None


@dataclass
class ShowResult:
    feed: Feed
    name: str
    ok: bool
    error: str | None = None
    episodes: list[Episode] = field(default_factory=list)


def episode_key(url: str) -> str:
    # Eigener Namensraum: dieselbe URL kann zusätzlich als Artikel (Shownotes) im Feed stehen.
    return hashlib.sha256(("podcast|" + normalize_url(url)).encode("utf-8")).hexdigest()[:16]


def _duration_minutes(value: str | None) -> int | None:
    if not value:
        return None
    try:
        parts = [int(float(p)) for p in value.strip().split(":")]
    except ValueError:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return round(seconds / 60) or None


def _published(item: ET.Element) -> datetime | None:
    try:
        value = parsedate_to_datetime((item.findtext("pubDate") or "").strip())
    except (TypeError, ValueError, IndexError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def parse_show(feed: Feed, data: bytes, cfg: Config, now: datetime) -> tuple[str, list[Episode]]:
    channel = ET.fromstring(data).find("channel")
    if channel is None:
        raise ValueError("kein RSS-Podcast-Feed")
    name = feed.name or html_to_text(channel.findtext("title")) or urlsplit(feed.url).hostname or feed.url
    cutoff = now - timedelta(hours=cfg.podcasts.lookback_hours)
    episodes: list[Episode] = []
    without_transcript = 0
    for item in channel.findall("item"):
        published = _published(item)
        if published is None or not cutoff <= published <= now + FUTURE_TOLERANCE:
            continue
        enclosure = item.find("enclosure")
        link = (item.findtext("link") or "").strip() or (enclosure.get("url", "") if enclosure is not None else "")
        url = urljoin(feed.url, link)
        title = html_to_text(item.findtext("title"))
        if not title or urlsplit(url).scheme not in ("http", "https"):
            continue
        duration = _duration_minutes(item.findtext("itunes:duration", namespaces=NS))
        transcripts: dict[str, str] = {}
        for tag in item.findall("podcast:transcript", NS):
            kind = (tag.get("type") or "").split(";")[0].strip().lower()
            if tag.get("url") and kind not in transcripts:
                transcripts[kind] = urljoin(feed.url, tag.get("url").strip())
        kind = next((k for k in TRANSCRIPT_TYPES if k in transcripts), None)
        if kind is not None:
            episodes.append(Episode(
                episode_key(url), title, url, name, published, duration,
                transcripts[kind], kind, user_agent=feed.user_agent,
            ))
            continue
        if feed.inline_transcript and enclosure is not None:
            text = html_to_text(item.findtext("content:encoded", namespaces=NS))
            if len(text) >= 1500:
                episodes.append(Episode(
                    episode_key(url), title, url, name, published, duration,
                    "", "text/html", inline_text=text, user_agent=feed.user_agent,
                ))
                continue
        without_transcript += 1
    if without_transcript:
        log.info("%s: %d Folge(n) ohne Transkript übersprungen", name, without_transcript)
    episodes.sort(key=lambda e: e.published, reverse=True)
    return name, episodes


def fetch_shows(cfg: Config, now: datetime) -> list[ShowResult]:
    feeds = cfg.podcasts.enabled_feeds

    def work(feed: Feed) -> ShowResult:
        try:
            urls = [feed.url, *( [feed.fallback_url] if feed.fallback_url else [])]
            last_error: Exception | None = None
            for url in urls:
                try:
                    data = _download(url, cfg, user_agent=feed.user_agent)
                    parsed_feed = feed if url == feed.url else feed.model_copy(update={"url": url})
                    name, episodes = parse_show(parsed_feed, data, cfg, now)
                    return ShowResult(feed, name, ok=True, episodes=episodes)
                except Exception as exc:
                    last_error = exc
            if last_error is None:
                raise ValueError("kein Podcast-Feed abgerufen")
            raise last_error
        except Exception as exc:
            name = feed.name or urlsplit(feed.url).hostname or feed.url
            return ShowResult(feed, name, ok=False, error=_describe(exc))

    if not feeds:
        return []
    with ThreadPoolExecutor(max_workers=min(cfg.fetch.max_workers, len(feeds))) as pool:
        return list(pool.map(work, feeds))


def select_episodes(results: list[ShowResult], seen: set[str], cfg: Config) -> list[Episode]:
    fresh = [e for r in results if r.ok for e in r.episodes if e.key not in seen]
    fresh.sort(key=lambda e: e.published, reverse=True)
    return fresh[: cfg.podcasts.max_episodes_per_run]


def transcript_to_text(raw: str, kind: str) -> str:
    if kind == "application/json":
        segments = json.loads(raw).get("segments") or []
        parts: list[str] = []
        speaker = None
        for segment in segments:
            body = str(segment.get("body") or "").strip()
            if not body:
                continue
            if segment.get("speaker") and segment["speaker"] != speaker:
                speaker = segment["speaker"]
                parts.append(f"{speaker}:")
            parts.append(body)
        return _SPACE.sub(" ", " ".join(parts)).strip()
    if kind == "text/html":
        return html_to_text(raw)
    if kind == "text/plain":
        return _SPACE.sub(" ", raw).strip()
    # WebVTT / SRT: Zeitstempel, Cue-Nummern und Formatierungs-Tags entfernen.
    lines: list[str] = []
    skip_block = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            skip_block = False
            continue
        if line.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            skip_block = not line.startswith("WEBVTT")
            continue
        if skip_block or "-->" in line or line.isdigit():
            continue
        text = _CUE_TAG.sub("", line).strip()
        if text and (not lines or lines[-1] != text):
            lines.append(text)
    return _SPACE.sub(" ", " ".join(lines)).strip()


def load_transcripts(episodes: list[Episode], cfg: Config) -> list[tuple[Episode, str]]:
    def work(episode: Episode) -> tuple[Episode, str] | None:
        try:
            if episode.inline_text:
                text = episode.inline_text
            else:
                raw = _download(episode.transcript_url, cfg, user_agent=episode.user_agent).decode("utf-8", "replace")
                text = transcript_to_text(raw, episode.transcript_type)
        except Exception as exc:
            log.warning("Transkript nicht ladbar: %s – %s (%s)", episode.show, episode.title, _describe(exc))
            return None
        if len(text) < 500:
            log.warning("Transkript zu kurz, übersprungen: %s – %s", episode.show, episode.title)
            return None
        return episode, truncate(text, cfg.podcasts.max_transcript_chars)

    if not episodes:
        return []
    with ThreadPoolExecutor(max_workers=min(cfg.fetch.max_workers, len(episodes))) as pool:
        return [r for r in pool.map(work, episodes) if r is not None]

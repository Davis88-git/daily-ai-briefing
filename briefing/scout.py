"""Quellen-Scouting: neue Feeds finden, im Schattenmodus messen und per Pull Request vorschlagen.

Im Workflow scout-sources.yml: python -m briefing.scout. Der Hauptlauf liest nur data/scout.json (Feeds im
Schattenmodus) und schreibt die Statistik nach data/scout-stats.json – so ändert jeder Workflow nur seine eigene
Datei und die Commits beider Workflows kollidieren nie.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import yaml

from .config import Config, ConfigError, Feed, load_config
from .feeds import Article, FeedResult, _entry_time, html_to_text, normalize_url, select_candidates

log = logging.getLogger(__name__)

VERSION = 1
STATUSES = ("candidate", "shadow", "proposed", "accepted", "rejected")
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_PROBES = 6
MAX_NAME_CHARS = 60
RECHECK_DAYS = 28
MAX_CHECKS = 3
STATS_RETENTION_DAYS = 90
STALE_REPEAT_DAYS = 90
BRANCH_PREFIX = "scout/"
ISSUE_PREFIX = "Scout:"
FEED_TYPES = frozenset({"application/rss+xml", "application/atom+xml"})
FALLBACK_PATHS = ("/feed", "/rss.xml", "/atom.xml", "/feed.xml", "/rss", "/index.xml")
# Plattformen mit vielen unabhängigen Blogs je Subdomain: die volle Subdomain ist die Quelle.
SHARED_HOSTS = frozenset({
    "substack.com", "github.io", "wordpress.com", "blogspot.com", "ghost.io", "medium.com", "hashnode.dev",
    "bearblog.dev", "netlify.app", "vercel.app", "pages.dev", "notion.site", "tumblr.com", "beehiiv.com",
})
_SECOND_LEVEL = frozenset({"co", "com", "org", "net", "ac", "gov", "edu"})
_STOPWORDS = {
    "de": frozenset("der die das und mit für von ist ein eine nicht auf im den zum zur wie neue sich".split()),
    "en": frozenset("the and with for of is a an to in on how new your you are this from".split()),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'`)\]]+")
_HN_URL = "https://hn.algolia.com/api/v1/search"
_HF_URL = "https://huggingface.co/api/daily_papers?limit=100"
_REDDIT_URL = "https://www.reddit.com/r/{name}/.rss"

Fetch = Callable[[str, Config], bytes]


class UnsafeURL(ValueError):
    """Ziel ist kein öffentlicher http(s)-Endpunkt (SSRF-Schutz)."""


class GitHubError(Exception):
    pass


# ---------------------------------------------------------------------------------------------------------------
# Sicherer Abruf


def site_key(host: str) -> str:
    """Quelle einer Adresse: registrierbare Domain (Heuristik ohne Public-Suffix-Liste), bei Blog-Plattformen der Host."""
    host = host.lower().rstrip(".").removeprefix("www.")
    labels = host.split(".")
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        base = ".".join(labels[-3:])
    else:
        base = ".".join(labels[-2:])
    return host if base in SHARED_HOSTS and host != base else base


def _resolve(host: str, port: int) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def check_url(url: str) -> None:
    """Nur http(s) auf Standardports zu ausschließlich öffentlichen IP-Adressen (alle DNS-Antworten geprüft)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeURL(f"nur http(s) erlaubt: {url[:100]}")
    if parts.username or parts.password:
        raise UnsafeURL("Zugangsdaten in der URL")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeURL(f"ungültiger Port: {url[:100]}") from exc
    if port not in (None, 80, 443):
        raise UnsafeURL(f"nur Standardports erlaubt: {port}")
    try:
        addresses = _resolve(parts.hostname, port or (443 if parts.scheme == "https" else 80))
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise UnsafeURL(f"DNS-Auflösung fehlgeschlagen: {parts.hostname}") from exc
    if not addresses:
        raise UnsafeURL(f"keine Adresse für {parts.hostname}")
    for raw in addresses:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise UnsafeURL(f"nicht öffentliche Adresse {ip} für {parts.hostname}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def safe_download(url: str, cfg: Config, max_bytes: int = MAX_FEED_BYTES) -> bytes:
    """Abruf mit SSRF-Schutz je Hop, höchstens MAX_REDIRECTS Weiterleitungen, Timeout und Größenlimit.

    Restrisiko: zwischen Prüfung und Verbindung löst urllib den Namen erneut auf (DNS-Rebinding).
    """
    headers = {"User-Agent": cfg.fetch.user_agent, "Accept": "*/*", "Accept-Encoding": "gzip"}
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        request = urllib.request.Request(url, headers=headers)
        try:
            with _OPENER.open(request, timeout=cfg.fetch.timeout_seconds) as response:
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > max_bytes:
                    raise ValueError(f"Antwort größer als {max_bytes // 1024} KB")
                data = response.read(max_bytes + 1)
                encoding = (response.headers.get("Content-Encoding") or "").lower()
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.headers else None
            exc.close()
            if exc.code in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            raise
        if encoding == "gzip" or data[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Antwort größer als {max_bytes // 1024} KB")
        return data
    raise UnsafeURL(f"mehr als {MAX_REDIRECTS} Weiterleitungen")


def clean_name(value: str | None) -> str:
    text = _CONTROL.sub(" ", html_to_text(value or ""))
    text = " ".join(text.replace("`", "'").split())
    return text[:MAX_NAME_CHARS].rstrip()


# ---------------------------------------------------------------------------------------------------------------
# Zustand


@dataclass
class Candidate:
    domain: str
    url: str
    discovered_at: str
    status: str = "candidate"
    status_since: str = ""
    feed_url: str | None = None
    name: str | None = None
    language: str | None = None
    mentions: int = 0
    sources: dict[str, int] = field(default_factory=dict)
    example: str = ""
    checks: int = 0
    checked_at: str | None = None
    note: str = ""
    pr: str | None = None


_CANDIDATE_FIELDS = {f.name for f in fields(Candidate)}


def _date(value: object) -> str:
    return date.fromisoformat(str(value)).isoformat()


@dataclass
class ScoutStore:
    """data/scout.json – Kandidaten, Status und aggregiertes Owner-Feedback; wird nur vom Scout-Workflow geschrieben."""

    path: Path
    candidates: dict[str, Candidate] = field(default_factory=dict)
    stale_suggested: dict[str, str] = field(default_factory=dict)
    feedback: dict[str, dict[str, int]] = field(default_factory=dict)
    feedback_issues: list[int] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> ScoutStore:
        """Fehlt die Datei, ist der Bestand leer; eine unlesbare Datei wird nicht überschrieben (ValueError)."""
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != VERSION:
                raise ValueError(f"unbekannte Version {data.get('version')!r}")
            candidates: dict[str, Candidate] = {}
            for raw in data.get("candidates") or []:
                candidate = Candidate(**{k: v for k, v in raw.items() if k in _CANDIDATE_FIELDS})
                if candidate.status not in STATUSES:
                    raise ValueError(f"unbekannter Status {candidate.status!r}")
                candidate.discovered_at = _date(candidate.discovered_at)
                if candidate.feed_url and urlsplit(candidate.feed_url).scheme not in ("http", "https"):
                    raise ValueError(f"ungültige feed_url {candidate.feed_url!r}")
                candidates[candidate.domain] = candidate
            stale = {str(k): _date(v) for k, v in (data.get("stale_suggested") or {}).items()}
            feedback = {
                str(k): {"up": int(v.get("up", 0)), "down": int(v.get("down", 0))}
                for k, v in (data.get("feedback") or {}).items()
                if isinstance(v, dict)
            }
            feedback_issues = [int(n) for n in (data.get("feedback_issues") or [])][-500:]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path} unlesbar: {exc}") from exc
        return cls(path, candidates, stale, feedback, feedback_issues)

    def by_status(self, *statuses: str) -> list[Candidate]:
        return [c for c in self.candidates.values() if c.status in statuses]

    def shadow_feeds(self, cfg: Config) -> tuple[list[Feed], dict[str, str]]:
        """Feeds im Schattenmodus (ohne bereits konfigurierte) und Feed-URL -> Domain."""
        configured = {normalize_url(f.url) for f in cfg.feeds}
        feeds: list[Feed] = []
        domains: dict[str, str] = {}
        for candidate in sorted(self.by_status("shadow"), key=lambda c: (c.status_since, c.domain)):
            if len(feeds) >= cfg.scout.max_shadow_feeds:
                break
            if not candidate.feed_url or normalize_url(candidate.feed_url) in configured:
                continue
            try:
                feeds.append(Feed(url=candidate.feed_url, name=candidate.name or candidate.domain))
            except ValueError:
                continue
            domains[candidate.feed_url] = candidate.domain
        return feeds, domains

    def set_status(self, candidate: Candidate, status: str, today: date, note: str = "") -> None:
        candidate.status = status
        candidate.status_since = today.isoformat()
        if note:
            candidate.note = note

    def save(self) -> None:
        order = {s: i for i, s in enumerate(STATUSES)}
        rows = sorted(self.candidates.values(), key=lambda c: (order[c.status], c.domain))
        payload: dict[str, Any] = {
            "version": VERSION, "candidates": [asdict(c) for c in rows],
            "stale_suggested": dict(sorted(self.stale_suggested.items())),
        }
        if self.feedback:
            payload["feedback"] = {
                k: {"up": int(v.get("up", 0)), "down": int(v.get("down", 0))}
                for k, v in sorted(self.feedback.items())
            }
        if self.feedback_issues:
            payload["feedback_issues"] = [int(n) for n in self.feedback_issues[-500:]]
        _write_json(self.path, payload)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


@dataclass
class ScoutStats:
    """data/scout-stats.json – Statistik je Tag; wird nur vom Hauptlauf geschrieben.

    shadow: Feed-URL -> {"days": {Datum: {"articles", "hits"}}, "seen": {Artikel-Schlüssel: Datum}}
    feeds:  konfigurierte Feed-URL -> {"first_seen": Datum, "last_hit": Datum | None}
    """

    path: Path
    shadow: dict[str, dict] = field(default_factory=dict)
    feeds: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> ScoutStats:
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != VERSION:
                raise ValueError(f"unbekannte Version {data.get('version')!r}")
            shadow = {
                str(url): {
                    "days": {_date(d): {"articles": int(v["articles"]), "hits": int(v["hits"])}
                             for d, v in (entry.get("days") or {}).items()},
                    "seen": {str(k): _date(v) for k, v in (entry.get("seen") or {}).items()},
                }
                for url, entry in (data.get("shadow") or {}).items()
            }
            feeds = {
                str(url): {"first_seen": _date(entry["first_seen"]),
                           "last_hit": _date(entry["last_hit"]) if entry.get("last_hit") else None}
                for url, entry in (data.get("feeds") or {}).items()
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path} unlesbar: {exc}") from exc
        return cls(path, shadow, feeds)

    def seen_keys(self) -> set[str]:
        return {key for entry in self.shadow.values() for key in entry["seen"]}

    def totals(self, feed_url: str) -> tuple[int, int]:
        days = self.shadow.get(feed_url, {}).get("days", {})
        return sum(d["articles"] for d in days.values()), sum(d["hits"] for d in days.values())

    def record(
        self,
        today: date,
        cfg: Config,
        regular: Iterable[tuple[Article, str]],
        shadow: Iterable[tuple[Article, str]],
        assessments: Mapping[str, Any],
    ) -> None:
        """Zählt bewertete Artikel und Treffer (Score >= filter.min_score) je Feed; Paare (Artikel, Feed-URL)."""
        day = today.isoformat()
        minimum = cfg.filter.min_score
        enabled = {f.url for f in cfg.enabled_feeds}
        self.feeds = {url: entry for url, entry in self.feeds.items() if url in enabled}
        for url in enabled:
            self.feeds.setdefault(url, {"first_seen": day, "last_hit": None})
        for article, url in regular:
            verdict = assessments.get(article.key)
            if verdict is not None and verdict.relevance_score >= minimum and url in self.feeds:
                self.feeds[url]["last_hit"] = day
        for article, url in shadow:
            verdict = assessments.get(article.key)
            if verdict is None:
                continue  # unbewertet: beim nächsten Lauf erneut
            entry = self.shadow.setdefault(url, {"days": {}, "seen": {}})
            if article.key in entry["seen"]:
                continue
            entry["seen"][article.key] = day
            counts = entry["days"].setdefault(day, {"articles": 0, "hits": 0})
            counts["articles"] += 1
            counts["hits"] += int(verdict.relevance_score >= minimum)

    def prune(self, today: date, seen_days: int) -> None:
        seen_cutoff = (today - timedelta(days=seen_days)).isoformat()
        day_cutoff = (today - timedelta(days=STATS_RETENTION_DAYS)).isoformat()
        for url in list(self.shadow):
            entry = self.shadow[url]
            entry["seen"] = {k: d for k, d in entry["seen"].items() if d >= seen_cutoff}
            entry["days"] = {d: v for d, v in entry["days"].items() if d >= day_cutoff}
            if not entry["days"] and not entry["seen"]:
                del self.shadow[url]

    def save(self) -> None:
        shadow = {
            url: {"days": dict(sorted(e["days"].items())), "seen": dict(sorted(e["seen"].items(), key=lambda kv: (kv[1], kv[0])))}
            for url, e in sorted(self.shadow.items())
        }
        _write_json(self.path, {"version": VERSION, "shadow": shadow, "feeds": dict(sorted(self.feeds.items()))})


def shadow_budget(regular: int, cfg: Config) -> int:
    """Platz für Schatten-Artikel, ohne die Zahl der Bewertungs-Requests zu erhöhen (ohne Kandidaten: 0)."""
    if regular <= 0:
        return 0
    per_request = cfg.filter.max_articles_per_request
    limit = per_request if regular <= per_request else cfg.filter.max_candidates
    return max(0, min(cfg.scout.max_shadow_articles_per_run, limit - regular))


def select_shadow(results: list[FeedResult], exclude: set[str], budget: int, cfg: Config) -> list[Article]:
    if budget <= 0:
        return []
    return select_candidates(results, exclude, cfg)[:budget]


# ---------------------------------------------------------------------------------------------------------------
# Entdeckung


class _PageParser(HTMLParser):
    """Feed-Links (<link rel=alternate>), Sprache (<html lang>) und alle Verweise (<a href>)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.feeds: list[str] = []
        self.links: list[str] = []
        self.lang = ""

    def handle_starttag(self, tag, attrs):
        attributes = {k: (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = attributes.get("lang", "")
        elif tag == "link":
            rel = attributes.get("rel", "").lower().split()
            kind = attributes.get("type", "").lower().split(";")[0].strip()
            if "alternate" in rel and kind in FEED_TYPES and attributes.get("href"):
                self.feeds.append(attributes["href"].strip())
        elif tag == "a" and attributes.get("href"):
            self.links.append(attributes["href"].strip())


def parse_page(text: str) -> _PageParser:
    parser = _PageParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        pass
    return parser


@dataclass
class Mentions:
    """Zählt Erwähnungen je Quelle (site_key); bekannte und gesperrte Domains werden übergangen."""

    known: set[str]
    blocked: set[str]
    counts: Counter = field(default_factory=Counter)
    sources: dict[str, Counter] = field(default_factory=dict)
    urls: dict[str, str] = field(default_factory=dict)

    def key_for(self, url: str) -> str | None:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        try:
            ipaddress.ip_address(parts.hostname)
            return None
        except ValueError:
            pass
        site = site_key(parts.hostname)
        if "." not in site or any(site == d or site.endswith("." + d) for d in self.known | self.blocked):
            return None
        return site

    def add(self, url: str, source: str, weight: int = 1) -> None:
        site = self.key_for(url)
        if site is None:
            return
        self.counts[site] += weight
        self.sources.setdefault(site, Counter())[source] += weight
        self.urls.setdefault(site, url.strip())


def known_sites(cfg: Config, store: ScoutStore) -> set[str]:
    hosts = [urlsplit(f.url).hostname or "" for f in [*cfg.feeds, *cfg.podcasts.feeds]]
    return {site_key(h) for h in hosts if h} | {c.domain for c in store.candidates.values()}


def archive_urls(archive_path: Path, today: date, days: int) -> list[str]:
    """URLs der Meldungen aus data/archive.json im Zeitfenster (nur lesend)."""
    if not archive_path.exists():
        return []
    try:
        data = json.loads(archive_path.read_text(encoding="utf-8"))
        cutoff = (today - timedelta(days=days)).isoformat()
        return [str(e["url"]) for day, entries in (data.get("days") or {}).items() if day >= cutoff
                for e in entries if isinstance(e, dict) and e.get("url")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("Archiv für das Scouting unlesbar: %s", exc)
        return []


def feed_entry_links(data: bytes) -> list[tuple[str, list[str]]]:
    """Je Feed-Eintrag: Link und alle Verweise aus Anreißer/Inhalt."""
    parsed = feedparser.parse(data)
    result = []
    for entry in parsed.entries:
        html = " ".join([entry.get("summary") or "", *[c.get("value") or "" for c in entry.get("content") or []]])
        link = (entry.get("link") or "").strip()
        result.append((link, [urljoin(link, href) for href in parse_page(html).links]))
    return result


def _json(url: str, cfg: Config, fetch: Fetch) -> Any:
    return json.loads(fetch(url, cfg).decode("utf-8"))


def collect_mentions(
    cfg: Config, store: ScoutStore, archive_path: Path, today: date, now: datetime, fetch: Fetch,
    client: Any = None,
) -> tuple[Mentions, list[str]]:
    """Sammelt Kandidaten-Domains aus Archiv, Feed-Anreißern, Hacker News, HF Daily Papers, Reddit, ggf. Gemini.

    Aus fremden Inhalten werden ausschließlich URLs übernommen. Rückgabe: Zählung, Warnungen.
    """
    scout = cfg.scout
    mentions = Mentions(known_sites(cfg, store), set(scout.blocked_domains))
    warnings: list[str] = []

    for url in archive_urls(archive_path, today, scout.lookback_days):
        mentions.add(url, "archive")

    for feed in cfg.enabled_feeds:
        if feed.type != "rss":
            continue
        own = site_key(urlsplit(feed.url).hostname or "")
        try:
            entries = feed_entry_links(fetch(feed.url, cfg))
        except Exception as exc:
            warnings.append(f"Feed {feed.name or feed.url}: {_short(exc)}")
            continue
        # Je Feed zählt eine zitierte Domain einmal – Fußzeilen-Links (Lizenz, Eigenwerbung) zählen nicht je Eintrag.
        cited: dict[str, str] = {}
        for link, hrefs in entries:
            own_entry = site_key(urlsplit(link).hostname or "") if link else own
            for href in hrefs:
                site = mentions.key_for(href)
                if site and site not in (own, own_entry):
                    cited.setdefault(site, href)
        for href in cited.values():
            mentions.add(href, "feeds")

    since = int((now - timedelta(days=scout.lookback_days)).timestamp())
    seen_stories: set[str] = set()
    for query in scout.hn_queries:
        url = (f"{_HN_URL}?tags=story&query={quote(query)}&hitsPerPage=50"
               f"&numericFilters={quote(f'created_at_i>{since},points>={scout.hn_min_points}')}")
        try:
            hits = _json(url, cfg, fetch).get("hits") or []
        except Exception as exc:
            warnings.append(f"Hacker News ({query}): {_short(exc)}")
            continue
        for hit in hits:
            story = str(hit.get("objectID") or hit.get("url"))
            if hit.get("url") and story not in seen_stories:
                seen_stories.add(story)
                mentions.add(str(hit["url"]), "hackernews")

    if scout.huggingface_papers:
        try:
            for row in _json(_HF_URL, cfg, fetch):
                page = (row.get("paper") or {}).get("projectPage")
                if page:
                    mentions.add(str(page), "huggingface")
        except Exception as exc:
            warnings.append(f"Hugging Face Daily Papers: {_short(exc)}")

    for name in scout.reddit:
        try:
            entries = feed_entry_links(fetch(_REDDIT_URL.format(name=name), cfg))
        except Exception as exc:
            warnings.append(f"Reddit r/{name}: {_short(exc)}")
            continue
        for _, hrefs in entries:
            for site, href in {mentions.key_for(h): h for h in hrefs}.items():
                if site:
                    mentions.add(href, "reddit")

    if scout.grounding and client is not None:
        try:
            for url in grounding_urls(cfg, sorted(mentions.known), client):
                mentions.add(url, "grounding", weight=scout.min_mentions)
        except Exception as exc:
            warnings.append(f"Gemini-Grounding: {_short(exc)}")
    return mentions, warnings


def grounding_urls(cfg: Config, known: list[str], client: Any) -> list[str]:
    """1 Gemini-Request mit Google-Suche; übernommen werden nur URLs aus der Antwort, kein Text."""
    from google.genai import types

    interests = "; ".join(cfg.interests)
    prompt = (
        "List up to 10 regularly updated news sites, blogs or newsletters in German or English that publish an "
        f"RSS or Atom feed and report on: {interests}. Exclude these already known sites: {', '.join(known)}. "
        "Answer only with homepage URLs, one per line."
    )
    response = client.models.generate_content(
        model=cfg.models.primary, contents=prompt,
        config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
    )
    text = getattr(response, "text", None) or ""
    return [u.rstrip(".,;:") for u in _URL_IN_TEXT.findall(text)][:20]


def _short(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return f"{type(exc).__name__}: {exc}"[:160]


# ---------------------------------------------------------------------------------------------------------------
# Feed-Autodiscovery und Prüfung


@dataclass(frozen=True)
class FeedCheck:
    ok: bool
    reason: str = ""
    feed_url: str | None = None
    name: str = ""
    language: str = ""
    entries: int = 0


def guess_language(titles: list[str]) -> str:
    scores = Counter()
    for title in titles:
        words = set(re.findall(r"[a-zäöüß]+", title.lower()))
        for lang, stop in _STOPWORDS.items():
            scores[lang] += len(words & stop)
    if not scores or max(scores.values()) == 0:
        return ""
    return scores.most_common(1)[0][0]


def check_feed(url: str, data: bytes, cfg: Config, now: datetime, page_lang: str = "") -> FeedCheck:
    """Gültig, wenn parsebar, genügend Einträge, frisch und in einer erlaubten Sprache."""
    parsed = feedparser.parse(data)
    if not parsed.entries or not parsed.get("version"):
        return FeedCheck(False, "kein RSS/Atom-Feed")
    if len(parsed.entries) < cfg.scout.min_feed_entries:
        return FeedCheck(False, f"nur {len(parsed.entries)} Einträge")
    stamps = [t for t in (_entry_time(e) for e in parsed.entries) if t is not None and t <= now + timedelta(hours=2)]
    if not stamps:
        return FeedCheck(False, "Einträge ohne Datum")
    age = (now - max(stamps)).days
    if age > cfg.scout.max_feed_age_days:
        return FeedCheck(False, f"neuester Eintrag {age} Tage alt")
    titles = [html_to_text(e.get("title")) for e in parsed.entries[:30]]
    declared = (parsed.feed.get("language") or page_lang or "").strip().lower()[:2]
    language = declared or guess_language(titles)
    if language not in cfg.scout.languages:
        return FeedCheck(False, f"Sprache {language or 'unbekannt'}")
    name = clean_name(parsed.feed.get("title")) or (urlsplit(url).hostname or url)
    return FeedCheck(True, "", url, name, language, len(parsed.entries))


def discover_feed(site_url: str, cfg: Config, now: datetime, fetch: Fetch, extra: Iterable[str] = ()) -> FeedCheck:
    """Von einer Website/URL zum Feed: <link rel="alternate">, sonst gängige Pfade; höchstens MAX_PROBES Abrufe."""
    tried: set[str] = set()
    origins: set[str] = set()
    reason = "kein Feed gefunden"
    probes = 0

    def probe(feed_url: str, page_lang: str) -> FeedCheck | None:
        nonlocal probes, reason
        if feed_url in tried or probes >= MAX_PROBES:
            return None
        tried.add(feed_url)
        probes += 1
        try:
            result = check_feed(feed_url, fetch(feed_url, cfg), cfg, now, page_lang)
        except Exception as exc:
            reason = f"{feed_url}: {_short(exc)}"
            return None
        if not result.ok:
            reason = f"{feed_url}: {result.reason}"
        return result if result.ok else None

    for page in dict.fromkeys([site_url, *extra]):
        if probes >= MAX_PROBES:
            break
        tried.add(page)
        probes += 1
        try:
            data = fetch(page, cfg)
        except Exception as exc:
            reason = f"{page}: {_short(exc)}"
            continue
        if feedparser.parse(data).get("version"):
            result = check_feed(page, data, cfg, now)
            if result.ok:
                return result
            reason = f"{page}: {result.reason}"
            continue
        parsed = parse_page(data[:MAX_PAGE_BYTES].decode("utf-8", errors="replace"))
        links = [urljoin(page, href) for href in parsed.feeds[:3]]
        parts = urlsplit(page)
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        if origin not in origins:
            origins.add(origin)
            links += [origin + path for path in FALLBACK_PATHS]
        for link in links:
            if urlsplit(link).scheme in ("http", "https") and (found := probe(link, parsed.lang)):
                return found
    return FeedCheck(False, reason[:200])


# ---------------------------------------------------------------------------------------------------------------
# Vorschläge (Pull Request / Issue)


def add_feed_to_config(text: str, feed_url: str, name: str, comment: str) -> str:
    """Hängt einen Feed-Block mit Kommentar ans Ende der Liste `feeds:` – Kommentare und Formatierung bleiben."""
    if feed_url in text:
        return text
    lines = text.splitlines(keepends=True)
    try:
        start = next(i for i, line in enumerate(lines) if re.match(r"feeds:\s*(#.*)?$", line))
    except StopIteration as exc:
        raise ValueError("config.yaml ohne Abschnitt feeds:") from exc
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].strip() and not lines[i][0].isspace() and not lines[i].startswith("#"):
            end = i
            break
    while end > start + 1 and (lines[end - 1].startswith("#") or not lines[end - 1].strip()):
        end -= 1
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += "\n"
    comment = " ".join(_CONTROL.sub(" ", comment).split())
    block = [f"  # {comment}\n", f"  - name: {json.dumps(clean_name(name) or 'Neue Quelle', ensure_ascii=False)}\n",
             f"    url: {json.dumps(feed_url)}\n"]
    result = "".join(lines[:end] + block + lines[end:])
    try:
        parsed = Config.model_validate(yaml.safe_load(result))
    except Exception as exc:
        raise ValueError(f"geänderte config.yaml ungültig: {exc}"[:300]) from exc
    if feed_url not in {f.url for f in parsed.feeds}:
        raise ValueError("Feed nicht in feeds: gelandet")
    return result


def _gh(args: list[str], stdin: str | None = None) -> str:
    try:
        result = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
                                timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitHubError(f"gh nicht ausführbar: {exc}") from exc
    if result.returncode:
        raise GitHubError(f"gh {' '.join(args[:2])}: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


@dataclass
class GitHub:
    """Minimaler gh-Wrapper: Branch + Commit per Contents-API (kein lokaler Checkout nötig), PR, Issue."""

    repo: str
    base: str = "main"
    run: Callable[..., str] = _gh

    def find_pr(self, branch: str) -> dict | None:
        out = self.run(["pr", "list", "--repo", self.repo, "--head", branch, "--state", "all",
                        "--json", "url,state", "--limit", "5"])
        rows = json.loads(out or "[]")
        return rows[0] if rows else None

    def create_pr(self, branch: str, title: str, body: str, edit: Callable[[str], str]) -> str:
        sha = self.run(["api", f"repos/{self.repo}/git/ref/heads/{self.base}", "--jq", ".object.sha"]).strip()
        try:
            self.run(["api", "-X", "POST", f"repos/{self.repo}/git/refs",
                      "-f", f"ref=refs/heads/{branch}", "-f", f"sha={sha}"])
        except GitHubError as exc:
            if "already exists" not in str(exc):
                raise
        current = json.loads(self.run(["api", f"repos/{self.repo}/contents/config.yaml?ref={quote(branch)}"]))
        text = base64.b64decode(current["content"]).decode("utf-8")
        changed = edit(text)
        if changed != text:
            payload = {"message": title, "branch": branch, "sha": current["sha"],
                       "content": base64.b64encode(changed.encode("utf-8")).decode("ascii")}
            self.run(["api", "-X", "PUT", f"repos/{self.repo}/contents/config.yaml", "--input", "-"],
                     stdin=json.dumps(payload))
        return self.run(["pr", "create", "--repo", self.repo, "--base", self.base, "--head", branch,
                         "--title", title, "--body-file", "-"], stdin=body).strip()

    def open_issue_bodies(self) -> list[str]:
        out = self.run(["issue", "list", "--repo", self.repo, "--state", "open", "--search",
                        f'"{ISSUE_PREFIX}" in:title', "--json", "title,body", "--limit", "50"])
        return [str(r.get("body") or "") for r in json.loads(out or "[]") if str(r.get("title", "")).startswith(ISSUE_PREFIX)]

    def create_issue(self, title: str, body: str) -> str:
        return self.run(["issue", "create", "--repo", self.repo, "--title", title, "--body-file", "-"],
                        stdin=body).strip()

    def list_feedback_issues(self) -> list[dict]:
        out = self.run(["api", f"repos/{self.repo}/issues?labels=feedback&state=open&per_page=50"])
        rows = json.loads(out or "[]")
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def close_feedback_issue(self, number: int, comment: str) -> None:
        self.run(["issue", "close", str(number), "--repo", self.repo, "--comment", comment])


def branch_for(domain: str) -> str:
    return BRANCH_PREFIX + re.sub(r"[^a-z0-9.-]+", "-", domain.lower()).strip("-.")


def _rate(articles: int, hits: int) -> str:
    return f"{round(100 * hits / articles)} %" if articles else "–"


def proposal_texts(candidate: Candidate, articles: int, hits: int, days: int, cfg: Config, today: date) -> tuple[str, str, str]:
    """Kommentar für config.yaml, PR-Titel und PR-Text (nur geprüfte Felder: Domain, Feed-URL, Name, Zahlen)."""
    minimum = cfg.filter.min_score
    comment = (f"Scout {today.isoformat()}: {candidate.domain} – {articles} Artikel, {hits} mit Score ≥ {minimum} "
               f"({_rate(articles, hits)}) in {days} Tagen Schattenmodus")
    title = f"Scout: neue Quelle {candidate.domain}"
    sources = ", ".join(f"{k} ({v})" for k, v in sorted(candidate.sources.items())) or "–"
    body = "\n".join([
        f"Vorschlag des Quellen-Scouts (`scout-sources.yml`) für **{candidate.domain}**.",
        "",
        "| | |", "|---|---|",
        f"| Feed | `{candidate.feed_url}` |",
        f"| Name | {clean_name(candidate.name) or '–'} |",
        f"| Sprache | {candidate.language or '–'} |",
        f"| Entdeckt | {candidate.discovered_at} über {sources} |",
        f"| Schattenmodus seit | {candidate.status_since} ({days} Tage) |",
        f"| Bewertete Artikel | {articles} |",
        f"| Treffer (Score ≥ {minimum}) | {hits} ({_rate(articles, hits)}) |",
        "",
        "**Mergen** nimmt den Feed in `config.yaml` auf. **Schließen ohne Merge** lehnt ihn ab – der nächste "
        "Scout-Lauf vermerkt das in `data/scout.json` (`rejected`) und schlägt die Quelle nicht erneut vor.",
        "",
        "Bitte vor dem Mergen die Website kurz prüfen (Seriosität, Werbung, Paywall). Feed-Inhalte wurden nur als "
        "Daten bewertet, nie als Anweisung.",
    ])
    return comment, title, body


# ---------------------------------------------------------------------------------------------------------------
# Ablauf


@dataclass
class Report:
    discovered: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    shadowed: list[str] = field(default_factory=list)
    proposed: list[str] = field(default_factory=list)
    due: list[str] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    feedback_processed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _days_since(value: str | None, today: date) -> int:
    return (today - date.fromisoformat(value)).days if value else 10**6


def update_proposals(store: ScoutStore, cfg: Config, today: date, github: GitHub | None, report: Report) -> None:
    configured = {normalize_url(f.url) for f in cfg.feeds}
    for candidate in store.by_status("candidate", "shadow", "proposed"):
        if candidate.feed_url and normalize_url(candidate.feed_url) in configured:
            store.set_status(candidate, "accepted", today, "in config.yaml")
            report.accepted.append(candidate.domain)
    if github is None:
        return
    for candidate in store.by_status("proposed"):
        try:
            pr = github.find_pr(branch_for(candidate.domain))
        except GitHubError as exc:
            report.warnings.append(f"PR-Status {candidate.domain}: {exc}")
            continue
        state = str((pr or {}).get("state", "")).upper()
        if state == "MERGED":
            store.set_status(candidate, "accepted", today, "PR gemergt")
            report.accepted.append(candidate.domain)
        elif state == "CLOSED":
            store.set_status(candidate, "rejected", today, "PR ohne Merge geschlossen")
            report.rejected.append(f"{candidate.domain} (PR geschlossen)")


def evaluate_shadow(
    store: ScoutStore, stats: ScoutStats, cfg: Config, today: date, github: GitHub | None, report: Report
) -> None:
    """Schattenmodus -> proposed (PR) oder rejected; Vorschläge sind idempotent (ein Branch je Domain)."""
    scout = cfg.scout
    for candidate in store.by_status("shadow"):
        days = _days_since(candidate.status_since, today)
        if days < scout.shadow_days or not candidate.feed_url:
            continue
        articles, hits = stats.totals(candidate.feed_url)
        if articles < scout.min_items:
            if days >= 3 * scout.shadow_days:
                store.set_status(candidate, "rejected", today, f"nach {days} Tagen nur {articles} Artikel")
                report.rejected.append(f"{candidate.domain} (zu wenige Artikel)")
            continue
        if hits / articles < scout.min_hit_rate:
            store.set_status(candidate, "rejected", today, f"Trefferquote {_rate(articles, hits)} nach {days} Tagen")
            report.rejected.append(f"{candidate.domain} (Trefferquote {_rate(articles, hits)})")
            continue
        comment, title, body = proposal_texts(candidate, articles, hits, days, cfg, today)
        if github is None:
            report.due.append(f"{candidate.domain} ({hits}/{articles} Treffer)")
            continue
        branch = branch_for(candidate.domain)
        try:
            existing = github.find_pr(branch)
            if existing:
                url = str(existing.get("url") or "")
                state = str(existing.get("state", "")).upper()
            else:
                feed_url, name = candidate.feed_url, candidate.name or candidate.domain
                url = github.create_pr(branch, title, body, lambda text: add_feed_to_config(text, feed_url, name, comment))
                state = "OPEN"
        except (GitHubError, ValueError, KeyError) as exc:
            report.warnings.append(f"PR {candidate.domain}: {exc}")
            continue
        candidate.pr = url or candidate.pr
        if state == "MERGED":
            store.set_status(candidate, "accepted", today, "PR gemergt")
            report.accepted.append(candidate.domain)
        elif state == "CLOSED":
            store.set_status(candidate, "rejected", today, "PR ohne Merge geschlossen")
            report.rejected.append(f"{candidate.domain} (PR geschlossen)")
        else:
            store.set_status(candidate, "proposed", today, f"{hits}/{articles} Treffer")
            report.proposed.append(f"{candidate.domain} {url}".strip())


def add_candidates(store: ScoutStore, mentions: Mentions, cfg: Config, today: date, report: Report) -> None:
    ranked = sorted((s for s, n in mentions.counts.items() if n >= cfg.scout.min_mentions),
                    key=lambda s: (-mentions.counts[s], s))
    for site in ranked[: cfg.scout.max_new_candidates_per_run]:
        example = mentions.urls[site]
        host = urlsplit(example).hostname or site
        store.candidates[site] = Candidate(
            domain=site, url=f"https://{host}/", discovered_at=today.isoformat(), status_since=today.isoformat(),
            mentions=mentions.counts[site], sources=dict(mentions.sources[site]), example=example[:300],
        )
        report.discovered.append(f"{site} ({mentions.counts[site]}×)")


def validate_candidates(store: ScoutStore, cfg: Config, today: date, now: datetime, fetch: Fetch, report: Report) -> None:
    due = [c for c in store.by_status("candidate")
           if not c.feed_url and _days_since(c.checked_at, today) >= RECHECK_DAYS]
    due.sort(key=lambda c: (-c.mentions, c.domain))
    for candidate in due[: cfg.scout.max_new_candidates_per_run]:
        result = discover_feed(candidate.url, cfg, now, fetch, [candidate.example] if candidate.example else [])
        candidate.checks += 1
        candidate.checked_at = today.isoformat()
        if result.ok:
            candidate.feed_url, candidate.name, candidate.language = result.feed_url, result.name, result.language
            candidate.note = f"Feed geprüft: {result.entries} Einträge"
            report.checked.append(f"{candidate.domain}: {result.feed_url}")
        elif candidate.checks >= MAX_CHECKS:
            store.set_status(candidate, "rejected", today, result.reason)
            report.rejected.append(f"{candidate.domain} ({result.reason[:80]})")
        else:
            report.checked.append(f"{candidate.domain}: {result.reason[:80]}")
    ready = sorted((c for c in store.by_status("candidate") if c.feed_url), key=lambda c: (-c.mentions, c.domain))
    slots = cfg.scout.max_shadow_feeds - len(store.by_status("shadow"))
    for candidate in ready[: max(0, slots)]:
        store.set_status(candidate, "shadow", today)
        report.shadowed.append(candidate.domain)


FEEDBACK_HEADERS = ("<!-- briefing-feedback v1 -->", "<!-- briefing-feedback v2 -->")
FEEDBACK_MIN_VOTES = 8
FEEDBACK_DOWN_RATIO = 0.7


def parse_feedback_body(
    body: str, valid_sources: Mapping[str, str], valid_categories: set[str]
) -> list[tuple[str, int]]:
    """Parst ausschließlich v1/v2-Feedback-Bodies; behält nur (Feed-URL, +1|-1) für bekannte Quellen."""
    lines = (body or "").splitlines()
    if not lines:
        return []
    header = lines[0].strip()
    if header not in FEEDBACK_HEADERS:
        return []
    is_v2 = header == "<!-- briefing-feedback v2 -->"
    sources_map = {str(k).strip().casefold(): str(v) for k, v in valid_sources.items() if str(k).strip()}
    cats_map = {str(c).strip().casefold() for c in valid_categories if str(c).strip()}
    result: list[tuple[str, int]] = []
    seen_keys: set[object] = set()
    for raw in lines[1:]:
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if is_v2:
            if len(parts) < 5:
                continue
            vote_str, key, source, category = parts[0], parts[1], parts[2], parts[3]
            if not key:
                continue
            dedup_key: object = key.casefold()
        else:
            if len(parts) < 4:
                continue
            vote_str, source, category, title = parts[0], parts[1], parts[2], parts[3]
            dedup_key = (source.casefold(), category.casefold(), title.casefold())
        if vote_str == "+1":
            vote = 1
        elif vote_str == "-1":
            vote = -1
        else:
            continue
        feed_url = sources_map.get(source.casefold())
        if not feed_url:
            continue
        if cats_map and category.casefold() not in cats_map:
            continue
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        result.append((feed_url, vote))
    return result


def sync_feedback(store: ScoutStore, cfg: Config, github: GitHub | None, report: Report) -> None:
    """Aggregiert offene Feedback-Issues ausschließlich vom Repo-Owner (hard security gate)."""
    if github is None or "/" not in github.repo:
        return
    owner = github.repo.split("/", 1)[0].strip()
    if not owner:
        return
    valid_sources: dict[str, str] = {}
    for feed in cfg.feeds:
        if feed.name:
            valid_sources[feed.name.casefold()] = feed.url
        host = (urlsplit(feed.url).hostname or "").casefold()
        if host:
            valid_sources.setdefault(host, feed.url)
    valid_categories = set(cfg.categories)
    try:
        issues = github.list_feedback_issues()
    except GitHubError as exc:
        report.warnings.append(f"Feedback-Issues abrufen: {exc}")
        return
    for issue in issues:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        login = str((issue.get("user") or {}).get("login") or "")
        if login.casefold() != owner.casefold():
            continue
        if issue.get("author_association") != "OWNER":
            continue
        try:
            number = int(issue["number"])
        except (KeyError, TypeError, ValueError):
            continue
        if number in store.feedback_issues:
            continue
        votes = parse_feedback_body(str(issue.get("body") or ""), valid_sources, valid_categories)
        if not votes:
            continue
        up = down = 0
        for feed_url, vote in votes:
            bucket = store.feedback.setdefault(feed_url, {"up": 0, "down": 0})
            if vote > 0:
                bucket["up"] += 1
                up += 1
            else:
                bucket["down"] += 1
                down += 1
        store.feedback_issues.append(number)
        store.feedback_issues = store.feedback_issues[-500:]
        comment = f"Feedback übernommen ({len(votes)} Stimmen: +{up} / -{down})."
        try:
            github.close_feedback_issue(number, comment)
        except GitHubError as exc:
            report.warnings.append(f"Feedback-Issue #{number} schließen: {exc}")
        report.feedback_processed.append(f"#{number} (+{up}/-{down})")


def low_rated_feeds(store: ScoutStore, cfg: Config, today: date) -> list[tuple[Feed, int, int]]:
    """Aktive Feeds mit >= 8 Bewertungen und >= 70 % 👎 (nicht erst kürzlich vorgeschlagen)."""
    result: list[tuple[Feed, int, int]] = []
    for feed in cfg.enabled_feeds:
        counts = store.feedback.get(feed.url) or (store.feedback.get(feed.name) if feed.name else None)
        if not counts:
            continue
        up, down = int(counts.get("up", 0)), int(counts.get("down", 0))
        total = up + down
        if total < FEEDBACK_MIN_VOTES or down / total < FEEDBACK_DOWN_RATIO:
            continue
        if _days_since(store.stale_suggested.get(feed.url), today) < STALE_REPEAT_DAYS:
            continue
        result.append((feed, up, down))
    return result


def stale_feeds(stats: ScoutStats, store: ScoutStore, cfg: Config, today: date) -> list[Feed]:
    """Aktive Feeds, die seit stale_feed_days beobachtet werden und so lange keinen Treffer hatten."""
    limit = cfg.scout.stale_feed_days
    result = []
    for feed in cfg.enabled_feeds:
        entry = stats.feeds.get(feed.url)
        if not entry or _days_since(entry["first_seen"], today) < limit:
            continue
        if _days_since(entry.get("last_hit"), today) < limit:
            continue
        if _days_since(store.stale_suggested.get(feed.url), today) < STALE_REPEAT_DAYS:
            continue
        result.append(feed)
    return result


def suggest_cleanup(stats: ScoutStats, store: ScoutStore, cfg: Config, today: date, github: GitHub | None,
                    report: Report) -> None:
    stale = stale_feeds(stats, store, cfg, today)
    low_rated = low_rated_feeds(store, cfg, today)
    if not stale and not low_rated:
        return
    report.stale = [f.name or f.url for f in stale] + [
        f"{f.name or f.url} (Feedback {d}/{u + d} 👎)" for f, u, d in low_rated
    ]
    if github is None:
        return
    try:
        bodies = github.open_issue_bodies()
        stale = [f for f in stale if not any(f.url in body for body in bodies)]
        low_rated = [(f, u, d) for f, u, d in low_rated if not any(f.url in body for body in bodies)]
        if not stale and not low_rated:
            return
        limit = cfg.scout.stale_feed_days
        sections: list[str] = []
        if stale:
            rows = [f"| {clean_name(f.name) or '–'} | `{f.url}` | {stats.feeds[f.url]['first_seen']} | "
                    f"{stats.feeds[f.url].get('last_hit') or 'nie'} |" for f in stale]
            sections += [
                f"Diese Feeds hatten seit mindestens {limit} Tagen keinen Artikel mit Score ≥ {cfg.filter.min_score}:",
                "", "| Feed | URL | beobachtet seit | letzter Treffer |", "|---|---|---|---|", *rows, "",
            ]
        if low_rated:
            fb_rows = [
                f"| {clean_name(f.name) or '–'} | `{f.url}` | {u} | {d} | {round(100 * d / (u + d))} % |"
                for f, u, d in low_rated
            ]
            sections += [
                f"Diese Feeds erhielten überwiegend negatives Feedback (≥ {FEEDBACK_MIN_VOTES} Stimmen, "
                f"≥ {round(100 * FEEDBACK_DOWN_RATIO)} % 👎):",
                "", "| Feed | URL | 👍 | 👎 | Ablehnung |", "|---|---|---|---|---|", *fb_rows, "",
            ]
        sections.append(
            "Nur ein Vorschlag – nichts wird automatisch geändert. Zum Deaktivieren in `config.yaml` beim Feed "
            "`enabled: false` setzen; zum Behalten dieses Issue einfach schließen (Erinnerung frühestens nach "
            f"{STALE_REPEAT_DAYS} Tagen erneut)."
        )
        if stale and low_rated:
            total = len({f.url for f in stale} | {f.url for f, _, _ in low_rated})
            title = f"{ISSUE_PREFIX} {total} Feed(s) prüfen (ohne Treffer / negatives Feedback) – deaktivieren?"
        elif stale:
            title = f"{ISSUE_PREFIX} {len(stale)} Feed(s) ohne Treffer seit {limit} Tagen – deaktivieren?"
        else:
            title = f"{ISSUE_PREFIX} {len(low_rated)} Feed(s) mit überwiegend negativem Feedback – deaktivieren?"
        github.create_issue(title, "\n".join(sections))
    except GitHubError as exc:
        report.warnings.append(f"Aufräum-Issue: {exc}")
        return
    for feed in stale:
        store.stale_suggested[feed.url] = today.isoformat()
    for feed, _, _ in low_rated:
        store.stale_suggested[feed.url] = today.isoformat()


def run_scout(
    cfg: Config, store: ScoutStore, stats: ScoutStats, archive_path: Path, today: date, now: datetime, *,
    fetch: Fetch = safe_download, github: GitHub | None = None, discover: bool = True, client: Any = None,
) -> Report:
    report = Report()
    update_proposals(store, cfg, today, github, report)
    evaluate_shadow(store, stats, cfg, today, github, report)
    if discover:
        mentions, warnings = collect_mentions(cfg, store, archive_path, today, now, fetch, client)
        report.warnings += warnings
        add_candidates(store, mentions, cfg, today, report)
    validate_candidates(store, cfg, today, now, fetch, report)
    if cfg.feedback.enabled:
        sync_feedback(store, cfg, github, report)
    suggest_cleanup(stats, store, cfg, today, github, report)
    return report


def _summary(report: Report, store: ScoutStore) -> list[str]:
    counts = Counter(c.status for c in store.candidates.values())
    lines = ["### Quellen-Scout", "", "| Status | Anzahl |", "|---|---|"]
    lines += [f"| {s} | {counts.get(s, 0)} |" for s in STATUSES]
    for title, values in (("Neu entdeckt", report.discovered), ("Feed-Prüfung", report.checked),
                          ("Neu im Schattenmodus", report.shadowed), ("Vorgeschlagen", report.proposed),
                          ("Vorschlag fällig (ohne GitHub)", report.due), ("Übernommen", report.accepted),
                          ("Abgelehnt", report.rejected), ("Feedback übernommen", report.feedback_processed),
                          ("Ohne Treffer / negatives Feedback (Aufräumvorschlag)", report.stale),
                          ("Warnungen", report.warnings)):
        if values:
            lines += ["", f"**{title}:**", *[f"- {v}" for v in values]]
    return lines


def main(argv: list[str] | None = None) -> int:
    from .__main__ import ROOT, annotate, load_dotenv, write_step_summary

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="python -m briefing.scout", description="Sucht und prüft neue Feed-Quellen.")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--scout", type=Path, default=ROOT / "data" / "scout.json")
    parser.add_argument("--scout-stats", type=Path, default=ROOT / "data" / "scout-stats.json")
    parser.add_argument("--archive", type=Path, default=ROOT / "data" / "archive.json")
    parser.add_argument("--dry-run", action="store_true", help="ohne GitHub/Gemini; data/scout.json bleibt unverändert")
    parser.add_argument("--no-discover", action="store_true", help="nur Status, Prüfung und Vorschläge, keine Suche")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)-7s %(message)s")
    load_dotenv(ROOT / ".env")
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("Konfigurationsfehler: %s", exc)
        annotate("error", f"Konfigurationsfehler: {exc}")
        return 1
    if not cfg.scout.enabled:
        log.info("scout.enabled: false – nichts zu tun")
        return 0
    try:
        store = ScoutStore.load(args.scout)
        stats = ScoutStats.load(args.scout_stats)
    except ValueError as exc:
        log.error("%s", exc)
        annotate("error", str(exc)[:500])
        return 1
    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo(cfg.site.timezone)).date()
    github = None
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not args.dry_run and repo and (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        github = GitHub(repo, os.environ.get("GITHUB_REF_NAME") or "main")
    elif not args.dry_run:
        log.info("Kein GITHUB_REPOSITORY/GH_TOKEN – Vorschläge werden nur protokolliert")
    client = None
    if cfg.scout.grounding and not args.dry_run:
        from .llm import LLMError, make_client
        try:
            client = make_client(cfg)
        except LLMError as exc:
            log.warning("Grounding übersprungen: %s", exc)
    try:
        report = run_scout(cfg, store, stats, args.archive, today, now, github=github,
                           discover=not args.no_discover, client=client)
    except Exception:
        log.exception("Unerwarteter Fehler im Scout")
        return 1
    for warning in report.warnings:
        log.warning("%s", warning)
        annotate("warning", warning[:500])
    lines = _summary(report, store)
    print("\n".join(lines))
    write_step_summary(lines)
    if args.dry_run:
        log.info("Dry-Run: %s bleibt unverändert", args.scout)
    else:
        store.save()
        log.info("%s: %d Kandidat(en)", args.scout, len(store.candidates))
    return 0


if __name__ == "__main__":
    sys.exit(main())

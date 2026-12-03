from __future__ import annotations

import calendar
import gzip
import hashlib
import html
import io
import logging
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser

from .config import Config, Feed

log = logging.getLogger(__name__)

MAX_FEED_BYTES = 10 * 1024 * 1024
FUTURE_TOLERANCE = timedelta(hours=2)
TRACKING_PARAMS = frozenset(
    {"fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid", "_hsenc", "_hsmi", "ref_src"}
)
_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
_BLOCK_TAGS = frozenset(
    {"p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "td", "figure", "figcaption"}
)
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Article:
    key: str
    title: str
    url: str
    source: str
    published: datetime
    snippet: str


@dataclass
class FeedResult:
    feed: Feed
    name: str
    ok: bool
    error: str | None = None
    articles: list[Article] = field(default_factory=list)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(value: str | None) -> str:
    if not value:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        text = "".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value)
    return _SPACE.sub(" ", html.unescape(text)).strip()


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut} …"


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    port = parts.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", netloc, path, urlencode(query), ""))


def article_key(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:16]


def _entry_time(entry) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(attr)
        if value:
            try:
                return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
            except (OverflowError, OSError, TypeError, ValueError):
                continue
    return None


def _entry_text(entry) -> str:
    summary = html_to_text(entry.get("summary"))
    if len(summary) >= 160:
        return summary
    contents = [html_to_text(c.get("value")) for c in entry.get("content") or []]
    return max([summary, *contents], key=len)


def parse_feed(feed: Feed, data: bytes, cfg: Config, now: datetime) -> tuple[str, list[Article]]:
    parsed = feedparser.parse(data)
    if not parsed.entries and parsed.bozo:
        raise ValueError(f"kein gültiger Feed ({parsed.get('bozo_exception')})"[:160])
    name = feed.name or html_to_text(parsed.feed.get("title")) or urlsplit(feed.url).hostname or feed.url
    cutoff = now - timedelta(hours=cfg.filter.lookback_hours + cfg.filter.overlap_hours)
    articles: list[Article] = []
    undated = 0
    for entry in parsed.entries:
        published = _entry_time(entry)
        if published is None:
            undated += 1
            continue
        if not cutoff <= published <= now + FUTURE_TOLERANCE:
            continue
        title = html_to_text(entry.get("title"))
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue
        url = urljoin(feed.url, link)
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        try:
            key = article_key(url)
        except ValueError:
            continue
        snippet = truncate(_entry_text(entry), cfg.filter.snippet_chars)
        articles.append(Article(key, title, url, name, published, snippet))
    if undated:
        log.info("%s: %d Einträge ohne Datum übersprungen", name, undated)
    articles.sort(key=lambda a: a.published, reverse=True)
    return name, articles


def _download(url: str, cfg: Config) -> bytes:
    headers = {"User-Agent": cfg.fetch.user_agent, "Accept": _ACCEPT, "Accept-Encoding": "gzip"}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=cfg.fetch.timeout_seconds) as response:
        data = response.read(MAX_FEED_BYTES + 1)
        encoding = (response.headers.get("Content-Encoding") or "").lower()
    # Manche Server komprimieren auch ungefragt; urllib entpackt nicht selbst.
    if encoding == "gzip" or data[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            data = compressed.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("Feed größer als 10 MB")
    return data


def _describe(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, TimeoutError):
            return "Timeout"
        return f"nicht erreichbar: {exc.reason}"[:160]
    if isinstance(exc, TimeoutError):
        return "Timeout"
    return f"{type(exc).__name__}: {exc}"[:160]


def fetch_all(cfg: Config, now: datetime) -> list[FeedResult]:
    feeds = cfg.enabled_feeds

    def work(feed: Feed) -> FeedResult:
        try:
            name, articles = parse_feed(feed, _download(feed.url, cfg), cfg, now)
        except Exception as exc:
            name = feed.name or urlsplit(feed.url).hostname or feed.url
            return FeedResult(feed, name, ok=False, error=_describe(exc))
        return FeedResult(feed, name, ok=True, articles=articles)

    with ThreadPoolExecutor(max_workers=min(cfg.fetch.max_workers, len(feeds))) as pool:
        return list(pool.map(work, feeds))


def select_candidates(results: list[FeedResult], seen: set[str], cfg: Config) -> list[Article]:
    """Neue Artikel je Feed (neueste zuerst, gedeckelt), reihum gemischt bis max_candidates."""
    taken = set(seen)
    per_feed: list[list[Article]] = []
    for result in results:
        if not result.ok:
            continue
        limit = result.feed.max_items or cfg.filter.max_items_per_feed
        fresh: list[Article] = []
        for article in result.articles:
            if len(fresh) >= limit:
                break
            if article.key not in taken:
                taken.add(article.key)
                fresh.append(article)
        per_feed.append(fresh)
    rounds = max(map(len, per_feed), default=0)
    ordered = [lst[i] for i in range(rounds) for lst in per_feed if i < len(lst)]
    return ordered[: cfg.filter.max_candidates]

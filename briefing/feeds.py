from __future__ import annotations

import calendar
import gzip
import hashlib
import html
import io
import logging
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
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
_PODCAST_UA = "Mozilla/5.0 (compatible; Overcast/3.0; +http://overcast.fm/)"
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


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_DATE_MDY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b")
_DATE_DMY = re.compile(r"\b(\d{1,2})\.?\s+([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?)?")
_LISTING_BLOCKS = frozenset({"article", "li"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4"})


def parse_listing_date(value: str) -> datetime | None:
    """Datum aus <time datetime> oder Text („Dec 4, 2026“, „4 December 2026“, ISO); ohne Uhrzeit 00:00 UTC."""
    text = value.strip()
    if match := _DATE_ISO.search(text):
        year, month, day, hour, minute, second, zone = match.groups()
        try:
            stamp = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
            if zone and zone != "Z":
                sign = 1 if zone[0] == "+" else -1
                digits = zone[1:].replace(":", "")
                offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
                return stamp.replace(tzinfo=timezone(sign * offset)).astimezone(timezone.utc)
            return stamp.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    for pattern, order in ((_DATE_MDY, (0, 1, 2)), (_DATE_DMY, (1, 0, 2))):
        if match := pattern.search(text):
            groups = match.groups()
            month = _MONTHS.get(groups[order[0]][:3].lower())
            if month:
                try:
                    return datetime(int(groups[order[2]]), month, int(groups[order[1]]), tzinfo=timezone.utc)
                except ValueError:
                    return None
    return None


@dataclass
class _Block:
    tag: str
    time: str = ""
    href: str | None = None
    title: str = ""
    summary: str = ""
    emitted_child: bool = False


class _ListingParser(HTMLParser):
    """Sucht <article>/<li>-Blöcke mit <time>, einer verlinkten Überschrift und optional einem Absatz."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_Block] = []
        self.entries: list[_Block] = []
        self.page_title = ""
        self._anchors: list[str | None] = []
        self._skip = 0
        self._in_title = False
        self._time: list[str] | None = None
        self._heading: list[str] | None = None
        self._heading_href: str | None = None
        self._para: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in ("script", "style", "svg"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _LISTING_BLOCKS:
            self.blocks.append(_Block(tag))
        elif tag == "a":
            href = (attributes.get("href") or "").strip() or None
            self._anchors.append(href)
            if self._heading is not None and self._heading_href is None:
                self._heading_href = href
        elif tag == "time" and self.blocks and not self.blocks[-1].time:
            self._time = [attributes.get("datetime") or ""]
        elif tag in _HEADINGS and self.blocks and self.blocks[-1].href is None:
            self._heading = []
            self._heading_href = next((a for a in reversed(self._anchors) if a), None)
        elif tag == "p" and self.blocks and self.blocks[-1].title and not self.blocks[-1].summary and self._heading is None:
            self._para = []

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg"):
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._anchors:
            self._anchors.pop()
        elif tag == "time" and self._time is not None:
            if self.blocks:
                # datetime-Attribut hat Vorrang vor dem angezeigten Text.
                self.blocks[-1].time = self._time[0] or " ".join("".join(self._time[1:]).split())
            self._time = None
        elif tag in _HEADINGS and self._heading is not None:
            title = " ".join("".join(self._heading).split())
            if self.blocks and title and self._heading_href:
                self.blocks[-1].title, self.blocks[-1].href = title, self._heading_href
            self._heading = None
        elif tag == "p" and self._para is not None:
            if self.blocks:
                self.blocks[-1].summary = " ".join("".join(self._para).split())
            self._para = None
        elif tag in _LISTING_BLOCKS and any(b.tag == tag for b in self.blocks):
            while self.blocks:
                block = self.blocks.pop()
                if block.tag == tag:
                    break
            if block.time and block.title and block.href and not block.emitted_child:
                self.entries.append(block)
                if self.blocks:
                    self.blocks[-1].emitted_child = True
            elif block.emitted_child and self.blocks:
                self.blocks[-1].emitted_child = True

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.page_title += data
        if self._time is not None:
            self._time.append(data)
        elif self._heading is not None:
            self._heading.append(data)
        elif self._para is not None:
            self._para.append(data)


def _site(host: str) -> str:
    labels = host.lower().removeprefix("www.").split(".")
    return ".".join(labels[-2:])


def parse_listing(feed: Feed, data: bytes, cfg: Config, now: datetime) -> tuple[str, list[Article]]:
    """HTML-Übersichtsseite als Feed: Titel, Link und Datum stammen aus dem Markup (nie vom LLM)."""
    parser = _ListingParser()
    try:
        parser.feed(data.decode("utf-8", errors="replace"))
        parser.close()
    except Exception as exc:
        raise ValueError(f"HTML nicht lesbar ({exc})"[:160]) from exc
    name = feed.name or html_to_text(parser.page_title) or urlsplit(feed.url).hostname or feed.url
    site = _site(urlsplit(feed.url).hostname or "")
    cutoff = now - timedelta(hours=cfg.filter.lookback_hours + cfg.filter.overlap_hours)
    recognized: dict[str, Article] = {}
    for block in parser.entries:
        url = urljoin(feed.url, block.href or "")
        parts = urlsplit(url)
        # Nur Beiträge der eigenen Website (keine Werbe-/Fremdlinks).
        if parts.scheme not in ("http", "https") or _site(parts.hostname or "") != site:
            continue
        published = parse_listing_date(block.time)
        if published is None:
            continue
        try:
            key = article_key(url)
        except ValueError:
            continue
        snippet = truncate(html_to_text(block.summary), cfg.filter.snippet_chars)
        recognized.setdefault(key, Article(key, html_to_text(block.title), url, name, published, snippet))
    if not recognized:
        raise ValueError("keine Einträge erkannt (Seitenstruktur geändert?)")
    articles = [a for a in recognized.values() if cutoff <= a.published <= now + FUTURE_TOLERANCE]
    articles.sort(key=lambda a: a.published, reverse=True)
    return name, articles


def _decode_download(data: bytes, encoding: str = "") -> bytes:
    if encoding == "gzip" or data[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            data = compressed.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("Feed größer als 10 MB")
    return data


def _curl_download(url: str, cfg: Config, ua: str) -> bytes:
    curl = shutil.which("curl")
    if not curl:
        raise RuntimeError("curl nicht verfügbar")
    command = [
        curl, "-fsSL", "--compressed",
        "--max-time", str(cfg.fetch.timeout_seconds),
        "--max-filesize", str(MAX_FEED_BYTES),
        "-A", ua,
        "-H", f"Accept: {_ACCEPT}",
        url,
    ]
    result = subprocess.run(
        command, capture_output=True, timeout=cfg.fetch.timeout_seconds + 5, check=False
    )
    if result.returncode:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(stderr or f"curl fehlgeschlagen (Exit {result.returncode})")
    return _decode_download(result.stdout)


def _download(url: str, cfg: Config, *, user_agent: str | None = None) -> bytes:
    ua = user_agent or cfg.fetch.user_agent
    headers = {"User-Agent": ua, "Accept": _ACCEPT, "Accept-Encoding": "gzip"}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=cfg.fetch.timeout_seconds) as response:
            data = response.read(MAX_FEED_BYTES + 1)
            encoding = (response.headers.get("Content-Encoding") or "").lower()
        return _decode_download(data, encoding)
    except urllib.error.HTTPError as exc:
        if exc.code != 403:
            raise
        try:
            return _curl_download(url, cfg, ua)
        except Exception:
            if ua == _PODCAST_UA:
                raise
            return _curl_download(url, cfg, _PODCAST_UA)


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


def fetch_all(
    cfg: Config,
    now: datetime,
    feeds: list[Feed] | None = None,
    download: Callable[[str, Config], bytes] | None = None,
) -> list[FeedResult]:
    """Ruft die aktivierten Feeds (bzw. feeds) parallel ab; download ersetzt den Standard-Abruf (z. B. SSRF-Schutz)."""
    feeds = cfg.enabled_feeds if feeds is None else feeds
    fetch = download or _download
    if not feeds:
        return []

    def work(feed: Feed) -> FeedResult:
        parse = parse_listing if feed.type == "html" else parse_feed
        try:
            urls = [feed.url, *( [feed.fallback_url] if feed.fallback_url else [])]
            last_error: Exception | None = None
            for url in urls:
                try:
                    data = _download(url, cfg, user_agent=feed.user_agent) if download is None else fetch(url, cfg)
                    parsed_feed = feed if url == feed.url else feed.model_copy(update={"url": url})
                    name, articles = parse(parsed_feed, data, cfg, now)
                    return FeedResult(feed, name, ok=True, articles=articles)
                except Exception as exc:
                    last_error = exc
            if last_error is None:
                raise ValueError("kein Feed abgerufen")
            raise last_error
        except Exception as exc:
            name = feed.name or urlsplit(feed.url).hostname or feed.url
            return FeedResult(feed, name, ok=False, error=_describe(exc))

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

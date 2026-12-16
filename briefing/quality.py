"""Qualität ohne LLM: Primärquellen-Kennzeichnung und Volltext-Auszüge für die Podcast-Skripte.

Volltext fließt bewusst NICHT in die Bewertung: die Zusammenfassungen entstehen im Bewertungs-Request vor dem
Ranking; Volltext für die Top-N bräuchte einen zweiten Request. Die Skripte von Briefing und Deep Dive sind
ohnehin je ein Request – dort ergänzt der Auszug den Kontext ohne Zusatzkosten.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .config import Config
from .feeds import truncate

if TYPE_CHECKING:
    from .render import BriefingItem

log = logging.getLogger(__name__)

MIN_PARAGRAPH_CHARS = 40
MIN_TEXT_CHARS = 200
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside", "form",
                   "button", "figure", "figcaption"})
_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
_CHARSET = re.compile(rb"""charset=["']?([A-Za-z0-9_.:-]{2,40})""")
_SPACE = re.compile(r"\s+")


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".").removeprefix("www.")


def is_primary(url: str, domains: Sequence[str]) -> bool:
    """Herstellerseite/Primärquelle, wenn der Host einer Domain der Liste entspricht oder darunter liegt."""
    host = host_of(url)
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


class _ReadableParser(HTMLParser):
    """Einfache Readability-Heuristik: Text aus <p>, bevorzugt innerhalb von <article>/<main>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.article: list[str] = []
        self.other: list[str] = []
        self._skip = 0
        self._container = 0
        self._paragraph: list[str] | None = None
        self._in_container = False

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            return
        if tag in _SKIP:
            self._skip += 1
        elif tag in ("article", "main"):
            self._container += 1
        elif tag == "p" and not self._skip:
            self._flush()
            self._paragraph, self._in_container = [], self._container > 0

    def handle_endtag(self, tag):
        if tag in _SKIP and self._skip:
            self._skip -= 1
        elif tag in ("article", "main") and self._container:
            self._flush()
            self._container -= 1
        elif tag == "p":
            self._flush()

    def handle_data(self, data):
        if self._paragraph is not None and not self._skip:
            self._paragraph.append(data)

    def _flush(self) -> None:
        if self._paragraph is None:
            return
        text = _SPACE.sub(" ", "".join(self._paragraph)).strip()
        if len(text) >= MIN_PARAGRAPH_CHARS:
            (self.article if self._in_container else self.other).append(text)
        self._paragraph = None

    def close(self) -> None:
        super().close()
        self._flush()


def extract_text(html: str) -> str:
    parser = _ReadableParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return ""
    article = " ".join(parser.article)
    return article if len(article) >= MIN_TEXT_CHARS else " ".join(parser.article + parser.other)


def decode_html(data: bytes) -> str:
    match = _CHARSET.search(data[:4096])
    encoding = match.group(1).decode("ascii") if match else "utf-8"
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def fetch_fulltexts(
    items: Sequence[BriefingItem], cfg: Config, download: Callable[..., bytes]
) -> dict[str, str]:
    """Auszüge für die Top-N Meldungen nach Score (Abruf über den SSRF-geschützten Downloader des Scouts)."""
    limit = cfg.quality.fulltext_top_n
    top = sorted(items, key=lambda i: (-i.score, -i.published.timestamp()))[:limit]
    if not top:
        return {}
    max_bytes = cfg.quality.fulltext_max_kb * 1024

    def work(item: BriefingItem) -> tuple[str, str]:
        try:
            data = download(item.url, cfg, max_bytes)
        except Exception as exc:
            log.info("Volltext übersprungen (%s): %s", host_of(item.url), str(exc)[:160])
            return item.key, ""
        text = extract_text(decode_html(data))
        if len(text) < MIN_TEXT_CHARS:
            log.info("Volltext übersprungen (%s): kein Artikeltext erkannt", host_of(item.url))
            return item.key, ""
        return item.key, truncate(text, cfg.quality.fulltext_chars)

    with ThreadPoolExecutor(max_workers=min(cfg.fetch.max_workers, len(top))) as pool:
        results = dict(pool.map(work, top))
    return {key: text for key, text in results.items() if text}

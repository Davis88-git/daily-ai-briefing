from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ConfigError(Exception):
    pass


def normalize_base_url(value: str) -> str:
    """Prüft eine http(s)-Basisadresse und ergänzt den abschließenden Schrägstrich."""
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise ValueError(f"ungültige Basis-URL: {value}")
    return value.strip().rstrip("/") + "/"


class _Strict(BaseModel):
    # Tippfehler in config.yaml sollen auffallen statt still ignoriert zu werden.
    model_config = ConfigDict(extra="forbid")


class Site(_Strict):
    title: str = "KI-Briefing"
    short_name: str = "KI-Briefing"
    description: str = "Kuratierte KI-News des Tages"
    timezone: str = "Europe/Berlin"
    # Absolute Adresse der Seite (für Feeds); None = Pages-URL aus dem Workflow (SITE_BASE_URL).
    base_url: str | None = None

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str | None) -> str | None:
        return normalize_base_url(value) if value else None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unbekannte Zeitzone: {value}") from exc
        return value


class Models(_Strict):
    primary: str = Field(min_length=1)
    fallback: str | None = None
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    request_timeout_seconds: int = Field(300, ge=10, le=900)
    max_attempts: int = Field(3, ge=1, le=5)
    retry_backoff_seconds: list[int] = Field(default_factory=lambda: [20, 60])


class Filter(_Strict):
    min_score: int = Field(7, ge=1, le=10)
    lookback_hours: int = Field(24, ge=1, le=168)
    overlap_hours: int = Field(2, ge=0, le=24)
    max_items_per_feed: int = Field(20, ge=1, le=200)
    max_articles_per_request: int = Field(80, ge=1, le=200)
    max_candidates: int = Field(160, ge=1)
    snippet_chars: int = Field(600, ge=100, le=4000)
    min_coverage: float = Field(0.9, gt=0, le=1)
    max_items_on_page: int = Field(40, ge=1)
    max_items_per_source: int = Field(5, ge=1)
    seen_retention_days: int = Field(14, ge=1, le=365)


class Fetch(_Strict):
    timeout_seconds: int = Field(20, ge=1, le=120)
    max_workers: int = Field(8, ge=1, le=32)
    user_agent: str = Field("Mozilla/5.0 (compatible; DailyAIBriefing/1.0; +https://github.com/)", min_length=1)


class Feed(_Strict):
    url: str
    name: str | None = None
    enabled: bool = True
    max_items: int | None = Field(None, ge=1, le=200)
    user_agent: str | None = None
    fallback_url: str | None = None
    inline_transcript: bool = False
    # rss = RSS/Atom; html = News-Übersichtsseite ohne Feed (Titel/Datum/Link aus <article>/<li> mit <time>)
    type: Literal["rss", "html"] = "rss"

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"ungültige Feed-URL: {value}")
        return value

    @field_validator("fallback_url")
    @classmethod
    def _fallback_url(cls, value: str | None) -> str | None:
        return cls._http_url(value) if value else None


class Host(_Strict):
    name: str = Field(min_length=1, max_length=30)
    voice: str = Field(min_length=1)
    style: str = ""


class BriefingAudio(_Strict):
    max_minutes: int = Field(8, ge=2, le=30)
    words_per_article: int = Field(90, ge=30, le=300)       # Ziel = 150 + N × Artikel + 150 × Podcast-Folge
    lead_articles: int = Field(10, ge=3, le=30)
    min_minutes: int = Field(5, ge=1, le=30)                # Untergrenze des Ziels …
    min_articles: int = Field(8, ge=1, le=100)              # … ab so vielen Meldungen
    max_tts_requests: int = Field(6, ge=1, le=30)           # Free-Tier-Schutz inkl. Wiederholungen

    @model_validator(mode="after")
    def _minutes(self) -> BriefingAudio:
        if self.min_minutes > self.max_minutes:
            raise ValueError("audio.briefing.min_minutes darf höchstens audio.briefing.max_minutes sein")
        return self


class Audio(_Strict):
    enabled: bool = True
    language: Literal["de", "en"] = "en"
    briefing: BriefingAudio = Field(default_factory=BriefingAudio)
    words_per_minute: int = Field(150, ge=100, le=220)
    # Mindestlänge: unter min_ratio × Ziel bis zu length_retries Nachbesserungs-Requests (Briefing und Deep Dive).
    min_ratio: float = Field(0.8, gt=0, le=1)
    length_retries: int = Field(2, ge=0, le=3)
    # Weiterer Lauf am selben Tag: Briefing nur neu vertonen ab so vielen neuen Meldungen (0 = immer neu).
    regenerate_min_new_items: int = Field(3, ge=0, le=100)
    tts_model: str = "gemini-3.8-flash-tts"
    tts_fallback: str | None = "gemini-3.8-flash-lite-tts"
    max_words_per_request: int = Field(650, ge=100, le=1500)
    request_timeout_seconds: int = Field(180, ge=30, le=600)
    time_budget_seconds: int = Field(900, ge=60, le=1800)
    bitrate_kbps: Literal[32, 40, 48, 56, 64, 80, 96] = 48
    hosts: list[Host] = Field(
        default_factory=lambda: [
            Host(name="Alex", voice="Puck", style="curious, upbeat news host"),
            Host(name="Mia", voice="Kore", style="calm, knowledgeable tech analyst"),
        ],
        min_length=2,
        max_length=2,
    )

    @model_validator(mode="after")
    def _distinct_hosts(self) -> Audio:
        if self.hosts[0].name.casefold() == self.hosts[1].name.casefold():
            raise ValueError("audio.hosts brauchen zwei verschiedene Namen")
        return self


class Podcasts(_Strict):
    enabled: bool = True
    lookback_hours: int = Field(72, ge=1, le=336)
    max_episodes_per_run: int = Field(5, ge=1, le=20)
    max_transcript_chars: int = Field(100_000, ge=2_000, le=400_000)
    feeds: list[Feed] = Field(default_factory=list)

    @field_validator("feeds")
    @classmethod
    def _rss_only(cls, value: list[Feed]) -> list[Feed]:
        if any(f.type != "rss" for f in value):
            raise ValueError("podcasts.feeds unterstützen nur type: rss")
        return value

    @property
    def enabled_feeds(self) -> list[Feed]:
        return [f for f in self.feeds if f.enabled] if self.enabled else []


_SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")
_DOMAIN = re.compile(r"(?=.{3,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class Scout(_Strict):
    """Quellen-Scouting: neue Feeds erst im Schattenmodus messen, dann per Pull Request vorschlagen."""

    enabled: bool = False
    shadow_days: int = Field(10, ge=3, le=60)               # Mindestdauer im Schattenmodus
    min_items: int = Field(10, ge=1, le=500)                # … mit mindestens so vielen bewerteten Artikeln
    min_hit_rate: float = Field(0.15, ge=0, le=1)           # … und diesem Anteil mit Score >= filter.min_score
    max_shadow_feeds: int = Field(5, ge=1, le=20)
    max_shadow_articles_per_run: int = Field(20, ge=1, le=200)
    max_new_candidates_per_run: int = Field(8, ge=1, le=30)
    lookback_days: int = Field(14, ge=1, le=90)             # Archiv-Fenster für zitierte Domains
    min_mentions: int = Field(2, ge=1, le=50)
    max_feed_age_days: int = Field(14, ge=1, le=90)         # neuester Feed-Eintrag höchstens so alt
    min_feed_entries: int = Field(3, ge=1, le=100)
    languages: list[Literal["de", "en"]] = Field(default_factory=lambda: ["de", "en"], min_length=1)
    stale_feed_days: int = Field(30, ge=7, le=365)          # Aufräumvorschlag für Feeds ohne Treffer
    hn_queries: list[str] = Field(default_factory=lambda: ["LLM", "AI agents", "open-weight model"])
    hn_min_points: int = Field(100, ge=0, le=5000)
    huggingface_papers: bool = False
    reddit: list[str] = Field(default_factory=list)
    grounding: bool = False                                 # 1 Gemini-Request mit Google-Suche je Scout-Lauf
    blocked_domains: list[str] = Field(default_factory=lambda: [
        "github.com", "github.io", "youtube.com", "youtu.be", "x.com", "twitter.com", "linkedin.com", "lnkd.in",
        "facebook.com", "instagram.com", "threads.net", "tiktok.com", "bsky.app", "mastodon.social", "t.me",
        "discord.com", "discord.gg", "reddit.com", "redd.it", "news.ycombinator.com", "ycombinator.com", "arxiv.org",
        "wikipedia.org", "medium.com", "google.com", "goo.gl", "apple.com", "spotify.com", "amazon.com", "amzn.to",
        "t.co", "bit.ly", "aka.ms", "ow.ly", "buff.ly", "tinyurl.com", "huggingface.co", "doi.org", "archive.org",
        "creativecommons.org", "gravatar.com", "feedburner.com", "wordpress.org", "wp.com", "patreon.com",
        "ko-fi.com", "buymeacoffee.com", "imgur.com", "flickr.com", "giphy.com",
    ])

    @field_validator("reddit")
    @classmethod
    def _subreddits(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _SUBREDDIT.fullmatch(name):
                raise ValueError(f"ungültiger Subreddit-Name: {name}")
        return value

    @field_validator("blocked_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        cleaned = [d.strip().lower().removeprefix("www.") for d in value]
        for domain in cleaned:
            if not _DOMAIN.fullmatch(domain):
                raise ValueError(f"ungültige Domain: {domain}")
        return cleaned

    @field_validator("hn_queries")
    @classmethod
    def _queries(cls, value: list[str]) -> list[str]:
        if any(not q.strip() or len(q) > 100 for q in value):
            raise ValueError("scout.hn_queries: Suchbegriffe dürfen nicht leer und höchstens 100 Zeichen lang sein")
        return [q.strip() for q in value]


class Archive(_Strict):
    enabled: bool = True
    retention_days: int = Field(90, ge=7, le=730)
    history_days: int = Field(45, ge=1, le=365)
    max_threads_in_prompt: int = Field(40, ge=0, le=200)
    max_timeline_entries: int = Field(20, ge=2, le=200)
    # Tagesbriefing kumulativ: weitere Läufe am selben Tag zeigen auch die bereits archivierten Meldungen des Tages.
    carry_over: bool = True
    summary_chars: int = Field(400, ge=100, le=600)     # Zusammenfassung je Meldung im Archiv (Seite, Skripte)

    @model_validator(mode="after")
    def _history_within_retention(self) -> Archive:
        if self.history_days > self.retention_days:
            raise ValueError("archive.history_days darf höchstens archive.retention_days sein")
        return self


class Deepdive(_Strict):
    enabled: bool = True
    max_per_day: int = Field(1, ge=1, le=3)
    min_items_today: int = Field(2, ge=1, le=20)        # Auslöser: so viele Meldungen des Strangs heute …
    min_max_score: int = Field(9, ge=1, le=10)          # … oder eine Meldung mit mindestens diesem Score
    min_timeline_entries: int = Field(2, ge=1, le=200)  # Strang braucht so viele Meldungen insgesamt
    cooldown_days: int = Field(7, ge=0, le=90)
    min_minutes: int = Field(12, ge=3, le=40)
    max_minutes: int = Field(20, ge=3, le=40)
    time_budget_seconds: int = Field(1200, ge=60, le=3600)
    max_tts_requests: int = Field(8, ge=1, le=30)
    fulltext_max_articles: int = Field(8, ge=0, le=20)  # Volltext für heutige Meldungen + Timeline (0 = aus)
    fulltext_chars: int = Field(3000, ge=200, le=8000)
    fallback: bool = True                               # sonst: Strang/Meldung mit höchstem Score heute …
    fallback_min_score: int = Field(8, ge=1, le=10)     # … ab diesem Score, auch ohne Vorgeschichte

    @model_validator(mode="after")
    def _minutes(self) -> Deepdive:
        if self.min_minutes > self.max_minutes:
            raise ValueError("deepdive.min_minutes darf höchstens deepdive.max_minutes sein")
        return self


class Episodes(_Strict):
    enabled: bool = True
    retention_days: int = Field(60, ge=1, le=365)
    max_total_mb: int = Field(300, ge=10, le=900)       # GitHub Pages: max. 1 GB je Seite


class ArticleFeeds(_Strict):
    enabled: bool = True
    top_min_score: int = Field(8, ge=1, le=10)
    max_days: int = Field(14, ge=1, le=90)
    max_entries: int = Field(100, ge=10, le=500)


def _clean_domains(value: list[str]) -> list[str]:
    cleaned = [d.strip().lower().removeprefix("www.") for d in value]
    for domain in cleaned:
        if not _DOMAIN.fullmatch(domain):
            raise ValueError(f"ungültige Domain: {domain}")
    return cleaned


class Pages(_Strict):
    """Archivseiten je Tag, Themenseiten je Strang und clientseitige Suche (alles aus archive.json, ohne LLM)."""

    enabled: bool = True
    search: bool = True
    topic_pages: bool = True
    max_index_items: int = Field(3000, ge=50, le=20_000)    # Suchindex: neueste N Meldungen
    summary_chars: int = Field(200, ge=0, le=400)           # gekürzte Zusammenfassung im Suchindex
    max_topic_pages: int = Field(300, ge=1, le=2000)        # Themenseiten: zuletzt aktualisierte N Stränge


class Weekly(_Strict):
    """Wochenrückblick: 1 Gemini-Request pro Woche aus archive.json."""

    enabled: bool = True
    weekday: int = Field(6, ge=0, le=6)                     # 0 = Montag … 6 = Sonntag
    catch_up_days: int = Field(1, ge=0, le=5)               # verpassten Rückblick bis N Tage später nachholen
    max_threads: int = Field(12, ge=1, le=40)
    max_items: int = Field(20, ge=0, le=60)
    max_timeline_entries: int = Field(10, ge=2, le=50)
    retention_weeks: int = Field(26, ge=1, le=104)
    audio: bool = False                                     # zusätzlich als Podcast-Folge (kind weekly)
    max_minutes: int = Field(8, ge=2, le=20)
    max_tts_requests: int = Field(4, ge=1, le=20)
    time_budget_seconds: int = Field(900, ge=60, le=1800)


class Metrics(_Strict):
    """Betriebskennzahlen je Lauf (data/metrics.json) und Statusseite."""

    enabled: bool = True
    retention_days: int = Field(60, ge=7, le=365)
    status_page: bool = True
    feed_outage_days: int = Field(3, ge=2, le=30)           # Warnung ab N Tagen Ausfall in Folge
    max_requests_per_day: int = Field(20, ge=1, le=100_000)       # Text-Requests (Free-Tier-RPD, selbst eintragen)
    max_tts_requests_per_day: int = Field(15, ge=1, le=100_000)
    warn_ratio: float = Field(0.8, gt=0, le=1)


class Cluster(_Strict):
    """Meldungen desselben Themenstrangs am selben Tag als eine Karte (braucht archive für die Strang-Zuordnung)."""

    enabled: bool = True
    max_per_cluster: int = Field(4, ge=2, le=10)


_DEFAULT_PRIMARY = [
    "openai.com", "anthropic.com", "deepmind.google", "blog.google", "research.google", "ai.google.dev",
    "ai.meta.com", "about.fb.com", "engineering.fb.com", "microsoft.com", "blogs.microsoft.com", "nvidia.com",
    "mistral.ai", "huggingface.co", "github.blog", "aws.amazon.com", "x.ai", "cohere.com", "stability.ai",
    "machinelearning.apple.com", "arxiv.org", "europa.eu",
]


class Quality(_Strict):
    """Volltext-Auszüge für die Podcast-Skripte (0 = aus) und deterministisches Badge „Primärquelle“."""

    fulltext_top_n: int = Field(0, ge=0, le=20)             # 0 = aus
    fulltext_chars: int = Field(1500, ge=200, le=5000)
    fulltext_max_kb: int = Field(1024, ge=64, le=5120)
    primary_badge: bool = True
    primary_domains: list[str] = Field(default_factory=lambda: list(_DEFAULT_PRIMARY))

    @field_validator("primary_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        return _clean_domains(value)


_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")


class FeedbackConfig(_Strict):
    """👍/👎 nur im Browser (localStorage); Export bzw. vorbefüllter Issue-Link erst nach Klick."""

    enabled: bool = True
    repo: str | None = None                                 # "owner/repo"; None = aus site.base_url/SITE_BASE_URL

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str | None) -> str | None:
        if value is not None and not _REPO.fullmatch(value):
            raise ValueError(f"feedback.repo muss owner/repo sein: {value}")
        return value


class Config(_Strict):
    site: Site = Field(default_factory=Site)
    language: Literal["de", "en"] = "de"
    audience: str = "technisch interessierte Leserinnen und Leser"
    models: Models
    filter: Filter = Field(default_factory=Filter)
    fetch: Fetch = Field(default_factory=Fetch)
    interests: list[str] = Field(min_length=1)
    exclusions: list[str] = Field(default_factory=list)
    categories: list[str] = Field(min_length=2)
    tags: list[str] = Field(default_factory=list)
    feeds: list[Feed] = Field(min_length=1)
    podcasts: Podcasts = Field(default_factory=Podcasts)
    audio: Audio = Field(default_factory=lambda: Audio(enabled=False))
    # Ohne Abschnitt in config.yaml aus: Verhalten wie vor Einführung des Archivs.
    archive: Archive = Field(default_factory=lambda: Archive(enabled=False))
    deepdive: Deepdive = Field(default_factory=lambda: Deepdive(enabled=False))
    episodes: Episodes = Field(default_factory=lambda: Episodes(enabled=False))
    article_feeds: ArticleFeeds = Field(default_factory=ArticleFeeds)
    scout: Scout = Field(default_factory=Scout)
    pages: Pages = Field(default_factory=lambda: Pages(enabled=False))
    weekly: Weekly = Field(default_factory=lambda: Weekly(enabled=False))
    metrics: Metrics = Field(default_factory=lambda: Metrics(enabled=False))
    cluster: Cluster = Field(default_factory=lambda: Cluster(enabled=False))
    quality: Quality = Field(default_factory=lambda: Quality(primary_badge=False))
    feedback: FeedbackConfig = Field(default_factory=lambda: FeedbackConfig(enabled=False))

    @field_validator("categories")
    @classmethod
    def _unique_categories(cls, value: list[str]) -> list[str]:
        cleaned = [c.strip() for c in value]
        if any(not c for c in cleaned) or len({c.casefold() for c in cleaned}) != len(cleaned):
            raise ValueError("Kategorien müssen eindeutig und nicht leer sein")
        return cleaned

    @field_validator("tags")
    @classmethod
    def _valid_tags(cls, value: list[str]) -> list[str]:
        cleaned = [" ".join(t.split()) for t in value]
        if len(cleaned) > 20:
            raise ValueError("tags: höchstens 20 Tags erlaubt")
        if any(not t or len(t) > 40 for t in cleaned):
            raise ValueError("tags: jeder Tag muss 1–40 Zeichen lang sein")
        if len({t.casefold() for t in cleaned}) != len(cleaned):
            raise ValueError("tags müssen eindeutig sein")
        return cleaned

    @model_validator(mode="after")
    def _consistent(self) -> Config:
        if not self.enabled_feeds:
            raise ValueError("mindestens ein Feed muss aktiviert sein")
        if self.filter.max_candidates > 2 * self.filter.max_articles_per_request:
            raise ValueError(
                "filter.max_candidates darf höchstens 2 × filter.max_articles_per_request sein"
            )
        if self.scout.enabled and self.scout.max_shadow_articles_per_run > self.filter.max_articles_per_request:
            raise ValueError("scout.max_shadow_articles_per_run darf höchstens filter.max_articles_per_request sein")
        if self.audio.enabled and self.audio.briefing.max_minutes * self.audio.words_per_minute > (
            self.audio.briefing.max_tts_requests * self.audio.max_words_per_request
        ):
            raise ValueError(
                "audio.briefing.max_minutes × audio.words_per_minute passt nicht in "
                "audio.briefing.max_tts_requests × audio.max_words_per_request"
            )
        if self.deepdive.enabled:
            if not (self.audio.enabled and self.archive.enabled and self.episodes.enabled):
                raise ValueError("deepdive.enabled erfordert audio.enabled, archive.enabled und episodes.enabled")
            if self.deepdive.max_minutes * self.audio.words_per_minute > (
                self.deepdive.max_tts_requests * self.audio.max_words_per_request
            ):
                raise ValueError(
                    "deepdive.max_minutes × audio.words_per_minute passt nicht in "
                    "deepdive.max_tts_requests × audio.max_words_per_request"
                )
        if self.pages.enabled and not self.archive.enabled:
            raise ValueError("pages.enabled erfordert archive.enabled")
        if self.weekly.enabled and not self.archive.enabled:
            raise ValueError("weekly.enabled erfordert archive.enabled")
        if self.cluster.enabled and not self.archive.enabled:
            raise ValueError("cluster.enabled erfordert archive.enabled (Gruppierung über Themenstränge)")
        if self.weekly.enabled and self.weekly.audio:
            if not (self.audio.enabled and self.episodes.enabled):
                raise ValueError("weekly.audio erfordert audio.enabled und episodes.enabled")
            if self.weekly.max_minutes * self.audio.words_per_minute > (
                self.weekly.max_tts_requests * self.audio.max_words_per_request
            ):
                raise ValueError(
                    "weekly.max_minutes × audio.words_per_minute passt nicht in "
                    "weekly.max_tts_requests × audio.max_words_per_request"
                )
        if self.quality.fulltext_top_n and not self.audio.enabled:
            raise ValueError("quality.fulltext_top_n > 0 erfordert audio.enabled (Volltext fließt nur in die Podcast-Skripte)")
        return self

    @property
    def enabled_feeds(self) -> list[Feed]:
        return [f for f in self.feeds if f.enabled]


def load_config(path: Path) -> Config:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: YAML-Mapping erwartet")
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ConfigError(Exception):
    pass


class _Strict(BaseModel):
    # Tippfehler in config.yaml sollen auffallen statt still ignoriert zu werden.
    model_config = ConfigDict(extra="forbid")


class Site(_Strict):
    title: str = "KI-Briefing"
    short_name: str = "KI-Briefing"
    description: str = "Kuratierte KI-News des Tages"
    timezone: str = "Europe/Berlin"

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

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"ungültige Feed-URL: {value}")
        return value


class Host(_Strict):
    name: str = Field(min_length=1, max_length=30)
    voice: str = Field(min_length=1)
    style: str = ""


class Audio(_Strict):
    enabled: bool = True
    language: Literal["de", "en"] = "en"
    max_minutes: int = Field(12, ge=2, le=30)
    words_per_minute: int = Field(150, ge=100, le=220)
    tts_model: str = "gemini-3.8-flash-tts"
    tts_fallback: str | None = "gemini-3.8-flash-lite-tts"
    max_words_per_request: int = Field(650, ge=100, le=1500)
    request_timeout_seconds: int = Field(180, ge=30, le=600)
    time_budget_seconds: int = Field(600, ge=60, le=1800)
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

    @property
    def enabled_feeds(self) -> list[Feed]:
        return [f for f in self.feeds if f.enabled] if self.enabled else []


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
    feeds: list[Feed] = Field(min_length=1)
    podcasts: Podcasts = Field(default_factory=Podcasts)
    audio: Audio = Field(default_factory=lambda: Audio(enabled=False))

    @field_validator("categories")
    @classmethod
    def _unique_categories(cls, value: list[str]) -> list[str]:
        cleaned = [c.strip() for c in value]
        if any(not c for c in cleaned) or len({c.casefold() for c in cleaned}) != len(cleaned):
            raise ValueError("Kategorien müssen eindeutig und nicht leer sein")
        return cleaned

    @model_validator(mode="after")
    def _consistent(self) -> Config:
        if not self.enabled_feeds:
            raise ValueError("mindestens ein Feed muss aktiviert sein")
        if self.filter.max_candidates > 2 * self.filter.max_articles_per_request:
            raise ValueError(
                "filter.max_candidates darf höchstens 2 × filter.max_articles_per_request sein"
            )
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

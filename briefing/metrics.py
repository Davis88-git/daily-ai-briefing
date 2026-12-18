"""Betriebskennzahlen je Lauf (data/metrics.json, rollierend) und Warnungen für Feed-Ausfälle und Quote."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import Metrics as MetricsConfig

VERSION = 1
MAX_RUNS_PER_DAY = 6
MAX_REASON_CHARS = 300
_FIELDS = ("requests", "tts_requests", "feeds", "candidates", "checked", "items", "tts_seconds", "episode_bytes")
# Je Art (briefing/deepdive): Skriptlänge, Ziel und Nachbesserungen; nur vorhanden, wenn erfasst.
_LENGTH_FIELDS = ("script_words", "target_words", "length_retries")


def run_entry(
    *, now: datetime, today: date, requests: int, tts_requests: int, models: Sequence[str], feeds: int,
    failed_feeds: Sequence[str], candidates: int, checked: int, items: int, tts_seconds: int, episode_bytes: int,
    dry_run: bool = False, script_words: Mapping[str, int] | None = None, target_words: Mapping[str, int] | None = None,
    length_retries: Mapping[str, int] | None = None, deepdive_skipped_reason: str = "",
) -> dict:
    entry = {
        "at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "date": today.isoformat(),
        "requests": requests, "tts_requests": tts_requests, "models": list(dict.fromkeys(models)), "feeds": feeds,
        "failed_feeds": sorted(set(failed_feeds)), "candidates": candidates, "checked": checked, "items": items,
        "tts_seconds": tts_seconds, "episode_bytes": episode_bytes,
    }
    for name, values in zip(_LENGTH_FIELDS, (script_words, target_words, length_retries)):
        if values:
            entry[name] = {str(k): int(v) for k, v in sorted(values.items())}
    if deepdive_skipped_reason:
        entry["deepdive_skipped_reason"] = deepdive_skipped_reason[:MAX_REASON_CHARS]
    if dry_run:
        entry["dry_run"] = True
    return entry


def _run(raw: dict) -> dict:
    entry = {"at": str(raw["at"]), "date": date.fromisoformat(str(raw["date"])).isoformat()}
    datetime.fromisoformat(entry["at"].replace("Z", "+00:00"))
    for name in _FIELDS:
        entry[name] = int(raw.get(name) or 0)
    entry["models"] = [str(m) for m in raw.get("models") or []]
    entry["failed_feeds"] = [str(f) for f in raw.get("failed_feeds") or []]
    for name in _LENGTH_FIELDS:
        if raw.get(name):
            entry[name] = {str(k): int(v) for k, v in sorted(dict(raw[name]).items())}
    if raw.get("deepdive_skipped_reason"):
        entry["deepdive_skipped_reason"] = str(raw["deepdive_skipped_reason"])[:MAX_REASON_CHARS]
    if raw.get("dry_run"):
        entry["dry_run"] = True
    return entry


@dataclass
class MetricsStore:
    path: Path
    runs: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> MetricsStore:
        """Fehlende Datei = leer. Unlesbar = ValueError (wird nicht überschrieben)."""
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != VERSION:
                raise ValueError(f"unbekannte Version {data.get('version')!r}")
            runs = [_run(raw) for raw in data.get("runs") or []]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path} unlesbar: {exc}") from exc
        return cls(path, sorted(runs, key=lambda r: r["at"]))

    def add(self, entry: dict) -> None:
        self.runs.append(entry)
        self.runs.sort(key=lambda r: r["at"])

    def prune(self, today: date, retention_days: int) -> int:
        cutoff = (today - timedelta(days=retention_days)).isoformat()
        before = len(self.runs)
        self.runs = [r for r in self.runs if r["date"] >= cutoff][-retention_days * MAX_RUNS_PER_DAY:]
        return before - len(self.runs)

    def save(self) -> None:
        lines = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in self.runs)
        text = f'{{"version":{VERSION},\n"runs":[\n{lines}\n]}}\n'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)


def real_runs(runs: Sequence[dict]) -> list[dict]:
    return [r for r in runs if not r.get("dry_run")]


def last_per_day(runs: Sequence[dict]) -> list[tuple[str, dict]]:
    days: dict[str, dict] = {}
    for run in sorted(runs, key=lambda r: r["at"]):
        days[run["date"]] = run
    return sorted(days.items())


def feed_outages(runs: Sequence[dict], threshold: int) -> dict[str, int]:
    """Feeds, die im letzten Lauf ausfielen und an mindestens threshold Lauftagen in Folge (je letzter Lauf)."""
    days = last_per_day(runs)
    if not days:
        return {}
    result: dict[str, int] = {}
    for name in days[-1][1].get("failed_feeds") or []:
        streak = 0
        for _, run in reversed(days):
            if name not in (run.get("failed_feeds") or []):
                break
            streak += 1
        if streak >= threshold:
            result[name] = streak
    return result


def quota_usage(runs: Sequence[dict], today: date) -> tuple[int, int]:
    day = today.isoformat()
    todays = [r for r in real_runs(runs) if r["date"] == day]
    return sum(r["requests"] for r in todays), sum(r["tts_requests"] for r in todays)


def warnings_for(runs: Sequence[dict], today: date, cfg: MetricsConfig) -> list[str]:
    real = real_runs(runs)
    warnings = [
        f"Feed „{name}“ seit {days} Lauftagen in Folge nicht erreichbar"
        for name, days in sorted(feed_outages(real, cfg.feed_outage_days).items())
    ]
    text, tts = quota_usage(real, today)
    for label, used, limit in (("Gemini-Text-Requests", text, cfg.max_requests_per_day),
                               ("TTS-Requests", tts, cfg.max_tts_requests_per_day)):
        if used >= cfg.warn_ratio * limit:
            warnings.append(f"Quote knapp: {used}/{limit} {label} heute ({used / limit:.0%})")
    return warnings


def daily_series(runs: Sequence[dict], name: str, *, total: bool) -> list[tuple[str, int]]:
    """Wert je Tag: Summe aller Läufe (total) oder letzter Lauf des Tages."""
    if not total:
        return [(day, run[name]) for day, run in last_per_day(runs)]
    sums: dict[str, int] = {}
    for run in runs:
        sums[run["date"]] = sums.get(run["date"], 0) + run[name]
    return sorted(sums.items())


def sparkline(values: Sequence[float], width: int = 120, height: int = 30, pad: int = 2) -> str:
    """Punkte für <polyline> (nur Zahlen, daher ohne Escaping einbettbar)."""
    if not values:
        return ""
    if len(values) == 1:
        values = [values[0], values[0]]
    low, high = min(values), max(values)
    span = (high - low) or 1
    step = (width - 2 * pad) / (len(values) - 1)
    return " ".join(
        f"{pad + i * step:.1f},{height - pad - (v - low) / span * (height - 2 * pad):.1f}" for i, v in enumerate(values)
    )

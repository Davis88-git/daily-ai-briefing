"""Gedächtnis des Briefings: Themenstränge mit Timeline und die Meldungen der letzten Tage (data/archive.json)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Archive as ArchiveConfig
from .feeds import normalize_url, truncate
from .llm import Assessment
from .render import BriefingItem, PodcastItem, ThreadBadge

log = logging.getLogger(__name__)

VERSION = 1
MAX_SLUG_CHARS = 60
MAX_STATUS_CHARS = 160
HISTORY_PER_THREAD = 3
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass
class TimelineEntry:
    date: str
    headline: str
    url: str
    source: str
    key: str


@dataclass
class Thread:
    id: str
    title: str
    first_seen: str
    last_updated: str
    status: str = ""
    timeline: list[TimelineEntry] = field(default_factory=list)


@dataclass(frozen=True)
class HistoryEntry:
    date: str
    days_ago: int
    source: str
    headline: str
    point: str
    url: str = ""
    key: str = ""


@dataclass(frozen=True)
class ThreadHistory:
    id: str
    title: str
    earlier: tuple[HistoryEntry, ...]


def slugify(title: str) -> str:
    """Stabile Strang-ID aus dem Titel; gleicher Titel = gleicher Strang."""
    text = title.casefold()
    for umlaut, ascii_form in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        text = text.replace(umlaut, ascii_form)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(slug) > MAX_SLUG_CHARS:
        slug = slug[:MAX_SLUG_CHARS].rsplit("-", 1)[0]
    return slug or "thread-" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:8]


def _iso(value: object) -> str:
    return date.fromisoformat(str(value)).isoformat()


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(_STAMP)


def _when(value: object, fallback: datetime) -> datetime:
    """Gespeicherter UTC-Zeitpunkt; ältere Einträge ohne Feld (oder unlesbar) bekommen fallback."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return fallback
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def status_from(item: BriefingItem) -> str:
    """Deterministischer Strang-Stand: erster Satz der neuesten Zusammenfassung (sonst Feed-Titel)."""
    text = " ".join((item.summary or item.title).split())
    return truncate(_SENTENCE_END.split(text, maxsplit=1)[0], MAX_STATUS_CHARS)


@dataclass
class ArchiveStore:
    path: Path
    threads: dict[str, Thread] = field(default_factory=dict)
    days: dict[str, list[dict]] = field(default_factory=dict)
    # Podcast-Folgen der Seite je Tag – nur für weitere Läufe am selben Tag (Carry-over), nur der aktuelle Tag bleibt.
    podcasts: dict[str, list[dict]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> ArchiveStore:
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != VERSION:
                raise ValueError(f"unbekannte Version {data.get('version')!r}")
            threads: dict[str, Thread] = {}
            for raw in data.get("threads") or []:
                timeline = [
                    TimelineEntry(_iso(e["date"]), str(e["headline"]), str(e["url"]), str(e["source"]), str(e["key"]))
                    for e in raw.get("timeline") or []
                ]
                thread = Thread(
                    str(raw["id"]), str(raw["title"]), _iso(raw["first_seen"]), _iso(raw["last_updated"]),
                    str(raw.get("status") or ""), timeline,
                )
                threads[thread.id] = thread
            days = {
                _iso(day): [dict(entry) for entry in entries if isinstance(entry, dict)]
                for day, entries in (data.get("days") or {}).items()
            }
            podcasts = {
                _iso(day): [dict(entry) for entry in entries if isinstance(entry, dict)]
                for day, entries in (data.get("podcasts") or {}).items()
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning("%s unlesbar (%s) – starte ohne Historie", path, exc)
            return cls(path)
        return cls(path, threads, days, podcasts)

    def prune(self, today: date, retention_days: int) -> tuple[int, int]:
        """Entfernt Tage und inaktive Stränge außerhalb der Aufbewahrung. Rückgabe: (Stränge, Tage)."""
        cutoff = (today - timedelta(days=retention_days)).isoformat()
        stale = [tid for tid, t in self.threads.items() if t.last_updated < cutoff]
        for tid in stale:
            del self.threads[tid]
        old_days = [day for day in self.days if day < cutoff]
        for day in old_days:
            del self.days[day]
        self.podcasts = {day: entries for day, entries in self.podcasts.items() if day >= today.isoformat()}
        return len(stale), len(old_days)

    def prompt_threads(self, today: date, cfg: ArchiveConfig) -> list[dict[str, str]]:
        """Kompakte Liste offener Stränge für den Bewertungs-Request, neueste zuerst."""
        cutoff = (today - timedelta(days=cfg.history_days)).isoformat()
        active = [t for t in self.threads.values() if t.last_updated >= cutoff]
        active.sort(key=lambda t: (t.last_updated, len(t.timeline)), reverse=True)
        return [
            {"id": t.id, "title": t.title, "status": t.status, "last_updated": t.last_updated}
            for t in active[: cfg.max_threads_in_prompt]
        ]

    def _resolve(self, verdict: Assessment | None, day: str) -> str | None:
        if verdict is None:
            return None
        if verdict.thread_id and verdict.thread_id in self.threads:
            return verdict.thread_id
        if not verdict.new_thread_title:
            return None
        thread_id = slugify(verdict.new_thread_title)
        if thread_id not in self.threads:
            self.threads[thread_id] = Thread(thread_id, verdict.new_thread_title, day, day)
        return thread_id

    def record(
        self, items: list[BriefingItem], assessments: Mapping[str, Assessment], today: date, cfg: ArchiveConfig
    ) -> list[BriefingItem]:
        """Legt die Meldungen der Seite ab und schreibt Stränge fort (nur im Speicher; save() separat).

        Rückgabe: dieselben Meldungen mit aufgelöster thread_id. Titel, URL und Quelle stammen aus dem Feed.
        """
        day = today.isoformat()
        day_items = self.days.setdefault(day, [])
        known = {str(e.get("key")) for e in day_items}
        updated: set[str] = set()
        resolved: dict[str, str | None] = {}
        # Höchster Score zuerst: bestimmt den Strang-Stand des Tages.
        for item in sorted(items, key=lambda i: i.score, reverse=True):
            thread_id = self._resolve(assessments.get(item.key), day)
            if thread_id:
                thread = self.threads[thread_id]
                if all(e.key != item.key for e in thread.timeline):
                    thread.timeline.append(TimelineEntry(day, item.title, item.url, item.source, item.key))
                    thread.timeline.sort(key=lambda e: e.date)
                    del thread.timeline[: -cfg.max_timeline_entries]
                thread.last_updated = max(thread.last_updated, day)
                if thread_id not in updated:
                    thread.status = status_from(item)
                    updated.add(thread_id)
            if item.key not in known:
                entry = {
                    "key": item.key, "title": item.title, "url": item.url, "source": item.source,
                    "score": item.score, "category": item.category,
                    "summary": truncate(item.summary, cfg.summary_chars), "published": _stamp(item.published),
                }
                if thread_id:
                    entry["thread_id"] = thread_id
                day_items.append(entry)
                known.add(item.key)
            resolved[item.key] = thread_id
        if not day_items:
            del self.days[day]
        return [replace(i, thread_id=resolved[i.key]) for i in items]

    def day_items(
        self, today: date, tz: str, categories: Sequence[str], min_score: int, exclude: Iterable[str] = ()
    ) -> list[BriefingItem]:
        """Bereits archivierte Meldungen des (lokalen) Tages als Seitenmeldungen (Carry-over weiterer Läufe).

        Ohne gespeicherte Veröffentlichungszeit (ältere Einträge) gilt 00:00 Uhr Ortszeit des Tages; unbekannte
        Kategorien landen in der Auffangkategorie (letzte), Meldungen unter min_score entfallen.
        """
        fallback = datetime.combine(today, time(), tzinfo=ZoneInfo(tz))
        skip = set(exclude)
        result: list[BriefingItem] = []
        for entry in self.days.get(today.isoformat(), []):
            key, title, url = str(entry.get("key") or ""), str(entry.get("title") or ""), str(entry.get("url") or "")
            score = _int(entry.get("score"))
            if not key or not title or not url or key in skip or score < min_score:
                continue
            category = str(entry.get("category") or "")
            thread_id = str(entry.get("thread_id") or "") or None
            result.append(BriefingItem(
                title, url, str(entry.get("source") or ""), _when(entry.get("published"), fallback),
                category if category in categories else categories[-1], score, str(entry.get("summary") or ""),
                key, thread_id if thread_id in self.threads else None,
            ))
            skip.add(key)
        return result

    def record_podcasts(self, items: Sequence[PodcastItem], today: date, cfg: ArchiveConfig) -> None:
        """Legt die Podcast-Folgen der Seite für weitere Läufe am selben Tag ab (ohne Dubletten per URL)."""
        if not items:
            return
        entries = self.podcasts.setdefault(today.isoformat(), [])
        known = {normalize_url(str(e.get("url") or "")) for e in entries}
        for item in items:
            if normalize_url(item.url) in known:
                continue
            entries.append({
                "title": item.title, "url": item.url, "show": item.show, "published": _stamp(item.published),
                "duration": item.duration_minutes, "score": item.score,
                "summary": truncate(item.summary, cfg.summary_chars), "points": list(item.key_points),
            })
            known.add(normalize_url(item.url))

    def day_podcasts(self, today: date, tz: str, exclude_urls: Iterable[str] = ()) -> list[PodcastItem]:
        fallback = datetime.combine(today, time(), tzinfo=ZoneInfo(tz))
        skip = {normalize_url(u) for u in exclude_urls}
        result: list[PodcastItem] = []
        for entry in self.podcasts.get(today.isoformat(), []):
            title, url = str(entry.get("title") or ""), str(entry.get("url") or "")
            if not title or not url or normalize_url(url) in skip:
                continue
            duration = _int(entry.get("duration"), 0) or None
            points = tuple(str(p) for p in entry.get("points") or [] if str(p).strip())
            result.append(PodcastItem(
                title, url, str(entry.get("show") or ""), _when(entry.get("published"), fallback), duration,
                _int(entry.get("score")), str(entry.get("summary") or ""), points,
            ))
            skip.add(normalize_url(url))
        return result

    def history(self, items: list[BriefingItem], today: date, history_days: int) -> list[ThreadHistory]:
        """Vorgeschichte (vor heute, innerhalb history_days) der Stränge heutiger Meldungen."""
        day = today.isoformat()
        cutoff = (today - timedelta(days=history_days)).isoformat()
        today_keys = {i.key for i in items}
        summaries = {(d, str(e.get("key"))): str(e.get("summary") or "") for d, es in self.days.items() for e in es}
        result: list[ThreadHistory] = []
        for thread_id in dict.fromkeys(i.thread_id for i in items if i.thread_id):
            thread = self.threads.get(thread_id)
            if thread is None:
                continue
            earlier = [e for e in thread.timeline if cutoff <= e.date < day and e.key not in today_keys]
            entries = tuple(
                HistoryEntry(
                    e.date, (today - date.fromisoformat(e.date)).days, e.source, e.headline,
                    summaries.get((e.date, e.key)) or e.headline,
                )
                for e in earlier[-HISTORY_PER_THREAD:]
            )
            if entries:
                result.append(ThreadHistory(thread.id, thread.title, entries))
        return result

    def timeline(self, thread_id: str, today: date) -> list[HistoryEntry]:
        """Komplette gespeicherte Timeline eines Strangs (inkl. heute) mit Kernaussage aus den Tagesmeldungen."""
        thread = self.threads.get(thread_id)
        if thread is None:
            return []
        summaries = {(d, str(e.get("key"))): str(e.get("summary") or "") for d, es in self.days.items() for e in es}
        return [
            HistoryEntry(e.date, (today - date.fromisoformat(e.date)).days, e.source, e.headline,
                         summaries.get((e.date, e.key)) or e.headline, e.url, e.key)
            for e in thread.timeline
        ]

    def badges(self, items: list[BriefingItem]) -> dict[str, ThreadBadge]:
        """Anzeige „Teil von …“ nur für Stränge mit mindestens zwei Meldungen."""
        result: dict[str, ThreadBadge] = {}
        for thread_id in {i.thread_id for i in items if i.thread_id}:
            thread = self.threads.get(thread_id)
            if thread and len(thread.timeline) >= 2:
                result[thread_id] = ThreadBadge(thread.title, date.fromisoformat(thread.first_seen), len(thread.timeline))
        return result

    def save(self) -> None:
        # Kompakt, aber zeilenweise (ein Strang bzw. eine Meldung je Zeile) – kleine Git-Diffs.
        def line(obj: object) -> str:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

        threads = ",\n".join(line(asdict(self.threads[tid])) for tid in sorted(self.threads))
        days = ",\n".join(
            f"{line(day)}:[\n" + ",\n".join(line(e) for e in self.days[day]) + "\n]" for day in sorted(self.days)
        )
        podcasts = ",\n".join(
            f"{line(day)}:[\n" + ",\n".join(line(e) for e in self.podcasts[day]) + "\n]"
            for day in sorted(self.podcasts) if self.podcasts[day]
        )
        tail = f',\n"podcasts":{{\n{podcasts}\n}}' if podcasts else ""
        text = f'{{"version":{VERSION},\n"threads":[\n{threads}\n],\n"days":{{\n{days}\n}}{tail}}}\n'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

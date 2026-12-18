"""Gedächtnis des Briefings: Themenstränge mit Timeline und die Meldungen der letzten Tage (data/archive.json)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path

from .config import Archive as ArchiveConfig
from .feeds import truncate
from .llm import Assessment
from .render import BriefingItem, ThreadBadge

log = logging.getLogger(__name__)

VERSION = 1
MAX_SLUG_CHARS = 60
MAX_STATUS_CHARS = 160
MAX_DAY_SUMMARY_CHARS = 200
HISTORY_PER_THREAD = 3
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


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


def status_from(item: BriefingItem) -> str:
    """Deterministischer Strang-Stand: erster Satz der neuesten Zusammenfassung (sonst Feed-Titel)."""
    text = " ".join((item.summary or item.title).split())
    return truncate(_SENTENCE_END.split(text, maxsplit=1)[0], MAX_STATUS_CHARS)


@dataclass
class ArchiveStore:
    path: Path
    threads: dict[str, Thread] = field(default_factory=dict)
    days: dict[str, list[dict]] = field(default_factory=dict)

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
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning("%s unlesbar (%s) – starte ohne Historie", path, exc)
            return cls(path)
        return cls(path, threads, days)

    def prune(self, today: date, retention_days: int) -> tuple[int, int]:
        """Entfernt Tage und inaktive Stränge außerhalb der Aufbewahrung. Rückgabe: (Stränge, Tage)."""
        cutoff = (today - timedelta(days=retention_days)).isoformat()
        stale = [tid for tid, t in self.threads.items() if t.last_updated < cutoff]
        for tid in stale:
            del self.threads[tid]
        old_days = [day for day in self.days if day < cutoff]
        for day in old_days:
            del self.days[day]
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
                    "summary": truncate(item.summary, MAX_DAY_SUMMARY_CHARS),
                }
                if thread_id:
                    entry["thread_id"] = thread_id
                day_items.append(entry)
                known.add(item.key)
            resolved[item.key] = thread_id
        if not day_items:
            del self.days[day]
        return [replace(i, thread_id=resolved[i.key]) for i in items]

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
        text = f'{{"version":{VERSION},\n"threads":[\n{threads}\n],\n"days":{{\n{days}\n}}}}\n'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

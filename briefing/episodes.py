"""Episodenarchiv (data/episodes.json): veröffentlichte Folgen (Briefing, Deep Dive, Wochenrückblick) für Seite und Podcast-Feed.

Im Workflow: python -m briefing.episodes files [PFAD] listet die Dateien (MP3 + Transkript), die dauerhaft
aufbewahrt werden (nur Standardbibliothek).
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .audio import AudioEpisode, Turn

VERSION = 1
KINDS = ("briefing", "deepdive", "weekly")
MAX_TRANSCRIPT_CHARS = 400
# Nur so benannte Dateien verwaltet das Archiv (schützt auch vor Pfadangaben im Index).
EPISODE_FILE = re.compile(r"^(?:briefing|deepdive|weekly)-[A-Za-z0-9-]+\.(?:mp3|txt)$")


@dataclass
class EpisodeEntry:
    id: str
    kind: str
    title: str
    date: str
    published: str
    file: str
    bytes: int
    seconds: int
    description: str = ""
    transcript: str = ""
    transcript_file: str = ""
    thread_id: str | None = None

    def files(self) -> list[str]:
        return [f for f in (self.file, self.transcript_file) if f]


def transcript_text(turns: tuple[Turn, ...] | list[Turn]) -> str:
    return "\n\n".join(f"{t.speaker}: {t.text}" for t in turns) + "\n"


def transcript_turns(text: str) -> list[tuple[str, str]]:
    """Umkehrung von transcript_text: (Sprecher, Text) je Absatz; Absätze ohne „Name: “ werden übersprungen."""
    turns = []
    for block in text.split("\n\n"):
        speaker, sep, said = block.strip().partition(": ")
        if sep and speaker and said.strip():
            turns.append((speaker, " ".join(said.split())))
    return turns


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def entry_for(audio: AudioEpisode, day: date, published: datetime, description: str) -> EpisodeEntry:
    stem = audio.filename.removesuffix(".mp3")
    spoken = " ".join(t.text for t in audio.turns)
    return EpisodeEntry(
        id=stem,
        kind=audio.kind,
        title=audio.title,
        date=day.isoformat(),
        published=published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        file=audio.filename,
        bytes=len(audio.data),
        seconds=audio.seconds,
        description=description,
        transcript=_short(spoken, MAX_TRANSCRIPT_CHARS),
        transcript_file=f"{stem}.txt",
        thread_id=audio.thread_id,
    )


def write_transcript(out_dir: Path, audio: AudioEpisode) -> str:
    name = audio.filename.removesuffix(".mp3") + ".txt"
    (out_dir / name).write_text(transcript_text(audio.turns), encoding="utf-8", newline="\n")
    return name


def _entry(raw: dict) -> EpisodeEntry:
    entry = EpisodeEntry(
        id=str(raw["id"]), kind=str(raw["kind"]), title=str(raw.get("title") or ""),
        date=date.fromisoformat(str(raw["date"])).isoformat(), published=str(raw["published"]),
        file=str(raw["file"]), bytes=int(raw["bytes"]), seconds=int(raw["seconds"]),
        description=str(raw.get("description") or ""), transcript=str(raw.get("transcript") or ""),
        transcript_file=str(raw.get("transcript_file") or ""),
        thread_id=str(raw["thread_id"]) if raw.get("thread_id") else None,
    )
    datetime.fromisoformat(entry.published.replace("Z", "+00:00"))
    if entry.kind not in KINDS:
        raise ValueError(f"unbekannte Art {entry.kind!r}")
    for name in entry.files():
        if not EPISODE_FILE.match(name):
            raise ValueError(f"ungültiger Dateiname {name!r}")
    return entry


@dataclass
class EpisodeIndex:
    path: Path
    episodes: list[EpisodeEntry] = field(default_factory=list)
    # Strang-ID -> Datum des letzten Deep Dives (Cooldown), unabhängig von der Aufbewahrung der Dateien.
    deepdive_log: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> EpisodeIndex:
        """Fehlende Datei = leerer Index. Unlesbar = ValueError: ein leerer Index würde sonst alle Folgen löschen."""
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != VERSION:
                raise ValueError(f"unbekannte Version {data.get('version')!r}")
            episodes = [_entry(raw) for raw in data.get("episodes") or []]
            log = {str(k): date.fromisoformat(str(v)).isoformat() for k, v in (data.get("deepdive_log") or {}).items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path} unlesbar: {exc}") from exc
        return cls(path, episodes, log)

    def add(self, entry: EpisodeEntry, *, replace_day: bool = False) -> None:
        """Neue Folge (ersetzt dieselbe ID). replace_day: ersetzt außerdem Briefing/Wochenrückblick desselben Tages
        bzw. den Deep Dive desselben Strangs am selben Tag (weitere Läufe am Tag erzeugen keine zusätzliche Folge)."""
        def same_slot(e: EpisodeEntry) -> bool:
            if e.id == entry.id:
                return True
            if not replace_day or e.kind != entry.kind or e.date != entry.date:
                return False
            return entry.kind != "deepdive" or e.thread_id == entry.thread_id

        self.episodes = [e for e in self.episodes if not same_slot(e)] + [entry]

    def on_day(self, day: date, kind: str) -> list[EpisodeEntry]:
        """Folgen einer Art an einem (lokalen) Tag, neueste zuerst."""
        return sorted((e for e in self.episodes if e.kind == kind and e.date == day.isoformat()),
                      key=lambda e: (e.published, e.id), reverse=True)

    def deepdives_on(self, day: date) -> set[str]:
        """Stränge mit Deep Dive an diesem Tag (Episoden und deepdive_log) – Tageszähler über mehrere Läufe."""
        done = {e.thread_id or e.id for e in self.on_day(day, "deepdive")}
        return done | {tid for tid, d in self.deepdive_log.items() if d == day.isoformat()}

    def note_deepdive(self, thread_id: str, day: date) -> None:
        self.deepdive_log[thread_id] = day.isoformat()

    def prune(self, today: date, retention_days: int, max_total_bytes: int, cooldown_days: int) -> list[EpisodeEntry]:
        """Entfernt Folgen außerhalb der Aufbewahrung und – älteste zuerst – über dem Größenlimit."""
        cutoff = (today - timedelta(days=retention_days)).isoformat()
        kept = sorted((e for e in self.episodes if e.date >= cutoff), key=lambda e: (e.published, e.id))
        removed = [e for e in self.episodes if e.date < cutoff]
        while len(kept) > 1 and sum(e.bytes for e in kept) > max_total_bytes:
            removed.append(kept.pop(0))
        self.episodes = kept[::-1]
        self.deepdive_log = {
            tid: day for tid, day in self.deepdive_log.items()
            if (today - date.fromisoformat(day)).days < cooldown_days
        }
        return removed

    def files(self) -> set[str]:
        return {name for e in self.episodes for name in e.files()}

    def total_bytes(self) -> int:
        return sum(e.bytes for e in self.episodes)

    def save(self) -> None:
        def line(obj: object) -> str:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

        episodes = ",\n".join(line(asdict(e)) for e in sorted(self.episodes, key=lambda e: (e.published, e.id), reverse=True))
        log = line(dict(sorted(self.deepdive_log.items())))
        text = f'{{"version":{VERSION},\n"deepdive_log":{log},\n"episodes":[\n{episodes}\n]}}\n'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2) or argv[0] != "files":
        print("Aufruf: python -m briefing.episodes files [data/episodes.json]", file=sys.stderr)
        return 2
    path = Path(argv[1] if len(argv) == 2 else "data/episodes.json")
    if not path.exists():
        print(f"{path} fehlt", file=sys.stderr)
        return 1
    for name in sorted(EpisodeIndex.load(path).files()):
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

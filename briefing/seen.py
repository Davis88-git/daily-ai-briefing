from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class SeenStore:
    """Artikel-Schlüssel -> Zeitpunkt der ersten Verarbeitung (UTC, ISO 8601)."""

    path: Path
    items: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> SeenStore:
        if not path.exists():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            items = {str(k): str(v) for k, v in data["items"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning("%s unlesbar (%s) – starte mit leerem Bestand", path, exc)
            items = {}
        return cls(path, items)

    def keys(self) -> set[str]:
        return set(self.items)

    def prune(self, now: datetime, retention_days: int) -> int:
        cutoff = now - timedelta(days=retention_days)
        kept: dict[str, str] = {}
        for key, stamp in self.items.items():
            try:
                seen_at = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if seen_at.tzinfo is None:
                seen_at = seen_at.replace(tzinfo=timezone.utc)
            if seen_at >= cutoff:
                kept[key] = stamp
        removed = len(self.items) - len(kept)
        self.items = kept
        return removed

    def add(self, keys: Iterable[str], now: datetime) -> int:
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        before = len(self.items)
        for key in keys:
            self.items.setdefault(key, stamp)
        return len(self.items) - before

    def save(self) -> None:
        ordered = dict(sorted(self.items.items(), key=lambda kv: (kv[1], kv[0])))
        payload = json.dumps({"version": 1, "items": ordered}, indent=2) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

"""Entscheidet, ob ein automatischer Lauf nötig ist: nicht, wenn das heutige Briefing schon online ist.

Im Workflow: python3 -m briefing.guard (nur Standardbibliothek; Env FORCE, PAGE_URL).
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timezone


def published_today(version_doc: dict, now: datetime) -> bool:
    """Vergleicht Kalendertage mit dem UTC-Offset der Seite aus version.json – ohne Zeitzonen-Datenbank."""
    published = datetime.fromisoformat(version_doc["generated_local"])
    return published.date() == now.astimezone(published.tzinfo).date()


def decide(force: bool, page_url: str, now: datetime) -> tuple[bool, str]:
    if force:
        return True, "Manueller Lauf – wird ausgeführt."
    try:
        url = f"{page_url.rstrip('/')}/version.json?t={int(time.time())}"
        with urllib.request.urlopen(url, timeout=20) as response:
            doc = json.load(response)
        if published_today(doc, now):
            return False, f"Briefing von heute ist bereits online (Stand {doc['generated_at']}) – Lauf übersprungen."
        return True, f"Letztes Briefing: {doc['generated_at']} – Lauf wird ausgeführt."
    except Exception as exc:
        # Im Zweifel laufen lassen: lieber ein Lauf zu viel als ein fehlendes Briefing.
        return True, f"Stand der Seite nicht ermittelbar ({exc}) – Lauf wird ausgeführt."


def main() -> None:
    run, note = decide(os.environ.get("FORCE") == "true", os.environ.get("PAGE_URL", ""), datetime.now(timezone.utc))
    print(note)
    for variable, text in (("GITHUB_OUTPUT", f"run={str(run).lower()}\n"), ("GITHUB_STEP_SUMMARY", f"{note}\n")):
        path = os.environ.get(variable)
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text)


if __name__ == "__main__":
    main()

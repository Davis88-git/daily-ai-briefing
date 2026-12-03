"""CLI: python -m briefing [--dry-run] [--config PFAD] [--seen PFAD] [--out PFAD] [-v]"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError, load_config
from .feeds import fetch_all, select_candidates
from .llm import LLMError, assess, make_client, mock_assess
from .render import RunInfo, build_items, render_site
from .seen import SeenStore

ROOT = Path(__file__).resolve().parent.parent
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_FEEDS_FAILED = 2
EXIT_LLM_FAILED = 3

log = logging.getLogger("briefing")


def load_dotenv(path: Path) -> None:
    """Minimaler .env-Loader für lokale Läufe; bereits gesetzte Variablen haben Vorrang."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip().strip("\"'")
        if key and value:
            os.environ.setdefault(key, value)


def annotate(level: str, message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level}::{escaped}", flush=True)


def write_step_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m briefing", description="Erzeugt das tägliche KI-News-Briefing als statische Seite."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--seen", type=Path, default=ROOT / "data" / "seen.json")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument(
        "--dry-run", action="store_true", help="ohne Gemini (Platzhalter-Bewertung); seen.json bleibt unverändert"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    now = datetime.now(timezone.utc)
    client = None if args.dry_run else make_client(cfg)

    seen = SeenStore.load(args.seen)
    pruned = seen.prune(now, cfg.filter.seen_retention_days)

    results = fetch_all(cfg, now)
    failed = [f"{r.name} ({r.error})" for r in results if not r.ok]
    for result in results:
        if result.ok:
            log.info("Feed ok: %s – %d Artikel im Zeitfenster", result.name, len(result.articles))
        else:
            log.warning("Feed fehlgeschlagen: %s – %s", result.name, result.error)
            annotate("warning", f"Feed fehlgeschlagen: {result.name} – {result.error}")
    if len(failed) == len(results):
        message = f"Alle {len(results)} Feeds fehlgeschlagen – Abbruch, die bestehende Seite bleibt online"
        log.error(message)
        annotate("error", message)
        return EXIT_FEEDS_FAILED

    in_window = sum(len(r.articles) for r in results if r.ok)
    candidates = select_candidates(results, seen.keys(), cfg)
    log.info("%d Artikel im Zeitfenster, davon %d neue Kandidaten", in_window, len(candidates))

    models: list[str] = []
    if not candidates:
        assessments = {}
    elif args.dry_run:
        assessments = mock_assess(candidates, cfg)
    else:
        assessments, models = assess(candidates, cfg, client=client)

    items = build_items(candidates, assessments, cfg)
    info = RunInfo(
        generated_at=now,
        feeds_total=len(results),
        feeds_failed=failed,
        checked=len(assessments),
        models=models,
        dry_run=args.dry_run,
    )
    version = render_site(
        cfg, items, info, out_dir=args.out, template_dir=ROOT / "templates", static_dir=ROOT / "static"
    )
    log.info("Seite erzeugt: %s (Version %s, %d Meldungen)", args.out / "index.html", version, len(items))

    added = 0
    if args.dry_run:
        log.info("Dry-Run: seen.json bleibt unverändert")
    else:
        # Erst nach erfolgreicher Bewertung und Rendering fortschreiben.
        added = seen.add((c.key for c in candidates if c.key in assessments), now)
        seen.save()
        log.info("seen.json: +%d neu, -%d bereinigt, %d gesamt", added, pruned, len(seen.items))

    summary = [
        f"### {cfg.site.title} – Version {version}",
        "",
        "| Kennzahl | Wert |",
        "|---|---|",
        f"| Quellen erreichbar | {len(results) - len(failed)}/{len(results)} |",
        f"| Artikel im Zeitfenster | {in_window} |",
        f"| Neue Kandidaten | {len(candidates)} |",
        f"| Bewertet | {len(assessments)} |",
        f"| Auf der Seite (Score ≥ {cfg.filter.min_score}) | {len(items)} |",
        f"| Modell(e) | {', '.join(dict.fromkeys(models)) or ('Dry-Run' if args.dry_run else '–')} |",
        f"| seen.json | +{added} / −{pruned} |",
    ]
    if failed:
        summary += ["", "**Nicht erreichbar:** " + ", ".join(failed)]
    write_step_summary(summary)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)-7s %(message)s")
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "google_genai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    load_dotenv(ROOT / ".env")
    try:
        return run(args)
    except ConfigError as exc:
        log.error("Konfigurationsfehler: %s", exc)
        annotate("error", f"Konfigurationsfehler: {exc}")
        return EXIT_ERROR
    except LLMError as exc:
        message = f"Gemini fehlgeschlagen: {exc} – Abbruch, die bestehende Seite bleibt online"
        log.error(message)
        annotate("error", message)
        return EXIT_LLM_FAILED
    except Exception:
        log.exception("Unerwarteter Fehler")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())

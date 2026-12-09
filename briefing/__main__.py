"""CLI: python -m briefing [--dry-run] [--config PFAD] [--seen PFAD] [--out PFAD] [-v]"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .audio import make_episode, mock_episode
from .config import ConfigError, load_config
from .feeds import fetch_all, select_candidates
from .llm import LLMError, assess, digest_podcasts, make_client, mock_assess, mock_digest
from .podcasts import fetch_shows, load_transcripts, select_episodes
from .render import RunInfo, build_items, build_podcast_items, drop_covered, render_site, version_for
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

    podcast_items, digested, notes, shows_total = [], {}, [], 0
    if cfg.podcasts.enabled_feeds:
        shows = fetch_shows(cfg, now)
        shows_total = len(shows)
        for show in shows:
            if show.ok:
                log.info("Podcast ok: %s – %d Folge(n) mit Transkript im Zeitfenster", show.name, len(show.episodes))
            else:
                failed.append(f"{show.name} ({show.error})")
                log.warning("Podcast-Feed fehlgeschlagen: %s – %s", show.name, show.error)
                annotate("warning", f"Podcast-Feed fehlgeschlagen: {show.name} – {show.error}")
        episodes = select_episodes(shows, seen.keys(), cfg)
        loaded = load_transcripts(episodes, cfg)
        log.info("%d neue Podcast-Folge(n), %d Transkript(e) geladen", len(episodes), len(loaded))
        if loaded and args.dry_run:
            digested = mock_digest(loaded, cfg)
        elif loaded:
            try:
                digested, podcast_model = digest_podcasts(loaded, cfg, client=client)
                models.append(podcast_model)
            except LLMError as exc:
                # Optionaler Teil: Artikel erscheinen trotzdem, Folgen werden beim nächsten Lauf nachgeholt.
                log.warning("Podcasts übersprungen: %s", exc)
                annotate("warning", f"Podcasts übersprungen: {exc}")
                notes.append("🎧 Podcasts konnten heute nicht ausgewertet werden und folgen beim nächsten Lauf.")
        podcast_items = build_podcast_items([e for e, _ in loaded], digested, cfg)

    items = drop_covered(build_items(candidates, assessments, cfg), podcast_items)

    audio = None
    if cfg.audio.enabled and (items or podcast_items):
        if args.dry_run:
            audio = mock_episode(items, podcast_items, cfg, version_for(now))
        else:
            try:
                audio, audio_models = make_episode(items, podcast_items, cfg, version_for(now), client=client)
                models.extend(audio_models)
            except Exception as exc:
                # Optionaler Teil: die Seite erscheint auch ohne Hörfassung.
                log.warning("Audio übersprungen: %s", exc, exc_info=not isinstance(exc, LLMError))
                annotate("warning", f"Audio übersprungen: {exc}"[:500])
                notes.append("🎧 Die Hörfassung konnte heute nicht erzeugt werden.")

    info = RunInfo(
        generated_at=now,
        feeds_total=len(results) + shows_total,
        feeds_failed=failed,
        checked=len(assessments),
        models=models,
        dry_run=args.dry_run,
        notes=notes,
    )
    version = render_site(
        cfg, items, info, out_dir=args.out, template_dir=ROOT / "templates", static_dir=ROOT / "static",
        podcasts=podcast_items,
        audio=audio,
    )
    log.info(
        "Seite erzeugt: %s (Version %s, %d Meldungen, %d Podcast-Folgen)",
        args.out / "index.html", version, len(items), len(podcast_items),
    )

    added = 0
    if args.dry_run:
        log.info("Dry-Run: seen.json bleibt unverändert")
    else:
        # Erst nach erfolgreicher Bewertung und Rendering fortschreiben.
        added = seen.add((c.key for c in candidates if c.key in assessments), now)
        added += seen.add(digested, now)
        seen.save()
        log.info("seen.json: +%d neu, -%d bereinigt, %d gesamt", added, pruned, len(seen.items))

    summary = [
        f"### {cfg.site.title} – Version {version}",
        "",
        "| Kennzahl | Wert |",
        "|---|---|",
        f"| Quellen erreichbar | {info.feeds_total - len(failed)}/{info.feeds_total} |",
        f"| Artikel im Zeitfenster | {in_window} |",
        f"| Neue Kandidaten | {len(candidates)} |",
        f"| Bewertet | {len(assessments)} |",
        f"| Auf der Seite (Score ≥ {cfg.filter.min_score}) | {len(items)} |",
        f"| Podcast-Folgen ausgewertet / auf der Seite | {len(digested)} / {len(podcast_items)} |",
        f"| Hörfassung | {f'{audio.seconds // 60}:{audio.seconds % 60:02d} min, {len(audio.data) / 1e6:.1f} MB' if audio else '–'} |",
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

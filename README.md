# Daily AI Briefing

Jeden Morgen ein kuratiertes KI-News-Briefing als statische, mobile-optimierte Seite – komplett serverlos:
GitHub Actions sammelt RSS/Atom-Feeds, Gemini (Google AI Studio, Free Tier) bewertet und fasst zusammen,
GitHub Pages liefert aus. Kein Login, kein Server, kein Build-Tooling.

**Live:** <https://davis88-git.github.io/daily-ai-briefing/>

## So funktioniert's

```text
Auslöser: Cron 04:17 UTC (GitHub) und/oder externer Cron (cron-job.org, empfohlen) oder „Run workflow“
               ─► Wächter: automatische Läufe enden hier, wenn das Briefing von heute schon online ist
               ─► Feeds abrufen (parallel, Timeout, letzte 48 h + 2 h Puffer, max. 20 je Feed)
               ─► nur neue Artikel (data/seen.json, Einträge > 14 Tage werden bereinigt)
               ─► Quellen-Scout (optional): Feeds im Schattenmodus füllen freie Plätze im Bewertungs-Request
                  (nie auf der Seite, nie in seen.json; Zählung in data/scout-stats.json)
               ─► Gedächtnis (optional): offene Themenstränge aus data/archive.json (letzte 45 Tage, max. 40)
               ─► Gemini: 1 Batch-Request (ab 81 Kandidaten 2) → je ID: relevance_score, category, summary
                  (+ thread_id bzw. new_thread_title: Zuordnung zu einem Themenstrang, im selben Request)
               ─► Podcasts mit Transkript (optional): 1 weiterer Request → je Folge: Score, Zusammenfassung, Kernaussagen
               ─► Tagesbriefing kumulativ (mit Gedächtnis): + Meldungen/Podcast-Folgen früherer Läufe desselben Tages
                  aus data/archive.json (kein Request) – Seite, Hörfassung und Deep Dive sehen den ganzen Tag
               ─► Deep Dive (optional): Strang mit viel Bewegung heute, sonst Fallback auf den höchsten Score heute
                  (Auswahl ohne KI) → Volltext-Auszüge der heutigen Meldungen + Timeline-Quellen (kein Request) →
                  Skript (1 Request, bei < 80 % der Mindestlänge bis zu 2 Nachbesserungen) → Gemini-TTS
                  (höchstens max_tts_requests) → MP3
               ─► Hörfassung (optional): Dialog-Skript inkl. Vorgeschichte der Stränge und Verweis auf den Deep Dive
                  (1 Request, bei < 80 % des Wortziels bis zu 2 Nachbesserungen) → Gemini-TTS mit 2 Stimmen
                  (je ~4–5 Min. 1 Request) → MP3
                  (Volltext, optional: Auszüge der Top-N Artikel fließen als Kontext in beide Skripte – kein Request)
               ─► Wochenrückblick (optional, am Stichtag, 1×/Kalenderwoche): Stränge + Meldungen der letzten 7 Tage aus
                  data/archive.json → 1 Request → Themen, Entwicklungslinien, Takeaways (data/weekly.json)
               ─► Merge per ID: Titel, URL, Quelle, Zeitpunkt 1:1 aus dem Feed – nie vom LLM
               ─► dist/: index.html (Inline-CSS/JS), version.json, Manifest, Icons, podcast.xml,
                  MP3s + Transkripte aller Folgen der letzten 60 Tage (aus dem Release „episodes“),
                  ohne LLM aus data/*.json: archiv/ (Tagesseiten + Suche), thema/, woche/, status.html
               ─► neue Folgen ans Release „episodes“, abgelaufene löschen
               ─► Commit data/seen.json, archive.json, episodes.json, scout-stats.json, weekly.json, metrics.json
                  [skip ci] ─► Deploy auf GitHub Pages
Wöchentlich, getrennt: scout-sources.yml sucht neue Quellen und schlägt bewährte per Pull Request vor (siehe Quellen-Scout)
```

| Pfad | Zweck |
|---|---|
| `config.yaml` | Feeds, Interessen, Ausschlüsse, Kategorien, Mindest-Score, Sprache, Modelle, Limits, Quellen-Scout |
| `briefing/` | Python-Paket (`python -m briefing`): `feeds.py` (ETL inkl. HTML-Listing-Adapter), `podcasts.py` (Podcast-Transkripte), `seen.py` (Dedupe), `archive.py` (Gedächtnis/Themenstränge), `llm.py` (Gemini), `audio.py` (Hörfassung), `deepdive.py` (Deep Dive: Auswahl, Skript, Vertonung), `episodes.py` (Episodenarchiv), `podcast_feed.py` (RSS), `render.py` (HTML), `pages.py` (Archiv-, Themen-, Wochen- und Statusseiten, Suchindex), `weekly.py` (Wochenrückblick), `quality.py` (Volltext-Auszüge, Primärquelle), `metrics.py` (Betriebskennzahlen), `guard.py` (Wächter gegen Doppelläufe), `scout.py` (Quellen-Scout, `python -m briefing.scout`) |
| `templates/` | Jinja2-Templates (Hauptseite, `page.html.j2` als Basis der Zusatzseiten), CSS und Scripts (Update-Check und Player, Lese-UX `ui.js`, Suche, Feedback; werden inline eingebettet, CSP per Hash) |
| `static/` | App-Icons (SVG + PNG), erzeugt mit `tools/make_icons.py` |
| `data/seen.json` | Bereits verarbeitete Artikel; wird nach jedem erfolgreichen Lauf committet |
| `data/archive.json` | Gedächtnis: Meldungen der Seite je Tag und Themenstränge mit Timeline; wird wie `seen.json` committet |
| `data/episodes.json` | Episodenindex: alle veröffentlichten Folgen (Briefing/Deep Dive) und Deep-Dive-Cooldowns; wird wie `seen.json` committet |
| `data/scout.json` | Quellen-Scout: Kandidaten mit Status (`candidate`/`shadow`/`proposed`/`accepted`/`rejected`); nur der Scout-Workflow schreibt |
| `data/scout-stats.json` | Statistik je Tag für Feeds im Schattenmodus (Artikel, Treffer) und letzter Treffer je Feed; nur der Hauptlauf schreibt |
| `data/weekly.json` | Gespeicherte Wochenrückblicke (eine Zeile je Kalenderwoche, `retention_weeks`); nur der Hauptlauf schreibt |
| `data/metrics.json` | Betriebskennzahlen je Lauf (rollierend `metrics.retention_days`, eine Zeile je Lauf); nur der Hauptlauf schreibt |
| Release `episodes` | Dauerhafte Ablage der MP3s und Transkripte (Release-Assets, vom Workflow verwaltet) |
| `.github/workflows/daily-briefing.yml` | Zeitplan, Build, Episoden sichern, Commit, Deploy |
| `.github/workflows/scout-sources.yml` | Optional, wöchentlich: neue Quellen suchen, prüfen, per Pull Request vorschlagen |
| `tests/` | Unit-Tests (stdlib `unittest`) |

## Einrichtung (einmalig)

1. **Gemini API-Key (kostenlos):** [aistudio.google.com](https://aistudio.google.com) → mit privatem Google-Konto anmelden →
   **Get API key** → **Create API key** → kopieren. **Kein Billing/Abrechnungskonto verknüpfen** – dann bleibt
   das Projekt im Free Tier und kann keine Kosten verursachen (schlimmstenfalls greift ein Rate-Limit).
   Den Hinweis zu Nutzern im EWR unter „Kosten, Sicherheit & Datenschutz“ beachten.
2. **Repository:** öffentlich (Public) anlegen, ohne README/.gitignore/Lizenz (z. B. `daily-ai-briefing`).
3. **Secret:** Settings → Secrets and variables → Actions → **New repository secret** → `GEMINI_API_KEY`.
4. **Pages:** Settings → Pages → Build and deployment → Source: **GitHub Actions**.
5. **Rechte:** Settings → Actions → General → Workflow permissions → **Read and write permissions**
   (Commit der `data/*.json` und Release-Assets der Podcast-Folgen). Für Vorschläge des Quellen-Scouts zusätzlich
   **Allow GitHub Actions to create and approve pull requests** aktivieren (sonst bleiben fällige Vorschläge im
   Schattenmodus und erscheinen nur als Warnung).
6. **Code pushen** (im Projektordner; noreply-Adresse unter GitHub → Settings → Emails):

   ```powershell
   git config user.name "<Name>"
   git config user.email "<id>+<github-user>@users.noreply.github.com"
   git add -A
   git commit -m "feat: daily AI briefing"
   git remote add origin https://github.com/<github-user>/daily-ai-briefing.git
   git push -u origin main
   ```

7. **Erster Lauf:** Actions → **Daily AI Briefing** → **Run workflow** → `main`. Nach ca. 1–2 Minuten zeigt
   der Job `deploy` die URL der Seite.
8. **Zuverlässiger Zeitplan:** externen Auslöser einrichten (siehe [Externer Zeitplan](#externer-zeitplan-cron-joborg)).
   GitHubs eigener Cron ist unzuverlässig und startet bei manchen Konten gar nicht.

## Lokal entwickeln

```powershell
uv venv --python 3.14 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt

.venv\Scripts\python -m briefing --dry-run         # echte Feeds, Platzhalter-Bewertung, kein Key nötig
.venv\Scripts\python -m unittest discover -s tests # Unit-Tests
```

- **Echter Lauf lokal:** `.env.example` nach `.env` kopieren, Key eintragen (`.env` ist gitignored), dann
  `.venv\Scripts\python -m briefing`. Achtung: schreibt `data/seen.json`, `data/archive.json`,
  `data/episodes.json`, `data/scout-stats.json`, `data/weekly.json` und `data/metrics.json` fort – ggf. danach
  `git checkout data/` (bzw. neue Dateien löschen), damit der nächste Cron-Lauf dieselben Artikel noch sieht.
- **Vorschau:** `.venv\Scripts\python -m http.server 8000` → <http://localhost:8000/dist/>
- **Icons neu erzeugen** (Pillow nur hierfür): `uv run --with pillow python tools/make_icons.py`
- Optionen: `--config`, `--seen`, `--archive`, `--episodes`, `--scout`, `--scout-stats`, `--weekly`, `--metrics`,
  `--out`, `--weekly-now`, `-v` (siehe `python -m briefing --help`). `--dry-run` ruft weder Gemini noch TTS auf
  (Platzhalter-Folgen mit 3 s Stille, auch für Deep Dive und Wochenrückblick) und schreibt nichts nach `data/`;
  Archiv-, Wochen- und Statusseiten entstehen trotzdem in `--out`. `--weekly-now` erzeugt den Wochenrückblick bis
  heute sofort (auch außerhalb des Stichtags; im echten Lauf 1 Request) – zum Ausprobieren:
  `.venv\Scripts\python -m briefing --dry-run --weekly-now`.
- **Quellen-Scout lokal:** `.venv\Scripts\python -m briefing.scout --dry-run` (echte Abrufe von Feeds, Hacker News
  usw., aber ohne GitHub/Gemini und ohne Schreiben von `data/scout.json`); Optionen `--scout`, `--scout-stats`,
  `--archive`, `--no-discover`.
- **Feeds lokal:** nur mit `site.base_url` oder Umgebungsvariable `SITE_BASE_URL`, z. B.
  `$env:SITE_BASE_URL = "http://localhost:8000/dist/"`; sonst entfallen `podcast.xml`, `feed.xml` und `top.xml`.

## Konfiguration

Alles Fachliche steht in `config.yaml` und wird beim Laden validiert (Tippfehler führen zu Exit 1 mit Hinweis).

- **Sprache:** `language: de | en` (bei `en` auch die Kategorien übersetzen).
- **Relevanz:** `filter.min_score` (Standard 6), `interests`, `exclusions`, `audience`. Gemini ist angewiesen,
  Anbieter (Google, OpenAI, Anthropic, Meta …) gleich zu behandeln und Eigen-PR nicht höher zu bewerten.
- **Vielfalt:** `filter.max_items_per_source` (Standard 5) begrenzt die Meldungen je Quelle auf der Seite.
- **Kategorien:** feste Liste in Anzeigereihenfolge; Gemini muss eine davon wählen (Enum im Schema).
  Die letzte ist die Auffangkategorie.
- **Feeds:** `name`, `url`, optional `enabled: false` und `max_items`. Schwerpunkt sind unabhängige Medien
  (international und deutschsprachig), Herstellerblogs ergänzen; optionale, geprüfte Feeds stehen deaktiviert
  in der Datei. `type: html` (statt Standard `rss`) liest eine News-Übersichtsseite ohne Feed: Einträge sind
  `<article>`/`<li>`-Blöcke mit `<time>` und verlinkter Überschrift; Titel, Link, Datum und Anreißer stammen aus dem
  Markup, nur Links der eigenen Website zählen. Ohne Uhrzeit gilt 00:00 UTC. Erkennt der Adapter gar nichts mehr
  (Relaunch), erscheint die Quelle als „nicht erreichbar“ statt still zu verstummen. Genutzt für Anthropic; Mistral
  hat inzwischen RSS, für Meta AI gibt es weder Feed noch stabiles Markup (Ersatz: „Engineering at Meta“,
  Details in den Kommentaren in `config.yaml`).
- **Zeitfenster:** `filter.lookback_hours` (48) – dank `seen.json` erscheint nichts doppelt; nach einem
  ausgefallenen Tag werden verpasste Artikel nachgeholt.
- **Podcasts:** Abschnitt `podcasts` – Feeds mit `<podcast:transcript>` oder optional `inline_transcript: true`
  (Volltext-Transkript in `content:encoded` bei vorhandenem Audio-Enclosure, z. B. Dwarkesh) sowie optionalem
  `fallback_url` und `user_agent` je Feed. Gemini fasst je Folge zusammen, zieht 3–5 Kernaussagen heraus und ordnet
  relevante Folgen bestehenden oder neuen Themensträngen zu (Rubrik „🎧 Aus Podcasts“). Titel, Link, Sendung, Datum
  und Dauer kommen aus dem Feed. Scheitert dieser Schritt, erscheinen die Artikel trotzdem; die Folgen werden beim
  nächsten Lauf nachgeholt. Abschalten: `podcasts.enabled: false`.
- **Tags:** Optionale Liste `tags` in `config.yaml` (z. B. `Open Weights`, `Coding & Agents`, `Benchmark`, `Paper`,
  `Automotive`, `EU AI Act`, `Security`, `On-Device`) – Gemini vergibt im bestehenden Bewertungs-Request bis zu zwei
  passende Tags je Meldung; sie erscheinen auf den Karten und als klickbare Facettenfilter in der Archivsuche.
- **Hörfassung:** Abschnitt `audio` – Gemini schreibt aus genau den Meldungen und Podcast-Kernaussagen der Seite
  einen Dialog für zwei Moderatoren (`hosts`, Stimmen aus der Gemini-TTS-Liste), `gemini-3.8-flash-tts` vertont
  ihn (Free Tier). Länge nach Themenlage: Ziel = 150 + `briefing.words_per_article` (90) × Meldungen + 150 ×
  Podcast-Folgen Wörter, ab `briefing.min_articles` (8) Meldungen mindestens `briefing.min_minutes` (5 Min.),
  höchstens `audio.briefing.max_minutes` (Code-Standard 8, `config.yaml`: 12) – bei 14 Meldungen ≈ 1410 Wörter
  ≈ 9,5 Min. Der Prompt nennt Ziel, Mindestwörter und ein Wortbudget je Meldung. **Mindestlänge:** Liegt das Skript
  unter `audio.min_ratio` (0,8) × Ziel, schickt der Lauf bis zu `audio.length_retries` (2) Nachbesserungs-Requests
  mit demselben Material und dem bisherigen Skript (Auftrag: vertiefen – Hintergrund, Einordnung, Zusammenhänge,
  Folgen für die Zielgruppe; nichts erfinden, Unbekanntes benennen). Behalten wird das längste gültige Skript,
  gekappt auf die Obergrenze; scheitert eine Nachbesserung, gilt das bisherige Skript. Vertonung höchstens
  `briefing.max_tts_requests` (6) TTS-Requests inkl. Wiederholungen in `time_budget_seconds` (900). Log und
  Step Summary zeigen je Folge Ist/Ziel in Wörtern und Minuten sowie die Zahl der Nachbesserungen. Sprache
  `audio.language` (unabhängig von der Seite, gilt auch für den Podcast-Feed). Gibt es heute einen Deep Dive,
  verweist das Briefing beim betreffenden Thema mit einem Satz darauf – nur wenn der Deep Dive tatsächlich
  erzeugt wurde (er entsteht deshalb vor dem Briefing). Auf der Seite oben als Player mit aufklappbarem
  Transkript; die Seite lädt nicht neu, solange eine Folge läuft. Scheitert die Vertonung, erscheint die Seite
  ohne Player. Die Hörfassung entsteht aus der **kumulierten** Meldungsliste des Tages (siehe Gedächtnis). Bei
  wenig Material (weniger als `briefing.min_articles` Meldungen) richtet sich die Länge nach dem Material statt
  künstlich zu strecken; Log und Step Summary zeigen dann „wenig Material“. **Weitere Läufe am selben Tag:** Es gibt
  je lokalem Tag genau eine Briefing-Folge. Kamen seit der vorhandenen Folge weniger als
  `audio.regenerate_min_new_items` (3) neue Meldungen bzw. Podcast-Folgen dazu, bleibt sie (kein Request, schont die
  Quote; Step Summary: „beibehalten aus früherem Lauf heute“), sonst wird sie neu vertont und ersetzt die alte in
  Seite, `episodes.json`, Feed und Release. Scheitert die Neuvertonung, bleibt die vorhandene Folge. `0` = immer neu
  vertonen. Abschalten: `audio.enabled: false`.
- **Deep Dive:** Abschnitt `deepdive` – ausführliche Zusatzfolge (`min_minutes`–`max_minutes`, Standard 12–20)
  zu höchstens `max_per_day` Themensträngen je lokalem Tag – über alle Läufe des Tages gezählt (Deep Dives des Tages
  in `episodes.json`): Ein weiterer Lauf erzeugt keinen zweiten Deep Dive, holt einen fehlenden bzw. gescheiterten
  aber nach; vorhandene Deep Dives des Tages bleiben auf der Seite. Auswahl deterministisch: Der Strang hat heute mindestens
  `min_items_today` Meldungen **oder** eine Meldung mit Score ≥ `min_max_score` (Wendepunkt), insgesamt
  mindestens `min_timeline_entries` Meldungen (Vorgeschichte aus `archive.json`) und wurde nicht innerhalb von
  `cooldown_days` schon vertont (vermerkt in `data/episodes.json`, `deepdive_log`). Vorrang: mehr Meldungen heute,
  dann Score-Summe, Max-Score, Länge der Timeline. **Fallback** (`fallback: true`): Erfüllt kein Strang die
  Schwellen, nimmt der Lauf den Strang bzw. die Einzelmeldung mit der höchsten Gewichtung heute (Score-Summe, dann
  Max-Score; Max-Score ≥ `fallback_min_score`, Standard 8) – ohne Mindest-Vorgeschichte, aber mit Cooldown. Eine
  Meldung ohne Strang bekommt einen Ad-hoc-Plan (`thread_id` = Slug des Titels; Cooldown und `deepdive_log` laufen
  über diese ID). Entsteht kein Deep Dive, steht der Grund (welche Schwelle je Strang verfehlt wurde, Fallback-Score,
  Cooldown oder Fehler) im Log, in der Step Summary, in `metrics.json` (`deepdive_skipped_reason`) und auf
  `status.html`. **Material:** Gemini erhält Strang-Titel, die komplette gespeicherte Timeline (Datum, Quelle, Titel,
  Kernaussage), die heutigen Meldungen mit Zusammenfassung und `fulltext_excerpt`-Auszüge: für alle heutigen
  Meldungen des Strangs und die URLs der Timeline (neueste zuerst), höchstens `fulltext_max_articles` (8) Quellen à
  `fulltext_chars` (3000) Zeichen, über den SSRF-geschützten Abruf (einzelne Fehlschläge werden übersprungen). Daraus
  baut das Skript Hintergrund, Chronologie, Einordnung und offene Fragen mit Wortbudget je Abschnitt, ohne etwas zu
  ergänzen (keine Google-Suche: Fundstellen wären nicht prüfbar). Mindestlänge wie beim Briefing (Ziel für
  `min_ratio`: `min_minutes`); bleibt das Material trotz Nachbesserungen dünn, richtet sich die Länge danach statt
  künstlich zu strecken (Warnung im Log). Vertonung mit eigenem Zeitbudget `time_budget_seconds` (1200) und
  höchstens `max_tts_requests` (8) TTS-Requests inkl. Wiederholungen. Scheitert etwas, entfällt nur der Deep Dive
  (Warnung + Hinweis auf der Seite); Briefing und Seite erscheinen trotzdem. Braucht `audio`, `archive` und
  `episodes`. Abschalten: `deepdive.enabled: false` (nur das Briefing wie bisher).
- **Episodenarchiv & Podcast-Feed:** Abschnitt `episodes` – `data/episodes.json` führt alle Folgen (ID, Art
  `briefing`/`deepdive`/`weekly`, Titel, Datum, Strang, Datei, Bytes, Sekunden, Beschreibung, Transkript-Kurzfassung).
  Die MP3s und Transkripte (`.txt`) liegen dauerhaft als Assets am GitHub-Release `episodes`; der Workflow legt
  sie vor jedem Lauf zurück nach `dist/`, lädt neue hoch und löscht abgelaufene. Aufbewahrung `retention_days`
  (60), Größenlimit `max_total_mb` (300; älteste zuerst; Pages erlaubt max. 1 GB). Bei ~3–4 MB Briefing + ~5–7 MB
  Deep Dive je Tag greift meist das Größenlimit (~30–60 Tage). `dist/podcast.xml` (RSS 2.0 + iTunes-Tags,
  `podcast:transcript`) enthält Briefing, Deep Dives („Deep Dive: …“) und ggf. Wochenrückblicke, Enclosures mit absoluter URL aus
  `site.base_url` bzw. der Pages-URL. **Shownotes:** Je Folge speichert `episodes.json` bis zu 25 Quellenlinks
  (`links`: Meldungen und Podcast-Folgen des Briefings, Meldungen und Timeline des Deep Dives, Links der
  Wochenthemen; nur `http(s)`), im Feed als `content:encoded` (Beschreibung + Linkliste). `<link>` je Folge zeigt
  auf die Themenseite (Deep Dive) bzw. die Archivseite des Tages (Briefing), sofern erzeugt, sonst auf die Startseite.
  Je lokalem Tag eine Briefing-Folge: Eine neu vertonte Folge eines weiteren
  Laufs ersetzt die des Tages im Index; der Workflow löscht das alte Asset, weil es nicht mehr im Index steht
  (andere Tage bleiben unberührt). Abschalten: `episodes.enabled: false` (nur die heutige MP3, kein Feed).

  *Warum Release-Assets?* Pages-Deploys ersetzen die Seite komplett; die Dateien müssen also außerhalb von
  `dist/` überleben. Ein Branch mit MP3s würde die Git-Historie mit jeder Folge dauerhaft vergrößern (Löschen
  gibt nichts frei), Actions-Cache und -Artefakte laufen ab bzw. werden verdrängt, das Nachladen von der
  Live-Seite verliert Folgen nach einem einzigen fehlerhaften Deploy. Release-Assets sind dauerhaft, löschbar,
  ohne externen Dienst und mit dem vorhandenen `contents: write` verwaltbar; ausgeliefert wird trotzdem von
  Pages (gleiche Herkunft – CSP `media-src 'self'` bleibt, Feed-URLs bleiben stabil). Ohne lesbaren Index löscht
  der Workflow nichts; fehlen beim Wiederherstellen Dateien, fehlen sie nur in diesem Deploy im Feed.
- **Artikel-Feeds:** `feed.xml` und `top.xml` (Atom 1.0) enthalten kuratierte Artikel aus dem Archiv, ohne Archiv
  nur die aktuelle Ausgabe. Unter `article_feeds` lassen sich der Zeitraum (`max_days`, 14), die Obergrenze
  (`max_entries`, 100) und der Mindestscore für `top.xml` (`top_min_score`, 8) einstellen. Beide Feeds verwenden
  dieselbe Basis-URL wie der Podcast-Feed und lassen sich mit `article_feeds.enabled: false` abschalten.
- **Markdown & Offline:** Das Briefing (auch nur die Top-Meldungen), Wochenrückblicke und Themen-Timelines lassen
  sich direkt als Markdown mit Quellenlinks kopieren. Unter HTTPS oder `localhost` speichert die App besuchte
  Seiten und den abgerufenen Suchindex lokal; „Offline speichern“ lädt die Hörfassung ausdrücklich herunter.
  Der Browser-Cache behält höchstens 35 Seiten-/Suchindex-Einträge und zwei gespeicherte Folgen.
- **Gedächtnis:** Abschnitt `archive` – `data/archive.json` speichert je Tag die Meldungen der Seite (Titel, URL,
  Quelle, Score, Kategorie, Zusammenfassung gekürzt auf `summary_chars` (400), Veröffentlichungszeit `published`,
  Strang) und Themenstränge (`threads`: stabile ID aus dem
  Titel, Titel, erstes/letztes Datum, kurzer Stand, Timeline mit Datum/Titel/URL/Quelle). Im Bewertungs-Request
  sieht Gemini die offenen Stränge (`history_days`, höchstens `max_threads_in_prompt`) und ordnet relevante
  Meldungen per `thread_id` zu oder schlägt einen neuen Strang vor; unbekannte IDs werden verworfen. Der
  Strang-Stand ist deterministisch der erste Satz der neuesten Zusammenfassung. Die Hörfassung erhält für
  Stränge mit Vorgeschichte bis zu 3 frühere Meldungen (Datum, Tage zurück, Kernaussage) und stellt Rückbezüge
  her, ohne darüber hinaus etwas zu ergänzen. Auf der Seite: „Teil von: … · seit … · n Meldungen“ ab zwei
  Meldungen je Strang.   Bereinigung nach `retention_days` (inkl. archivierter Podcast-Folgen und deren Strang-Zuordnung); Timeline je Strang
  höchstens `max_timeline_entries`. Fehler im Archiv sind nur Warnungen (Lauf ohne Historie). Größe: ca. 15–30 KB je Tag (eine Zeile je Meldung bzw. Strang). **Tagesbriefing kumulativ**
  (`carry_over: true`): Jeder Lauf nimmt die schon archivierten Meldungen des aktuellen lokalen Tages
  (`site.timezone`) wieder auf (Titel, URL, Quelle, Score, Kategorie, Zusammenfassung, Strang aus dem Archiv; ohne
  gespeicherte Zeit – Einträge vor dieser Version – gilt 00:00 Uhr des Tages), ohne Dubletten per Schlüssel; Sortierung,
  `max_items_on_page` und `max_items_per_source` gelten für die Gesamtliste. Podcast-Folgen der Seite liegen dafür
  zusätzlich unter `podcasts` (nur der aktuelle Tag). Meldungen anderer Tage werden nie übernommen. `carry_over: false`
  bzw. `archive.enabled: false`: wie früher zeigt jeder Lauf nur die seit dem letzten Lauf neuen Artikel, und jeder
  Lauf erhält eine eigene Briefing-Folge. Abschalten: `archive.enabled: false` (Verhalten wie ohne Archiv).
- **Archiv & Suche:** Abschnitt `pages` (braucht `archive`) – ohne LLM bei jedem Lauf neu aus `archive.json`
  (`dist/` ist flüchtig): `archiv/<YYYY-MM-DD>.html` je Tag (Meldungen nach Kategorie, Links nur `http(s)`),
  `archiv/index.html` mit Tagen, Wochenrückblicken, Themensträngen und Volltextsuche, `thema/<id>.html` mit der
  Timeline je Strang (ab 2 Meldungen, höchstens `max_topic_pages`). Das 30-Tage-Themenradar zeigt bis zu sechs
  aktive Stränge mit 7-/30-Tage-Zählung und die Verteilung aller archivierten Meldungen nach Kategorie.
  Die Suche ist ein eigenes Inline-Script (CSP-Hash,
  keine Fremd-Skripte), lädt `search-index.json` (gleiche Herkunft, neueste `max_index_items` Meldungen, Zusammenfassung
  auf `summary_chars` gekürzt; `<`/`>`/`&` als Unicode-Escape) und setzt Treffer nur per `textContent`. Größe:
  Index ~0,3 KB je Meldung, Seiten je ~10 KB (Inline-CSS). Hauptseite: Link „🗂 Archiv & Suche“; die Strang-Zeile
  „Teil von …“ verlinkt auf die Themenseite. Abschalten: `pages.enabled: false` (bzw. `search`/`topic_pages`).
- **Wochenrückblick:** Abschnitt `weekly` (braucht `archive`) – am Stichtag `weekday` (Standard Sonntag) genau
  1 Gemini-Request mit den Strängen (inkl. Vorgeschichte aus der Timeline, höchstens `max_threads`) und weiteren
  Top-Meldungen (`max_items`) der 7 Tage bis zum Stichtag: Einleitung, 3–6 Themen der Woche, Entwicklungslinien
  (nur aus den gelieferten Timeline-Daten, keine erfundenen Wendungen) und 3–5 Takeaways für `audience`. Gemini
  liefert nur Referenz-IDs und Texte; Titel, Links und Daten setzt der Code aus dem Archiv ein, unbekannte IDs
  werden verworfen. Gespeichert in `data/weekly.json` (`retention_weeks`), Seite `woche/<YYYY-Www>.html`, Link auf der
  Hauptseite. **Robust gegen Doppelläufe:** steht die Kalenderwoche schon in `weekly.json`, gibt es keinen weiteren
  Request; scheitert er, wird nichts gespeichert und der nächste Lauf bis `catch_up_days` nach dem Stichtag holt ihn
  nach. Manuell: „Run workflow“ mit Haken *weekly* bzw. `--weekly-now` (Rückblick bis heute; ein vorgezogener
  Rückblick wird am Stichtag einmal vervollständigt). Optional als Podcast-Folge (`weekly.audio: true`, Art
  `weekly`, eigenes Zeitbudget und TTS-Limit; braucht `audio` und `episodes`). Abschalten: `weekly.enabled: false`.
- **Themen-Cluster:** `cluster.enabled` (braucht `archive`) – Meldungen desselben Strangs am selben Tag erscheinen als
  eine Karte („n Quellen berichten“), alle Quellenlinks und Zusammenfassungen bleiben in der Karte erhalten.
- **Qualität:** Abschnitt `quality` – `primary_badge` kennzeichnet Herstellerseiten/Primärquellen deterministisch
  über `primary_domains` (Domain oder Subdomain, keine Suffix-Tricks wie `notopenai.com`). `fulltext_top_n` > 0 lädt
  für die N bestbewerteten Meldungen die Artikelseite über denselben SSRF-geschützten Abruf wie der Quellen-Scout
  (öffentliche IPs, Port 80/443, Weiterleitungen je Hop geprüft, Größenlimit `fulltext_max_kb`), extrahiert den
  Artikeltext (Absätze in `<article>`/`<main>`, ohne Navigation/Skripte) und gibt höchstens `fulltext_chars` Zeichen
  als markierte Daten an die Skripte von Briefing und Deep Dive. *Entscheidung:* nicht an die Bewertung – dort
  entstehen Ranking und Zusammenfassung in einem Request vor der Auswahl; Volltext für die Top-N bräuchte einen
  zweiten. Die Skripte sind ohnehin je ein Request, der Auszug kostet dort nur Tokens. Braucht `audio`.
- **Feedback:** Abschnitt `feedback` – 👍/👎 je Meldung (auch innerhalb eines Clusters), gespeichert nur im Browser
  (`localStorage`, höchstens 300 Einträge). „Feedback exportieren“ lädt eine JSON-Datei herunter, „Als GitHub-Issue
  vorbereiten“ öffnet ein vorbefülltes Issue (Label `feedback`) im eigenen Repo (`repo` oder aus der Pages-URL) –
  abgeschickt wird es erst dort per Klick. Die Seite selbst sendet nichts.
- **Betriebsübersicht:** Abschnitt `metrics` – `data/metrics.json` speichert je erfolgreichem Lauf kompakt
  Zeitpunkt, Text- und TTS-Requests (inkl. Wiederholungen), Modelle, Quellen, ausgefallene Feeds, Kandidaten,
  Bewertete, Meldungen, Audio-Sekunden und Folgen-Bytes (rollierend `retention_days`, höchstens 6 Läufe je Tag),
  dazu je Art (`briefing`/`deepdive`) `script_words`, `target_words` und `length_retries` sowie
  `deepdive_skipped_reason`, wenn kein Deep Dive entstand.
  `status.html` zeigt Warnungen, Sparklines (Inline-SVG, keine Bibliothek) und die letzten Läufe (inkl. Skriptlänge
  Ist/Ziel und Deep-Dive-Status bzw. Grund). Warnung (Step-Summary
  und Annotation), wenn ein Feed an `feed_outage_days` Lauftagen in Folge ausfällt oder die Requests des Tages
  `warn_ratio` von `max_requests_per_day` bzw. `max_tts_requests_per_day` erreichen (Limits selbst aus AI Studio
  übernehmen; gezählt wird je Kalendertag in `site.timezone`, Google setzt die Quote um Mitternacht Pacific Time
  zurück). Abgebrochene Läufe (Exit ≠ 0) werden nicht erfasst – dort fehlt ohnehin der Commit.
- **Modelle:** `models.primary` / `models.fallback`, Retry-Verhalten, optional `thinking_level`.
- **Volumen:** bis `max_articles_per_request` (80) genau 1 Request, darüber 2; harte Grenze `max_candidates` (160).

## Quellen-Scout

Neue Quellen werden nie ungeprüft aufgenommen (Spam, Prompt-Injection): Der Scout findet und misst Kandidaten,
aufgenommen wird ein Feed erst durch den Merge eines Pull Requests. Abschnitt `scout` in `config.yaml`;
`scout.enabled: false` = Hauptlauf exakt wie ohne Scout (kein Abruf, kein Prompt-Zusatz, keine Datei).

```text
scout-sources.yml (montags + „Run workflow“, unabhängig vom Briefing)
  ─► Status abgleichen: PR gemergt → accepted, PR ohne Merge geschlossen → rejected, Feed in config.yaml → accepted
  ─► Schattenmodus auswerten: nach shadow_days mit ≥ min_items Artikeln und Trefferquote ≥ min_hit_rate → PR
     (Branch scout/<domain>, Feed-Block mit Kommentar in config.yaml) → proposed; zu niedrige Quote → rejected
  ─► Entdecken: zitierte Domains aus data/archive.json (lookback_days) und aus Links in Feed-Anreißern (je Feed
     einmal gezählt), Hacker News (Algolia-API, ab hn_min_points), optional HF Daily Papers, Reddit, Gemini mit
     Google-Suche (grounding) → nur Domains/URLs, ≥ min_mentions, ohne bekannte und blocked_domains → candidate
  ─► Feed-Autodiscovery: <link rel="alternate" type="application/rss+xml|atom+xml">, sonst /feed, /rss.xml,
     /atom.xml, /feed.xml, /rss, /index.xml; Prüfung: parsebar, ≥ min_feed_entries, neuester Eintrag ≤ max_feed_age_days,
     Sprache in languages (Feed-/Seitenangabe, sonst Stoppwort-Heuristik) → bis max_shadow_feeds in den Schattenmodus
  ─► Aufräumvorschlag: aktive Feeds ohne Treffer seit stale_feed_days → ein Issue (nie automatisch deaktiviert)
  ─► Commit data/scout.json

Hauptlauf (täglich)
  ─► Feeds mit Status shadow werden mitgeholt; ihre neuen Artikel füllen nur freie Plätze im ohnehin anstehenden
     Bewertungs-Request (höchstens max_shadow_articles_per_run, nie ein zusätzlicher Request, ohne reguläre
     Kandidaten gar keine) und sind im Prompt als "trial" markiert (zählen nicht beim Dubletten-Abwerten)
  ─► nie auf der Seite, nie im Archiv, nie in seen.json; Zählung je Tag (Artikel, Treffer mit Score ≥ min_score)
     in data/scout-stats.json, bereits gezählte Artikel werden dort vermerkt
```

- **Zwei Dateien, zwei Schreiber:** `data/scout.json` schreibt nur der Scout, `data/scout-stats.json` nur der
  Hauptlauf. So kollidieren die Commits beider Workflows nie (gemeinsame Concurrency-Gruppe würde wartende
  Briefing-Läufe abbrechen). Eine unlesbare Datei wird nicht überschrieben (Scout: Exit 1; Hauptlauf: Warnung,
  Lauf ohne Schattenmodus).
- **Freigabe:** PR prüfen (Website, Seriosität, Paywall) und **mergen** – ab dem nächsten Briefing ist der Feed
  regulär dabei. Der Kommentar über dem Eintrag nennt Domain, Artikelzahl, Treffer, Quote und Datum.
- **Ablehnen:** den PR **ohne Merge schließen** – der nächste Scout-Lauf setzt den Kandidaten auf `rejected`.
  Alternativ (auch für Kandidaten ohne PR) in `data/scout.json` bei der Domain `"status": "rejected"` eintragen und
  committen. Abgelehnte Domains werden nie erneut entdeckt oder vorgeschlagen. Kandidaten ohne gültigen Feed werden
  alle 28 Tage erneut geprüft und nach 3 Fehlversuchen abgelehnt; ohne genügend Artikel nach 3 × `shadow_days` ebenfalls.
- **Idempotenz:** je Domain genau ein Branch `scout/<domain>`; existiert dazu schon ein PR (offen, gemergt oder
  geschlossen), wird kein zweiter erstellt – auch wenn der Commit von `scout.json` einmal verloren ging.
  Aufräum-Issues erscheinen je Feed höchstens alle 90 Tage und nicht, solange ein offenes Scout-Issue den Feed nennt.
- **Rechte:** der Workflow braucht `contents: write` (Commit, Branch), `pull-requests: write` (PR) und
  `issues: write` (Aufräumvorschlag) sowie die Einstellung aus Einrichtung Schritt 5. PRs werden über die
  Contents-API erzeugt (kein lokaler Branch-Wechsel); von `GITHUB_TOKEN` erzeugte PRs starten keine Workflows.
- **Kosten:** ohne `grounding` kein einziger zusätzlicher Gemini-Request; mit `grounding: true` genau einer je
  Scout-Lauf (Secret `GEMINI_API_KEY`). Hacker News, HF und Reddit brauchen keinen Key.
- **Quellen-Erreichbarkeit (Stand 16.12.2026):** Hacker News Algolia (`hn.algolia.com/api/v1/search`) und
  Hugging Face (`huggingface.co/api/daily_papers`) liefern JSON ohne Key; HF bringt fast nur Projektseiten auf
  github.io (gesperrt), daher standardmäßig aus. Reddit-RSS antwortete mit 404/429 (blockt Rechenzentrums-IPs);
  Fehler werden toleriert und nur als Warnung gemeldet.
- **Warum nicht als reguläre Trendquellen?** Hacker News geht als normaler (deaktivierter) Feed über hnrss.org
  (Drittanbieter, zeitweise 502; Anreißer nur Punkte). HF Daily Papers (~50 Paper/Tag, nur JSON) würde den
  Kandidatenrahmen fluten, Reddit ist aus GitHub Actions nicht zuverlässig erreichbar – beides bleibt beim Scout.

## Betrieb

- **Zeitplan:** GitHub-Cron `17 4 * * *` (**UTC** → 05:17 MEZ bzw. 06:17 MESZ) plus – empfohlen – der externe
  Auslöser (siehe unten). Pro Tag entsteht genau ein Briefing; der 2-h-Puffer im Zeitfenster fängt Verspätungen ab.
- **Manuelle Läufe** („Run workflow“, Haken *force* gesetzt) laufen immer. Das Tagesbriefing ist kumulativ je lokalem
  Kalendertag (`site.timezone`): Ein weiterer Lauf am selben Tag ergänzt die neuen Artikel zu den Meldungen der
  früheren Läufe des Tages (aus `data/archive.json`), statt die Seite durch die wenigen neuen zu ersetzen –
  `seen.json` sorgt weiter dafür, dass jeder Artikel nur einmal bewertet wird. Es bleibt bei einer Briefing-Folge je
  Tag (neu vertont erst ab `audio.regenerate_min_new_items` neuen Meldungen) und höchstens `deepdive.max_per_day`
  Deep Dives je Tag. Automatische Läufe (Cron, externer Auslöser) verhalten sich genauso, laufen aber nur, solange
  das Briefing von heute noch nicht online ist. Ohne Archiv (`archive.enabled: false`) bzw. mit
  `archive.carry_over: false` gilt das alte Verhalten: Die Seite zeigt nur die seit dem letzten Lauf neuen Artikel.
- **Inaktivität:** In öffentlichen Repos deaktiviert GitHub Zeitpläne nach 60 Tagen ohne Repo-Aktivität.
  Der tägliche `seen.json`-Commit hält das Repo normalerweise aktiv; falls doch deaktiviert:
  Actions → Workflow → **Enable workflow**.
- **Fehlschläge:** GitHub schickt bei fehlgeschlagenen Läufen eine E-Mail. Die Seite vom Vortag bleibt online.
- **Wochenrückblick:** entsteht im normalen Tageslauf am Stichtag (bzw. bis `catch_up_days` danach), kein eigener
  Workflow und kein eigener Zeitplan. Mehrere Auslöser am selben Tag sind unkritisch (Wächter + `weekly.json`).
  Manuell: „Run workflow“ → Haken *weekly*.
- **Betriebsübersicht:** `…/status.html`; Warnungen zu Feed-Ausfällen in Folge und knapper Quote stehen zusätzlich
  in der Step-Summary des Laufs. Optionale Teile (Wochenrückblick, Archivseiten, Status, Volltext) scheitern nur
  mit Warnung; die Hauptseite verlinkt nur, was erzeugt wurde.

| Exit-Code | Bedeutung | Folge |
|---|---|---|
| 0 | Erfolg (auch: keine neuen Artikel → Hinweis-Seite, kein API-Aufruf) | Episoden sichern + Commit `data/*.json` + Deploy |
| 1 | Konfigurationsfehler oder unerwarteter Fehler | kein Commit, kein Deploy |
| 2 | Alle Feeds fehlgeschlagen (einzelne Ausfälle sind nur Warnungen) | kein Commit, kein Deploy |
| 3 | Gemini gescheitert (Key fehlt/ungültig, nach Retries + Fallback-Modell) | kein Commit, kein Deploy |

**Typische Fehlerbilder**

- `HTTP 429 RESOURCE_EXHAUSTED` – Free-Tier-Limit; es wird mit Backoff wiederholt und dann das Fallback-Modell
  genutzt. Tritt es dauerhaft auf, `max_items_per_feed` senken oder Feeds deaktivieren.
- `HTTP 503 UNAVAILABLE … high demand` – Gemini überlastet (trifft Free Tier zuerst). Nach Retries auf beiden
  Modellen bricht der Lauf ab; ein zweiter Termin beim externen Auslöser (z. B. 07:00) holt das Briefing nach.
- `HTTP 404 NOT_FOUND` beim Modell – Modell-ID in `config.yaml` prüfen (Fallback greift automatisch).
- Deep Dive fehlt („konnte heute nicht erzeugt werden“) – meist TTS-Limit (429) oder Zeitbudget; Briefing und
  Seite sind davon nicht betroffen. Bei häufigem Auftreten `deepdive.max_minutes` senken. Ohne Hinweis auf der
  Seite: Grund in der Step Summary („kein Deep Dive: …“) bzw. auf `status.html` – z. B. alle Stränge mit zu wenig
  Bewegung und höchster Score unter `deepdive.fallback_min_score`, oder alle Kandidaten im Cooldown.
- Folge deutlich kürzer als das Ziel – Step Summary/Log zeigen Ist/Ziel und Nachbesserungen. Bleibt sie trotz
  `audio.length_retries` kurz, war das Material dünn (Log: „Länge richtet sich nach dem Material“) oder die
  Nachbesserung scheiterte (Warnung, z. B. 429) – dann gilt das erste Skript.
- Warnung „Upload fehlgeschlagen“ / „Podcast-Folgen konnten nicht wiederhergestellt werden“ – Release
  `episodes` bzw. Workflow-Rechte (Schritt 5) prüfen; die Seite erscheint trotzdem.
- `HTTP 400 API key not valid` – Secret `GEMINI_API_KEY` neu setzen.
- `Get Pages site failed` – Pages-Quelle steht nicht auf **GitHub Actions** (Einrichtung Schritt 4).
- Push des `seen.json`-Commits abgelehnt – Workflow-Rechte auf **Read and write** setzen (Schritt 5).
- Feed dauerhaft „nicht erreichbar“ – URL prüfen oder `enabled: false`; der Rest läuft weiter.
- Morgens kein neues Briefing – unter Actions prüfen, ob überhaupt ein Lauf gestartet wurde. Wenn nicht:
  externen Auslöser einrichten bzw. dessen Ausführungsverlauf prüfen (Statuscodes siehe
  [Externer Zeitplan](#externer-zeitplan-cron-joborg); `401 Bad credentials` = Token abgelaufen → neu erzeugen und
  eintragen). GitHubs eigenen Cron registriert eine geänderte Cron-Zeile neu; hilft das nicht, liegt es an
  GitHub (Support-Ticket mit Repo-URL und erwarteter UTC-Zeit).

## Externer Zeitplan (cron-job.org)

GitHubs `schedule` ist nur „best effort“: Läufe starten verspätet, entfallen unter Last oder bei manchen Konten
nie. Zuverlässiger ist ein kostenloser externer Cron-Dienst, der den Workflow per API startet
(`workflow_dispatch`). Mehrere Auslöser sind unkritisch: Der Job `check` beendet automatische Läufe, sobald
das Briefing von heute online ist.

1. **Token (GitHub):** Profilbild → **Settings** → **Developer settings** → **Personal access tokens** →
   **Fine-grained tokens** → **Generate new token**
   - Name `cron-job daily-ai-briefing`, Ablauf z. B. 1 Jahr (Erinnerung in den Kalender)
   - Repository access: **Only select repositories** → `daily-ai-briefing`
   - Permissions → Repository permissions → **Actions: Read and write** – sonst nichts
   - Token kopieren (wird nur einmal angezeigt). Es kann nur Workflows dieses Repos starten, keinen Code ändern.
2. **cron-job.org:** kostenlos registrieren → **Cronjob erstellen**
   - **Allgemein:** URL `https://api.github.com/repos/Davis88-git/daily-ai-briefing/actions/workflows/daily-briefing.yml/dispatches`;
     Ausführung **Benutzerdefiniert**: Stunden `5` und `6`, Minuten `35`, sonst alles (der zweite Termin wird nur
     wirksam, wenn der erste nichts veröffentlicht hat)
   - **Erweitert:** Zeitzone **Europe/Berlin**, Anfrage-Methode **POST**, Anfrage-Body
     `{"ref":"main","inputs":{"force":"false"}}`, Schalter **„Erfordert HTTP-Authentifizierung“ aus** und diese
     Header (Key und Wert jeweils getrennt eintragen):

     | Key | Wert |
     |---|---|
     | `Authorization` | `Bearer github_pat_…` (das Wort `Bearer`, ein Leerzeichen, dann das Token) |
     | `Accept` | `application/vnd.github+json` |
     | `Content-Type` | `application/json` |

   - **Benachrichtigungen:** bei Fehlschlag aktivieren
3. **Testen:** **Testlauf** → Status `204` → unter Actions erscheint ein Lauf „Manually run by …“. Ist das
   Briefing von heute schon online, endet er nach dem Job `check` – das ist gewollt.

   | Status | Ursache |
   |---|---|
   | `401 Requires authentication` | Header falsch: Key nicht genau `Authorization` oder Wert ohne `Bearer ` davor |
   | `401 Bad credentials` | Token falsch, unvollständig kopiert oder abgelaufen |
   | `403 Must have admin rights …` | Schalter „Erfordert HTTP-Authentifizierung“ ist an |
   | `403 Resource not accessible …` | Token ohne *Actions: Read and write* oder ohne dieses Repo |
   | `404` / `422` | URL bzw. Anfrage-Body falsch |

## Auf dem Smartphone

- **iPhone (Safari):** Seite öffnen → Teilen-Symbol → **Zum Home-Bildschirm** → **Hinzufügen**.
- **Android (Chrome):** Seite öffnen → Menü ⋮ → **Zum Startbildschirm hinzufügen** (bzw. **App installieren**).

Die App öffnet im Vollbild. Beim Öffnen oder Zurückkehren prüft ein kleines Script `version.json` und lädt
einmalig neu, wenn ein neuerer Stand veröffentlicht wurde (umgeht den 10-Minuten-Cache von GitHub Pages).
Links öffnen im In-App-Browser; „Fertig“ führt zurück zum Briefing.

**Lesen & Hören (ohne Request, alles im Browser):**

- **⚡ In 30 Sekunden:** Ab 6 Karten stehen oben bis zu 3 Top-Meldungen (Score ≥ 8 bevorzugt, je Strang höchstens
  eine) mit Quelle, Kategorie, erstem Satz der Zusammenfassung und Sprunglink zur Karte (`#item-<id>`).
- **Filter-Chips:** ★ Top, 🆕 Neu und 🔖 Gemerkt vor den Kategorien; erneutes Tippen schaltet den Filter ab, leere
  Kategorien werden ausgeblendet, ohne Treffer erscheint ein Hinweis.
- **Neu seit letztem Besuch:** Beim ersten Öffnen eines Tages gilt alles als gesehen; kommen bei einem weiteren
  Lauf am selben Tag Meldungen hinzu, tragen sie beim nächsten Besuch das Badge „Neu“ (Chip 🆕 mit Anzahl).
  Gesehen wird beim Verlassen der Seite bzw. per „Als gelesen markieren“ gespeichert (`briefing-seen-ui`).
- **Merken:** 🔖 auf jeder Karte (unabhängig von `feedback`), höchstens 200 Einträge (`briefing-saved`, älteste
  fallen weg). Der Filter 🔖 zeigt gemerkte Karten des Tages und darunter Gemerktes früherer Tage (nur `http(s)`-Links).
- **Karten:** Die ganze Karte öffnet den Artikel, Text in der Zusammenfassung bleibt markier- und kopierbar (kein
  Klick, solange Text markiert ist).
- **Player:** Hörposition je Folge (höchstens 10, `briefing-audio-pos`) und Tempo 1×–2× (`briefing-audio-rate`)
  bleiben erhalten; Zeitmarken im Transkript springen an die Stelle (geschätzt anteilig an der Textlänge, auch im
  `.txt`-Transkript als `[MM:SS]`). Sperrbildschirm: ±15 s, Vor/Zurück springt zur nächsten/vorigen Zeitmarke.
- **Vortag:** Kopfnavigation „← Vortag“ auf die letzte Archivseite vor heute; Archivtage haben oben und unten
  einen Blätter-Link.

## Podcast abonnieren

Unter den Playern steht „Podcast abonnieren“ mit der Feed-URL
<https://davis88-git.github.io/daily-ai-briefing/podcast.xml>.
In der Podcast-App „Podcast per URL hinzufügen“ wählen (Apple Podcasts: Mediathek → … → *Sendung per URL
folgen*; Pocket Casts, AntennaPod, Overcast: *Add by URL*) und die URL einfügen. Der Feed enthält Briefing und
Deep Dives (mit `weekly.audio: true` auch Wochenrückblicke); er ist mit `itunes:block` für Verzeichnisse gesperrt und nur per URL abonnierbar.

## Kosten, Sicherheit & Datenschutz

- 0 €: GitHub Actions/Pages sind für öffentliche Repos kostenlos, Gemini läuft im Free Tier ohne Billing.
- **Free Tier und Audio:** Die TTS-Modelle haben niedrige Free-Tier-Limits (Requests pro Minute und pro Tag,
  siehe AI Studio → Rate limits). Manuelle Zusatzläufe verbrauchen dasselbe Kontingent; bei 429 entfällt zuerst
  der Deep Dive bzw. die Hörfassung. Der Wochenrückblick kostet 1 Text-Request pro Woche (mit `weekly.audio`
  zusätzlich höchstens `weekly.max_tts_requests`); Archiv, Suche, Cluster, Primärquelle, Feedback, Volltext und
  Status kommen ohne Request aus.
- **Quota-Rechnung je Tageslauf** (ohne Fehler-Wiederholungen; TTS-Requests = Skriptwörter ÷
  `max_words_per_request` 650, aufgerundet):

  | | vorher | jetzt (typisch) | jetzt (Obergrenze) |
  |---|---|---|---|
  | Text: Bewertung | 1 (ab 81 Kandidaten 2) | 1–2 | 2 |
  | Text: Podcasts | 1 | 1 | 1 |
  | Text: Briefing-Skript | 1 | 1–2 | 3 (1 + `length_retries`) |
  | Text: Deep-Dive-Skript | 0–1 (selten) | 1–2 (fast täglich, Fallback) | 3 |
  | **Text gesamt** | **3–4** | **4–7** | **9** (+1 Wochenrückblick) |
  | TTS: Briefing | 2 (≤ 8 Min. ≈ 1200 Wörter) | 2–3 (9–12 Min. ≈ 1400–1800 Wörter) | 6 (`briefing.max_tts_requests`) |
  | TTS: Deep Dive | 0–5 (selten) | 3–5 (12–20 Min. ≈ 1800–3000 Wörter) | 8 (`deepdive.max_tts_requests`) |
  | **TTS gesamt** | **2–7** | **5–8** | **14** |

  Jeder Nachbesserungs-Request versucht Primär- und Fallback-Modell je einmal (höchstens 2 Requests je Runde);
  die regulären Skript-Requests wiederholen wie bisher. Die Obergrenzen passen zu `metrics.max_requests_per_day`
  (20) und `metrics.max_tts_requests_per_day` (15); die tatsächlichen Free-Tier-Limits selbst in AI Studio prüfen
  und dort eintragen. Weniger Verbrauch: `audio.length_retries: 0`, `deepdive.fallback: false` oder
  `audio.briefing.max_minutes` senken.
- **Nutzungsbedingungen:** Laut [Gemini-API-Bedingungen](https://ai.google.dev/gemini-api/terms) gilt:
  „You may use only Paid Services when making API Clients available to users in the European Economic Area,
  Switzerland, or the United Kingdom.“ Ob eine statische Seite mit KI-Zusammenfassungen für Leser im EWR darunter
  fällt, vor dem Teilen selbst bewerten; im Zweifel Paid Tier aktivieren (AI Studio → API-Schlüssel →
  *Set up billing*, Mindest-Prepay 5 $).
- **Datennutzung:** Free-Tier-Inhalte darf Google grundsätzlich zur Produktverbesserung nutzen; für Nutzer im
  EWR, der Schweiz und UK gelten laut denselben Bedingungen aber auch im Free Tier die Datenregeln der bezahlten
  Dienste. Gesendet werden ohnehin nur öffentliche Feed-Titel und -Anreißer – keine internen Inhalte in
  `config.yaml` eintragen.
- Repo und Seite sind öffentlich (Seite mit `noindex`). Der API-Key liegt nur im Actions-Secret bzw. in der
  lokalen `.env`.
- Das Token des externen Auslösers liegt bei cron-job.org und darf nur Workflows dieses Repos starten;
  schlimmstenfalls könnte jemand damit zusätzliche Läufe auslösen. Bei Verdacht in GitHub widerrufen.
- LLM-Ausgaben gelten als nicht vertrauenswürdig: Jinja2-Autoescaping, nur `http(s)`-Links aus dem Feed,
  Content-Security-Policy mit Hashes, Feed-Texte im Prompt als Daten markiert.
- **Quellen-Scout:** Abrufe neuer Quellen nur über `http(s)` auf Port 80/443, ohne Zugangsdaten in der URL; jede
  DNS-Antwort muss eine öffentliche Adresse sein (keine privaten, Loopback-, Link-Local- oder Metadaten-Adressen,
  auch nicht als IPv4-mapped IPv6), Weiterleitungen höchstens 3 und je Hop erneut geprüft, Timeout aus
  `fetch.timeout_seconds`, Größenlimit 5 MB. Auch Schatten-Feeds im Hauptlauf laufen über diesen Abruf.
  Restrisiko: DNS-Rebinding zwischen Prüfung und Verbindung. Aus fremden Inhalten (Feeds, HN, Reddit, Gemini)
  werden nur URLs/Domains übernommen; Feed-Titel nur bereinigt und gekürzt als Name. Inhalte gehen nur als markierte
  Daten in den bestehenden Bewertungs-Request; Titel, Links und Daten kommen immer aus dem Feed, nie vom LLM.
- **Feedback & localStorage:** 👍/👎 liegen ausschließlich im Browser des Lesers (`localStorage`, Schlüssel
  `briefing-feedback`: Artikel-ID, Bewertung, Titel, Quelle, Kategorie, Datum). Die Seite überträgt nichts; Export und
  Issue-Link wirken erst nach Klick, das Issue ist öffentlich (öffentliches Repo) und wird erst auf GitHub abgeschickt.
  „Löschen“ bzw. Browserdaten löschen entfernt alles. Keine Cookies, kein Tracking. Ebenso nur lokal:
  `briefing-seen-ui` (gesehene Artikel-IDs des Tages), `briefing-saved` (Lesezeichen), `briefing-audio-pos` und
  `briefing-audio-rate` (Hörposition, Tempo).
- **Volltext-Abruf:** nur für die Top-N Meldungen (`quality.fulltext_top_n`) und für die Quellen des Deep Dives
  (`deepdive.fulltext_max_articles`), über den SSRF-geschützten Abruf (wie beim Quellen-Scout) mit Größenlimit; der
  Auszug geht als markierte Daten in den ohnehin stattfindenden
  Skript-Request, erscheint nie auf der Seite und wird nicht gespeichert.
- **Zusatzseiten:** Archiv-, Themen-, Wochen- und Statusseiten haben dieselbe CSP (`script-src 'none'` oder
  SHA-256-Hashes für die eingebettete Suche bzw. Markdown-Kopie). Alle Texte laufen durch Autoescaping.

## Bewusst nicht gebaut

- **Feedback-Texte im Bewertungs-Prompt:** Issue-Texte fließen nie in LLM-Prompts (Schutz vor Prompt-Injection).
  Stattdessen wertet `scout-sources.yml` ausschließlich `feedback`-Issues des Repo-Owners (`author_association == OWNER`)
  rein numerisch je bekannter Quelle aus (`data/scout.json`) und schlägt dauerhaft negativ bewertete Feeds im
  Aufräum-Issue zur Prüfung vor.
- **Volltext in der Bewertung** (zweiter Request) und Volltext für alle Meldungen des Briefings (Laufzeit, Fairness
  gegenüber Seiten mit Paywall/Bot-Schutz); der Deep Dive lädt nur die Quellen seines einen Themas.
- **Google-Suche (Grounding) im Deep-Dive-Skript:** zusammen mit strukturierter Ausgabe nicht verlässlich und die
  Fundstellen wären nicht prüfbar – das Skript nutzt nur gelieferte Fakten.
- **Serverseitige Suche** oder Such-Bibliotheken: die Suche bleibt eine einfache Teilwortsuche im Browser.
- **Metriken abgebrochener Läufe** (Exit ≠ 0): ohne Commit nicht persistierbar; dafür gibt es die Actions-E-Mail.
- **Eigener Workflow für den Wochenrückblick:** er läuft im Tageslauf mit (kein zweiter Commit-Pfad, keine Konflikte).

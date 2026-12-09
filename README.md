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
               ─► Gemini: 1 Batch-Request (ab 81 Kandidaten 2) → je ID: relevance_score, category, summary
               ─► Podcasts mit Transkript (optional): 1 weiterer Request → je Folge: Score, Zusammenfassung, Kernaussagen
               ─► Hörfassung (optional): Dialog-Skript (1 Request) → Gemini-TTS mit 2 Stimmen (je ~4–5 Min. 1 Request) → MP3
               ─► Merge per ID: Titel, URL, Quelle, Zeitpunkt 1:1 aus dem Feed – nie vom LLM
               ─► dist/: index.html (Inline-CSS/JS), version.json, Manifest, Icons
               ─► Commit data/seen.json [skip ci] ─► Deploy auf GitHub Pages
```

| Pfad | Zweck |
|---|---|
| `config.yaml` | Feeds, Interessen, Ausschlüsse, Kategorien, Mindest-Score, Sprache, Modelle, Limits |
| `briefing/` | Python-Paket (`python -m briefing`): `feeds.py` (ETL), `podcasts.py` (Podcast-Transkripte), `seen.py` (Dedupe), `llm.py` (Gemini), `audio.py` (Hörfassung), `render.py` (HTML), `guard.py` (Wächter gegen Doppelläufe) |
| `templates/` | Jinja2-Template, CSS und Update-Check-Script (werden inline eingebettet, CSP per Hash) |
| `static/` | App-Icons (SVG + PNG), erzeugt mit `tools/make_icons.py` |
| `data/seen.json` | Bereits verarbeitete Artikel; wird nach jedem erfolgreichen Lauf committet |
| `.github/workflows/daily-briefing.yml` | Zeitplan, Build, Commit, Deploy |
| `tests/` | Unit-Tests (stdlib `unittest`) |

## Einrichtung (einmalig)

1. **Gemini API-Key (kostenlos):** [aistudio.google.com](https://aistudio.google.com) → mit privatem Google-Konto anmelden →
   **Get API key** → **Create API key** → kopieren. **Kein Billing/Abrechnungskonto verknüpfen** – dann bleibt
   das Projekt im Free Tier und kann keine Kosten verursachen (schlimmstenfalls greift ein Rate-Limit).
   Den Hinweis zu Nutzern im EWR unter „Kosten, Sicherheit & Datenschutz“ beachten.
2. **Repository:** öffentlich (Public) anlegen, ohne README/.gitignore/Lizenz (z. B. `daily-ai-briefing`).
3. **Secret:** Settings → Secrets and variables → Actions → **New repository secret** → `GEMINI_API_KEY`.
4. **Pages:** Settings → Pages → Build and deployment → Source: **GitHub Actions**.
5. **Rechte:** Settings → Actions → General → Workflow permissions → **Read and write permissions**.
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
  `.venv\Scripts\python -m briefing`. Achtung: schreibt `data/seen.json` fort – ggf. danach
  `git checkout data/seen.json`, damit der nächste Cron-Lauf dieselben Artikel noch sieht.
- **Vorschau:** `.venv\Scripts\python -m http.server 8000` → <http://localhost:8000/dist/>
- **Icons neu erzeugen** (Pillow nur hierfür): `uv run --with pillow python tools/make_icons.py`
- Optionen: `--config`, `--seen`, `--out`, `-v` (siehe `python -m briefing --help`).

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
  in der Datei.
- **Zeitfenster:** `filter.lookback_hours` (48) – dank `seen.json` erscheint nichts doppelt; nach einem
  ausgefallenen Tag werden verpasste Artikel nachgeholt.
- **Podcasts:** Abschnitt `podcasts` – nur Feeds, die Transkripte per `<podcast:transcript>` mitliefern
  (heise KI-Update, Latent Space, Practical AI, Dwarkesh). Gemini fasst je Folge zusammen und zieht 3–5
  Kernaussagen heraus (Rubrik „🎧 Aus Podcasts“). Titel, Link, Sendung, Datum und Dauer kommen aus dem Feed.
  Scheitert dieser Schritt, erscheinen die Artikel trotzdem; die Folgen werden beim nächsten Lauf nachgeholt.
  Abschalten: `podcasts.enabled: false`. Ob ein Podcast Transkripte liefert: im Feed nach `podcast:transcript` suchen.
- **Hörfassung:** Abschnitt `audio` – Gemini schreibt aus genau den Meldungen und Podcast-Kernaussagen der Seite
  einen Dialog für zwei Moderatoren (`hosts`, Stimmen aus der Gemini-TTS-Liste), `gemini-3.8-flash-tts` vertont
  ihn (Free Tier). Länge nach Themenlage, höchstens `max_minutes`; Sprache `audio.language` (unabhängig von der
  Seite). Auf der Seite oben als Player mit aufklappbarem Transkript; die Seite lädt nicht neu, solange das Audio
  läuft. Scheitert die Vertonung, erscheint die Seite ohne Player. Abschalten: `audio.enabled: false`.
- **Modelle:** `models.primary` / `models.fallback`, Retry-Verhalten, optional `thinking_level`.
- **Volumen:** bis `max_articles_per_request` (80) genau 1 Request, darüber 2; harte Grenze `max_candidates` (160).

## Betrieb

- **Zeitplan:** GitHub-Cron `17 4 * * *` (**UTC** → 05:17 MEZ bzw. 06:17 MESZ) plus – empfohlen – der externe
  Auslöser (siehe unten). Pro Tag entsteht genau ein Briefing; der 2-h-Puffer im Zeitfenster fängt Verspätungen ab.
- **Manuelle Läufe** („Run workflow“, Haken *force* gesetzt) laufen immer und ersetzen das aktuelle Briefing
  durch die seit dem letzten Lauf neuen Artikel.
- **Inaktivität:** In öffentlichen Repos deaktiviert GitHub Zeitpläne nach 60 Tagen ohne Repo-Aktivität.
  Der tägliche `seen.json`-Commit hält das Repo normalerweise aktiv; falls doch deaktiviert:
  Actions → Workflow → **Enable workflow**.
- **Fehlschläge:** GitHub schickt bei fehlgeschlagenen Läufen eine E-Mail. Die Seite vom Vortag bleibt online.

| Exit-Code | Bedeutung | Folge |
|---|---|---|
| 0 | Erfolg (auch: keine neuen Artikel → Hinweis-Seite, kein API-Aufruf) | Commit `seen.json` + Deploy |
| 1 | Konfigurationsfehler oder unerwarteter Fehler | kein Commit, kein Deploy |
| 2 | Alle Feeds fehlgeschlagen (einzelne Ausfälle sind nur Warnungen) | kein Commit, kein Deploy |
| 3 | Gemini gescheitert (Key fehlt/ungültig, nach Retries + Fallback-Modell) | kein Commit, kein Deploy |

**Typische Fehlerbilder**

- `HTTP 429 RESOURCE_EXHAUSTED` – Free-Tier-Limit; es wird mit Backoff wiederholt und dann das Fallback-Modell
  genutzt. Tritt es dauerhaft auf, `max_items_per_feed` senken oder Feeds deaktivieren.
- `HTTP 503 UNAVAILABLE … high demand` – Gemini überlastet (trifft Free Tier zuerst). Nach Retries auf beiden
  Modellen bricht der Lauf ab; ein zweiter Termin beim externen Auslöser (z. B. 07:00) holt das Briefing nach.
- `HTTP 404 NOT_FOUND` beim Modell – Modell-ID in `config.yaml` prüfen (Fallback greift automatisch).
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

## Kosten, Sicherheit & Datenschutz

- 0 €: GitHub Actions/Pages sind für öffentliche Repos kostenlos, Gemini läuft im Free Tier ohne Billing.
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

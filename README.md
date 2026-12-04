# Daily AI Briefing

Jeden Morgen ein kuratiertes KI-News-Briefing als statische, mobile-optimierte Seite – komplett serverlos:
GitHub Actions sammelt RSS/Atom-Feeds, Gemini (Google AI Studio, Free Tier) bewertet und fasst zusammen,
GitHub Pages liefert aus. Kein Login, kein Server, kein Build-Tooling.

**Live:** <https://davis88-git.github.io/daily-ai-briefing/>

## So funktioniert's

```text
Cron 04:17 UTC ─► Feeds abrufen (parallel, Timeout, letzte 24 h + 2 h Puffer, max. 20 je Feed)
               ─► nur neue Artikel (data/seen.json, Einträge > 14 Tage werden bereinigt)
               ─► Gemini: 1 Batch-Request (ab 81 Kandidaten 2) → je ID: relevance_score, category, summary
               ─► Merge per ID: Titel, URL, Quelle, Zeitpunkt 1:1 aus dem Feed – nie vom LLM
               ─► dist/: index.html (Inline-CSS/JS), version.json, Manifest, Icons
               ─► Commit data/seen.json [skip ci] ─► Deploy auf GitHub Pages
```

| Pfad | Zweck |
|---|---|
| `config.yaml` | Feeds, Interessen, Ausschlüsse, Kategorien, Mindest-Score, Sprache, Modelle, Limits |
| `briefing/` | Python-Paket (`python -m briefing`): `feeds.py` (ETL), `seen.py` (Dedupe), `llm.py` (Gemini), `render.py` (HTML) |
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
- **Relevanz:** `filter.min_score` (Standard 7), `interests`, `exclusions`, `audience`.
- **Kategorien:** feste Liste in Anzeigereihenfolge; Gemini muss eine davon wählen (Enum im Schema).
  Die letzte ist die Auffangkategorie.
- **Feeds:** `name`, `url`, optional `enabled: false` und `max_items`. Optionale, geprüfte Feeds stehen
  deaktiviert in der Datei.
- **Modelle:** `models.primary` / `models.fallback`, Retry-Verhalten, optional `thinking_level`.
- **Volumen:** bis `max_articles_per_request` (80) genau 1 Request, darüber 2; harte Grenze `max_candidates` (160).

## Betrieb

- **Zeitplan:** `17 4 * * *` ist **UTC** → 05:17 MEZ bzw. 06:17 MESZ. GitHub startet Cron-Läufe oft einige
  Minuten (selten länger) verspätet; der 2-h-Puffer im Zeitfenster fängt das ab.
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
- `HTTP 404 NOT_FOUND` beim Modell – Modell-ID in `config.yaml` prüfen (Fallback greift automatisch).
- `HTTP 400 API key not valid` – Secret `GEMINI_API_KEY` neu setzen.
- `Get Pages site failed` – Pages-Quelle steht nicht auf **GitHub Actions** (Einrichtung Schritt 4).
- Push des `seen.json`-Commits abgelehnt – Workflow-Rechte auf **Read and write** setzen (Schritt 5).
- Feed dauerhaft „nicht erreichbar“ – URL prüfen oder `enabled: false`; der Rest läuft weiter.
- Geplanter Lauf bleibt aus, „Run workflow“ funktioniert aber – Cron-Zeile im Workflow minimal ändern
  (z. B. die Minute) und auf `main` committen; GitHub registriert den Zeitplan dann neu. Hilft das nicht,
  liegt es an GitHub (Support-Ticket mit Repo-URL und erwarteter UTC-Zeit).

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
- LLM-Ausgaben gelten als nicht vertrauenswürdig: Jinja2-Autoescaping, nur `http(s)`-Links aus dem Feed,
  Content-Security-Policy mit Hashes, Feed-Texte im Prompt als Daten markiert.

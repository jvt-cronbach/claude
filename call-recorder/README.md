# CallRecorder – lokale Aufnahme, Transkription und Zusammenfassung von Teams-Gesprächen

CallRecorder ist ein Windows-11-Programm mit Hauptfenster und Symbol im Infobereich (Tray). Es nimmt Gespräche
– typischerweise Microsoft-Teams-Anrufe über ein Headset – **mit Einwilligung aller
Teilnehmenden** auf, ohne die Aufzeichnungsfunktion von Teams zu nutzen, und erstellt
anschließend **lokal** (die Zusammenfassung wahlweise auch mit Claude über die Anthropic-API,
siehe unten):

- ein Transkript mit Sprechernamen und Zeitstempeln (`transcript.md`),
- ein kurzes Ergebnisprotokoll mit Entscheidungen und Aufgaben (`summary.md`),
- Metadaten inkl. Einwilligungsbestätigung (`meta.json`),
- die Audiospuren (FLAC oder Opus).

Audio und Stimmprofile verlassen den Rechner nie. Transkripte bleiben lokal – **außer** Sie
wählen ausdrücklich Claude (Anthropic) als Anbieter für die Zusammenfassung (Abschnitt 6a): Dann
wird für jede Zusammenfassung der Transkripttext an Anthropic übertragen. Das ist eine bewusste,
gesondert bestätigte Einstellung (nie per Preset), die Einwilligungsabfrage nennt sie dann
ausdrücklich. Weitere Netzwerkzugriffe gibt es nur für den Kalender (Microsoft Graph, nur
Termin-Metadaten), für das Herunterladen der Modelle – und für **einen bewusst ausgelösten
Schritt**: Auf Klick kann die **Zusammenfassung** (nur sie) an einen SharePoint-Ordner übergeben
werden, damit z. B. ein Microsoft-365-Assistent sie lesen kann (Abschnitt 10). Dieser Schritt
geschieht nie automatisch.

---

## Inhalt

1. [Rechtlicher Hinweis](#1-rechtlicher-hinweis)
2. [So funktioniert es](#2-so-funktioniert-es)
3. [Voraussetzungen](#3-voraussetzungen)
4. [Installation](#4-installation) (4a. [Updates](#4a-updates))
5. [Entra-App-Registrierung (Kalender, optional SharePoint-Upload)](#5-entra-app-registrierung-kalender-optional-sharepoint-upload)
6. [Sprachmodell für die Zusammenfassung](#6-sprachmodell-für-die-zusammenfassung)
   (6a. [Claude über die Anthropic-API](#6a-claude-über-die-anthropic-api-cloud))
7. [Erster Start und Bedienung](#7-erster-start-und-bedienung)
   (7a. [Das Hauptfenster](#7a-das-hauptfenster), 7b. [Automatisches Ende einer Aufnahme](#7b-automatisches-ende-einer-aufnahme),
   7c. [Nach der Aufnahme](#7c-nach-der-aufnahme), 7d. [Neue Oberfläche (Vorschau)](#7d-neue-oberfläche-vorschau),
   7e. [Call-Erkennung: was im Leerlauf abgefragt wird](#7e-call-erkennung-was-callrecorder-im-leerlauf-abfragt--und-was-nicht),
   7f. [Gerätewahl: wo Teams aufnimmt und ausgibt](#7f-gerätewahl-wo-teams-aufnimmt-und-ausgibt-seit-043))
8. [Sprecher zuordnen und Stimmprofile](#8-sprecher-zuordnen-und-stimmprofile)
9. [Transkript schrittweise verbessern](#9-transkript-schrittweise-verbessern)
10. [Zusammenfassung an SharePoint übergeben](#10-zusammenfassung-an-sharepoint-übergeben)
11. [Ergebnisse einer Aufnahme](#11-ergebnisse-einer-aufnahme) (11a. [Löschen und automatisches Löschen](#11a-löschen-und-automatisches-löschen))
12. [Kommandozeile](#12-kommandozeile)
13. [Konfiguration](#13-konfiguration)
14. [Wo liegen welche Daten?](#14-wo-liegen-welche-daten)
15. [Fehlerbehebung](#15-fehlerbehebung)
16. [Für Entwickler](#16-für-entwickler)

---

## 1. Rechtlicher Hinweis

**Einwilligung (§ 201 StGB).** Wer das nichtöffentlich gesprochene Wort eines anderen
unbefugt aufnimmt, macht sich strafbar. Nehmen Sie deshalb nur auf, wenn **alle**
Teilnehmenden vorher informiert wurden und **ausdrücklich zugestimmt** haben – am besten
zu Beginn des Gesprächs, sodass die Zustimmung auch in der Aufnahme enthalten ist. Wenn Sie
Zusammenfassungen an SharePoint übergeben (Abschnitt 10), sollten die Teilnehmenden auch
darüber informiert sein.
CallRecorder fragt vor **jeder** Aufnahme; eine Aufnahme startet nie ohne Ihren Klick für genau diese
Aufnahme, und die Frage lässt sich nicht abschalten. Wie gefragt wird, legt `[consent] mode` fest
(*Einstellungen → Aufnahme → Vor der Aufnahme*, nie per Preset):

- **`ask` – Eine Frage vor der Aufnahme (Standard):** Der Startdialog zeigt Titel, Teilnehmende und den
  Hinweis „Aufnehmen nur, wenn alle Teilnehmenden informiert sind und zugestimmt haben (§ 201 StGB) …“;
  ein Klick auf **„Aufnehmen“** startet, „Nicht aufnehmen“ bricht ab. In `meta.json` steht dann
  wahrheitsgemäß *vom Nutzer gestartet, Hinweis angezeigt* (`"mode": "ask"`, `"confirmed": false`, der
  angezeigte Hinweistext) – **keine** Bestätigung der Einwilligung.
- **`confirm` – Ausdrückliche Bestätigung der Einwilligung:** ein nie vorausgewähltes Häkchen
  „Ja, alle Teilnehmenden haben der Aufnahme zugestimmt“; ohne Häkchen startet keine Aufnahme. In
  `meta.json` steht `"confirmed": true` mit dem Bestätigungstext.

In beiden Fällen werden Zeitstempel, Ihr Name, die Teilnehmerliste und der zu diesem Zeitpunkt
eingestellte Zusammenfassungs-Anbieter (`summary_provider`) gespeichert. Die rechtliche Verantwortung,
dass die Zustimmung aller Teilnehmenden tatsächlich vorliegt, bleibt bei der Person, die aufnimmt.

**Ende der Aufnahme.** Die Zustimmung gilt für das Gespräch, nicht für das, was danach im Raum gesagt
oder abgespielt wird. CallRecorder erkennt deshalb das Gesprächsende und beendet die Aufnahme nach
einem sichtbaren Countdown (Abschnitt 7b); zusätzlich gibt es eine Höchstdauer. Der **Start** bleibt
immer Ihre Entscheidung – automatisch gestartet wird nie.

**Zusammenfassung durch Claude (Anthropic).** Ist dieser Anbieter gewählt (Abschnitt 6a), lautet
der Einwilligungstext vor jeder Aufnahme (Dialog und Konsole) ausdrücklich, dass das Transkript zur
Zusammenfassung an Anthropic übertragen wird, und die Aufnahme startet nur mit diesem Text. Für
ältere Aufnahmen, deren Einwilligung den Hinweis nicht enthält, wird nichts übertragen, bis Sie
die Zustimmung nachträglich gesondert bestätigen (wird in `meta.json` unter
`consent.additional_confirmations` vermerkt). Klären Sie vorab, ob die Übertragung an einen
Cloud-Anbieter mit Ihren Datenschutzpflichten vereinbar ist (Auftragsverarbeitung, Verarbeitung
außerhalb der EU, Vertraulichkeit; maßgeblich sind die kommerziellen Bedingungen von Anthropic).

**Datenschutz (DSGVO).** Aufnahmen, Transkripte und Protokolle sind personenbezogene
Daten. Informieren Sie die Teilnehmenden über Zweck, Speicherdauer und – bei Claude – über die
Übertragung an Anthropic und löschen Sie Aufnahmen, wenn sie nicht mehr benötigt werden.

**Stimmprofile sind biometrische Daten (Art. 9 DSGVO).** Für die automatische
Wiedererkennung speichert CallRecorder pro Person einen „Stimmabdruck“ (Sprecher-Embedding).
Diese Profile

- werden **nur lokal** gespeichert und unter Windows mit DPAPI verschlüsselt (nur Ihr
  Windows-Konto auf diesem Rechner kann sie lesen),
- werden nur angelegt, wenn Sie eine Stimme ausdrücklich einer Person zuordnen
  (Häkchen „Stimme merken“),
- lassen sich jederzeit einzeln oder komplett löschen (Hauptfenster: *Extras → Stimmprofile
  verwalten …* oder `callrec profiles delete "Name"`).

Holen Sie für das Anlegen eines Stimmprofils am besten eine gesonderte Einwilligung der
Person ein. Zusätzlich liegen in jedem Aufnahmeordner unter `data\speaker_embeddings.npz`
die Embeddings der Sprecher dieses Gesprächs (für die spätere Zuordnung); löschbar mit
`callrec purge-voiceprints <Ordner>` bzw. `--all`.

---

## 2. So funktioniert es

1. **Start** im Hauptfenster („Aufnahme starten …“), per Tastenkürzel (Standard
   **Strg+Alt+Umschalt+R**) oder im Tray-Menü.
   Wenn Teams das Mikrofon öffnet oder ein Online-Termin beginnt, fragt CallRecorder
   zusätzlich nach, ob aufgenommen werden soll – es startet **nie** von selbst.
2. **Kalender:** Der aktuell laufende Termin wird aus Outlook (Microsoft Graph) gesucht.
   Betreff → Aufnahmename (z. B. `2026-11-19_1400_Projekt-Jour-fixe`), Organisator und
   Teilnehmende → mögliche Sprecher. Ohne Kalender: Titel und Teilnehmende eintippen oder
   eine `.ics`-Einladung importieren.
3. **Einwilligung bestätigen** → Aufnahme läuft. Ein roter Balken oben rechts und das rote
   Tray-Symbol zeigen das deutlich an.
4. **Aufnahme:** Zwei getrennte Spuren über WASAPI, ohne virtuellen Audiotreiber:
   - Ihr Mikrofon und
   - ein Loopback-Mitschnitt des Ausgabegeräts = die Gegenseite –
   jeweils **dort, wo Teams gerade aufnimmt bzw. ausgibt** (ohne Teams-Sitzung: Windows-Standardgerät
   für *Kommunikation*). Wechselt Teams während des Calls das Gerät, folgt die Aufnahme (Abschnitt 7f).
   Beide Spuren werden fortlaufend auf die Festplatte geschrieben (absturzsicher; bei einem
   Absturz geht höchstens die letzte ~2 Sekunden verloren).
   **Ende:** von Hand (Schaltfläche, roter Balken, Tastenkürzel, Tray) oder – wenn das Gespräch vorbei
   ist – nach einem Countdown „Call scheint beendet – Aufnahme endet in 30 s“ (Abschnitt 7b).
5. **Nach dem Stopp** fragt CallRecorder einmal „Aufnahme beendet – jetzt vollständig verarbeiten?“
   (Abschnitt 7c). Dann läuft im Hintergrund (Fortschritt im Hauptfenster und im Tray-Tooltip):
   FLAC/Opus erzeugen → Transkription mit faster-whisper (NVIDIA-GPU, sonst direkt CPU) →
   Sprechertrennung der Gegenseite (sherpa-onnx) → Abgleich mit gespeicherten Stimmprofilen →
   `transcript.md` → Zusammenfassung lokal über Ollama/OpenAI-kompatiblen Server **oder** – nur
   wenn ausdrücklich gewählt – über Claude (Anthropic-API; dafür verlässt der Transkripttext den
   Rechner) → `summary.md`.
6. **Unbekannte Stimmen** erscheinen als „Sprecher 1 … n“. Der Zuordnungsdialog öffnet sich
   automatisch; einmal zugeordnete Stimmen werden bei späteren Gesprächen erkannt – automatisch aber
   nur, wenn die Person an diesem Gespräch teilnimmt (Einladung oder von Ihnen eingetragen).

Die Mikrofonspur ist immer **Sie** (Name aus dem Microsoft-Konto bzw. den Einstellungen).

---

## 3. Voraussetzungen

- Windows 11, ein Benutzerkonto mit Administratorrechten (nur für die Installation von
  Python/Treibern nötig)
- **Python 3.12 oder 3.13** (64 Bit) von python.org oder `winget install Python.Python.3.12`
  (mit „tcl/tk“, ist Standard). Python 3.11 geht nicht (numpy 2.5 gibt es dafür nicht).
- Visual C++ Runtime 2015–2022 x64 (`msvcp140.dll`, für die Transkription; meist schon
  vorhanden, sonst `winget install Microsoft.VCRedist.2015+.x64` – `setup.ps1` warnt)
- Optional: NVIDIA-Grafikkarte mit aktuellem Treiber (CUDA 12 kompatibel, Treiber ≥ 525).
  Für `large-v3` werden ca. 5 GB Grafikspeicher benötigt. **Ohne NVIDIA-GPU** (z. B. nur
  AMD Radeon oder Intel-Grafik) erkennt CallRecorder das einmalig und transkribiert direkt auf der
  CPU; mit `transcription.model = "auto"` (Standard) dann mit `large-v3-turbo` (int8). Zum
  Vergleich: Auf einem Rechner ohne NVIDIA-GPU brauchte `large-v3` ca. 45 s für 19 s Audio.
- Optional: [Ollama](https://ollama.com) für die lokale Zusammenfassung **oder** ein
  Anthropic-API-Konto für Claude (Abschnitt 6a)
- Freier Speicher: ~4 GB (Modelle + NVIDIA-Bibliotheken) plus Aufnahmen
  (Spuren werden in der Geräte-Abtastrate, meist 48 kHz mono, gespeichert: FLAC grob
  100–200 MB pro Stunde und Spur, Opus etwa ein Zehntel davon; während der Aufnahme
  belegt die WAV-Zwischendatei ca. 350 MB pro Stunde und Spur)

---

## 4. Installation

**Empfohlen (mit Updates aus der App):** Git für Windows installieren (`winget install Git.Git`, enthält
den Git Credential Manager – bei einem privaten Repository einmal im Browser bei GitHub anmelden), dann
`install-callrecorder.ps1` herunterladen und ausführen:

```powershell
powershell -ExecutionPolicy Bypass -File .\install-callrecorder.ps1
```

Das Skript klont das Repository nach `%LOCALAPPDATA%\Programs\CallRecorder` (anderer Ordner:
`-InstallDir`; nur der Ordner `call-recorder` wird ausgecheckt), checkt **genau die freigegebene
Version** aus (Abschnitt 4a) und ruft `setup.ps1` auf (Optionen wie `-NoCuda` werden weitergegeben). Eine
bisherige ZIP-Installation: CallRecorder vorher beenden; Einstellungen, API-Schlüssel, Modelle,
Stimmprofile und Aufnahmen liegen außerhalb des Programmordners und bleiben erhalten; Startmenü-Verknüpfung
und Autostart-Eintrag werden auf den neuen Ordner umgestellt. Der alte Ordner kann danach gelöscht werden.

**Ohne Git (ZIP, wie bisher):**

1. Ordner `call-recorder` an einen festen Ort kopieren, z. B. `C:\Tools\call-recorder`.
2. PowerShell in diesem Ordner öffnen und ausführen:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup.ps1
   ```

   Optionen:
   - `-Autostart` – CallRecorder bei der Anmeldung starten (im Infobereich). Das ist derselbe Eintrag wie
     *Einstellungen → Allgemein → Mit Windows starten* bzw. die Zeile „Mit Windows starten“ im Reiter
     **Einrichtung**: ein Wert `CallRecorder` unter `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
     mit `"<Ordner>\.venv\Scripts\pythonw.exe" -m callrec tray --minimized`. Wird der Programmordner
     verschoben, korrigiert CallRecorder den Eintrag beim nächsten Start selbst (Hinweis im Tray); eine
     Autostart-Verknüpfung älterer Versionen im Autostart-Ordner wird dabei entfernt.
   - `-WithWhisperModel` – das Whisper-Modell (≈ 3 GB) gleich mitladen
   - NVIDIA-Bibliotheken (ca. 1,5 GB) werden **nur installiert, wenn eine NVIDIA-Grafikkarte
     erkannt wird** (Grafikadapter bzw. `nvidia-smi`).
     `-NoCuda` – nie installieren; `-WithCuda` – trotzdem installieren
   - `-PythonVersion 3.13` – andere Python-Version (nur 3.12 oder 3.13)

   Das Skript legt `.venv` an, installiert alle Pakete in exakt gepinnten Versionen
   (`requirements.txt`, `requirements-cuda.txt`, `constraints-win.txt`), prüft die Importe
   und die GPU (Ergebnis wird gemerkt, `callrec gpu`), legt die Konfiguration an, lädt die
   Sprechertrennungsmodelle und erstellt eine Startmenü-Verknüpfung „CallRecorder“.

   **Bestehende Installation ohne NVIDIA-GPU:** In einer älteren `config.toml` steht
   `model = "large-v3"` – das gilt als bewusste Wahl und bleibt (im Protokoll steht dann ein
   Hinweis). Für die automatische Wahl `model = "auto"` eintragen bzw. in den Einstellungen
   *Transkription → Whisper-Modell* „auto“ wählen.

3. Konfiguration öffnen und mindestens die Kalenderdaten eintragen (Abschnitt 5):

   ```powershell
   notepad "$env:APPDATA\CallRecorder\config.toml"
   ```

4. Audiogeräte prüfen:

   ```powershell
   .venv\Scripts\python -m callrec devices
   ```

5. Testaufnahme in der Konsole (nimmt ein paar Sekunden auf, Enter beendet):

   ```powershell
   .venv\Scripts\python -m callrec record --title "Test" --no-calendar
   ```

### 4a. Updates

*Hilfe → Nach Updates suchen …* (auch im Reiter **Einrichtung**, Zeile „Version und Updates“) zeigt die
installierte und die freigegebene Version mit den Neuerungen. Aktualisiert wird **nur nach Ihrem Klick**;
zusätzlich sieht CallRecorder einmal täglich nach und benachrichtigt nur (`update.check_daily`). Während
einer Aufnahme oder Verarbeitung ist ein Update nicht möglich – „Nach Abschluss aktualisieren“ merkt es
vor. Für das Update beendet sich CallRecorder; ein kleines Hilfsprogramm (außerhalb der Python-Umgebung
der App, deren Dateien Windows sonst sperrt) wechselt auf die neue Version, installiert Python-Pakete nur,
wenn sich die Anforderungen geändert haben (die bisherige Umgebung wird dafür gesichert), richtet
Verknüpfung, Autostart und GPU-Prüfung neu ein (`callrec postinstall`) und startet CallRecorder wieder.
Schlägt ein Schritt fehl, werden Programmstand und Python-Umgebung zurückgesetzt; beim nächsten Start
steht, was schiefging (Einzelheiten: `%LOCALAPPDATA%\CallRecorder\logs\update.log`). *Vorherige Version
wiederherstellen* im selben Dialog kehrt zum Stand vor dem letzten Update zurück. Ist GitHub nicht
erreichbar (VPN, Proxy), bricht die Suche nach spätestens 3 Minuten mit einer Meldung ab.

**Was installiert wird:** Auf dem Zweig wird laufend gearbeitet; installiert wird nie der neueste Stand,
sondern genau der Commit, den `call-recorder/release.json` nennt (Version, Commit, Datum, Neuerungen,
Python-Bereich). CallRecorder prüft vor dem Wechsel, dass dieser Commit zum Zweig gehört und in
`src/callrec/__init__.py` dieselbe Version meldet, und nach dem Wechsel, dass genau er ausgecheckt ist.
Die Quelle steht nur in `config.toml` (`[update] repo_url`, `branch`; nur `https://github.com/…`), nie in
einem Preset oder im Repository selbst. Kommandozeile: `callrec update check | install | restore`.

**Eine Version freigeben (Betreuer):** Eine Datei kann nicht den Commit nennen, der sie selbst enthält.
Deshalb: 1. die geprüfte Version mit erhöhtem `__version__` committen und pushen; 2.
`python call-recorder/tools/cut_release.py <geprüfter Commit> --notes "…"` – prüft, dass der Commit zum
aktuellen Stand gehört und die Version passt, und schreibt `release.json`; 3. **nur** `release.json`
committen und pushen. Spätere Arbeitsstände auf dem Zweig ändern daran nichts. Solange `release.json`
`"commit": null` enthält, ist nichts freigegeben (Installation und Update lehnen dann ab).

**Versuch Transcribe 2 Nano (seit 0.5):** Ist der Versuch eingerichtet (Abschnitt 9, „Versuch:
Transcribe 2 Nano“), installiert ein Update mit geänderten Anforderungen auch `requirements-nano.txt` neu –
mit derselben Sicherung der Umgebung und demselben Zurücksetzen bei einem Fehler. Haben sich dabei die
gepinnten Versionen geändert, ist Nano erst nach einem erneuten Selbsttest wieder auswählbar (bis dahin
transkribiert Whisper).

---

## 5. Entra-App-Registrierung (Kalender, optional SharePoint-Upload)

CallRecorder liest Ihren Kalender mit **delegierten** Rechten (nur Ihr eigener Kalender,
nur lesend). Es wird **kein** geheimer Schlüssel benötigt („öffentlicher Client“).

1. <https://entra.microsoft.com> öffnen → **Identität → Anwendungen → App-Registrierungen**
   → **Neue Registrierung**.
2. **Name:** z. B. `CallRecorder (lokal)`.
   **Unterstützte Kontotypen:** *Nur Konten in diesem Organisationsverzeichnis (Einzelner
   Mandant)*.
   **Umleitungs-URI:** Plattform **Öffentlicher Client/nativ (mobil und Desktop)**, Wert
   `http://localhost` → **Registrieren**.
3. Auf der **Übersicht** notieren:
   - **Anwendungs-ID (Client)** → `client_id`
   - **Verzeichnis-ID (Mandant)** → `tenant_id`
4. **Authentifizierung:** Prüfen, dass unter *Mobilgerät- und Desktopanwendungen* die URI
   `http://localhost` steht. Unter *Erweiterte Einstellungen* **Öffentliche Clientflows
   zulassen** auf **Ja** stellen und speichern.
5. **API-Berechtigungen → Berechtigung hinzufügen → Microsoft Graph → Delegierte
   Berechtigungen**: `Calendars.Read` auswählen. `User.Read` ist meist schon vorhanden
   (sonst ebenfalls hinzufügen). Keine Anwendungsberechtigungen!
6. Als Mandantenadministrator **„Administratorzustimmung für <Mandant> erteilen“** klicken
   (sonst erscheint die Zustimmung beim ersten Anmelden).
7. In `%APPDATA%\CallRecorder\config.toml` eintragen:

   ```toml
   [calendar]
   client_id = "00000000-0000-0000-0000-000000000000"
   tenant_id = "11111111-1111-1111-1111-111111111111"
   ```

8. Anmelden (öffnet den Browser; danach bleibt die Anmeldung im DPAPI-verschlüsselten
   Token-Cache gespeichert):

   ```powershell
   .venv\Scripts\python -m callrec login
   .venv\Scripts\python -m callrec event     # zeigt, welcher Termin jetzt gewählt würde
   ```

   Einfacher: Der Reiter **Einrichtung** führt durch genau diese Schritte (Zeile „Microsoft-Anmeldung“):
   Anwendungs-ID und Verzeichnis-ID über **„Client-ID eintragen …“** speichern, dann **„Bei Microsoft
   anmelden …“** klicken. Danach steht dort zur Kontrolle Ihr aktueller bzw. nächster Termin mit den
   Teilnehmenden („Termine prüfen“ fragt erneut ab).

   **Wofür die Kalenderdaten genutzt werden:** Die Aufnahme heißt wie der Termin (Ordner
   `2026-11-19_1400_<Betreff>`); nur die Teilnehmenden können bei der Stimmerkennung automatisch
   zugeordnet werden (Abschnitt 8) und stehen im Dialog „Sprecher zuordnen“ zur Auswahl.
   **Nachträglich:** Für Aufnahmen von vor der Anmeldung im Hauptfenster die Aufnahme wählen → *Weitere … →
   Termin zuordnen …*. CallRecorder sucht die Termine im Zeitraum der Aufnahme (der am besten passende
   zuerst), übernimmt nach Ihrer Wahl Teilnehmende (und auf Wunsch den Betreff als Titel; der Ordnername
   bleibt) und lässt die Sprechererkennung mit den Teilnehmenden erneut laufen – manuelle Zuordnungen
   bleiben.

### Optional: Berechtigung für den direkten SharePoint-Upload

Nur nötig, wenn Sie die Zusammenfassung **per Graph-Upload** übergeben wollen
(`[handoff] mode = "graph"`). Für das empfohlene Standardverfahren – Kopieren in einen von
OneDrive synchronisierten Ordner – braucht die App **keine** zusätzliche Berechtigung.

CallRecorder fordert die Datei-Berechtigung **erst beim ersten Upload** an (inkrementelle
Zustimmung); die normale Anmeldung fragt weiterhin nur `Calendars.Read` und `User.Read` an.

Empfohlen (am engsten): **`Sites.Selected` (delegiert)**. Damit darf die App nur in
SharePoint-Websites schreiben, die ihr ein Administrator ausdrücklich freigegeben hat – und
auch dort nur, soweit Ihr eigenes Benutzerkonto Zugriff hat.

1. App-Registrierung → **API-Berechtigungen → Berechtigung hinzufügen → Microsoft Graph →
   Delegierte Berechtigungen** → `Sites.Selected` → Administratorzustimmung erteilen.
2. Website-ID und Bibliotheks-(Laufwerks-)ID ermitteln, z. B. im
   [Graph Explorer](https://developer.microsoft.com/graph/graph-explorer) (als Administrator angemeldet):
   - `GET https://graph.microsoft.com/v1.0/sites/firma.sharepoint.com:/sites/Team` → `id`
   - `GET https://graph.microsoft.com/v1.0/sites/{site-id}/drives` → `id` der Bibliothek
     (z. B. „Dokumente“; beginnt meist mit `b!`)
3. Der App Schreibrecht **auf genau diese Website** geben (benötigt im Graph Explorer
   `Sites.FullControl.All` und eine SharePoint-Administratorrolle):

   ```http
   POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
   Content-Type: application/json

   { "roles": ["write"],
     "grantedToIdentities": [{ "application": { "id": "<client_id>", "displayName": "CallRecorder (lokal)" } }] }
   ```

4. In `config.toml`:

   ```toml
   [handoff]
   mode = "graph"
   graph_drive_id = "b!...."
   graph_folder = "Gesprächsprotokolle"
   graph_scope = "Sites.Selected"
   ```

Einfachere, aber **breitere** Alternative: `graph_scope = "Files.ReadWrite.All"` (delegiert;
die App kann dann alle Dateien lesen und schreiben, auf die Sie Zugriff haben). Schritt 3
entfällt. Hochgeladen wird mit `PUT /drives/{drive-id}/root:/{Ordner}/{Datei}:/content`
(eine vorhandene Datei gleichen Namens wird ersetzt).

**Terminauswahl:** Die Auswahlliste im Hauptfenster („Termine aktualisieren“) zeigt **alle Termine
des heutigen Tages** (Mitternacht bis Mitternacht Ortszeit, auch bereits vorbei und später): zuerst
Besprechungen, die gerade laufen oder in den nächsten 10 Minuten beginnen bzw. vor höchstens 10 Minuten
endeten (einstellbar), dann die übrigen nach zeitlicher Nähe, Online-Besprechungen (Teams) vor anderen.
Ganztägige und mehrtägige Einträge, „frei“/„abwesend“, abgesagte und abgelehnte Termine sowie lange
Blocker ohne Teilnehmende (z. B. „Rückreise“) stehen markiert am Ende und werden nie vorausgewählt; läuft
gerade keine Besprechung, ist „Ohne Termin“ vorausgewählt. Dieselbe Rangfolge benennt eine neue
Aufnahme. *Termin zuordnen …* zeigt alle Termine des Aufnahmetags (bei Aufnahmen über Mitternacht auch des
Folgetags) mit Uhrzeit, Organisation und Anzahl der Teilnehmenden, der am besten überlappende zuerst.
Im Protokoll steht, wie viele Termine abgefragt wurden und warum ein Termin nachrangig ist.

**Immer der heutige Tag (seit 0.5.1).** Die Terminliste gilt immer für den Tag, an dem sie benutzt wird –
auch wenn CallRecorder tagelang im Infobereich läuft und der Laptop jede Nacht schläft. Sie wird im
Hintergrund aktualisiert, unabhängig von der Call-Erkennung (auch bei `off`/`calendar_only`) und davon, ob
Teams läuft: alle 5 Minuten, sofort beim Tageswechsel (auch nach einem Ruhezustand über Mitternacht), nach
dem Aufwachen, beim Zeigen des Fensters, vor dem Startdialog, wenn ein Call vermutet wird, und mit
„Termine aktualisieren“ (der Knopf meldet ausdrücklich Erfolg oder Fehlschlag). Termine eines anderen Tages
werden nie als heutige angeboten (dafür gibt es *Termin zuordnen …*). Klappt ein Abruf nicht, steht in
Übersicht und Startdialog, warum – z. B. „Stand: Mo 14:02 – Kalender nicht erreichbar …“ (Netzwerk/VPN),
„Die Anmeldung bei Microsoft ist abgelaufen“ mit dem Knopf **Erneut bei Microsoft anmelden** (auch in der
Einrichtung; der Hinweis kommt höchstens einmal am Tag) oder „Microsoft bremst die Abfragen – nächster
Versuch um …“. Ist der Stand älter als 15 Minuten, ist er *veraltet*: Er wird noch angezeigt, aber eine neue
Aufnahme bekommt daraus keinen Termin und keine Teilnehmenden mehr – der Startdialog sagt das und startet
„Ohne Termin“; den Termin dann nachträglich mit *Termin zuordnen …* setzen. Eine Aufnahme wird nie nach
einem Termin benannt, der nicht von heute ist. Diagnose: *Einrichtung → Kalender-Diagnose* oder
`callrec event --debug` (Abschnitt 15).

---

## 6. Sprachmodell für die Zusammenfassung

Die Zusammenfassung erzeugt standardmäßig ein **lokal laufendes** Sprachmodell. Drei Anbieter
sind möglich (`[summary] provider`):

| Anbieter | Typische Adresse | Hinweis |
|---|---|---|
| `ollama` (Standard) | `http://127.0.0.1:11434` | Modelle direkt aus CallRecorder laden/aktualisieren |
| `openai` – beliebiger OpenAI-kompatibler Server | LM Studio: `http://127.0.0.1:1234/v1`, llama.cpp `llama-server`: `http://127.0.0.1:9931/v1` (Standardport laut aktueller llama.cpp-Doku) | Modelle in der Oberfläche des Servers laden |
| `anthropic` – Claude (Cloud) | fest `https://api.anthropic.com` | **Transkript verlässt den Rechner**, nur mit Bestätigung, Abschnitt 6a |

Ohne NVIDIA-GPU sind lokale Sprachmodelle sehr langsam; dann ist Claude (6a) die schnellere
Alternative – mit den genannten Folgen für den Datenschutz.

**Ollama einrichten**

1. Installieren: <https://ollama.com/download> oder `winget install Ollama.Ollama`.
2. Modell wählen und laden – entweder in CallRecorder unter **Einstellungen →
   Zusammenfassung** („Installierte Modelle abfragen“, Modell eintragen, „Modell laden /
   aktualisieren“ mit Fortschrittsanzeige) oder in PowerShell:

   ```powershell
   ollama pull gemma3:12b          # Standard, ca. 8 GB
   .venv\Scripts\python -m callrec llm models
   .venv\Scripts\python -m callrec llm pull gemma3:4b   # kleiner, für wenig Grafikspeicher
   ```

   Ein erneutes „Laden“ eines vorhandenen Modells aktualisiert es auf den neuesten Stand.
3. **Ollama selbst aktualisieren:** CallRecorder zeigt die installierte Version an
   (`callrec llm version`), aktualisiert aber keine Software von sich aus. Update:

   ```powershell
   winget upgrade Ollama.Ollama
   ```

Läuft der Server nicht oder fehlt das Modell, wird die Zusammenfassung **übersprungen** (mit
Hinweis im Hauptfenster und Vermerk in `meta.json`). Später nachholen: im Hauptfenster die Aufnahme
wählen → **„Zusammenfassung neu erstellen“** oder `callrec summarize <Ordner>`.

**Nur lokal (Ollama/OpenAI-kompatibel):** CallRecorder akzeptiert für diese beiden Anbieter nur Adressen auf diesem Rechner (`localhost`,
`127.x.x.x`, `::1`) und ignoriert dafür Proxy-Einstellungen. Weiterleitungen (HTTP 3xx)
werden nie befolgt; mehrdeutige Adressen (mit `@`, `\` oder Leerzeichen) werden abgelehnt.
Adresse und Freigabe lassen sich nur in `config.toml` ändern, nicht über ein Preset. Ein Server auf einem anderen
Rechner lässt sich nur mit der absichtlich deutlich benannten Einstellung
`allow_remote_endpoint_data_leaves_this_computer = true` nutzen – dann **verlassen
Gesprächsinhalte diesen Rechner**; das Protokoll und die Einstellungen weisen darauf hin, und
`summary.md` vermerkt es.

**Anweisungen anpassen:** Die Texte, die das Modell bekommt, liegen als bearbeitbare Dateien in
`%APPDATA%\CallRecorder\prompts\` (siehe Abschnitt 9).

**Fortschritt:** Während das Modell arbeitet, zeigen Hauptfenster, Tray-Tooltip und Konsole die verstrichene
Zeit („Protokoll: warte auf ollama (gemma3:12b) – 95 s“), bei Claude zusätzlich die bereits
empfangenen Zeichen.

### 6a. Claude über die Anthropic-API (Cloud)

> **Achtung:** Mit diesem Anbieter wird für jede Zusammenfassung der **vollständige
> Transkripttext** (mit Sprechernamen und Zeitstempeln) sowie Titel, Datum und die Namen der
> Teilnehmenden an Anthropic übertragen. **Nie** übertragen werden Audio, Stimmprofile,
> Sprecher-Embeddings, E-Mail-Adressen und `meta.json`.

1. **Konto und Schlüssel:** Unter <https://console.anthropic.com> anmelden, unter *Billing*
   Guthaben aufladen und unter *API Keys* einen Schlüssel erstellen (beginnt mit `sk-ant-`).
   Abgerechnet wird **pro Token** (Eingabe und Ausgabe) über Ihr Anthropic-Konto; Preise siehe
   Anthropic-Website. Zur Orientierung (Stand 11/2026, je 1 Mio. Token Eingabe/Ausgabe):
   Claude Opus 5.5 4 $/20 $, Sonnet 5.5 2 $/10 $, Haiku 5.5 0,10 $/0,50 $. Ein einstündiges
   Gespräch hat grob 15 000–25 000 Token Transkript. Die Token je Zusammenfassung stehen in
   `meta.json` unter `processing.summary.usage`.
2. **Aktivieren:** *Einstellungen → Zusammenfassung*: Anbieter `anthropic` wählen, Schlüssel
   eintragen, **„Schlüssel speichern“**, **„Verbindung testen“** (sendet nur „Antworte nur mit: OK“
   und prüft Schlüssel, Modell, Netz und Guthaben – kostet einen Bruchteil eines Cents), dann
   **„Speichern“** und die Rückfrage „Transkripte an Anthropic senden?“ mit *Ja* bestätigen.
   Oder in PowerShell:

   ```powershell
   .venv\Scripts\python -m callrec anthropic set-key     # Eingabe unsichtbar
   .venv\Scripts\python -m callrec anthropic enable      # zeigt den Hinweis, Bestätigung mit "ja"
   .venv\Scripts\python -m callrec anthropic test
   .venv\Scripts\python -m callrec anthropic status
   .venv\Scripts\python -m callrec anthropic disable     # zurück zu Ollama, Freigabe widerrufen
   ```

   Ein Preset kann diesen Anbieter **nie** auswählen oder freigeben (wird ignoriert und gemeldet).
   Wechseln Sie in den Einstellungen auf einen lokalen Anbieter, wird die Freigabe widerrufen.
3. **Wo liegt der Schlüssel?** Nicht in `config.toml`, nicht in Presets, nicht im Protokoll,
   sondern in `%LOCALAPPDATA%\CallRecorder\anthropic_api_key.bin`, mit Windows-DPAPI
   verschlüsselt (nur Ihr Windows-Konto auf diesem Rechner kann ihn lesen). Alternativ wird die
   Umgebungsvariable `ANTHROPIC_API_KEY` verwendet (der gespeicherte Schlüssel hat Vorrang).
   Löschen: `callrec anthropic delete-key` bzw. „Schlüssel löschen“.
4. **Modell:** Standard ist `claude-opus-5-5` (beste Qualität); in den Einstellungen sind
   `claude-sonnet-5-5` und `claude-haiku-5-5` (günstiger) auswählbar, `anthropic_effort` steuert
   die Denktiefe (`medium` = Standard). Bei einer Ablehnung durch die Sicherheitsfilter von
   Anthropic darf die API automatisch ein Ersatzmodell nutzen (`anthropic_refusal_fallback`); das
   tatsächlich verwendete Modell steht in `summary.md` und `meta.json` (`served_model`).
5. **Technik:** Verbindungen nur zu `https://api.anthropic.com` (fest eingestellt, keine
   konfigurierbare Adresse, `ANTHROPIC_BASE_URL` wird ignoriert, Weiterleitungen werden nicht
   befolgt). Bei Überlastung (529), Ratenlimit (429) oder Netzproblemen wird mit Wartezeit
   wiederholt (`anthropic_max_retries` = 4 Versuche); ein neuer Versuch startet nur innerhalb von
   `anthropic_retry_budget_s` (300 s) ab dem ersten Versuch. Die gesamte Wartezeit je Anfrage ist
   damit begrenzt auf Budget + Verbindungsaufbau + max. Funkstille (300 + 15 + 180 s ≈ 8 min;
   vorher konnten es bei schlechtem Netz über 10 min werden). Der Status zeigt immer den aktuellen
   Stand („Versuch 1/4 fehlgeschlagen (Zeitüberschreitung), neuer Versuch 2/4 in 20 s – noch 12 s“,
   „Versuch 2/4 läuft – 35 s“). Danach wird die Zusammenfassung übersprungen – **das Transkript ist
   trotzdem fertig**, die Aufnahme gilt nicht als fehlgeschlagen, und die Meldung nennt, wie die
   Zusammenfassung später nachgeholt wird. Sehr lange Transkripte werden automatisch in Teile zerlegt
   (`anthropic_max_chunk_chars`). Fehlermeldungen (Schlüssel ungültig, kein Guthaben,
   Ausgabenlimit, keine Verbindung) erscheinen auf Deutsch im Hauptfenster (mit nächstem Schritt), im
   Tray und in `meta.json`.
6. **Ältere Aufnahmen** (Einwilligung ohne Anthropic-Hinweis) werden erst nach einer gesonderten
   Bestätigung übertragen: „Zusammenfassung neu erstellen“ im Hauptfenster fragt nach, auf der Konsole
   `callrec summarize <Ordner> --confirm-anthropic`.

---

## 7. Erster Start und Bedienung

Start über **Startmenü → CallRecorder** (oder automatisch mit Windows, siehe unten). Es öffnet sich das
**Hauptfenster** (Abschnitt 7a); das
Symbol erscheint zusätzlich im Infobereich (ggf. über „^“ einblenden und in die Taskleiste ziehen).
**Schließen des Fensters beendet CallRecorder nicht** – es läuft im Infobereich weiter (Aufnahme per
Tastenkürzel, Erinnerungen, Verarbeitung). Ein Klick auf das Symbol öffnet das Fenster wieder.
Wer CallRecorder lieber nur im Infobereich starten möchte: *Einstellungen → Allgemein → Beim Start
nur im Infobereich* (`[ui] start_minimized = true`).

**Mit Windows starten:** *Einstellungen → Allgemein → Mit Windows starten* oder im Reiter **Einrichtung**
„Mit Windows starten“. CallRecorder startet dann bei der Anmeldung im Infobereich (ohne Fenster), damit
Erinnerung, Tastenkürzel und das automatische Aufnahme-Ende immer bereit sind. Der Eintrag liegt nur in
Ihrem Benutzerkonto (keine Administratorrechte); Details und Reparatur siehe Abschnitt 4, `-Autostart`.

| Symbol | Bedeutung |
|---|---|
| ![](src/callrec/ui/assets/png/callrec-32.png) indigo mit Mikrofon und rotem Punkt | bereit |
| ![](src/callrec/ui/assets/png/callrec-recording-32.png) **rot mit weißem Punkt** + roter Balken oben rechts | **Aufnahme läuft** (auch das Fenstersymbol in der Taskleiste wird rot) |
| ![](src/callrec/ui/assets/png/callrec-busy-32.png) orange | Verarbeitung läuft (Fortschritt im Tooltip) |

**An die Taskleiste anheften:** CallRecorder hat ein eigenes Logo und erscheint in der Taskleiste als
„CallRecorder“ (nicht als Python). Zum Anheften: CallRecorder starten, Rechtsklick auf das Symbol in der
Taskleiste → **„An Taskleiste anheften“** (oder im Startmenü Rechtsklick auf *CallRecorder* → *An Taskleiste
anheften*). Ein Klick auf den angehefteten Knopf startet CallRecorder bzw. holt das laufende Fenster nach
vorn. Nach dem Update auf 0.3.1 erneuert der Installationsschritt (`callrec postinstall`, läuft beim Update
automatisch) die Startmenü-Verknüpfung mit Logo und App-Kennung; ein früher angehefteter Python-Knopf
sollte einmal gelöst und neu angeheftet werden.

**Zweiter Start:** Läuft CallRecorder schon, holt ein weiterer Start (Startmenü, angehefteter Knopf) nur
das Hauptfenster der laufenden Instanz nach vorn.

**Herunterfahren / Abmelden:** Läuft beim Herunterfahren oder Abmelden von Windows eine Aufnahme, wird sie
regulär beendet und gespeichert (Ende „Windows wurde heruntergefahren oder abgemeldet“); die Frage zur
Verarbeitung kommt beim nächsten Start. Das Schließen des Fensters blockiert das Herunterfahren nicht.

**Tastenkürzel:** **Strg+Alt+Umschalt+R** startet bzw. beendet die Aufnahme
(änderbar unter *Einstellungen* oder `[hotkey] toggle`).

**Tray-Menü** (kurz gehalten – alles Weitere im Hauptfenster):

- *CallRecorder öffnen* (auch: Klick auf das Symbol)
- *Aufnahme starten … / Aufnahme beenden*
- *Letzte Aufnahme: Zusammenfassung an SharePoint übergeben …*
- *Laufende Verarbeitung abbrechen* (nur sichtbar, während etwas läuft)
- *Einstellungen …*, *Beenden*

**Aufnahmedialog:** Titel und Teilnehmende sind aus dem Kalender vorausgefüllt und können
geändert werden (eine Person pro Zeile, optional `Name <mail@firma.de>`). Mit
**„.ics-Einladung importieren …“** lässt sich eine Einladung aus Outlook laden
(Termin öffnen → Datei → Speichern unter → `.ics`). Im Modus `ask` startet **„Aufnehmen“** sofort
(der Hinweis steht im Dialog); im Modus `confirm` wird **„Aufnahme starten“** erst aktiv, wenn das
Häkchen gesetzt ist (Abschnitt 1). Tastenkürzel, Tray-Menü und Startknopf öffnen denselben Dialog.

**Erinnerung („Call erkannt“):** Öffnet Teams (`ms-teams.exe` bzw. klassisch `Teams.exe`) eine aktive
Mikrofon-Sitzung oder beginnt ein Online-Termin, erscheint unten rechts „Call erkannt: <Termin> –
aufnehmen?“ (wie das erkannt wird und was CallRecorder dafür abfragt: Abschnitt 7e). Im Modus `ask` ist das **die eine Frage**: **„Aufnehmen“** startet sofort mit dem erkannten
Termin und seinen Teilnehmenden (der Hinweis steht im Fenster), „Nicht aufnehmen“ schließt, „Details …“
öffnet den vollständigen Startdialog. Im Modus `confirm` öffnet „Aufnahme vorbereiten …“ den Dialog mit
dem Häkchen. Das Fenster nimmt Teams nie den Tastaturfokus, reagiert nicht auf Enter und startet nach
Ablauf (90 s) nichts; danach ist 10 Minuten Ruhe.

**Absturz / Stromausfall:** Beim nächsten Start werden unterbrochene Aufnahmen automatisch
repariert und verarbeitet (oder `callrec repair <Ordner>`).

### 7a. Das Hauptfenster

Das Fenster hat oben den Bereich **Aufnahme** und unten den Bereich **Verarbeitung**. Dazwischen steht
standardmäßig die **kompakte Ansicht**: die letzten fünf Aufnahmen mit ihrem Stand und je **einer**
Schaltfläche für den wichtigsten nächsten Schritt („Jetzt verarbeiten“, „Sprecher zuordnen“,
„Zusammenfassung erstellen“, „Übergeben“) sowie „Öffnen“. Ist die Einrichtung unvollständig, steht darüber
ein Hinweis mit „Einrichtung öffnen“. **„Mehr …“** (oben rechts im Bereich Aufnahme) bzw. „Alle Aufnahmen …“
schaltet auf die volle Ansicht mit den Reitern **Aufnahmen** und **Einrichtung** um, „Kompakt“ zurück; die
Wahl wird gemerkt.

**Aufnahme (oben)**

- Große Schaltfläche **„● Aufnahme starten …“** bzw. **„■ Aufnahme beenden“**. Während der Aufnahme
  stehen daneben „Aufnahme läuft“, die Laufzeit, der Titel und zwei Pegelanzeigen (*Ich* =
  Mikrofon, *Gegenseite* = Headset-Wiedergabe). Bleibt die Anzeige *Ich* beim Sprechen leer, nimmt
  das Mikrofon nichts auf.
- **Termin:** die gerade laufenden Termine aus dem Outlook-Kalender, der wahrscheinlichste ist
  vorausgewählt. Laufen mehrere, lässt sich hier ein anderer wählen. **„Ohne Termin …“** startet
  mit leerem Titel. Ohne Microsoft-Anmeldung gibt es nur diesen Eintrag.
- Gestartet wird **immer über den Startdialog** (Abschnitt 1, eine Frage bzw. Bestätigung je nach
  Modus): Dort stehen Titel und Teilnehmende des gewählten Termins und lassen sich ändern oder von Hand
  eintippen.
- Darunter eine Zeile **„Automatisches Ende: …“**: was am Gesprächsende passiert (z. B. „Anruf-App
  erkannt: ms-teams.exe (PID 1234) auf Headset Mikrofon, Stille 3 min, höchstens 4 h, Stille seit 0:45“).
  Erkennt CallRecorder das Ende, erscheint hier (und im roten Balken) der gelbe Hinweis mit Countdown und
  den Schaltflächen **„Weiter aufnehmen“** und **„Jetzt beenden“** (Abschnitt 7b).

**Reiter „Aufnahmen“**

- Links die Liste aller Aufnahmen, neueste zuerst: Datum, Titel, Dauer, Sprache (bei schmaler Liste
  ausgeblendet, sie stehen auch rechts) und je Schritt der
  Stand – *Transkript*, *Sprecher* (✓ = alle zugeordnet, „2 offen“), *Zusammenf.* (✓, „–“ = fehlt,
  „Fehler“), *SharePoint* (✓ mit Datum, „geändert“ = seit der Übergabe neu erstellt, „–“ = noch
  nicht übergeben). „…“ = wird gerade verarbeitet.
- **Suchen** findet Titel, Ordnernamen und Teilnehmende. Der **Filter** daneben zeigt z. B. nur
  Aufnahmen „Ohne Zusammenfassung“, „Sprecher noch zuordnen“, „Noch nicht an SharePoint übergeben“,
  „Seit der Übergabe geändert“ oder „Mit Fehlern“.
- Rechts die gewählte Aufnahme: Datum, Dauer, Sprache, Teilnehmende, Hinweise (z. B. warum eine
  Zusammenfassung fehlt) und **wann und wohin sie zuletzt an SharePoint übergeben wurde** und ob sich
  die Zusammenfassung seitdem geändert hat.
- Darunter **Zusammenfassung** und **Transkript** lesbar formatiert (Überschriften, Listen, Tabellen).
  Gibt es mehrere Versionen (Abschnitt 9), wählt **„Version“** eine ältere aus.
- **„Groß anzeigen“** öffnet Zusammenfassung bzw. Transkript in einem eigenen, großen Fenster (praktisch
  auf kleinen Bildschirmen; **Esc** schließt es).
- Schaltflächen: **Jetzt verarbeiten** (nur bei noch nicht verarbeiteten Aufnahmen, z. B. nach „Später“),
  **An SharePoint übergeben …** (übergibt nur die Zusammenfassung, mit Vorschau und
  Rückfrage wie bisher; steht „Erneut an SharePoint übergeben …“ da, hat sich die Zusammenfassung seit
  der letzten Übergabe geändert), **Sprecher zuordnen …**, **Zusammenfassung neu erstellen**,
  **Anhören** (Audio im Standard-Player). Unter **„Weitere …“**: **Ordner öffnen**, **Termin zuordnen …** (Abschnitt 5, nur mit Microsoft-Anmeldung), **Neu transkribieren …** (Sprache automatisch /
  Deutsch / Englisch, optional ein Preset; neue Version, die alte bleibt), **Komplett neu
  verarbeiten …**, **Umbenennen …** und **Löschen …**.
- **Umbenennen** ändert nur den angezeigten Titel. Der Ordnername bleibt, weil SharePoint und der
  Assistent die Aufnahme daran wiedererkennen (`recording_id`).
- **Löschen** verschiebt den ganzen Aufnahmeordner (Audio, Transkript, Zusammenfassung,
  Stimm-Embeddings) nach einer Rückfrage in den **Windows-Papierkorb**. Hat das Laufwerk keinen
  Papierkorb, fragt Windows vorher, ob endgültig gelöscht werden soll. Klappt der Papierkorb nicht,
  bietet CallRecorder ausdrücklich das **endgültige** Löschen an. Bereits an SharePoint übergebene
  Zusammenfassungen bleiben in SharePoint. Während eine Aufnahme läuft oder verarbeitet wird, sind
  Löschen und Umbenennen gesperrt.
- Tastatur: **Strg+F** springt in die Suche, **Pfeil runter** in die Liste, **Eingabe** in den
  Text, **Entf** löscht (mit Rückfrage), **F5** aktualisiert, **Strg+Tab** wechselt den Reiter,
  **Alt** bzw. **F10** öffnet das Menü, **Esc** schließt das Fenster in den Infobereich.

**Reiter „Einrichtung“** – was eingerichtet ist und was fehlt, je mit einer Schaltfläche zur Lösung:

| Punkt | Geprüft wird | Schaltfläche |
|---|---|---|
| Audiogeräte | Mikrofon und Ausgabegerät gefunden (nicht während einer Aufnahme) | *Geräte einstellen …* |
| Whisper-Modell | gewähltes Modell vollständig heruntergeladen | *Jetzt herunterladen* (wie `callrec models --whisper`) |
| Zusammenfassung | Anbieter eingerichtet; **Verbindung testen** (lokal automatisch, Claude nur auf Klick) | *Verbindung testen*, *Einstellungen …* |
| Microsoft-Anmeldung (optional) | Schritt-für-Schritt-Anleitung; Client-ID eingetragen? angemeldet? aktueller/nächster Termin mit Teilnehmenden | *Client-ID eintragen …*, *Bei Microsoft anmelden …*, *Termine prüfen* |
| SharePoint-Übergabe (optional) | Übergabeordner eingestellt, erreichbar, von OneDrive synchronisiert | *Einstellungen …* |
| Automatisches Aufnahme-Ende | an/aus, welche Signale, Countdown, Höchstdauer – also was am Gesprächsende passiert | *Einstellungen …* |
| Mit Windows starten (optional) | Autostart-Eintrag vorhanden und aktuell (veraltet → wird korrigiert) | *Mit Windows starten*, *Jetzt korrigieren*, *Entfernen* |

Microsoft-Anmeldung und SharePoint-Ordner sind **optional**. Ohne sie funktioniert alles andere:
Titel und Teilnehmende tippen Sie beim Start ein, die Zusammenfassung bleibt lokal, bis die Übergabe
eingerichtet ist. Fehlt ein Pflichtpunkt, steht am Reiter „Einrichtung (!)“.

**Verarbeitung (unten)** – die laufende Verarbeitung mit Schritt, Fortschritt und Aufnahme, die Zahl
der wartenden und **„Abbrechen“**. Eine Transkription oder ein Modell-Download wird sofort beendet;
andere Schritte (z. B. eine Zusammenfassung, die gerade bei Claude läuft) werden noch abgeschlossen,
danach stoppt die Verarbeitung. Darunter erscheinen Meldungen in einfachem Deutsch mit dem
**nächsten Schritt** und einer passenden Schaltfläche, z. B. bei einer Zeitüberschreitung zu Claude
der VPN-Hinweis und „Zusammenfassung neu erstellen“.

**Menü:** *Datei* (Aufnahmeordner, Protokolldatei, Beenden), *Extras* (Einstellungen, Stimmprofile
verwalten, Bei Microsoft anmelden, Einrichtung prüfen), *Hilfe* (diese Anleitung).

Fenstergröße, -position, Listenbreite, Reiter und Filter werden gemerkt
(`%LOCALAPPDATA%\CallRecorder\window.json`); war das Fenster auf einem größeren oder inzwischen
abgezogenen Bildschirm, wird es auf den sichtbaren Bereich verkleinert. Das Fenster passt auf
1366×768 und ist für 125–150 % Skalierung ausgelegt (scharfe Schrift durch DPI-Awareness).

### 7d. Neue Oberfläche (Vorschau)

Seit Version 0.3 gibt es zusätzlich eine neue Oberfläche – lokales HTML/CSS/JS in einem
Edge-WebView2-Fenster (pywebview), gestaltet im Fluent-Stil, damit sie neben Teams vertraut wirkt:
Leiste links (*Übersicht, Aufnahmen, Einrichtung, Einstellungen*), Suche oben, Aufnahmeknopf oben rechts.
Die **Übersicht** beantwortet drei Fragen: *Was kommt als Nächstes* (Termin mit Teilnehmenden und
„Aufnahme starten …“, während der Aufnahme Laufzeit, Pegel und Countdown), *Was wartet* (je Aufnahme
eine Entscheidung mit einem Knopf) und *Was läuft gerade* (Verarbeitung mit Fortschritt und „Abbrechen“).
Alles aus dem klassischen Fenster ist erreichbar: Aufnahmen mit Suche und Filtern, Zusammenfassung und
Transkript mit Versionen (lange Transkripte werden abschnittsweise geladen), Übergabe mit Vorschau,
Sprecher zuordnen mit Hörprobe und „Das bin ich“, *Weitere* (neu transkribieren, Termin zuordnen,
Teilnehmende, neu prüfen, weitere Sprecher, umbenennen, löschen …), Einrichtung, alle Einstellungen
inkl. Anweisungen, Stimmprofile, Updates und Protokoll. Die kleine **Aufnahme-Anzeige** und „Call
erkannt“ sind eigene, immer obenliegende Fenster ohne Tastaturfokus. Fenster schließen = weiter im
Infobereich.

**Hell/Dunkel:** Teams' eigene Einstellung lässt sich von außen nicht zuverlässig lesen. Die Oberfläche
folgt deshalb dem Windows-App-Modus (*Windows-Einstellungen → Personalisierung → Farben*), wahlweise fest
*Hell* oder *Dunkel* (*Einstellungen → Allgemein → Darstellung*).

**Einschalten und zurück:**

- *Einstellungen → Allgemein → Oberfläche* (in beiden Oberflächen; im klassischen Fenster
  `ui.frontend = web`), gilt ab dem nächsten Start. Die neue Oberfläche hat außerdem unter
  *Einstellungen → Über CallRecorder* „Zum klassischen Fenster wechseln …“ (startet sofort neu).
- Kommandozeile: `callrec tray --ui web` bzw. `callrec tray --ui classic` (wird gemerkt;
  mit `--once` nur für diesen Start).
- Startet die neue Oberfläche nicht (WebView2-Laufzeit fehlt, pywebview-Fehler, Seite lädt nicht), öffnet
  sich automatisch das klassische Fenster mit einem Hinweis; die Einstellung bleibt unverändert.

**Sicherheit:** Die Seiten kommen aus dem Programmordner über einen nur lokal erreichbaren Server
(127.0.0.1, zufälliger Port, Schlüssel je Sitzung); fremde Inhalte und Navigation sind gesperrt, Links
öffnen im Browser. Texte aus Aufnahmen, Kalender und Transkripten werden nur als Text angezeigt.

### 7e. Call-Erkennung: was CallRecorder im Leerlauf abfragt – und was nicht

Ohne laufende Aufnahme hält CallRecorder **kein** Audiogerät offen: kein Audio-Stream, keine
PortAudio-Initialisierung, das eingebaute Mikrofon wird nicht angefasst. Für die Erinnerung „Call erkannt“
gibt es drei Modi (Einstellungen › Aufnahme-Ende, `detection.mode`; Änderungen wirken sofort):

| Modus | Was im Leerlauf passiert |
|---|---|
| `audio` (Standard) | Zuerst nur eine Prozessliste: Läuft kein Teams-Prozess, passiert nichts weiter (nächster Blick nach `idle_interval_s`, Standard 60 s). Läuft Teams, fragt CallRecorder alle `poll_interval_s` (Standard 15 s) bei Windows die Liste der Audio-Sitzungen **eines** Geräts ab: des Windows-Standardgeräts für Kommunikation (z. B. das Headset) – dazu Geräte, auf denen Teams während einer Aufnahme gesehen wurde. Das Standardgerät für Konsole/Multimedia (oft das eingebaute Mikrofonarray) wird nur abgefragt, wenn es selbst das Kommunikationsgerät ist. |
| `calendar_only` | Keine Audio-Abfrage. Erinnert wird nur, wenn ein Online-Termin aus dem Kalender beginnt. |
| `off` | Keine Erinnerung (Start per Tastenkürzel, Fenster oder Tray). |

Die Sitzungsabfrage liest nur die Liste der Audio-Sitzungen (Prozess und „aktiv/inaktiv“) – sie öffnet das
Gerät nicht (kein `IAudioClient`, kein Stream, kein Audio-Effekt des Treibers wird gestartet). Sie pausiert
während einer Aufnahme und 30 s nach dem Aufwachen aus dem Ruhezustand; ein erkannter Call wird nach 3 s
ein zweites Mal geprüft, dann erscheint die Erinnerung.

**Grenze des Modus `audio`:** Ist Teams auf ein bestimmtes Mikrofon eingestellt, das **nicht** das
Windows-Kommunikationsgerät ist (Teams › Einstellungen › Geräte), sieht CallRecorder den Call erst, nachdem
Teams auf diesem Gerät einmal während einer Aufnahme erkannt wurde – das Gerät wird dann gemerkt
(`callrec audio-status` zeigt es, `callrec audio-status --forget-endpoints` vergisst es). Die
Kalender-Erinnerung funktioniert davon unabhängig. Zuverlässig ist: in Windows (Einstellungen › System ›
Sound › Weitere Soundeinstellungen) das Headset als „Standardkommunikationsgerät“ festlegen.

**Beim Start und in den Einstellungen** werden nur die Namen der Audiogeräte gelesen. PortAudio – das
beim Initialisieren jedes Gerät kurz öffnet – läuft nur beim Start einer Aufnahme und auf **„Geräte prüfen“**
in der Einrichtung. Was die App gerade hält und abfragt, zeigt **Einrichtung › Audio-Diagnose** bzw.
`callrec audio-status` (mit `--live` zusätzlich alle Audiogeräte und ihre Sitzungen, eigene Prozesse markiert).

**Aufräumen:** Ein Wächter prüft im Leerlauf alle 30 s (ohne Audio-Abfrage), dass kein Audiogerät mehr offen
ist, schließt Übriggebliebenes und meldet es einmal. Bei leerer Verarbeitungs-Warteschlange werden
übrig gebliebene Arbeitsprozesse (Transkription, Sprechertrennung) beendet; beim Start auch solche einer
abgestürzten früheren Sitzung derselben Installation (erkannt an einer Markierung in ihrer Umgebung und am
Programmordner – fremde Python-Prozesse werden nie beendet). Arbeitsprozesse beenden sich außerdem
selbst, wenn die App weg ist oder sich nicht mehr meldet. Fallen während einer Aufnahme beide Audiogeräte
aus (getrennt, Ruhezustand), endet die Aufnahme nach 10 s sauber; fällt nur eins aus, läuft die andere Spur
weiter und die ausgefallene bleibt still (die Spuren bleiben deckungsgleich; ein Ersatzgerät wird nicht
automatisch geöffnet).

### 7f. Gerätewahl: wo Teams aufnimmt und ausgibt (seit 0.4.3)

**Regel:** Aufgenommen werden das Mikrofon, über das Teams gerade **aufnimmt**, und das Ausgabegerät, über
das Teams gerade **ausgibt** – nicht einfach die Windows-Standardgeräte. Entscheidend ist eine *aktive*
Audiositzung von Teams (bzw. eines von Teams gestarteten Hilfsprozesses); Teams hält auf mehreren Geräten
ruhende Sitzungen, die zählen nicht. Hat Teams aktive Wiedergabe-Sitzungen auf mehreren Geräten (z. B.
ein Benachrichtigungston über die Lautsprecher), gewinnt das Gerät, das zum Teams-Mikrofon gehört
(gleicher Gerätename in Klammern, z. B. „Kopfhörer (OpenRun Pro 2 by Shokz)“), dann das bisher
aufgenommene, dann eines mit Ton, dann der Standard. Ohne Teams-Sitzung (Aufnahme vor dem Beitreten,
Teams läuft nicht, Abfrage fehlgeschlagen) gilt wie bis 0.4.2 das Windows-Standardgerät für Kommunikation.

**Während der Aufnahme** prüft CallRecorder alle 2 s (nur lesend, ohne ein Gerät zu öffnen), wo Teams
aufnimmt und ausgibt. Sieht es Teams zweimal hintereinander auf einem anderen Gerät – z. B. weil das
Headset nach dem Beitreten verbunden wurde oder sein Akku leer ist –, schaltet es die betroffene Spur um.
Wechselt Teams nur eine Richtung (z. B. nur den Lautsprecher) und läuft die andere weiter über dasselbe
Gerät wie die aufgenommene Spur, wartet es etwa 10 s (ein kurzer Neustart eines Teams-Streams mit einem
Klingelton oder einer Bildschirmfreigabe auf einem anderen Gerät sieht für ein, zwei Sekunden genauso aus).
Eine Abfrage, die nur teilweise gelingt (ein Gerät verschwindet gerade), und ein Gerät, das kurz aus der
Liste fällt, während sein Stream weiterläuft, lösen nie einen Wechsel aus. Ein erst nach dem Start verbundenes Gerät kennt die Audiobibliothek noch nicht; dann werden beide Spuren
kurz angehalten und neu geöffnet (etwa eine Sekunde Lücke auf beiden Spuren). Lücken werden mit Stille
gefüllt, beide Spuren bleiben deckungsgleich. Ein Klingelton auf dem „sekundären Klingelgerät“ vor dem
Beitreten löst keinen Wechsel aus.

**Warnung:** Ist die Gegenseite 25 s still (`audio.remote_silence_alert_s`), während Teams auf einem
anderen Gerät ausgibt (oder dort Ton erzeugt, während es auf dem aufgenommenen nichts ausgibt), Teams'
Sitzung auf dem aufgenommenen Gerät Ton zeigt, der dort nicht ankommt, oder am Mikrofon ein Gespräch läuft,
ohne dass Teams auf dem aufgenommenen Gerät ausgibt, erscheint im roten Aufnahmebalken, im
Hauptfenster und als Benachrichtigung **„Gegenseite wird nicht aufgenommen – Ton läuft über …“** mit
**„Umschalten“**. Gibt Teams auf dem aufgenommenen Gerät aus, ist eine stille Gegenseite einfach still
(eigener Vortrag, Warteschleife, Wartebereich) – keine Warnung. Jeder Hinweis muss in zwei Abfragen
hintereinander bestehen. Die Warnung bleibt stehen, bis wieder Ton ankommt. Dasselbe gilt für das Mikrofon.
Ein in den Einstellungen **fest gewähltes** Gerät wird nie automatisch gewechselt; nutzt Teams ein anderes,
warnen Startfrage und Aufnahmebalken („Teams gibt über … aus, eingestellt ist …“).

**Nachher:** Jeder Wechsel und jede Warnung steht mit Uhrzeit in `meta.json` (`recording.route`). Fehlt
ein Teil der Gegenseite, steht „Achtung – Aufnahme unvollständig: Gegenseite fehlt von … bis …“ oben im
Transkript, in der Zusammenfassung und in den Aufnahmedetails. Ist die Spur der Gegenseite nach der
Transkription im Wesentlichen still, obwohl am Mikrofon lange gesprochen wurde, meldet CallRecorder das
nach der Verarbeitung ausdrücklich. *Weitere … → Gegenseite fehlt – aus der Mikrofonspur rekonstruieren*
trennt dann die Stimmen der Mikrofonspur: Waren die anderen über Lautsprecher/Freisprechgerät im Raum
zu hören, entsteht `transcript.rekonstruiert.md` (deutlich gekennzeichnet, unsicherer); ist dort nur eine
Stimme, sagt CallRecorder klar, dass die Gegenseite verloren ist.

**Nicht gewählt (und warum):** *Prozess-Loopback* (Windows-Funktion, die nur den Ton von Teams aufnimmt,
egal über welches Gerät) wäre am genauesten, braucht aber einen eigenen, hier nicht unter Windows
testbaren Audio-Client; vorgemerkt für eine spätere Version, nur mit automatischer Prüfung und Rückfall.
*Alle Ausgabegeräte gleichzeitig aufnehmen* würde fremden Ton (Musik, Systemklänge) mitschneiden.

### 7b. Automatisches Ende einer Aufnahme

Eine vergessene Aufnahme würde sonst weiter aufnehmen, was nach dem Gespräch im Raum gesagt oder abgespielt
wird. CallRecorder erkennt deshalb das Gesprächsende aus mehreren Signalen zusammen:

1. **Die Anruf-App gibt das Mikrofon frei.** Hatte Teams (`detection.teams_processes`, Standard
   `ms-teams.exe`, `teams.exe`; Groß/Klein und `.exe` egal, auch Hilfsprozesse wie `msedgewebview2.exe`,
   die *von Teams gestartet* wurden) während der Aufnahme eine aktive Mikrofon-Sitzung und ist sie dann
   **20 s** weg (`session_gone_s`) **und** die Gegenseite ebenso lange still, gilt das Gespräch als beendet.
   Spielt danach noch etwas (Video, Musik), reichen **120 s** ohne Teams-Sitzung (`session_gone_max_s`).
   Welche App erkannt wurde, steht im Hauptfenster und im Protokoll („Anruf-App erkannt: …“, beim Start der
   Aufnahme zusätzlich „Mikrofon-Sitzungen der Anruf-App: …“). Fehler der Abfrage (z. B. während ein
   Bluetooth-Headset das Profil wechselt und die Geräte kurz verschwinden) zählen als „unbekannt“, nie als
   „beendet“.
2. **Stille auf beiden Spuren** für **3 min** (`silence_minutes`; still = Spitzenpegel unter −45 dBFS,
   `silence_dbfs`). Das deckt auch Gespräche ohne Teams ab (andere App, Telefon über Softphone). Sind Sie
   stummgeschaltet, während andere reden, oder läuft Warteschleifenmusik, ist die Gegenseite nicht still –
   das zählt also nicht als Ende.
3. **Ende des Kalendertermins** – nur ein schwacher Hinweis: Danach genügen **60 s** Stille
   (`silence_after_event_end_s`). Allein beendet das Terminende nie eine Aufnahme.

**Nichts wird still abgeschnitten.** Im Hauptfenster und im roten Balken erscheint „**Call scheint beendet –
Aufnahme endet in 30 s**“ (`countdown_s`) mit **„Weiter aufnehmen“** und **„Jetzt beenden“**; dazu eine
Tray-Meldung (ist der rote Balken ausgeschaltet, öffnet sich das Fenster, ohne den Fokus zu nehmen). Spricht
jemand wieder bzw. ist Teams wieder aktiv, verschwindet der Hinweis von selbst. Ohne Reaktion wird die
Aufnahme genau wie von Hand beendet und verarbeitet. Vom Ton wird nichts weggeschnitten.
**„Weiter aufnehmen“** unterdrückt weitere Nachfragen für **15 min** (`snooze_minutes`); das Signal „Teams
weg“ zählt danach erst wieder, wenn Teams das Mikrofon erneut aktiv nutzt.

**Sicherheitsnetz** (gilt auch, wenn die Erkennung ausgeschaltet ist): **Höchstdauer 4 h**
(`max_duration_minutes`, 0 = aus) mit Vorwarnung **10 min** vorher; „Weiter aufnehmen“ verlängert um **60 min**
(`max_duration_extend_minutes`). Und eine Nachfrage, wenn **15 min** lang nur Stille aufgenommen wurde
(`silence_safety_minutes`).

Alles ist unter *Einstellungen → Aufnahme-Ende* einstellbar (Abschnitt 13). In `meta.json` steht unter
`recording.stop`, **warum und wann** die Aufnahme endete (`reason`: `manual`, `call_ended`, `silence`,
`max_duration`, `app_quit`, `device_lost`, `sleep`; `by`: `user` oder `automatic`; `at`; `detail`), unter `recording.autostop` die
erkannte Anruf-App und jede Nachfrage mit Ihrer Reaktion.

**Ruhezustand (seit 0.5.2).** Geht der PC während einer Aufnahme in den Ruhezustand (Deckel zu,
Energiesparen), endet die Aufnahme **am Beginn des Ruhezustands**: Beim Aufwachen erkennt CallRecorder den
Zeitsprung (Windows zählt die Schlafzeit getrennt), beendet die Aufnahme mit `reason = "sleep"` und kürzt
beide Spuren auf die Zeit davor (`recording.cut_at_s`, verschlafene Zeit in `recording.slept_s`). Es
entstehen keine Stunden Stille, keine Meldung „Gegenseite fehlt“ für die Schlafzeit, und auch eine
Höchstdauer, die erst beim Aufwachen auslöst, wird als Ruhezustand verbucht. Ging das Gespräch weiter,
bitte neu starten. Verarbeitungszeiten zählen die Schlafzeit ebenfalls nicht mit. Aufnahmen aus 0.5.1, die
schon über einen Ruhezustand hinweg verarbeitet wurden, werden nicht nachträglich gekürzt.

Grenzen: Wird nach dem Gespräch im Raum weitergesprochen und es war **kein** Teams-Gespräch, ist keine Spur
still – dann greift erst die Höchstdauer. Ein Tastenklick o. Ä. über −45 dBFS setzt die Stille zurück
(Schwelle ggf. anpassen).

### 7c. Nach der Aufnahme

Endet eine Aufnahme (von Hand oder automatisch), fragt CallRecorder **einmal**: „**Aufnahme beendet – jetzt
vollständig verarbeiten?**“ mit der Liste, was passiert, und Häkchen (vorbelegt aus *Einstellungen →
Allgemein*, `[processing]`): **Transkript**, **Sprecherzuordnung**, **Zusammenfassung**, **Übergabe der
Zusammenfassung an SharePoint (für den Claude-Assistenten)**.

- **Vollständig verarbeiten** startet eine Kette: Transkript (+ Sprechertrennung und -erkennung) → **sind
  Stimmen mit Text noch offen, öffnet sich „Sprecher zuordnen“** und die Kette wartet (mit „Überspringen“) →
  Zusammenfassung (damit die Namen drinstehen) → Übergabe. Die Übergabe ist durch Ihr Häkchen **für diese
  Aufnahme** freigegeben und läuft deshalb ohne die sonst übliche Vorschau – übergeben wird weiterhin
  ausschließlich die Zusammenfassung, vermerkt in `meta.json` (`handoffs[].authorized_by =
  "postcall_dialog"`, `preview_shown = false`). Ist kein SharePoint-Ordner eingerichtet oder gibt es keine
  Zusammenfassung, wird die Übergabe mit Hinweis übersprungen – die Kette scheitert daran nicht.
- **Später**: Die Aufnahme bleibt unverarbeitet in der Liste mit **„Jetzt verarbeiten“** (ein Klick:
  Transkript, Sprecher, Zusammenfassung – ohne Übergabe; die Übergabe danach wie gewohnt mit Vorschau).
- **Verwerfen …**: nach einer Rückfrage in den Papierkorb.

Der Stand der Kette steht in `meta.json` (`processing.chain`); nach einem Neustart wird sie fortgesetzt
(auch ein offener Zuordnungsdialog erscheint wieder). „Abbrechen“ im Bereich Verarbeitung bricht sie ab.
Wird CallRecorder während einer Aufnahme beendet, kommt die Frage beim nächsten Start.
**Ohne Rückfrage:** `[processing] after_recording = "full"` verarbeitet sofort vollständig; die Übergabe
läuft dann **nur**, wenn zusätzlich `handoff_without_asking = true` gesetzt ist (in den Einstellungen mit
eigener Bestätigung; nie über ein Preset).

---

## 8. Sprecher zuordnen und Stimmprofile

**Ihre eigene Stimme** wird nicht erkannt, sondern ist die Mikrofonspur: Alles, was dort gesprochen wird,
steht unter Ihrem Namen im Transkript (Vorname aus dem Microsoft-Konto, sonst aus *Ihr Name*, sonst
„Ich“; eigener Name unter *Einstellungen → Darstellung → Ihr Name im Transkript*). Deshalb steht Ihre
Stimme nicht in der Liste der zuzuordnenden Sprecher – der Dialog und der Transkriptkopf zeigen sie als
feste Zeile („Ich – Joost (Mikrofonspur), 12 Beiträge, 04:31 Sprechzeit“, mit „▶ Anhören“). Ein neuer
Name gilt beim nächsten Erstellen des Transkripts: *Weitere … → Transkript neu darstellen* (ohne neue
Transkription), danach „Zusammenfassung neu erstellen“.

Nach der Verarbeitung öffnet sich – falls es unbekannte Stimmen gibt – der Dialog
**„Sprecher zuordnen“**:

- je Stimme: Sprechzeit, ein Beispielsatz und **„▶ Anhören“**. Die Hörprobe ist die längste Stelle, an
  der nur diese Stimme spricht (keine andere Stimme der Gegenseite und nicht die eigene Mikrofonspur
  gleichzeitig), etwa 8–15 s mit etwas Rand; gibt es keine so lange Stelle, werden die längsten
  Beiträge mit kurzen Pausen aneinandergehängt. Angezeigt werden die Länge der Probe und die gesamte
  Sprechzeit; **„Weiteres Beispiel“** spielt eine andere Stelle (Probendateien liegen nur kurz in einem
  temporären Ordner und werden beim Schließen gelöscht). Gibt es für eine Stimme keine Hörprobe (fehlende
  Audiodateien), ist „Anhören“ ausgegraut und der Grund steht daneben,
- Auswahlliste mit den **Teilnehmenden dieses Termins** (noch nicht zugeordnete zuerst); freie Eingabe
  ist möglich – die Person wird dann als Teilnehmende der Aufnahme ergänzt,
- klingt eine Stimme wie jemand, der **nicht** eingeladen war, steht das nur als Vorschlag
  „klingt wie … (kein Teilnehmer dieses Termins)“ in der Liste; erst Ihre Auswahl ordnet zu (und ergänzt
  die Person als Teilnehmende),
- **„Das bin ich (meine Stimme auf der Spur der Gegenseite)“**: falls Ihre Stimme durch Mithören/Sidetone
  auch auf der Gegenseite landet; diese Beiträge werden Ihnen zugeordnet, doppelte Stellen der
  Mikrofonspur entfallen,
- **„Stimme merken“**: legt das Stimmprofil an bzw. verbessert ein bestehendes. Bei automatisch
  erkannten Stimmen ist es aus: eine unveränderte automatische Zuordnung bleibt automatisch (und wird bei
  „neu prüfen“ neu bewertet); erst mit Häkchen gilt sie als von Ihnen bestätigt,
- **„Übernehmen“** aktualisiert `transcript.md` (und auf Wunsch `summary.md`).

Werden zwei „Sprecher“ derselben Person zugeordnet (die Sprechertrennung teilt eine Stimme
gelegentlich auf), werden sie im Transkript zusammengeführt.

**Kurze Fragmente werden nicht abgefragt.** Die Sprechertrennung erzeugt manchmal Mini-„Sprecher“ aus
einem Husten, einem „mhm“, Störgeräuschen oder kurzem Durcheinanderreden. Eine Stimme mit weniger als
`[speakers] min_named_speech_s` Sekunden Sprache (Standard 5 s; *Einstellungen → Sprecher → Kurze
Fragmente ausblenden unter*) gilt als **kurzes Fragment**: Sie wird nicht zur Zuordnung angeboten, zählt
nirgends als offene Stimme (Liste, „Wartet“, Verarbeitungskette), wird nie mit Stimmprofilen verglichen
und trainiert keines. Ihr Text bleibt vollständig erhalten: Er geht an die passende Person, wenn das gut
begründet ist (die Stimme ähnelt einer erkannten Stimme mindestens mit der Erkennungsschwelle, oder das
Fragment liegt in bzw. direkt neben – höchstens 1 s – einem Beitrag genau einer Person), sonst steht er
im Transkript und in der Zusammenfassung als **„Unklar“**. Was zugeordnet oder offen gelassen wurde und
warum, steht in `meta.json` unter `processing.fragments`. Fragmente zählen nicht für die Begrenzung auf
die Teilnehmenden und nicht für die Regel „einzige weitere Person“. Im Dialog zeigt **„Kurze Fragmente
anzeigen“** sie trotzdem; ein dort benanntes Fragment bleibt benannt (ohne Stimmprofil).
*Sprecher neu erkennen* wendet die Regel auch auf ältere Aufnahmen an; manuelle Zuordnungen
bleiben unverändert.

**Automatische Erkennung – nur Teilnehmende (seit 0.4.1).** Eine Stimme wird automatisch nur einer Person
zugeordnet, die an *dieser* Aufnahme teilnimmt: aus der Kalendereinladung, beim Start eingetragen, über
*Weitere … → Teilnehmende bearbeiten …* oder *Termin zuordnen …* (die Erkennung läuft dann erneut, Ihre
manuellen Zuordnungen bleiben immer), von Ihnen im Dialog zugeordnet – oder eine Person, die unter
*Stimmprofile verwalten* auf „immer erkennen“ steht. Abgesagte Personen, Besprechungsräume, Verteiler
und optionale Teilnehmende ohne Zusage zählen nicht als erwartete Stimme. Die Regeln, in dieser Reihenfolge:

1. **Genau eine weitere erwartete Person, genau eine Stimme** (`single_participant_rule`): Die Stimme
   bekommt deren Namen – auch ohne Stimmprofil, **ohne Rückfrage** (seit 0.5.2, siehe „Nachfragen“). Gefragt
   wird nur bei einem Widerspruch: Eine andere bekannte, nicht eingeladene Stimme passt kalibriert deutlich
   besser („klingt eher wie …“), oder ein ausgereiftes Stimmprofil der eingeladenen Person passt deutlich
   nicht („statt … kam jemand anderes?“). Das Profil lernt daraus mit geringem Gewicht (ab
   `min_learn_speech_s`, 12 s), nie, wenn etwas dagegen spricht. Stehen weitere Personen auf der Einladung,
   die abgesagt oder als optionale Teilnehmende nicht zugesagt haben, ist es kein reines Zweiergespräch:
   Passt die Stimme klar besser zum Stimmprofil einer dieser Personen, wird nachgefragt (mit beiden Namen zur
   Auswahl); sonst bekommt die Stimme den Namen der erwarteten Person, der ohne passendes Stimmprofil einmal
   bestätigt wird.
2. **Stimmprofil**: Es konkurrieren nur die Teilnehmenden. Gesucht ist die beste Gesamtverteilung der
   Stimmen auf die Personen (jede Person höchstens einmal). Ein Name wird vergeben, wenn die Ähnlichkeit
   mindestens `match_threshold` (0,45) erreicht und jede andere, fast gleich gute Verteilung diese
   Zuordnung auch enthält (Vorsprung mindestens `match_margin`, 0,06). Gibt es nichts zu vergleichen (eine
   Stimme, nur eine Person mit Profil, aber weitere ohne), gilt `alone_threshold` (0,60). Ein Profil einer
   nicht eingeladenen Person verhindert die Zuordnung nur, wenn es mindestens `guard_margin` (0,10) näher
   ist. Ein Profil hält mehrere Stimmproben (Geräte, Räume); verglichen wird mit dem besseren Wert aus dem
   Mittel aller Proben und den zwei nächsten einzelnen Proben.
3. **Ausschluss** (`elimination_rule`): Sind alle erwarteten Personen bis auf eine erkannt und ist genau
   eine Stimme übrig, bekommt sie diesen Namen – außer sie ähnelt einer schon benannten Stimme dieses
   Gesprächs (vermutlich dieselbe Person, in zwei Stimmen geteilt) oder klingt klar nach jemand anderem.
   Passt die übrige Stimme fast so gut zum Profil einer schon benannten Person (bei einem noch nicht
   ausgereiften Profil: bis 0,15 darunter), wird gefragt („vertauscht?“).
4. **Alles Übrige** bleibt offen, aber mit dem wahrscheinlichsten Namen und seiner Ähnlichkeit
   vorbelegt; *Alle Vorschläge übernehmen* bestätigt sie mit einem Klick. Ohne Teilnehmerliste wird nur
   eine bekannte Stimme vorbelegt, die klar am nächsten ist (≥ 0,70).
5. **Spontanes Gespräch ohne Termin**: Namen werden nur an Teilnehmende des Gesprächs vergeben (aus der
   Einladung oder eingetragen). Passt genau eine Stimme der Gegenseite kalibriert klar zu einem
   ausgereiften Stimmprofil (und liegt klar vor allen anderen), bleibt sie trotzdem „Sprecher n“ in
   Transkript und Zusammenfassung; im Dialog „Sprecher zuordnen“ ist dieses Profil vorbelegt und wird mit
   einem Klick bestätigt. Erst die Bestätigung vergibt den Namen; gelernt wird vorher nichts. Bei „Nie
   nachfragen“ kommt kein Dialog, die Stimme bleibt „Sprecher n“.

Weitere Bedingungen: mindestens `min_match_speech_s` (6 s) Sprache ohne Überlappung (Stimmmerkmale
werden nur aus Abschnitten ohne gleichzeitiges Sprechen anderer gebildet); Ihre eigene Identität wird nie
einem Sprecher der Gegenseite zugeordnet; „nie automatisch“ je Person schaltet die automatische Zuordnung
für sie ab. **Warum** eine Stimme (nicht) erkannt wurde – Kandidaten, Werte, entscheidende Regel, wie weit
unter der Schwelle, gegen wen der Abstand fehlte – steht im Dialog unter „Warum?“, in den Details unter
*Weitere … → Warum (nicht) erkannt?* und mit `callrec speakers "<Ordner>" --explain`.

**Nachfragen (seit 0.5.2).** *Einstellungen → Sprecher → Nachfragen* (`speakers.ask_policy`):

- **Nachfragen nur bei Widerspruch (Standard)** – automatische Namen werden ohne Rückfrage vergeben; der
  Dialog kommt nur für offene Stimmen und bei positivem Gegenbeweis (andere bekannte Stimme passt klar
  besser, ausgereiftes Profil passt klar nicht, „vertauscht?“).
- **Nachfragen bei Unsicherheit** – das Verhalten bis 0.5.1: jede automatische Zuordnung unter 0,75 (und
  jede Regel ohne Stimmvergleich) wird vor der Zusammenfassung bestätigt.
- **Nie nachfragen** – kein Dialog; was offen bleibt, steht als „Sprecher n“ im Transkript, die
  Zusammenfassung wartet nie.

Ein bisher eingestelltes `confirm_below = 0.75` (der alte Standard) wird einmalig zu „nur bei Widerspruch“,
ein geänderter Wert zu „bei Unsicherheit“ (`0` zu „Nie“); die Einstellung lässt sich nicht per Preset
setzen. **Jeder automatische Name bleibt sichtbar:** Der Transkriptkopf nennt ihn mit Regel und Beleg
(„Automatisch benannt: Anna – einzige weitere Person (ohne Stimmvergleich)“), der Kopf der Zusammenfassung –
und damit auch die an SharePoint übergebene Datei – nennt alle noch nicht bestätigten automatischen Namen
(„Sprecher: automatisch zugeordnet, nicht geprüft: Anna“; die Zeile stammt vom Programm, nicht vom
Sprachmodell, und entfällt, sobald nach dem Bestätigen die Zusammenfassung neu erstellt ist), der Dialog
zeigt ihn unter „Warum?“, und eine Korrektur ist ein Klick in „Sprecher zuordnen“ – sie nimmt alles zurück, was das Profil
aus diesem Gespräch automatisch gelernt hatte.

**Restrisiko** (gemessen, siehe „Abwägung“ unten): Nimmt statt der eingeladenen Person jemand Unbekanntes
teil, dessen Stimme kein Profil hat, steht im Gespräch zu zweit der Name der eingeladenen Person im
Transkript und in der Zusammenfassung – markiert als automatisch, aber ungeprüft. In den Testreihen mit
offenem Headset traf das 3 bis 5 von 100 Gesprächen (0.5.1: 0) – fast ausschließlich solche, in denen statt der
eingeladenen Person jemand anderes teilnahm; in einer absichtlich schweren Reihe mit vielen solchen Fällen
und Fast-Doppelgängern 17 von 100. `callrec speakers report` zeigt, wie oft das bei Ihnen vorkommt. Wer das nicht hinnehmen will, wählt „Nachfragen bei Unsicherheit“.

**Kalibrierung und Reife (seit 0.5.2).** Rohe Ähnlichkeiten taugen schlecht als feste Schwelle (über ein
anderes Gerät erreicht dieselbe Person nur 0,36–0,66, zwei verschiedene Personen über dasselbe Gerät bis
0,75). Deshalb wird jede Ähnlichkeit an den *eigenen* Daten kalibriert: Ein Profil wird mit den übrigen
Profilen dieses PCs verglichen (t-Normierung: Wie weit liegt die Stimme über dem, was andere Stimmen bei
diesem Profil typischerweise erreichen?). Gemessen an 421 Stimmen von 14 Personen aus allen Testreihen sinkt die Gleichfehlerrate (gleich viele
falsche Annahmen wie falsche Ablehnungen) damit von 30 % auf 26 % bei 3 Proben je Profil, von 17 % auf
13 % bei 10 und von 12 % auf 10 % bei 20 Proben. Pro-Person-Schwellen und getrennte Werte je Gerät brachten nichts und sind nicht umgesetzt.
Ein Profil gilt als **ausgereift** ab 6 bestätigten (oder durch übereinstimmende Wiederholung belegten)
Proben von mindestens 2 Geräten bzw. 10 von einem Gerät; erst dann darf „passt deutlich nicht“ eine Frage
auslösen, und erst dann wird es in spontanen Gesprächen vorbelegt. Kalibriert wird erst ab 4 weiteren Profilen; vorher
gelten die festen Werte. *Stimmprofile verwalten* zeigt den Reifegrad je Profil.

**Abwägung (Testreihen, 0.5.1 gegen 0.5.2).** Synthetische Gespräche mit echten wespeaker-Stimmmerkmalen über
Teams-ähnliche Wege; das offene Headset (Gegenseite 20 dB leiser und 120 ms später auf dem Mikrofon, die
Transkription hört gut die Hälfte ihrer Wörter dort mit) ist die Standardbedingung. „Ungeprüft falsch“ =
ein falscher automatischer Name in einem Gespräch, für das kein Dialog kam (er landet so in der
Zusammenfassung).

| Reihe (Gespräche) | Version | Dialoge je 100 | Klicks zum Auswählen je 100 | falsche autom. Namen je 100 | Gespräche mit ungeprüft falschem Namen je 100 | davon „jemand anderes kam“ | Zweiergespräche mit Dialog |
|---|---|---|---|---|---|---|---|
| alltagsnah (66) | 0.5.1 | 91 | 102 | 1,5 | 0 | – | 34 von 39 |
| alltagsnah (66) | 0.5.2 Standard | 38 | 21 | 6,1 | 4,5 | 3 von 3 | 6 von 39 |
| alltagsnah (66) | 0.5.2 „bei Unsicherheit“ | 73 | 29 | 4,5 | 0 | – | 24 von 39 |
| ausgereifte Profile, 10–30 Proben je Kontakt (120) | 0.5.1 | 95 | 98 | 5,0 | 0 | – | 67 von 72 |
| ausgereifte Profile (120) | 0.5.2 Standard | 42 | 17 | 5,8 | 2,5 | 3 von 3 | 6 von 72 |
| ausgereifte Profile (120) | 0.5.2 „bei Unsicherheit“ | 88 | 21 | 7,5 | 0 | – | 58 von 72 |
| absichtlich schwer: viele Vertretungen, Doppelgänger (90) | 0.5.1 | 96 | 139 | 7,8 | 0 | – | 41 von 44 |
| absichtlich schwer (90) | 0.5.2 Standard | 60 | 37 | 26,7 | 16,7 | 14 von 15 | 12 von 44 |

Ohne Übersprechen auf dem Mikrofon sind die Werte für 0.5.2 praktisch gleich; 0.5.1 fragte dort in 86 von
100 alltagsnahen Gesprächen. Die vielen Rückfragen von 0.5.1 mit offenem Headset kamen vor allem daher,
dass die Stimme der Gegenseite als „vermutlich die eigene Stimme“ ausgeblendet wurde (in den
Zweiergesprächen der Reihe in rund der Hälfte der Fälle). Die restlichen Dialoge von 0.5.2 betreffen vor
allem Gespräche mit mehreren Personen, deren Stimmen sich nicht eindeutig verteilen lassen, und
Gespräche ohne Teilnehmerliste.

**Warum die Werte so sind.** Gemessen mit dem wespeaker-Modell an synthetischen Stimmen über
Teams-ähnliche Wege (Opus 12–24 kbit/s, Bluetooth-Schmalband, GSM, Laptop-Mikrofon mit Hall, Rauschen):
dieselbe Person erreicht über dasselbe Gerät im Mittel 0,81–0,92, über ein anderes Gerät nur 0,36–0,66;
zwei verschiedene Personen über dieselbe Geräteart 0,47–0,75 (Spitzen über 0,9). Eine feste Schwelle
gegen *alle* Profile (bis 0.4.0: 0,55 / 0,08, Lernen erst ab 0,75) blockierte deshalb meist die richtige
Person. Die Entscheidung *zwischen den wenigen Teilnehmenden* ist dagegen gut möglich.

**Anzahl der Sprecher.** Die Sprechertrennung teilt eine Stimme gelegentlich in mehrere „Sprecher“
auf. Die Teilnehmerliste begrenzt deshalb die Zahl der Sprecher der Gegenseite auf die erwarteten
Teilnehmenden ohne Sie (`speakers.limit_to_participants`, plus `extra_remote_speakers` nicht eingeladene
Gäste, Standard 0): ähnliche Stimmen werden zusammengeführt – anhand der gespeicherten Stimmmerkmale, ohne
das Audio neu auszuwerten; Stimmen, die Sie verschiedenen Personen zugeordnet haben, nie. Saßen nicht
eingeladene Personen mit am Gerät: im Dialog bzw. unter *Weitere … → Weitere Sprecher zulassen /
begrenzen*. Ohne Teilnehmerliste bleibt die automatische Sprecherzahl.

Ändern sich Sprechernamen, nachdem die Zusammenfassung erstellt wurde, zeigt das Hauptfenster
„Die Zusammenfassung beruht auf alten Sprechernamen“ – dann „Zusammenfassung neu erstellen“ und ggf.
erneut an SharePoint übergeben.

Namen werden robust verglichen: per E-Mail, wenn beide Seiten eine haben, sonst nach Namen ohne Titel
(„Dr.“, „Herr“ …), Klammerzusatz, mit umgestelltem „Nachname, Vorname“ und Umlauten (ä = ae).
`speakers.match_scope = "all_profiles"` stellt das frühere Verhalten (alle bekannten Profile,
`invitee_bonus` für Eingeladene) wieder her – nur in `config.toml` bzw. den Einstellungen, nie per Preset.

**Was ein Profil lernt.** Ein Profil entsteht aus einer Zuordnung, die Sie gemacht oder bestätigt
haben, oder aus einem Gespräch mit genau einer weiteren Person (jeweils mit mindestens
`min_learn_speech_s` = 12 s Sprache). Eine automatische Erkennung per Stimmprofil fügt eine weitere
Stimmprobe hinzu, wenn sie sicher war (≥ `auto_update_threshold` = 0,55 und doppelter Vorsprung) – mit
geringerem Gewicht (seit 0.5.2: Proben aus der Regel „einzige weitere Person“ zählen halb, aus der
Stimmprofil-Erkennung ein Drittel, bestätigte voll). Nichts wird gelernt, wenn kalibriert etwas dagegen
spricht. Eine unbestätigte Probe, die mit mindestens zwei anderen Aufnahmen derselben Person klar
übereinstimmt, zählt für die Reife wie eine bestätigte – so reift ein Profil durch wiederholte stimmige
Gespräche ohne Klicks. Eine Korrektur entfernt alles, was das betreffende Gespräch automatisch zum falschen
Profil beigetragen hat. Ein eingetippter Vorname („Anna“) wird bei der Teilnehmerin „Müller, Anna“ zu dieser
Person; ein früher eingetipptes Profil wird einmal vorgeschlagen und nach Ihrer Bestätigung mit der
Kalenderidentität verknüpft. *Stimmprofile verwalten* zeigt je Person, wie oft sie zuletzt automatisch
erkannt bzw. von Ihnen zugeordnet oder korrigiert wurde, Zahl und Herkunft der Stimmproben und die letzten
Ähnlichkeiten – das ehrliche „Lernstand“-Maß: Ein Profil ist nie „fertig“, es braucht je Gerät/Raum eine
Probe. Jeder Beitrag ist mit
Aufnahme und Sprecher gespeichert: Korrigieren Sie eine Zuordnung, wird der frühere Beitrag dieses
Sprechers zurückgenommen; erneutes Erkennen ersetzt den automatischen Beitrag einer Aufnahme, statt ihn
zu wiederholen. *Extras → Stimmprofile verwalten …* zeigt je Profil „Gelernt aus“ (Aufnahme, Sprecher,
Herkunft) mit „Eintrag entfernen“, „Nur Bestätigtes behalten“ und „Aus Ihren Zuordnungen neu aufbauen“
(baut das Profil nur aus Ihren manuellen Zuordnungen in den Aufnahmen neu auf – auch für Profile älterer
Versionen, deren Herkunft unbekannt ist). Nach dem Update auf 0.4.1 wird einmalig angeboten, alle Profile so
zu reparieren (eigene Zuordnungen übernehmen, eingetippte Namen verknüpfen, dieselbe Person unter zwei
Adressen zusammenführen; später: *Reparieren …* bzw. `callrec profiles repair`). Beitragen können nur
Aufnahmen, deren Sprecherdaten noch vorhanden sind – das automatische Löschen entfernt sie nach
`retention.max_age_days` (7) Tagen. *Sprecher in allen Aufnahmen neu erkennen* (bzw. `callrec reidentify
--all`) wendet danach die neuen Regeln an.

**Diagnose.** *Weitere … → Diagnose der Sprechererkennung exportieren …* bzw. `callrec diagnostics
"<Ordner>"` schreibt eine kleine JSON-Datei nach `%LOCALAPPDATA%\CallRecorder\diagnostics` – nur
Zahlen und Regelergebnisse (Sprechzeiten, Ähnlichkeiten, Regel, Teilnehmerzahl und -arten,
Sprecherbegrenzung, Spurprüfung, Einstellungen), keinen Ton, keinen Text, keine Stimmmerkmale, keinen
Titel. Namen werden durch „Person 1“, „Person 2“ … ersetzt, außer Sie wählen „Namen einschließen“
(`--names`).

**Ältere Aufnahmen.** Aufnahmen, die nach dem früheren Verfahren automatisch zugeordnet wurden, zeigen
im Hauptfenster einen Hinweis. *Weitere … → Sprecher neu erkennen …* zeigt zuerst, was sich ändern
würde (inklusive Zusammenführung zu vieler Sprecher auf die Teilnehmenden), und ändert nach Bestätigung nur
automatische Zuordnungen. Bei Aufnahmen früherer Versionen werden zusätzlich Zuordnungen zu Personen, die
nicht eingeladen waren, zum Zurücksetzen angeboten – frühere Versionen haben vorausgefüllte automatische
Namen beim „Übernehmen“ als bestätigt gespeichert; deren Profile werden dann aus Ihren übrigen
Zuordnungen neu aufgebaut. Die bisherige `speakers.json` wird unter `data\archive` gesichert;
manuelle Zuordnungen bleiben sonst unverändert. Ohne diesen Klick wird kein altes Transkript verändert.

**Mikrofonspur prüfen.** Nach der Sprechertrennung prüft CallRecorder, ob die Mikrofonspur plausibel
Ihre Stimme enthält. Seit 0.5.2 wird dafür die **Richtung** gemessen: Für jede Stimme der Gegenseite
vergleicht CallRecorder den Lautstärkeverlauf beider Spuren in 20-ms-Schritten – wie laut die Stimme auf dem
Mikrofon ankommt (gemessen an Ihrer eigenen Sprechlautstärke) und ob sie dort *später* (Gegenseite auf dem
Mikrofon: offenes Headset, Lautsprecher) oder *früher* (Ihre Stimme auf der Gegenseite: Mithören/Sidetone)
erscheint.

- **Offenes Headset (z. B. Knochenschall wie Shokz OpenRun)** – der Normalfall: Die Gegenseite ist leise
  (mindestens 9 dB unter Ihrer Stimme) und etwas später auf dem Mikrofon zu hören. Das ist kein Fehler und
  löst keine Warnung aus, nur einmalig einen ruhigen Hinweis. Wörter der Gegenseite, die die Transkription
  dadurch auch auf Ihrer Spur erkannt hat, werden dort entfernt und stehen nur einmal, bei der Gegenseite;
  der Transkriptkopf vermerkt „Eigene Spur bereinigt“. Entfernt wird nur ein Wort, das auf dem Mikrofon
  mindestens 6 dB leiser ist als die eigene Sprechlautstärke – sagen beide „genau“, sprechen beide
  gleichzeitig oder wird ein Satz der Gegenseite wiederholt, bleibt das eigene Wort stehen. Ohne gemessene
  Lautstärkeverläufe (Aufnahmen vor 0.5.2 ohne Audio) wird nichts entfernt. Ihr eigenes Stimmprofil wird nur aus Stellen
  gebildet, an denen allein das Mikrofon aktiv ist – die Gegenseite gelangt nie hinein.
- **Lautes Echo** (Lautsprecher, Bluetooth-Freisprechen, „Abhören“): Die Gegenseite ist fast so laut wie
  Sie oder die Mikrofonspur ist im Wesentlichen eine Kopie – dann warnt CallRecorder im Transkriptkopf, im
  Hauptfenster und im Dialog, mit der wahrscheinlichen Ursache und wo das Mikrofon geändert wird.
- **Mikrofon ohne Sprache**, während die Gegenseite viel spricht (falsches/stummes Mikrofon): Warnung.
- **Ihre Stimme auf der Spur der Gegenseite** (Mithören/Sidetone): nur wenn gemessen (laut genug und
  *früher* auf dem Mikrofon) wird dieser Sprecher als „eigene Stimme“ geführt. Hinweise ohne Messung (gleiche
  Wörter, ähnliche Stimme) blenden **nie** eine Stimme aus: Sie wird normal zugeordnet, der Dialog zeigt
  nur einen Hinweis mit „Das bin ich“.

Bis 0.5.1 wurde eine Stimme der Gegenseite schon auf Verdacht als „vermutlich die eigene Stimme“
ausgeblendet. Mit einem offenen Headset traf das gerade Zweiergespräche: Das Vergleichsprofil Ihrer Stimme
enthielt die Gegenseite mit. *Sprecher neu erkennen* repariert solche Aufnahmen (der Lautstärkeverlauf wird
dafür einmalig aus dem Audio berechnet); `callrec speakers report` zählt, wie viele Stimmen betroffen waren.

**Geschwindigkeit.** Die Sprechertrennung nutzt automatisch so viele Rechen-Threads, wie physische
Kerne vorhanden sind (minus einen, höchstens 8; während einer laufenden Aufnahme etwa die Hälfte).
Fest einstellen: `diarization.num_threads`. Ein `num_threads = 2` aus einer älteren `config.toml` (der
frühere Standardwert) gilt als „automatisch“. Dauer der Sprechertrennung (`processing.diarization.timing`)
und der Erkennung (`processing.identification.timing`) stehen in `meta.json`. Neu zuordnen, Teilnehmende
ändern und „neu prüfen“ verwenden die gespeicherten Stimmmerkmale der Aufnahme – das Audio wird dafür
nicht erneut ausgewertet.

Profile ansehen/löschen: Hauptfenster *Extras → Stimmprofile verwalten …* oder

```powershell
.venv\Scripts\python -m callrec profiles list
.venv\Scripts\python -m callrec profiles show "Anna Beispiel"      # gelernt aus welchen Aufnahmen
.venv\Scripts\python -m callrec profiles reset "Anna Beispiel"     # nur Bestätigtes behalten
.venv\Scripts\python -m callrec profiles rebuild "Anna Beispiel"   # aus Ihren Zuordnungen neu aufbauen
.venv\Scripts\python -m callrec profiles delete "Anna Beispiel"
.venv\Scripts\python -m callrec profiles delete-all
.venv\Scripts\python -m callrec recheck "<Ordner>"                  # Sprecherzuordnung neu prüfen
```

---

## 9. Transkript schrittweise verbessern

Alle Stellschrauben gibt es in **Einstellungen** (Reiter *Transkription*, *Sprecher*,
*Darstellung*, *Zusammenfassung*) und als einfache Textdateien:

| Datei (`%APPDATA%\CallRecorder\…`) | Inhalt |
|---|---|
| `config.toml` | alle Einstellungen, siehe Abschnitt 13 |
| `glossary.txt` | Glossar: ein Begriff pro Zeile (Namen, Firma, Produkte, Fachwörter) – wird Whisper als „Hotwords“ mitgegeben |
| `replacements.txt` | Korrekturliste für wiederkehrende Fehler: `falsch => richtig` (ganzes Wort, Groß/Klein egal) oder `re: Ausdruck => Ersatz` |
| `prompts\summary_system.txt`, `summary_final.txt`, `summary_chunk.txt` | Anweisungen für die Zusammenfassung; Platzhalter `{title}`, `{date}`, `{participants}`, `{material}` bzw. `{i}`, `{n}`, `{chunk}`. Daneben liegt jeweils `*.default.txt` = aktuelle Standardvorlage |
| `presets\<Name>.toml` | benannte Presets |

**Gliederung der Zusammenfassung** (Standardvorlage, für alle Anbieter gleich – damit ein
Assistent daraus Aufgaben und Projektstände übernehmen kann):

```
## Kurzfassung
## Entscheidungen
## Aufgaben            Tabelle | Aufgabe | Verantwortlich | Frist | – „offen“, wenn nicht genannt
## Projektstand und Updates   je Projekt/Thema ein Unterabschnitt (###)
## Offene Fragen
## Nächste Termine
```

Das Modell soll keine Verantwortlichen oder Fristen erfinden („offen“) und Fristen so übernehmen,
wie sie genannt wurden. Fehlt einer dieser Abschnitte in einer erzeugten Zusammenfassung, wird sie
trotzdem gespeichert; Protokoll und `meta.json` (`processing.summary.missing_sections`) nennen die
fehlenden Abschnitte.

**Neue Standardvorlage übernehmen:** Unveränderte Vorlagen früherer Versionen werden automatisch
auf die neue Gliederung aktualisiert. **Selbst angepasste Vorlagen bleiben unverändert.** Die
neue Standardvorlage liegt daneben als `summary_final.default.txt` (bzw. `summary_system…`,
`summary_chunk…`). Übernehmen: eigene Datei löschen (wird beim nächsten Start aus der Standardvorlage
neu angelegt) oder Inhalt der `.default.txt` hineinkopieren und eigene Ergänzungen wieder einfügen.

**Nur Geschäftsrelevantes.** Die Zusammenfassung konzentriert sich ausschließlich auf geschäftsrelevante
Inhalte; Smalltalk, Tratsch und Witze werden nicht berücksichtigt (ebenso Begrüßung, private Gespräche,
persönliche Neuigkeiten, Geplänkel über Dritte). Ein Witz oder eine Randbemerkung erscheint nie als
Entscheidung, Aufgabe, Projektstand oder offene Frage. Gab es nichts Geschäftsrelevantes, besteht die
Zusammenfassung nur aus der Zeile „Keine geschäftsrelevanten Inhalte – nichts protokolliert.“ Unveränderte
Vorlagen früherer Versionen werden beim Update auf diese Fassung umgestellt; angepasste bleiben, die neue
Standardvorlage liegt daneben als `.default.txt`.

**Prompt bearbeiten:** Hauptfenster *Extras → Zusammenfassungs-Prompt bearbeiten …* (auch unter
*Einstellungen → Zusammenfassung*): je Vorlage ein Reiter mit Erklärung der Platzhalter,
„Standard wiederherstellen“, eine Prüfung beim Speichern (fehlendes `{material}`/`{chunk}`, unbekannte
Platzhalter) und – mit ausgewählter Aufnahme – „Mit dieser Aufnahme testen“: speichert und erstellt die
Zusammenfassung dieser Aufnahme als neue Version (die bisherige bleibt zum Vergleich).

### Sprache des Gesprächs

Standard ist `transcription.language = "auto"`: CallRecorder misst die Sprache **je Aufnahme** –
an bis zu sechs 30-Sekunden-Abschnitten **Sprache** (nach der Pausenerkennung) je Spur, verteilt
über das ganze Gespräch, nicht nur am Anfang – und wählt nur unter `language_candidates`
(Standard `["de", "en"]`). Die erste Sprache der Liste gilt bei Zweifel: Eine andere wird nur
gewählt, wenn sie über beide Spuren gewichtet mindestens `language_switch_threshold` (0,75) erreicht
und mindestens `language_min_speech_s` (20 s) Sprache gemessen wurden. Ein kurzer, leiser oder
englischer Gruß am Anfang macht also kein deutsches Gespräch zu einem englischen. Beide Spuren
werden gemeinsam bewertet (ein Gespräch hat normalerweise eine Sprache); nur wenn **jede** Spur für
sich eindeutig eine andere Sprache zeigt (z. B. Sie Deutsch, Gegenseite Englisch), wird jede Spur in
ihrer eigenen Sprache transkribiert. Ergebnis, Wahrscheinlichkeiten und Begründung stehen im
Transkriptkopf („**Sprache:** Englisch (automatisch erkannt: de 0,04 / en 0,96; 9 Abschnitte, 270 s
Sprache)“), im Protokoll und in `meta.json` (`processing.transcription.language_detection`, Rohwerte
in `data\language_detect.json`). Die Messung kostet einmal Laden des Modells plus wenige Sekunden je
Abschnitt.

**Fest einstellen:** `language = "de"` (oder `"en"` …) erzwingt die Sprache. **Ältere
Konfigurationen:** Frühere Versionen schrieben `language = "de"` als Standardwert in jede
`config.toml` (auch beim Speichern der Einstellungen) – das war keine bewusste Wahl. Eine Datei mit
`language = "de"` **ohne** `language_candidates` wird deshalb beim ersten Start einmalig auf
`"auto"` mit `["de", "en"]` umgestellt (nur diese Zeile; Kommentare bleiben; einmaliger Hinweis im
Tray). Wer immer Deutsch will, stellt danach `language = "de"` wieder ein – jetzt mit
`language_candidates` in der Datei gilt das als bewusste Wahl. Andere Werte (`"en"` …) werden nie
umgestellt. Ältere Presets mit `language = "de"` schalten die Erkennung ebenfalls nicht mehr ab.

**Falsche Sprache erwischt?** Hauptfenster: Aufnahme wählen → *Weitere … → Neu transkribieren …* → Englisch
bzw. `callrec retranscribe <Ordner> --language en` (oder `--language auto` = neu erkennen). Es
entsteht eine neue Version, die alte bleibt.

**Sprachwechsel innerhalb einer Spur** (echte Mischgespräche): `multilingual = true`
(*Einstellungen → Sprache & Qualität*, experimentell). Das nutzt die Option `multilingual` von
faster-whisper 1.2.1: Sie erkennt die Sprache je 30-s-Fenster neu, allerdings **unter allen rund 100
Sprachen** (nicht nur den Kandidaten) und ohne die Sprache je Abschnitt auszugeben – deshalb nicht
Standard. Ohne diese Option wird jede Spur in einer Sprache transkribiert; englische Einschübe in
einem deutschen Gespräch werden dann meist trotzdem verstanden, können aber eingedeutscht werden.

**Schutz vor Wiederholungsschleifen** (*Einstellungen → Sprache & Qualität*): Whisper dekodiert einen
Abschnitt mit höherer „Temperatur“ neu, wenn der Text zu gleichförmig ist
(`compression_ratio_threshold`, 2,4) oder zu unsicher (`log_prob_threshold`, −1,0); dazu
`no_speech_threshold`, `temperature_fallback`, `repetition_penalty` und `no_repeat_ngram_size`
(Standardwerte = die von faster-whisper; die beiden letzten sind aus, weil sie auch echte
Wiederholungen unterdrücken können). Zusätzlich prüft CallRecorder nach der Transkription, ob sich eine
Wortfolge auffällig oft hintereinander wiederholt („mit Ihnen, mit Ihnen, mit Ihnen …“, ab
`repetition_warn_min_repeats` = 4 Wiederholungen, einzelne Wörter ab 8). Gefundene Stellen werden
**nicht gelöscht**, sondern im Transkriptkopf („**Warnung:** Gegenseite: mögliche
Wiederholungsschleife – [00:12:34] „mit Ihnen“ ×14 …“), im Protokoll und in `meta.json`
(`processing.transcription.<spur>.quality`) gemeldet. Häufigste Ursache ist eine falsche Sprache.

**Sprache der Zusammenfassung:** `summary.language` (Standard `de`). Die Zusammenfassung wird immer in
dieser Sprache geschrieben, auch bei englischen Gesprächen; CallRecorder teilt dem Sprachmodell dazu
die erkannte Gesprächssprache mit (zusätzlich zu den Vorlagen, gilt also auch für angepasste
Vorlagen). Die Überschriften bleiben die deutschen aus der Vorlage.

**Was wirkt worauf?**

- *Tempo und Genauigkeit* (Profil), *Whisper-Modell*, *Sprache*: siehe „Geschwindigkeit“ unten. Der
  Echtzeitfaktor (Rechenzeit ÷ Gesprächsdauer, < 1 = schneller als Echtzeit; seit 0.4 für beide Spuren
  zusammen) steht im Kopf von `transcript.md`, im Protokoll und in `meta.json`
  (`processing.transcription.timing`). Die Einstellungen zeigen das effektiv verwendete Gerät und Modell.
- *Zusatz-Prompt* (`initial_prompt`) und *Teilnehmernamen als Prompt*: Kontext für Whisper.
- *Glossar*: richtige Schreibweise von Eigennamen und Fachbegriffen.
- *VAD-Schwelle / Mindestpause / Polster*: wie Sprache und Stille erkannt werden (abgeschnittene
  Satzanfänge → Polster erhöhen; Störgeräusche als Text → Schwelle erhöhen).
- *Halluzinationsschutz*: unterdrückt erfundene Sätze in langen Pausen.
- *Clusterschwelle / feste Sprecheranzahl*: Sprechertrennung der Gegenseite;
  *Schwelle Wiedererkennung / Bonus*: Abgleich mit Stimmprofilen.
- *Darstellung*: Zeitstempel (`hh:mm:ss`, `mm:ss`, `none`), Zusammenfassen aufeinanderfolgender
  Beiträge und maximale Pause, Absatzlänge, Korrekturliste an/aus.

**Presets:** Einstellungen → „Als Preset speichern …“ (oder `callrec preset save Genau`).
Ein Preset enthält nur diese Abstimmungs-Einstellungen (nie Geräte, Kalender oder
SharePoint, nie Adresse/Schlüssel des KI-Servers, die Freigabe entfernter Server oder den Anbieter
Claude/Anthropic samt Freigabe). Aktivieren unter *Allgemein → Aktives Preset* oder einmalig:
`callrec retranscribe <Ordner> --preset Genau`.

**Vorher/Nachher vergleichen:** Wird eine Aufnahme mit geänderten Einstellungen neu verarbeitet
(Hauptfenster: *Weitere … → Neu transkribieren …* oder
`callrec retranscribe <Ordner>`), entsteht eine **neue Version**: `transcript.v2.md`,
`summary.v2.md` … Die bisherigen Versionen bleiben erhalten, `transcript.md`/`summary.md`
zeigen immer die neueste. In `meta.json` → `versions` steht zu jeder Version, mit welchen
Einstellungen (Modell, Prompt, Glossar, VAD, Korrekturen, Preset, Sprachmodell …) sie erstellt
wurde; `callrec versions <Ordner>` listet sie auf. Das vorherige Whisper-Rohergebnis wird in
`data\archive\` aufbewahrt. Ein reines Neu-Zeichnen nach einer Sprecherzuordnung erzeugt
keine neue Version.

**Sprecherzuordnungen bleiben erhalten:** Beim Neu-Transkribieren bleibt die Sprechertrennung
unverändert, manuelle Zuordnungen gelten weiter. Wird die Sprechertrennung neu berechnet
(`--steps rediarize`), werden manuelle Zuordnungen auf die neuen Sprecher übertragen, wenn
deren Redezeiten überwiegend übereinstimmen; sonst erscheinen sie wieder als „Sprecher N“.


### Geschwindigkeit

Auf einem PC ohne NVIDIA-GPU rechnet Whisper (`large-v3-turbo`, int8) auf dem Prozessor. Dort kostet
fast nur der *Encoder* Zeit (gemessen mit dem Aufbau von large-v3-turbo: etwa 4 s je 30-s-Abschnitt auf
4 Kernen, das Dekodieren 0,6–1,0 s, Wortzeiten 0,1 s). Seit 0.4:

- **Alle Kerne:** CTranslate2 nutzte ohne Vorgabe höchstens 4 Threads. Jetzt rechnen alle physischen
  Kerne, aufgeteilt auf zwei *parallele Spuren* (beide Spuren des Gesprächs werden in Teilen gleichzeitig
  transkribiert; das Modell liegt dabei nur einmal im Speicher). Auf 4 Kernen gemessen: 21–29 % weniger
  Zeit als mit einer Spur und 4 Threads; auf PCs mit 6–8 Kernen deutlich mehr, weil bisher nur 4 genutzt wurden.
- **Ein Prozess je Aufnahme:** Spracherkennung und beide Spuren laden das Modell nur noch einmal; Audio und
  Sprachaktivitätserkennung werden je Spur nur einmal berechnet; die Spracherkennung hört auf, sobald Anfang, Ende und
  Mitte eindeutig die Standardsprache (erster Kandidat) zeigen – deuten Abschnitte auf eine andere Sprache
  (z. B. eine englische Begrüßung), werden wie bisher alle Abschnitte gemessen; eine Spur ohne Sprache wird gar nicht transkribiert.
- **Sprechertrennung im eigenen Prozess** mit niedriger Priorität: Sie blockierte bisher das ganze Programm
  (Fenster, Tray, eine neue Aufnahme) für Minuten. Ab 6 Kernen (oder nach der Messung) läuft sie gleichzeitig
  mit der Transkription.
- **Hörfassung (mix) erst nach dem Transkript**, die Verarbeitung läuft immer mit niedriger Priorität.

**Profile** (*Einstellungen → Transkription → Tempo und Genauigkeit*, je Neu-Transkription wählbar):

| Profil | Einstellungen | Kosten an Qualität |
|---|---|---|
| Schnell | Beam 1, in Stapeln (8), keine Temperatur-Neuversuche, VAD-Mindestpause 1000 ms / Polster 300 ms, bis zu 3 Messabschnitte | etwa 10–20 % schneller als Ausgewogen; etwas mehr Fehler, Wiederholungsschleifen bleiben eher stehen (werden gemeldet) |
| Ausgewogen (Standard) | Beam 2, Neuversuche bei 0,4 und 0,8 (je 3 Kandidaten), VAD 2000/400 ms, Spracherkennung mit vorzeitigem Ende | praktisch wie Genau |
| Genau | Beam 5, alle Neuversuche 0,2 … 1,0 (je 5 Kandidaten), VAD 2000/400 ms, 6 Messabschnitte je Spur | Verhalten bis 0.3 |
| Eigene Einstellungen | die einzelnen Werte (`beam_size`, `temperature_fallback`, `vad_*`, `language_detection_windows`) | – |

Wortzeiten bleiben in allen Profilen an: Sie ordnen jedes Wort der richtigen Stimme zu (und kosten nur
etwa 2 %). Wer vor 0.4 eigene Werte eingestellt hatte, behält sie (Profil „Eigene Einstellungen“);
unveränderte Standardwerte wurden auf „Ausgewogen“ umgestellt.

**Während eines Anrufs** (Teams nutzt das Mikrofon) oder einer Aufnahme: siehe
[Last während eines Calls](#last-während-eines-calls-seit-044) – auf Notebooks pausiert die Verarbeitung
seit 0.4.4 standardmäßig. **Akkubetrieb und Energiesparmodus** drosseln den Prozessor stark; die
Einstellungen weisen darauf hin.

### Last während eines Calls (seit 0.4.4)

Bis 0.4.3 rechnete die Verarbeitung der vorigen Aufnahme während des nächsten Calls mit „halber Kraft“
weiter: eine von zwei Whisper-Spuren (auf 8 Kernen 3 Threads) plus die gleichzeitige Sprechertrennung
(2 Threads, nie gedrosselt), bei der Spracherkennung sogar beide Spuren – also 5–8 Kerne Dauerlast neben
einem Teams-Videocall. Niedrige Priorität hilft dagegen nicht: Prozessor und integrierte Grafik teilen sich
auf Notebooks ein Strom- und Temperaturbudget; wird es ausgeschöpft, takten alle Kerne und die Grafik
herunter – auch die, auf denen Teams läuft. Der Rechner wird heiß, Bild und Ton ruckeln.

**Regel seit 0.4.4** (`processing.during_call = "auto"`, Standard):

| Rechner | während eines Calls oder einer Aufnahme |
|---|---|
| mit Akku (Notebook, Tablet – auch am Netzteil) | **pausieren**: nichts wird gerechnet; weiter, sobald der Call vorbei ist |
| ohne Akku (Desktop-PC) | **Sparmodus**: eine Spur, niedrigste Priorität, Windows-Effizienzmodus (EcoQoS) |

„Call“ heißt: eine Aufnahme läuft, oder die Call-Erkennung sieht Teams am Mikrofon (Abschnitt 7e; ist die
Erkennung aus, zählen nur Aufnahmen). Pausiert wird wirklich: zwischen den Schritten, zwischen zwei
Abschnitten der Spracherkennung, zwischen zwei 30-s-Fenstern der Transkription und mitten in der
Sprechertrennung. Ein pausierter Arbeitsprozess hält das Modell (~1,6 GB) – nach 15 Minuten Pause wird er
beendet (`processing.unload_after_minutes`); nach dem Call geht die Transkription an derselben Stelle weiter
(fertige Teile werden nicht noch einmal transkribiert, `data\asr_checkpoint`). So sammeln sich auch bei
mehreren Calls hintereinander keine wartenden Prozesse an.

Pausiert werden die rechenintensiven Schritte (Transkription, Sprechertrennung und -erkennung, Rekonstruktion)
und die Zusammenfassung durch ein lokales Modell (Ollama/lokaler Server); das Schreiben des Transkripts und eine
Zusammenfassung über die Claude-API laufen auch während eines Calls. Hält allein die Call-Erkennung die Pause
(keine Aufnahme) länger als 2 Stunden – etwa weil Teams das Mikrofon nach einem Call offen hält –, rechnet die
Verarbeitung im Sparmodus weiter, damit keine Aufnahme dauerhaft liegen bleibt.

Im Hauptfenster steht dann „Verarbeitung pausiert, solange ein Call läuft“; **„Trotzdem jetzt
verarbeiten“** (dort und im Tray-Menü) hebt die Pause für den laufenden Call auf. Andere Einstellungen:
`pause` (immer anhalten), `gentle` (Sparmodus), `reduce` (wie bis 0.4.3). Wer `reduce` nie bewusst gewählt
hat (alter Standardwert in der config.toml), bekommt `auto`.

Außerdem kostet die Aufnahme selbst seit 0.4.4 deutlich weniger:

| Was läuft während eines Calls | Intervall | vorher (0.4.3) | jetzt (0.4.4) |
|---|---|---|---|
| Transkription/Sprechertrennung des vorigen Calls (Notebook) | dauernd | 5–8 Kerne Dauerlast | pausiert (0 %) |
| Gerätewahl: alle Geräte und Teams-Sitzungen lesen | 2 s | 1800 vollständige Abfragen/h, je eine Prozessliste | ~650–1000/h (2 s nach Änderungen und wenn die Gegenseite gerade still wird, sonst 5–10 s) + kurze Abfragen (nur Geräte-IDs) |
| Aufnahme-Ende: Teams-Mikrofon prüfen | 3 s | eigene Abfrage + Prozessliste | nutzt die Abfrage der Gerätewahl |
| Prozessliste der Anruf-App (psutil) | 2 s + 3 s | ~3000 Listen/h | ~60/h (Windows: ein Toolhelp-Aufruf) |
| Gerätenamen (Eigenschaftsspeicher) | je Abfrage und Gerät | jedes Mal | einmal je Gerät |
| Live-Zustand an das Hauptfenster | 250 ms | auch minimiert/verdeckt | 4×/s nur sichtbar, sonst nicht |
| Live-Zustand an die Aufnahme-Anzeige | 250 ms + eigene Abfrage 1 s | 5×/s, dazu Größe/Topmost (Win32) jedes Mal | 1×/s, Win32 nur bei Änderung |
| pulsierender roter Punkt, Pegel-Animation | 60 Bilder/s | dauernd (Hauptfenster und Anzeige) | statisch, Pegel ohne Layout |
| Aufnahme (Schreiben, Pegel, Lücken, soxr) | je Puffer | ~10 CPU-s je Stunde | unverändert |

**Selbst messen** – während eines Calls, ohne weitere Werkzeuge:

```powershell
.venv\Scripts\python -m callrec perf --seconds 60
```

oder *Einrichtung → Audio-Diagnose → „Last messen (20 s)“*. Ausgegeben werden die CPU-Last je
CallRecorder-Prozess (App, WebView2 nach Art, jeder Arbeitsprozess mit Threads), die größten anderen
Prozesse, ob die Verarbeitung läuft oder pausiert (und warum), Akku/Energiesparmodus, die Schleifen der App
pro Stunde und ein Ergebnis in einem Satz, z. B. „Hauptlast: Transkriptions-Arbeitsprozess mit 4 Threads“
oder „CallRecorder verursacht wenig Last; Hauptlast außerhalb: ms-teams.exe“. Die Messung selbst kostet
etwa zwei Prozesslisten. Im Task-Manager heißen App und Arbeitsprozesse beide „Python“; unterscheiden lassen
sie sich auf der Registerkarte *Details* (Spalte „Befehlszeile“ einblenden: `-m callrec.asr.worker` =
Transkription, `-m callrec.speakers.worker` = Sprechertrennung) – die PIDs stehen auch in `callrec perf`.

**Messen:** *Einstellungen → Transkription → Geschwindigkeit messen* oder `callrec benchmark`. Ein 90-s-Ausschnitt
der neuesten Aufnahme (die Stelle mit der meisten Sprache) läuft durch die Thread-Aufteilungen und Profile;
gemessen wird auch die Sprechertrennung. Das Ergebnis (`benchmark.json`, ohne Inhalte) bestimmt bei
automatischen Einstellungen die Aufteilung und ob die Sprechertrennung gleichzeitig läuft. Jede Aufnahme
speichert die Zeiten je Schritt (`meta.json` → `processing.timings`); die Details zeigen
„Verarbeitung: 6 min 40 s für 38 min Gespräch (…)“, und die Statusanzeige schätzt die Restzeit aus den
letzten Aufnahmen auf diesem PC.

**Modelle auf der CPU:** `large-v3-turbo` ist die beste Wahl. `small` ist nur etwa 1,5–2× schneller, macht
aber deutlich mehr Fehler; `medium` ist auf der CPU nicht schneller als turbo. `distil-large-v3(.5)` ist nur
für Englisch trainiert und hat denselben großen Encoder – nicht angeboten.

**Grafikchip von AMD (Radeon):** CTranslate2 (die Rechenbibliothek von faster-whisper) kennt nur CPU und
CUDA (NVIDIA; ROCm nur in eigenen Linux-Builds) – kein Vulkan, kein DirectML. Ein integrierter Radeon-Chip
lässt sich damit nicht nutzen; das ginge nur über eine zweite Spracherkennung (z. B. whisper.cpp mit Vulkan).


### Rückstand begrenzen (seit 0.5)

Seit 0.4.4 pausiert die Verarbeitung auf Notebooks während jedes Calls. An Tagen voller Calls, nach denen
der Deckel sofort zugeklappt wird, warteten Aufnahmen so bis zu einigen Tagen (Wochensimulation:
`python -m tests.weeksim`). Seit 0.5 gilt zusätzlich eine **Rückstandsgrenze**
(`processing.backlog_max_wait_hours`, Standard **12 Stunden**, `0` = aus; *Einstellungen → Transkription*):

- Wartet die **älteste** noch nicht verarbeitete Aufnahme länger als die Grenze (gezählt ab dem Ende der
  Aufnahme; eine Neu-Transkription ab dem Auftrag), rechnet die Verarbeitung bei `auto` auch **während eines
  Calls im Sparmodus** weiter – älteste zuerst –, bis die nächste wartende Aufnahme wieder unter der Grenze
  liegt; danach pausiert sie wieder.
- **Sparmodus**, so leicht wie möglich: eine Spur, niedrigste Priorität, Windows-Effizienzmodus (EcoQoS) und
  im Mittel höchstens **2 Threads** (Ryzen 7 7735U: zwei Kerne bei Effizienztakt sind grob 3–5 W, etwa ein
  Sechstel des gemeinsamen Budgets von Prozessor und Grafik; sechs Kerne bleiben für Teams). Ein
  Arbeitsprozess, der vor dem Call mit mehr Threads gestartet wurde, rechnet nur einen Teil jeder Minute
  (bei 4 Threads 30 von 60 s, bei 8 Threads 15 s) – im Mittel wieder zwei Kerne.
- Ohne Call und am Netzteil wird wie bisher mit voller Kraft abgearbeitet; ein zugeklappter Deckel
  (Standby) hält alles an – dagegen hilft keine Grenze.
- **„Anhalten“** (`pause`) bleibt für alle, die während Calls nie rechnen lassen wollen: dann gilt nur der
  Hinweis.
- **Hinweis:** Übersicht (Karte „In Arbeit“), klassisches Hauptfenster (Verarbeitung) und Tray zeigen ab
  einer Stunde Wartezeit „3 Aufnahmen warten, die älteste seit 14 h“, während eines Calls mit
  **„Jetzt verarbeiten“** (volle Kraft nur für diesen Call). Ist die Grenze überschritten, kommt einmal am
  Tag eine Benachrichtigung.
- **Automatisches Löschen:** Eine Aufnahme, deren Löschfrist (`retention.max_age_days`, Standard 7 Tage ab
  Beginn) in weniger als **2 Tagen** erreicht ist, wird **vorgezogen** und auch während eines Calls
  verarbeitet – in jeder Einstellung, auch bei „Anhalten“, mit einer Spur (wie „halbe Kraft“). Sonst würde
  ihr Transkript direkt nach einer späten Verarbeitung wieder gelöscht. Aufnahmen mit „Behalten“ sind
  davon nicht betroffen.

Wochensimulation (je 20 Wochen, Ryzen 7 7735U: Transkription ~0,3 × Gesprächsdauer; Verzögerung = Ende der
Aufnahme bis fertig; „wach“ = ohne die Zeit mit zugeklapptem Deckel, also über Wochenenden hinweg):

| Woche | 0.4.4: schlechteste / Median | 0.5 (Grenze 12 h): schlechteste / Median | unverarbeitet bis zur Löschfrist |
|---|---|---|---|
| normale Abende | 70,8 h (wach 12,9 h) / 3,5 h | 68,1 h (wach 8,3 h) / 3,1 h | 0 / 0 |
| Deckel direkt nach dem letzten Call zu | 112,4 h (wach 20,6 h) / 23,9 h | 87,3 h (wach 10,1 h) / 18,2 h | 0 / 0 |
| dazu Teams hält ab Mittwoch das Mikrofon | 137,6 h (wach 30,7 h) / 84,8 h | 71,7 h (wach 9,4 h) / 21,0 h | 0 / 0 |
| zwei Wochen, Deckel sofort zu, Teams hält das Mikrofon, „Anhalten“ | 308,2 h / 190,0 h, 537 nie fertig | 167,1 h / 119,7 h | **1559 → 0** |
| zwei Wochen, Deckel sofort zu, PC halb so schnell, „Anhalten“ | 260,7 h / 127,8 h | 164,2 h / 119,5 h | **371 → 0** |

Der Preis: in der Woche „Deckel sofort zu“ etwa 11 Stunden Sparmodus während Calls (0.4.4: 0). Die längsten
Verzögerungen bleiben Freitag → Montag (Wochenende mit zugeklapptem Deckel).

### Versuch: Transcribe 2 Nano (seit 0.5)

Cohere hat am 7. Dezember 2026 zwei offene Spracherkennungsmodelle veröffentlicht: *Transcribe 2* (~2 Mrd.
Parameter) und *Transcribe 2 Nano* (~0,45 Mrd.), Apache 2.0, 14 Sprachen (darunter Deutsch und Englisch),
Wort-Zeitstempel, ohne Sprechertrennung. CallRecorder kann **Nano als Versuch** neben Whisper nutzen.
**Whisper bleibt der Standard**; Nano wird nie automatisch gewählt.

**Wie es läuft:** über Hugging Face Transformers 5.27.1 (Modell `cohere_asr_v2`) auf PyTorch 2.15 (CPU) mit
torchaudio 2.11.1 für die Wort-Zeitstempel – der einzige vom Hersteller unterstützte Weg ohne GPU (eine
ONNX-Fassung für sherpa-onnx war bei Erscheinen nur ein offener Vorschlag, ohne Wort-Zeitstempel). Alles
um die Erkennung herum bleibt wie bei Whisper: Sprachaktivitätserkennung, Teile und Fortschritt, Pause und
Sparmodus während eines Calls, Fortsetzen nach dem Beenden, Sprecherzuordnung, Wiederholungsprüfung,
Versionen. Nano rechnet mit einer Spur und allen Threads; die Gewichte werden als float32 geladen (~1,8 GB
Arbeitsspeicher; die veröffentlichten bfloat16-Gewichte wären auf diesem Prozessor langsam).

**Einrichten:** *Einstellungen → Transkription → „Versuch: Transcribe 2 Nano einrichten …“* (oder
`callrec asr install nano`). Vorher steht, was geladen wird:

- Python-Pakete, fest gepinnt in `requirements-nano.txt`: **etwa 150 MB Download, 570 MB auf der
  Festplatte** (torch 2.15.0: 121 MB, transformers 5.27.1: 13 MB, sympy 6 MB, kernels 2,5 MB, networkx 2 MB,
  sentencepiece 1,6 MB und 16 kleine Pakete) von pypi.org/files.pythonhosted.org. Es werden nur Pakete
  **hinzugefügt** – vorher prüft `pip install --dry-run`, dass kein vorhandenes Paket verändert würde.
  Geprüft mit `pip download --platform win_amd64 --python-version 3.12` und `3.13`.
- Das Modell `CohereLabs/cohere-transcribe-2.0-nano` zum festen Stand `5c711e69110b…` (**etwa 0,92 GB**)
  von huggingface.co, mit Fortschritt wie beim Whisper-Modell. Größe und Prüfsumme der Modelldatei und der
  Tokenizer stehen im Programm fest; alle Dateien werden zusätzlich gegen die Angaben von Hugging Face
  geprüft und ihre Prüfsummen beim ersten Download festgehalten.
- Danach der **Selbsttest**: Modell laden, die zwei deutschen und zwei englischen Beispielsätze aus dem
  Modell-Repository transkribieren, prüfen, dass jedes Wort einen Zeitstempel hat (geordnet, im Ausschnitt),
  mit Whisper vergleichen (mindestens 60 % gleiche Wörter) und den Weg der App einmal ganz durchlaufen
  (Abschnitte mit Pausen, ein langer Abschnitt über 30 s). Erst dann ist Nano auswählbar.

Schlägt ein Schritt fehl, werden die hinzugefügten Pakete wieder deinstalliert und das Modell gelöscht – die
Installation ist wie vorher (der Grund steht in den Einstellungen und in `logs\nano.log`).
**„Versuch entfernen“** (`callrec asr remove nano`) deinstalliert nur die Pakete, die der Versuch
hinzugefügt hat (nie eines, das CallRecorder selbst braucht), löscht das Modell und stellt die Erkennung
wieder auf Whisper. Vorhandene Transkript-Versionen bleiben.

**Benutzen:** *Einstellungen → Transkription → Erkennung → „Transcribe 2 Nano (Versuch)“* für neue
Aufnahmen, oder für eine einzelne Aufnahme *Weitere … → „Mit Nano neu transkribieren (als neue Version)“*
bzw. im Dialog „Neu transkribieren“ unter *Erkennung* (`callrec retranscribe ORDNER --engine nano`). Die
bisherige Version bleibt; im Versionswechsler lassen sich beide Fassungen eines ganzen Gesprächs vergleichen.
Die Kopfzeile des Transkripts nennt die Erkennung.

- **Sprache:** Es gilt die Entscheidung der App (Whisper misst wie bisher an mehreren Stellen beider Spuren,
  Deutsch als Vorgabe, Kandidaten de/en – in einem eigenen Prozess, weil Whisper und PyTorch je eine eigene
  OpenMP-Bibliothek mitbringen und nicht im selben Prozess rechnen sollen). Nano bekommt die Sprache fest
  vorgegeben. Nanos eigene Erkennung wird nicht genutzt: sie
  meldet die erkannte Sprache nicht und ist laut Hersteller bei kurzen Abschnitten etwas ungenauer; Nano
  ist bei Sprachwechseln mitten im Satz schwächer.
- **Glossar und Zusatzkontext wirken bei Nano nicht** – das Modell hat dafür keinen dokumentierten
  Mechanismus. Die **Korrekturliste** gilt weiter.
- **Wortgetreu:** Nano läuft im Modus „verbatim“ (Füllwörter und Wiederholungen bleiben), nicht „clean“.
- **Sicherheitsnetz:** Ein Fehler beim Laden oder Rechnen, kein einziges Wort bei einer Spur mit Sprache, viel
  zu wenige Wörter (unter 25 je Minute Sprache) oder fehlende Wort-Zeitstempel (mehr als 5 % der Wörter) –
  dann transkribiert **Whisper** die Aufnahme automatisch; die Meldung sagt es, und `meta.json`
  (`processing.transcription.engine`) hält fest, welche Erkennung angefragt war und welche das Ergebnis lieferte.

**Vergleichen – der eigentliche Zweck des Versuchs:** *Einstellungen → Transkription → „Whisper und Nano
vergleichen …“* (oder `callrec benchmark --engines`, mit `--show-differences` die Stellen nebeneinander).
Ausschnitte (60 s, die sprachreichste Stelle) beider Spuren der zwei neuesten Aufnahmen und – wenn eine der
letzten 30 Aufnahmen englisch war – der neuesten englischen laufen durch beide Erkennungen, jede in einem
eigenen Prozess: Whisper mit der eingestellten bzw. gemessenen Thread-Aufteilung, Nano mit 4, 6 und 8
Threads gemessen und der schnellsten. Ergebnis: Echtzeitfaktor je Erkennung, höchster Speicherbedarf,
erkannte Sprache, gleiche Wörter, Wiederholungen und leere Ausschnitte – zusammengefasst in einem Satz, z. B.
„Nano ist auf diesem PC 6,2-mal schneller; 93 % gleiche Wörter; Abweichungen vor allem bei Namen und
großgeschriebenen Wörtern.“ Die abweichenden Stellen stehen nebeneinander (Kontext | Whisper | Nano) **nur
auf dem Bildschirm**; in `benchmark.json` und im Protokoll stehen nur Zahlen. Übernommen wird nichts
automatisch.

So liest man den Vergleich: Der Echtzeitfaktor ist Rechenzeit ÷ Länge des Ausschnitts (kleiner = schneller).
„Gleiche Wörter“ zählt Wörter ohne Groß-/Kleinschreibung und Satzzeichen in derselben Reihenfolge; welche
Fassung bei einer Abweichung stimmt, zeigt nur das Nachhören – Whisper ist dabei nicht die Wahrheit. Die
Kategorien (Zahlen, Füllwörter, großgeschriebene Wörter – im Deutschen Namen *und* Substantive –, kurze
Wörter) geben einen Hinweis, wo die Unterschiede liegen.

**Nicht geprüft** (das Modell konnte bei der Entwicklung nicht ausgeführt werden; der Selbsttest prüft genau
diese Annahmen, und zur Laufzeit fällt alles Unplausible auf Whisper zurück): dass die Transformers-Aufrufe
mit diesen Modelldateien so arbeiten wie im Quelltext von 5.27.1 beschrieben, dass torchaudio 2.11.1 mit
PyTorch 2.15 unter Windows lädt, dass PyTorch und die von faster-whisper (nur für Audio und
Sprachaktivitätserkennung) mitgeladene CTranslate2-Bibliothek im Nano-Prozess nur eine OpenMP-Laufzeit nutzen, die Geschwindigkeit und der Speicherbedarf auf dem Ryzen 7 7735U, die
Erkennungsqualität bei Teams-Audio, und dass der feste Modellstand der aktuelle von Cohere ist (übernommen aus
einer unabhängigen Implementierung, beim Download gegen Hugging Face geprüft).

---

## 10. Zusammenfassung an SharePoint übergeben

> **Bewusste Ausnahme von „nur lokal“.** Dieser Schritt überträgt Daten vom Rechner nach
> Microsoft 365. Er geschieht **nur auf Ihren Klick** und überträgt **ausschließlich die
> Zusammenfassung** – nie Transkript, Audio, Stimmprofile, Sprecherdaten oder `meta.json`.

Zweck: Ihr Claude-Assistent (oder jede andere Anwendung) kann die Zusammenfassungen über den
Microsoft-365-Connector in SharePoint lesen.

Übergeben wird **eine Markdown-Datei**, benannt wie die Aufnahme
(`2026-11-19_1400_Projekt-Jour-fixe.md`), mit einem YAML-Block am Anfang, kurzem Kopf (Titel,
Datum/Uhrzeit, Teilnehmende – Namen, E-Mails nur bei `include_participant_emails = true` –, falls
vorhanden die noch nicht bestätigten automatischen Sprechernamen aus dem Kopf von `summary.md`,
Hinweis auf die bestätigte Einwilligung, Version und Modell) und dem Inhalt von `summary.md`.
Der YAML-Block dient einem Assistenten zum Erkennen und Zusammenführen von Gesprächen (gleiche
`recording_id` = dasselbe Gespräch, höhere `summary_version` = neuere Fassung):

```yaml
---
callrec_summary: 1
recording_id: "2026-11-19_1400_Projekt-Jour-fixe"
title: "Projekt Jour fixe"
date: "2026-11-19"
start_time: "14:00"
started_at: "2026-11-19T14:00:00+01:00"
duration_min: 47
participants:
  - "Anna Beispiel"
summary_provider: "anthropic"
summary_model: "claude-opus-5-5"
summary_version: 2
---
``` Technisch kann
die Übergabefunktion nur ein „Zusammenfassungs-Dokument“ annehmen, das ausschließlich aus
`summary.md` gebaut wird; das ist durch Tests abgesichert. Übertragen wird genau die Fassung,
die die Vorschau zeigt – hat sich die Zusammenfassung inzwischen geändert (z. B. weil eine
Neuerstellung fertig wurde), bricht die Übergabe ab. Achtung: Die Zusammenfassung ist ein Text
des Sprachmodells und kann einzelne Aussagen wörtlich zitieren – deshalb die Vorschau lesen.

**In der Kette nach der Aufnahme** (Abschnitt 7c) läuft die Übergabe ohne Vorschau, weil Sie sie dort
für genau diese Aufnahme angehakt haben; übergeben wird auch dann nur die Zusammenfassung.

**Auslösen:** im Hauptfenster die Aufnahme wählen → **„An SharePoint übergeben …“**,
Tray-Menü **„Letzte Aufnahme: Zusammenfassung an SharePoint übergeben …“**, Schaltfläche im
Sprecher-Zuordnungsdialog oder `callrec handoff <Ordner>`. Das Hauptfenster zeigt je Aufnahme, wann und
wohin zuletzt übergeben wurde und ob sich die Zusammenfassung seitdem geändert hat (Spalte
*SharePoint* „geändert“, Filter „Seit der Übergabe geändert“). Ist noch kein Übergabeordner
eingestellt, bietet CallRecorder an, die Einstellungen zu öffnen. Es erscheint
immer eine Vorschau der Datei; erst „An SharePoint übergeben“ (bzw. Eingabe von `ja`) startet
die Übertragung. Wurde die Zusammenfassung neu erstellt, kann sie erneut übergeben werden –
die Datei in SharePoint wird dann ersetzt. Jede Übergabe (Zeit, Ziel, Version, Prüfsumme)
wird in `meta.json` unter `handoffs` vermerkt.

**Verfahren (Einstellungen → SharePoint):**

1. **`folder` (Standard, empfohlen):** Die Datei wird in einen lokalen Ordner kopiert, den
   OneDrive mit einer SharePoint-Bibliothek synchronisiert. Einrichtung: In SharePoint die
   Bibliothek/den Ordner öffnen → **Synchronisieren** → im Explorer erscheint z. B. `C:\Users\<Sie>\Firma\Team - Dokumente\Protokolle`.
   Diesen Pfad als *OneDrive-synchronisierter Ordner* eintragen. Keine zusätzliche
   App-Berechtigung nötig. (Den **Aufnahme**ordner bitte weiterhin nicht in OneDrive legen.)
2. **`graph`:** direkter Upload über Microsoft Graph – siehe Abschnitt 5 „Optional:
   Berechtigung für den direkten SharePoint-Upload“. Beim ersten Upload öffnet sich einmalig
   der Browser für die zusätzliche Zustimmung.

---

## 11. Ergebnisse einer Aufnahme

```
%USERPROFILE%\Anrufaufnahmen\2026-11-19_1400_Projekt-Jour-fixe\
├── audio\
│   ├── mic.flac          Ihre Spur
│   ├── remote.flac       Gegenseite (Loopback)
│   └── mix.flac          beide Spuren gemischt (zum Anhören)
├── transcript.md         Transkript mit Namen und Zeitstempeln (neueste Version)
├── transcript.v1.md …    alle Versionen (Abschnitt 9)
├── summary.md            Kurzfassung, Entscheidungen, Aufgaben, Projektstand, offene Fragen, nächste Termine
├── summary.v1.md …       alle Versionen
├── meta.json             Termin, Teilnehmende, Einwilligung, Geräte, Ende der Aufnahme (recording.stop), Modelle, Versionen mit Einstellungen, Übergaben, Verarbeitungskette
└── data\                 Zwischenergebnisse für die Nachbearbeitung
    ├── asr_mic.json / asr_remote.json   Whisper-Ergebnis mit Wort-Zeitstempeln
    ├── diarization.json                 Sprecherabschnitte der Gegenseite
    ├── speakers.json                    Zuordnung Sprecher → Name
    ├── utterances.json                  zusammengeführte Äußerungen
    ├── language_detect.json             gemessene Sprachwahrscheinlichkeiten je Spur und Abschnitt
    ├── archive\                         frühere Whisper-Ergebnisse
    └── speaker_embeddings.npz           Stimm-Embeddings dieses Gesprächs (biometrisch!)
```

Während der Aufnahme liegen dort `audio\mic.part.wav` und `audio\remote.part.wav`; sie
werden nach erfolgreicher Umwandlung gelöscht (`audio.keep_wav = true` behält sie).

### 11a. Löschen und automatisches Löschen

**Von Hand:** in der Aufnahme **„Löschen …“** (Knopf), im Menü *Weitere …*, per **Entf** in der Liste
oder per Rechtsklick auf eine Zeile. Mehrere Aufnahmen: **Strg+Klick** bzw. **Umschalt+Klick** und
**„Auswahl löschen …“**. Zur Wahl stehen:

- **Aufnahme vollständig löschen** – der ganze Ordner (Audio, Transkript, Zusammenfassung, Sprecherdaten);
  in den Windows-Papierkorb, wo es keinen gibt endgültig,
- **Audio und Transkript löschen (Zusammenfassung bleibt)** – Audio, alle Transkript-Versionen und alles,
  woraus sich das Gespräch rekonstruieren ließe (Whisper-Ergebnisse, Sprechertrennung, Sprecherdaten,
  Stimmmerkmale dieses Gesprächs, also der ganze Ordner `data\`). Es bleiben `summary.md` mit ihren
  Versionen und ein verkleinertes `meta.json` (Titel, Datum, Dauer, Teilnehmende, Start-/Einwilligungsvermerk,
  Modell der Zusammenfassung, Übergaben und ein Vermerk `retention`, was wann gelöscht wurde). Die Aufnahme
  heißt dann „Nur Zusammenfassung (Audio und Transkript gelöscht am …)“; die Zusammenfassung bleibt lesbar
  und übergebbar, alles, was Audio oder Transkript braucht, ist gesperrt,
- **Nur Audio löschen** – spart den meisten Platz; Transkript und Zusammenfassung bleiben, neu
  transkribieren und Hörproben sind danach nicht mehr möglich („Audio gelöscht“).

Die Teil-Löschungen sind **endgültig**. Jede Löschung wird vorher mit Nennung dessen bestätigt, was
verschwindet; während einer Aufnahme oder Verarbeitung ist Löschen gesperrt, und gelöscht wird nur
innerhalb des Aufnahmeordners. **An SharePoint übergebene Zusammenfassungen löscht CallRecorder nie.**

**Automatisch (`[retention]`, Standard: an):** Nach **7 Tagen** (ab Beginn der Aufnahme) werden **Audio und
Transkript endgültig gelöscht; die Zusammenfassung bleibt**. Einstellbar unter *Einstellungen → Löschen*
(nie per Preset): Alter, Umfang (`audio_transcript`, `recording` = alles, `audio` = nur Audio) und Art
(`permanent` oder `recycle_bin`). **Endgültig heißt: nicht rückgängig zu machen.** Es ist gewöhnliches
Löschen, kein sicheres Überschreiben – auf SSDs, in Sicherungen oder synchronisierten Ordnern können Reste
bleiben (der Aufnahmeordner liegt standardmäßig nicht in OneDrive).

- **Vorankündigung:** Übersicht und Aufnahmeliste zeigen „wird in 2 Tagen gelöscht“ und „N Aufnahmen
  werden in den nächsten 24 h gelöscht“ mit **„Behalten“** und **„Jetzt löschen …“**; fehlt einer solchen
  Aufnahme die Zusammenfassung (oder sind Sprecher offen), steht „Zusammenfassung fehlt – vor dem Löschen
  erstellen?“ dabei. Einmal am Tag erscheint eine Benachrichtigung, wenn etwas fällig ist.
- **„Behalten“** (Rechtsklick, *Weitere …* oder in der Vorankündigung) nimmt eine Aufnahme dauerhaft aus.
- **Nie gelöscht** werden laufende, wartende oder gerade verarbeitete Aufnahmen und solche mitten in der
  Verarbeitungskette. Eine nie fertig verarbeitete oder fehlgeschlagene Aufnahme wird erst gelöscht, nachdem
  sie mindestens 24 h als „wird gelöscht“ zu sehen war.
- **Erstes Einschalten:** Sind beim Update schon Aufnahmen älter als die Grenze, wird nichts sofort
  gelöscht, sondern einmal gefragt: „Wie eingestellt löschen“, „Diese behalten (anpinnen)“ oder
  „Automatisches Löschen ausschalten“.
- **Falsche Systemuhr:** Ist eine Aufnahme in der Zukunft datiert, wird nicht gelöscht; würde ein Lauf mehr
  als die Hälfte der Aufnahmen löschen (`max_share_per_run`), wird gefragt.
- Der Lauf geschieht beim Start und danach täglich im Hintergrund über denselben Weg wie das Löschen von
  Hand. Das **Löschprotokoll** `%LOCALAPPDATA%\CallRecorder\retention.log` (was, wann, warum – kein Inhalt)
  steht auch unter *Einstellungen → Löschen*.
- Stimmprofile werden nicht gelöscht; sie behalten, was sie gelernt haben („Gelernt aus“ zeigt die
  Aufnahme dann als gelöscht bzw. „nur noch Zusammenfassung“).
- Kommandozeile: `callrec retention status`, `callrec retention run [--yes]`, `callrec retention pin <Ordner>`,
  `callrec retention unpin <Ordner>`.

---

## 12. Kommandozeile

Alle Befehle mit `.venv\Scripts\python -m callrec …` (bzw. `callrec …` in der aktivierten
Umgebung):

| Befehl | Zweck |
|---|---|
| `tray [--minimized] [--ui web\|classic [--once]]` (oder ohne Argument) | Hauptfenster und Tray-Symbol starten; `--minimized` nur im Infobereich (so startet der Autostart); `--ui` wählt die Oberfläche und merkt sie (Abschnitt 7d), mit `--once` nur für diesen Start |
| `record [--title T] [--participants "A <a@x>; B"] [--ics F] [--no-calendar] [--no-process]` | Aufnahme in der Konsole (Einwilligung durch Eintippen von `ja` im Konsolenfenster; umgeleitete Eingabe wird nicht akzeptiert) |
| `process <Ordner> [--steps …] [--model M] [--device cuda\|cpu] [--language de\|en\|auto] [--preset P]` | (Neu-)Verarbeitung; Schritte: `finalize,transcribe,diarize,identify,render,summarize` oder Presets `all`, `retranscribe`, `rediarize`, `resummarize`, `render` |
| `retranscribe <Ordner> [--preset P] [--language en\|de\|auto] [--profile schnell\|ausgewogen\|genau] [--engine whisper\|nano]` | mit aktuellen Einstellungen neu transkribieren (neue Version, alte bleibt); `--language` erzwingt die Sprache für diesen Lauf (`auto` = neu erkennen), `--profile` Tempo/Genauigkeit, `--engine nano` mit dem Versuch Transcribe 2 Nano |
| `benchmark [--seconds S] [--folder F] [--no-diarization] [--show]` | Transkriptionsgeschwindigkeit dieses PCs messen (Profile, Thread-Aufteilung, Sprechertrennung) und die schnellste Aufteilung übernehmen; `--show` zeigt die letzte Messung (Abschnitt 9, „Geschwindigkeit“) |
| `benchmark --engines [--show-differences] [--seconds S] [--folder "A;B"]` | Whisper und Transcribe 2 Nano auf Ausschnitten eigener Aufnahmen vergleichen; `--show-differences` zeigt die abweichenden Stellen nebeneinander (nur in der Konsole) |
| `asr status \| install \| selftest \| remove [nano] [--yes]` | Versuch Transcribe 2 Nano: Stand anzeigen, einrichten (zeigt vorher, was geladen wird), Selbsttest wiederholen, entfernen |
| `versions <Ordner>` | Versionen von Transkript und Zusammenfassung mit Einstellungen |
| `handoff <Ordner> [--yes]` | **nur** die Zusammenfassung an SharePoint übergeben (mit Vorschau/Rückfrage) |
| `llm models \| version \| pull [Modell]` | Sprachmodelle anzeigen, Ollama-Version, Modell laden/aktualisieren |
| `preset list \| save <Name> \| show <Name>` | Presets verwalten |
| `summarize <Ordner> [--confirm-anthropic]` | Zusammenfassung neu erstellen (Fortschritt mit verstrichener Zeit); `--confirm-anthropic`: ältere Aufnahme nachträglich für Claude freigeben |
| `anthropic set-key \| delete-key \| status \| test \| enable \| disable [--model M]` | Claude (Anthropic-API) einrichten, Abschnitt 6a |
| `gpu [--recheck]` | ob eine NVIDIA-GPU nutzbar ist und welches Gerät/Modell die Transkription verwendet |
| `repair <Ordner>` | unterbrochene Aufnahme reparieren und Audio abschließen |
| `speakers <Ordner>` | erkannte Sprecher anzeigen |
| `speakers report [--last N] [--names] [--out DATEI]` | Auswertung der Sprechererkennung über die letzten N Aufnahmen (Standard 50): Gründe für Rückfragen, Teilnehmerzahlen, Zweiergespräche, Statistik je Kontakt, als „eigene Stimme“ ausgeblendete Stimmen, Vergleich alte/neue Regeln; schreibt eine anonymisierte JSON-Datei nach `%LOCALAPPDATA%\CallRecorder\diagnostics` (`--names`: mit Namen) |
| `speakers rebind --from JJJJ-MM-TT --to JJJJ-MM-TT [--apply]` | Termine neu zuordnen und Sprecher neu erkennen: findet Aufnahmen mit veraltetem Termin (falscher Tag), zeigt die Änderungen; `--apply` sichert vorher und wendet sie an. Von Hand eingetragene Teilnehmende bleiben; selbst zugeordnete Termine („Termin zuordnen“) und durch die Aufbewahrung bereits reduzierte Aufnahmen bleiben unverändert |
| `assign <Ordner> S1="Anna Beispiel" S2="Bernd" [--no-profile] [--resummarize]` | Sprecher zuordnen (ohne Dialog) |
| `review <Ordner>` | Zuordnungsdialog öffnen |
| `profiles list \| delete <Name/E-Mail/ID> \| delete-all` | Stimmprofile verwalten |
| `purge-voiceprints <Ordner> \| --all` | Stimm-Embeddings in Aufnahmeordnern löschen |
| `login`, `logout`, `whoami` | Microsoft-Anmeldung |
| `event [--ics F] [--debug]` | zeigt den Termin, der jetzt gewählt würde; `--debug`: Kalender-Diagnose – Anmeldestatus, Ablauf des Zugriffstokens (ohne Geheimnisse), letzter erfolgreicher und letzter fehlgeschlagener Abruf mit Grund, verwendeter Tag/Zeitraum, Zahl der Termine, dann ein Abruf jetzt |
| `devices` | Audiogeräte und aktuelle Auswahl (initialisiert PortAudio = vollständiger Gerätetest) |
| `perf [--seconds S] [--json]` | CPU-Last während eines Calls messen: CallRecorder-Prozesse (App, WebView2, Arbeitsprozesse mit Threads), größte andere Prozesse, Verarbeitung läuft/pausiert, Strom, Ergebnis in einem Satz (Abschnitt 9, „Last während eines Calls“) |
| `audio-status [--live] [--json] [--forget-endpoints]` | Was die laufende App an Audiogeräten hält und abfragt (Modus, abgefragtes Gerät, Anzahl Abfragen, letzte Ergebnisse/Fehler, letztes Aufwachen, Arbeitsprozesse); `--live` listet zusätzlich alle Audiogeräte und Sitzungen (nur lesend); `--forget-endpoints` vergisst gemerkte Teams-Geräte (Abschnitt 7e) |
| `models [download] [--whisper] [--model M]` | Modelle vorab laden; Whisper mit Fortschritt, Abbruch mit Strg+C, erneuter Aufruf setzt fort. „Fertig.“ erscheint nur, wenn das Modell danach vollständig und offline ladbar ist – sonst Fehlermeldung und Exit-Code ≠ 0 |
| `models list` | installierte Whisper-Modelle mit Größe, Vollständigkeit und Resten abgebrochener Downloads; `*` = wird verwendet |
| `models remove <Name> [--yes]` | ein Whisper-Modell löschen (z. B. `large-v3`, wenn nur noch `large-v3-turbo` genutzt wird) |
| `list` | Aufnahmen mit Stand je Schritt (wie die Liste im Hauptfenster) |
| `config path \| check \| files` | Konfigurationsdatei anzeigen/prüfen; `files` legt Glossar, Korrekturliste und Vorlagen an |

---

## 13. Konfiguration

Datei: `%APPDATA%\CallRecorder\config.toml` (wird beim ersten Start mit Kommentaren angelegt).
Wichtige Einstellungen:

| Schlüssel | Standard | Bedeutung |
|---|---|---|
| `general.user_name` | leer | Ihr Name im Transkript (leer = aus Microsoft-Konto) |
| `general.recordings_dir` | leer | Ablage (leer = `%USERPROFILE%\Anrufaufnahmen`; bitte nicht in OneDrive) |
| `audio.mic_device` | `auto` | `auto` = Gerät, das Teams gerade nutzt, sonst Windows-Standard für Kommunikation; oder (Teil des) Gerätenamens |
| `audio.loopback_device` | `auto` | dasselbe für das Ausgabegerät: wo Teams gerade **ausgibt** (Abschnitt 7f) |
| `audio.follow_call_app` | `true` | während der Aufnahme dem Gerätewechsel der Anruf-App folgen (nur Geräte auf `auto`) |
| `audio.remote_silence_alert_s` / `audio.alert_sound` | `25` / `false` | Warnung „Gegenseite wird nicht aufgenommen“ nach so vielen Sekunden Stille trotz laufendem Call; optional mit Signalton |
| `audio.format` | `flac` | `flac` oder `opus` |
| `transcription.model` | `auto` | `auto` = `large-v3` mit NVIDIA-GPU, sonst `large-v3-turbo`; oder fest z. B. `large-v3`, `medium` |
| `transcription.device` | `auto` | `auto` (NVIDIA-GPU nur wenn nutzbar, sonst direkt CPU), `cuda` (mit CPU-Rückfall) oder `cpu` |
| `transcription.language` | `auto` | je Aufnahme erkennen; `de`, `en` … erzwingt die Sprache (Abschnitt 9, „Sprache des Gesprächs“) |
| `transcription.language_candidates` | `["de", "en"]` | mögliche Sprachen, die erste gilt bei Zweifel |
| `transcription.language_switch_threshold` / `language_min_speech_s` / `language_detection_windows` | `0.75` / `20.0` / `6` | Erkennung: Schwelle für eine andere Sprache, Mindestsprache, Messabschnitte je Spur |
| `transcription.multilingual` | `false` | Sprachwechsel innerhalb einer Spur (experimentell) |
| `transcription.compression_ratio_threshold` / `log_prob_threshold` / `no_speech_threshold` / `temperature_fallback` | `2.4` / `-1.0` / `0.6` / `true` | Schutz vor Wiederholungsschleifen (0 = aus) |
| `transcription.repetition_penalty` / `no_repeat_ngram_size` / `repetition_warn_min_repeats` | `1.0` / `0` / `4` | Wiederholungs-Strafe, n-Gramm-Sperre, Warnung ab so vielen Wiederholungen |
| `summary.language` | `de` | Sprache der Zusammenfassung, unabhängig von der Gesprächssprache |
| `summary.anthropic_connect_timeout_s` / `anthropic_read_timeout_s` / `anthropic_retry_budget_s` / `anthropic_max_retries` | `15` / `180` / `300` / `4` | Claude: Verbindungsaufbau, max. Funkstille während der Antwort, Zeitbudget für Wiederholungen, Versuche |
| `diarization.cluster_threshold` | `0.4` | kleiner = Stimmen werden feiner getrennt |
| `diarization.num_speakers` | `0` | feste Sprecheranzahl der Gegenseite (0 = automatisch) |
| `diarization.num_threads` | `0` | Rechen-Threads der Sprechertrennung; `0` = automatisch (physische Kerne − 1, höchstens 8; während einer Aufnahme etwa die Hälfte). Der wirksame Wert steht unter *Einstellungen → Sprecher* und in `meta.json` (`processing.diarization.timing`) |
| `update.check_daily` | `true` | einmal täglich nach einer freigegebenen Version sehen und nur benachrichtigen |
| `update.repo_url` / `update.branch` | dieses Repository | Update-Quelle (nur `https://github.com/…`; nur in `config.toml`) |
| `speakers.ask_policy` | `contradiction` | Nachfragen: `contradiction` = nur bei Widerspruch, `uncertain` = bei Unsicherheit (bis 0.5.1), `never` = nie (Abschnitt 8). Ersetzt `confirm_below`; nie per Preset |
| `speakers.match_scope` | `participants` | `participants` = automatisch nur Teilnehmende dieser Aufnahme; `all_profiles` = alle Profile (früheres Verhalten). Nur in `config.toml`/Einstellungen, nie per Preset |
| `speakers.match_threshold` / `match_margin` | `0.45` / `0.06` | Schwelle für die Wiedererkennung unter den Teilnehmenden; Vorsprung vor der nächstbesten Verteilung der Stimmen auf die Teilnehmenden |
| `speakers.alone_threshold` / `guard_margin` | `0.6` / `0.1` | Schwelle ohne Vergleichsmöglichkeit; so viel näher muss ein Profil einer nicht eingeladenen Person sein, um eine Zuordnung zu verhindern |
| `speakers.single_participant_rule` / `elimination_rule` | `true` / `true` | Regel „einzige weitere Person“ bzw. Ausschlussregel |
| `speakers.min_match_speech_s` / `min_learn_speech_s` | `6` / `12` | Mindest-Sprechzeit (ohne Überlappung) für die automatische Erkennung bzw. damit ein Profil lernt |
| `speakers.auto_update_on_match` / `auto_update_threshold` | `true` / `0.55` | Profil bei sicherer automatischer Erkennung um eine Stimmprobe ergänzen (rücknehmbar) |
| `transcript.self_display_name` | leer | Ihr Name für die eigenen Beiträge; leer = Vorname aus dem Microsoft-Konto, sonst aus `general.user_name`, sonst „Ich“ |
| `general.preset` | leer | aktives Preset |
| `transcription.initial_prompt` | leer | Zusatz-Kontext für Whisper |
| `transcription.use_glossary` | `true` | Glossar als Hotwords |
| `transcription.vad_threshold` / `vad_min_silence_ms` / `vad_speech_pad_ms` | `0.5` / `2000` / `400` | Sprachaktivitätserkennung |
| `transcription.profile` | `ausgewogen` | `schnell`, `ausgewogen`, `genau` oder `eigene` (dann gelten `beam_size`, `temperature_fallback`, `vad_*`, `language_detection_windows`) |
| `transcription.cpu_threads` / `parallel_lanes` | `0` / `0` | Whisper-Threads insgesamt und parallele Spuren; `0` = automatisch (alle physischen Kerne, 2 Spuren ab 4 Kernen, bzw. Ergebnis von `callrec benchmark`) |
| `processing.during_call` | `auto` | während eines Anrufs/einer Aufnahme: `auto` = auf Notebooks `pause`, ohne Akku `gentle`; `pause` = anhalten; `gentle` = eine Spur, niedrigste Priorität, Effizienzmodus; `reduce` = etwa die Hälfte der Kerne (bis 0.4.3) |
| `processing.backlog_max_wait_hours` | `12` | Rückstand begrenzen: wartet die älteste noch nicht verarbeitete Aufnahme länger (Stunden), wird bei `auto` auch während eines Calls im Sparmodus weitergerechnet; `0` = aus (Abschnitt 9, „Rückstand begrenzen“) |
| `transcription.engine` | `whisper` | `whisper` oder `nano` (Versuch Transcribe 2 Nano – erst nach Einrichtung und bestandenem Selbsttest; Abschnitt 9) |
| `processing.unload_after_minutes` | `15` | ein so lange pausierter Arbeitsprozess wird beendet (gibt ~1,6 GB frei) und setzt nach dem Call fort; `0` = nie |
| `processing.parallel_diarization` | `auto` | Sprechertrennung gleichzeitig mit der Transkription: `auto` (Messung, sonst ab 6 Kernen), `on`, `off` |
| `transcription.beam_size` | `5` | Suchbreite (nur bei Profil `eigene`) |
| `transcript.timestamp_format` | `hh:mm:ss` | `hh:mm:ss`, `mm:ss`, `none` |
| `transcript.merge_same_speaker` / `merge_max_gap_s` | `true` / `1.5` | Beiträge zusammenfassen |
| `transcript.apply_replacements` | `true` | Korrekturliste anwenden |
| `summary.provider` | `ollama` | `ollama`, `openai` (OpenAI-kompatibel) oder `anthropic` (Claude, Cloud – Abschnitt 6a) |
| `summary.model` | `gemma3:12b` | Modellname (Ollama/OpenAI-kompatibel) |
| `summary.anthropic_model` / `anthropic_effort` | `claude-opus-5-5` / `medium` | Claude-Modell und Denktiefe |
| `summary.anthropic_transcripts_leave_this_computer_confirmed` | `false` | wird durch die Bestätigung gesetzt; nie per Preset |
| `summary.allow_remote_endpoint_data_leaves_this_computer` | `false` | nur `true`, wenn Inhalte den Rechner verlassen dürfen |
| `handoff.mode` | `folder` | `folder` (OneDrive-Ordner) oder `graph` |
| `handoff.folder` | leer | synchronisierter SharePoint-Ordner |
| `detection.teams_processes` | `["ms-teams.exe", "teams.exe"]` | Prozessnamen der Anruf-App für Erinnerung und Gesprächsende (auch von ihnen gestartete Hilfsprozesse) |
| `detection.enabled` / `mode` | `true` / `audio` | Erinnerung „Call erkannt“: `audio`, `calendar_only` (keine Audio-Abfrage) oder `off` (Abschnitt 7e); wirkt sofort |
| `detection.poll_interval_s` / `idle_interval_s` | `15` / `60` | Sitzungsabfrage des Kommunikationsgeräts, solange Teams läuft / Prozessprüfung ohne Teams (ohne Audio-Abfrage); ein alter Wert `3` wird als `15` gelesen |
| `autostop.enabled` | `true` | Gesprächsende automatisch erkennen (Abschnitt 7b) |
| `autostop.call_app_session` / `session_gone_s` / `session_gone_max_s` | `true` / `20` / `120` | Signal „Anruf-App nutzt das Mikrofon nicht mehr“ (mit stiller Gegenseite / auch wenn etwas spielt) |
| `autostop.silence_minutes` / `silence_dbfs` / `silence_after_event_end_s` | `3` / `-45` / `60` | Stille auf beiden Spuren; Schwelle; kürzere Stille nach Terminende |
| `autostop.countdown_s` / `snooze_minutes` | `30` / `15` | Countdown vor dem Beenden; Ruhe nach „Weiter aufnehmen“ |
| `autostop.max_duration_minutes` / `max_duration_warning_minutes` / `max_duration_extend_minutes` | `240` / `10` / `60` | Höchstdauer (0 = aus), Vorwarnung, Verlängerung |
| `autostop.silence_safety_minutes` | `15` | Nachfrage nach so langer Stille (0 = aus), auch bei `enabled = false` |
| `processing.after_recording` | `ask` | `ask` = nach der Aufnahme fragen, `full` = sofort vollständig verarbeiten (Abschnitt 7c) |
| `processing.default_speakers` / `default_summary` / `default_handoff` | `true` / `true` / `true` | Vorbelegung der Häkchen in der Frage (die Übergabe läuft trotzdem erst nach „Vollständig verarbeiten“; ein `false` aus einer Konfiguration vor 0.3 gilt als alter Standardwert) |
| `consent.mode` | `ask` | `ask` = eine Frage „Aufnehmen“ mit Hinweis (vermerkt: vom Nutzer gestartet), `confirm` = Häkchen zur Bestätigung der Einwilligung (vermerkt: bestätigt); nie per Preset (Abschnitt 1) |
| `ui.frontend` | `tk` | `tk` = klassisches Fenster, `web` = neue Oberfläche (Vorschau, Abschnitt 7d) |
| `ui.theme` | `system` | neue Oberfläche: `system` (Windows-App-Modus), `light`, `dark` |
| `processing.handoff_without_asking` | `false` | nur mit `full`: Zusammenfassung ohne Rückfrage an SharePoint übergeben (nie per Preset) |
| `hotkey.toggle` | `ctrl+alt+shift+r` | z. B. `ctrl+shift+f9`, `win+alt+r` |

Eine Einstellung zum Abschalten der Frage vor der Aufnahme gibt es nicht (`consent.mode` wählt nur
zwischen Frage und Bestätigung); andere Einträge dazu werden ignoriert und gemeldet.

---

## 14. Wo liegen welche Daten?

| Pfad | Inhalt |
|---|---|
| `%APPDATA%\CallRecorder\config.toml` | Konfiguration |
| `%APPDATA%\CallRecorder\glossary.txt`, `replacements.txt`, `prompts\`, `presets\` | Abstimmungsdateien (Abschnitt 9) |
| `%LOCALAPPDATA%\CallRecorder\logs\callrec.log` | Protokoll (rotierend, 5 × 5 MB; UTF-8 mit BOM, damit `Get-Content` Umlaute richtig zeigt) |
| `%LOCALAPPDATA%\CallRecorder\anthropic_api_key.bin` | Anthropic-API-Schlüssel (DPAPI-verschlüsselt, nur bei Claude) |
| `%LOCALAPPDATA%\CallRecorder\gpu_status.json` | Ergebnis der GPU-Prüfung (erneut: Einstellungen „GPU erneut prüfen“ / `callrec gpu --recheck`) |
| `%LOCALAPPDATA%\CallRecorder\msal_token_cache.bin` | Microsoft-Anmeldung (DPAPI-verschlüsselt) |
| `%LOCALAPPDATA%\CallRecorder\voiceprints.bin` | **Stimmprofile** (DPAPI-verschlüsselt) |
| `%LOCALAPPDATA%\CallRecorder\models\` | Whisper- und Sprechertrennungsmodelle |
| `%LOCALAPPDATA%\CallRecorder\calendar_cache.json`, `me.json` | zuletzt abgerufene Termine (mit Abrufzeit, Tag und letztem Fehler), Ihr Name |
| `%LOCALAPPDATA%\CallRecorder\retention.log`, `retention_state.json` | Löschprotokoll (ohne Inhalt) und Stand des automatischen Löschens |
| `%LOCALAPPDATA%\CallRecorder\pending_notices.json` | Hinweise nach einem Update, bis eine Oberfläche sie gezeigt hat |
| `%USERPROFILE%\Anrufaufnahmen\` | Aufnahmen (siehe Abschnitt 11); nach 7 Tagen werden Audio und Transkript automatisch gelöscht, die Zusammenfassung bleibt (Abschnitt 11a) |
| SharePoint-Übergabeordner | übergebene Zusammenfassungen – werden von CallRecorder **nie** gelöscht, auch nicht beim Löschen der Aufnahme |

**Was verlässt den Rechner?**
- Anfragen an `login.microsoftonline.com` und `graph.microsoft.com` (Anmeldung,
  Termin-Metadaten, Ihr Name),
- einmal täglich (abschaltbar: *Einstellungen → Allgemein*, `update.check_daily = false`) und bei
  *Nach Updates suchen*: ein `git fetch` des Update-Zweigs von `github.com` (es wird nichts von Ihnen
  gesendet außer der Anfrage selbst bzw. bei einem privaten Repository Ihrer GitHub-Anmeldung),
- Modell-Downloads von `huggingface.co` (Whisper; nur solange das Modell noch nicht lokal
  liegt), `github.com` (Sprechertrennung,
  SHA-256-geprüft) und – auf Ihren Klick – die Ollama-Modellbibliothek (Sprachmodelle laden/aktualisieren),
- **nur auf Ihren ausdrücklichen Klick:** die Zusammenfassung einer Aufnahme an SharePoint
  (Abschnitt 10),
- nur wenn Sie es ausdrücklich erlauben (`allow_remote_endpoint_data_leaves_this_computer`):
  Transkripttext an einen entfernten KI-Server,
- nur wenn Sie Claude ausdrücklich gewählt und bestätigt haben (Abschnitt 6a): für jede
  Zusammenfassung Transkripttext, Titel, Datum und Teilnehmernamen samt Anweisungstexten an
  `api.anthropic.com` (beim Verbindungstest nur „Antworte nur mit: OK“).

Audio, Stimmprofile, Sprecher-Embeddings, E-Mail-Adressen und `meta.json` werden nie an einen
KI-Anbieter übertragen; Transkripte nur im zuvor genannten Fall.

**Alles löschen:** CallRecorder beenden, die Ordner `%APPDATA%\CallRecorder`,
`%LOCALAPPDATA%\CallRecorder` und den Aufnahmeordner löschen.

---

## 15. Fehlerbehebung

Zuerst ins Protokoll schauen: Hauptfenster *Datei → Protokolldatei öffnen*. Für die Transkription
gibt es zusätzlich `data\asr_mic.log` / `data\asr_remote.log` im Aufnahmeordner.

**Rechner im Call heiß oder langsam.** Während des Calls `callrec perf --seconds 60` ausführen (oder
*Audio-Diagnose → Last messen*): Das Ergebnis nennt die Hauptlast. Steht dort ein Arbeitsprozess, obwohl ein
Call läuft, ist `processing.during_call` auf `reduce`/`gentle` gestellt – `auto` oder `pause` wählen.
Siehe Abschnitt 9, „Last während eines Calls“.

**Gegenseite ist stumm / falsches Gerät.** CallRecorder schneidet das Ausgabegerät mit, auf
dem Teams aktiv ausgibt, sonst das Windows-Standardgerät für *Kommunikation*, und folgt Teams
während der Aufnahme (Abschnitt 7f). Erscheint trotzdem „Gegenseite wird nicht aufgenommen“:
„Umschalten“ klicken. `callrec audio-status --live` zeigt, wo Teams gerade aufnimmt und ausgibt
und welche Geräte eine Aufnahme nähme. Fehlt die Gegenseite in einer fertigen Aufnahme: *Weitere … →
Gegenseite fehlt – aus der Mikrofonspur rekonstruieren* (nur möglich, wenn die Stimmen der Gegenseite
über Lautsprecher/Freisprechgerät auch am Mikrofon ankamen).
Bluetooth-Headsets haben zwei Ausgabegeräte („Kopfhörer“ und „Headset … Hands-Free“); im
Gespräch nutzt Teams meist das *Hands-Free*-Gerät.

**Mikrofon nimmt nichts auf.** *Windows-Einstellungen → Datenschutz und Sicherheit →
Mikrofon*: „Desktop-Apps den Zugriff auf das Mikrofon erlauben“ aktivieren. Wenn ein
Gerät „exklusiv“ belegt ist: *Systemsteuerung → Sound → Gerät → Eigenschaften → Erweitert*
→ „Anwendungen haben alleinige Kontrolle …“ deaktivieren.

**Meldung „Stream ist nicht mehr aktiv (Gerät getrennt?)“.** Das Headset wurde während der
Aufnahme getrennt oder gewechselt. Die Aufnahme bis dahin bleibt erhalten; Aufnahme
beenden und neu starten.

**Kein NVIDIA-Grafikchip (z. B. AMD Radeon).** Normal: CallRecorder prüft einmal und
transkribiert dann direkt auf der CPU, mit `model = "auto"` mit `large-v3-turbo`. Der
Echtzeitfaktor steht im Transkriptkopf, die Zeit je Schritt in den Details der Aufnahme. Dauert es zu
lange: Netzteil anschließen (Akkubetrieb/Energiesparmodus drosseln stark), `callrec benchmark` laufen
lassen und ggf. das Profil „Schnell“ wählen (Abschnitt 9, „Geschwindigkeit“). `callrec gpu` zeigt den Stand.

**Modell-Download scheint zu hängen.** Der erste Start lädt das Whisper-Modell (1,5–3 GB). Tray
und Konsole zeigen „Modell wird heruntergeladen: … MB von … GB (… %)“, danach „Modell wird
geladen“. Meldet die Download-Bibliothek (Xet) keinen Byte-Fortschritt, steht dort ehrlich
„Modell wird heruntergeladen … 3:20 min, bisher 900 MB auf der Festplatte (genauer Fortschritt
nicht verfügbar)“ – gemessen am Modellordner und am Xet-Zwischenspeicher. Nach dem Download wird
das Modell offline geprüft; nur dann erscheint „Modell vollständig heruntergeladen und geprüft“. Vorab laden: `callrec models --whisper` (Abbruch mit Strg+C, im Hauptfenster „Abbrechen“, im Tray „Laufende
Verarbeitung abbrechen“). Ein erneuter Start lädt nur fehlende Dateien; eine abgebrochene große
Datei beginnt neu, wobei der Xet-Zwischenspeicher von Hugging Face bereits geladene Teile
wiederverwenden kann (`%USERPROFILE%\.cache\huggingface\xet`). Die eigentliche Modelldatei
erscheint erst, wenn sie vollständig ist; bis dahin wachsen Zwischendateien und der Xet-Zwischenspeicher.

**Alte Modelle belegen Platz** (z. B. `large-v3` mit 5,75 GB nach einem abgebrochenen Download, obwohl
nur noch `large-v3-turbo` genutzt wird): `callrec models list` zeigt alle Modelle mit Größe und Resten
abgebrochener Downloads, `callrec models remove large-v3` löscht eines; ebenso unter *Einstellungen →
Transkription → Installierte Whisper-Modelle*.

**Transkript in der falschen Sprache / Wiederholungen** („mit Ihnen, mit Ihnen …“): Im Transkriptkopf
stehen erkannte Sprache und ggf. eine Warnung. Neu transkribieren: Hauptfenster *Weitere … →
Neu transkribieren … → Englisch* bzw. `callrec retranscribe <Ordner> --language en`. Steht in der
Konfiguration `language = "de"`, wird immer Deutsch erzwungen – für die automatische Erkennung
`"auto"` eintragen.

**„Ohne Text: Sprecher 6“ im Transkriptkopf.** Die Sprechertrennung hat eine Stimme gefunden, deren
Abschnitte zu kurz für ein erkanntes Wort waren (Räuspern, „mhm“). Sie wird nicht als sprechend und
nicht als „noch nicht zugeordnet“ gezählt, aber genannt, damit die Nummerierung nachvollziehbar bleibt.

**Konsole: Statuszeilen.** Im Konsolenfenster wird die Statuszeile an Ort und Stelle aktualisiert
(auf Fensterbreite gekürzt). Wird die Ausgabe in eine Datei umgeleitet, erscheint eine Zeile nur bei
einem neuen Schritt oder geänderten Prozenten, höchstens alle 30 s.

**Umlaute im Protokoll falsch.** Seit dieser Version ist `callrec.log` UTF-8 mit BOM; eine ältere
Datei ohne BOM wird beim Start einmalig zu `callrec.log.1` rotiert.

**Zusammenfassung mit Claude fehlt.** Meldung im Hauptfenster (Verarbeitung) bzw. `meta.json` lesen: Schlüssel ungültig
→ neu eintragen; kein Guthaben / Ausgabenlimit → in der Anthropic-Konsole aufladen bzw. Limit
erhöhen; keine Verbindung → Internet/Proxy/Firewall (`api.anthropic.com:443`).

**Claude: nur Zeitüberschreitungen / keine Verbindung, oft mit VPN.** Ein aktives VPN (beobachtet mit
NordVPN) kann Anfragen an `api.anthropic.com` bis zur Zeitüberschreitung hängen lassen; mit pausiertem
VPN klappt es sofort. Abhilfe: VPN für die Zusammenfassung kurz pausieren oder CallRecorder per
**Split-Tunneling** vom VPN ausnehmen (in der VPN-App die Programme `python.exe` und `pythonw.exe` aus
`<Installationsordner>\.venv\Scripts` als „nicht über VPN“ eintragen). Prüfen mit `callrec anthropic test`
bzw. *Einstellungen → Verbindung testen* – beide brechen nach etwa 20 s ab, statt zu hängen. Auch in
Zügen/Mobilfunk sind Zeitüberschreitungen häufig; die Zusammenfassung lässt sich jederzeit später
nachholen. Danach
„Zusammenfassung neu erstellen“. `callrec anthropic test` prüft alles mit einer Mini-Anfrage.

**Transkription läuft nur auf der CPU, obwohl eine NVIDIA-GPU vorhanden ist.** Im Protokoll steht dann
„Transkription auf CUDA fehlgeschlagen“; das Ergebnis wird gemerkt (danach direkt CPU), bis Sie
`callrec gpu --recheck` ausführen oder in den Einstellungen „GPU erneut prüfen“ klicken. Prüfen: `nvidia-smi` funktioniert, Setup wurde
ohne `-NoCuda` ausgeführt, Treiber aktuell. Test:
`.venv\Scripts\python -m callrec retranscribe <Ordner>` und die Datei `data\asr_mic.log`
lesen (z. B. „cudnn_ops64_9.dll not found“ → `setup.ps1` erneut ausführen).
Zu wenig Grafikspeicher → `transcription.model = "large-v3-turbo"` oder
`compute_type = "int8_float16"`.

**Zusammenfassung fehlt.** Der KI-Server läuft nicht oder das Modell fehlt (`callrec llm
models`). Danach `callrec summarize <Ordner>`. Bei OpenAI-kompatiblen Servern muss der
Modellname exakt dem dort angezeigten entsprechen.

**SharePoint-Übergabe schlägt fehl.** *folder*: Ordner existiert nicht / OneDrive pausiert
(OneDrive-Symbol prüfen). *graph*: `403` → bei `Sites.Selected` fehlt die Freigabe der
Website für die App (Abschnitt 5, Schritt 3) oder Ihr Konto hat dort kein Schreibrecht;
`404` → `graph_drive_id` oder Ordnerpfad prüfen.

**Terminliste zeigt einen anderen Tag / falsche Termine.** Seit 0.5.1 nicht mehr möglich ohne sichtbaren
Hinweis: Übersicht und Startdialog zeigen „Stand: … – <Grund>“. Bei „Anmeldung abgelaufen“ *Erneut bei
Microsoft anmelden* klicken (z. B. nach Kennwortwechsel oder wenn eine Unternehmensrichtlinie die
Anmeldung verkürzt); bei „nicht erreichbar“ Netzwerk/VPN prüfen – CallRecorder versucht es selbst erneut.
Bleibt es falsch: `callrec event --debug` ausführen (oder *Einrichtung → Kalender-Diagnose → Anzeigen*)
und die Ausgabe weitergeben – sie enthält keine Kennwörter oder Tokens, aber Kontoname und Terminbetreffe.

**Anmeldung schlägt fehl.**
- `AADSTS50011` (Redirect-URI) → in der App-Registrierung `http://localhost` unter
  *Mobilgerät- und Desktopanwendungen* eintragen.
- `AADSTS65001` (Zustimmung fehlt) → Administratorzustimmung erteilen.
- `AADSTS7000218` → *Öffentliche Clientflows zulassen* auf *Ja*.
- `AADSTS700016` (App nicht gefunden) → `client_id`/`tenant_id` prüfen.
Abmelden und neu anmelden: `callrec logout`, dann `callrec login`.

**Tastenkürzel funktioniert nicht.** Ein anderes Programm nutzt die Kombination (Hinweis
beim Start). Anderes Kürzel wählen und CallRecorder neu starten.

**Aufnahme endet nicht automatisch / zu früh.** Im Hauptfenster steht während der Aufnahme
„Automatisches Ende: …“. „Anruf-App (Teams) nicht erkannt“ → im Protokoll nach „Mikrofon-Sitzungen der
Anruf-App“ suchen bzw. im Task-Manager den Prozessnamen prüfen und `detection.teams_processes` ergänzen.
„Stille seit …“ zählt nie hoch → das Mikrofon rauscht über der Schwelle: `autostop.silence_dbfs` z. B. auf
`-40` setzen. Endet es in langen Pausen zu früh → `silence_minutes` erhöhen; „Weiter aufnehmen“ hilft im
Einzelfall. Warum eine Aufnahme endete, steht in `meta.json` unter `recording.stop`.

**Keine Teams-Erinnerung.** Das neue Teams heißt `ms-teams.exe`. Im Task-Manager prüfen, wie
der Prozess bei Ihnen heißt, und `detection.teams_processes` anpassen. Telefoniert Teams über ein anderes
Mikrofon als das Windows-Kommunikationsgerät, erkennt CallRecorder den Call erst nach einer Aufnahme auf
diesem Gerät (Abschnitt 7e) – oder das Headset in Windows als Standardkommunikationsgerät festlegen.
`callrec audio-status` zeigt, welches Gerät abgefragt wird und was die letzte Abfrage ergab. Die
Erinnerung ist nur ein Komfort – Start per Tastenkürzel funktioniert immer.

**Hohe CPU-Last eines Audio-Dienstes (z. B. eines Mikrofon-Effekts des Herstellers) im Leerlauf.**
CallRecorder öffnet im Leerlauf kein Audiogerät (Abschnitt 7e). Zum Gegenprüfen: Einrichtung ›
Audio-Diagnose › „Geräte und Sitzungen auflisten“ (bzw. `callrec audio-status --live`) zeigt, welche
Programme gerade eine aktive Mikrofon-Sitzung haben; CallRecorders eigene Prozesse sind markiert. Mit
`detection.mode = "calendar_only"` macht CallRecorder im Leerlauf gar keine Audio-Abfrage mehr.

**Falsche oder zu viele Sprecher.** `diarization.cluster_threshold` anpassen (größer =
weniger Sprecher) oder bei bekannter Anzahl `diarization.num_speakers` setzen, dann
`callrec process <Ordner> --steps rediarize`.

**„CallRecorder läuft bereits“.** Es darf nur eine Instanz laufen; ggf. im Task-Manager
`pythonw.exe` beenden.

**PowerShell blockiert das Setup.** Mit `-ExecutionPolicy Bypass` aufrufen (siehe oben).

---

## 16. Für Entwickler

**Prüfstand der verwendeten Fremd-APIs** (Stand dieser Version): Ollama `/api/tags`,
`/api/chat`, `/api/pull` (NDJSON mit `status`/`total`/`completed`, Fehler als `{"error": …}`),
`/api/version` – geprüft gegen `docs/api.md` und `docs/api/errors.mdx` im Ollama-Repository.
OpenAI-kompatibel `/v1/models` (`data[].id`) und `/v1/chat/completions`
(`choices[0].message.content`) – geprüft gegen die llama.cpp-Server-Doku. LM-Studio-Doku war
nicht erreichbar (Port 1234 = bekannter Standard, nicht erneut geprüft). Graph
`PUT …/root:/{pfad}:/content` (Content-Type `text/plain`, bis 250 MB) und das
`Sites.Selected`-Modell – geprüft gegen die microsoft-graph-docs.
Anthropic: Python-SDK `anthropic` 2.10.0 – `client.beta.messages.stream(...)` +
`get_final_message()`, Modell-IDs, `output_config.effort`, adaptives Denken (Standard, daher
kein `thinking`-Parameter), kein `temperature`, Refusal-Fallback (`server-side-fallback-2026-07-01`,
`fallbacks="default"`), Fehlerklassen und Fehlercodes – geprüft gegen die claude-api-Referenz und
den installierten SDK-Quelltext (dort u. a.: API-Schlüssel wird als `Authorization: Bearer`
gesendet, `anthropic-version: 2026-10-21`, Standard-HTTP-Client folgt Weiterleitungen – daher
eigener Client mit `follow_redirects=False`). Hugging Face: Fortschritt über `tqdm_class` von
`snapshot_download` – geprüft gegen den Quelltext von huggingface_hub 2.4.0 (Weg `snapshot_download` →
`xet_get` → `XetDownloadProgressReporter` → `_AggregatedTqdm`; ein Test treibt genau diesen Code mit
einer nachgebildeten Xet-Sitzung) und hf_xet 1.8.0 (`progress_callback(GroupProgressReport, dict)`);
Prüfung danach mit `faster_whisper.utils.download_model(local_files_only=True)`.
faster-whisper 1.2.1 (`transcribe.py`): Parameter `compression_ratio_threshold`, `log_prob_threshold`,
`no_speech_threshold`, `temperature` (Liste = Rückfall), `repetition_penalty`, `no_repeat_ngram_size`,
`hallucination_silence_threshold`, `multilingual` (erkennt je 30-s-Fenster mit
`model.detect_language` unter allen Sprachen, ohne Sprache je Segment), `language_detection_segments`
(nur aufeinanderfolgende Fenster ab Beginn der Sprache) – deshalb eigene Messung über
`feature_extractor` → `pad_or_trim` → `encode` → `model.detect_language` an verteilten Stellen.

Aufbau (`src/callrec/`):

| Modul | Aufgabe |
|---|---|
| `audio/capture.py` | plattformunabhängiger Zwei-Spur-Rekorder, Lückenfüllung, Zeitbasis |
| `audio/wavwriter.py` | absturzsichere WAV-Datei mit periodischem Header-Update, Reparatur |
| `audio/wasapi.py` | **Windows:** PyAudioWPatch (WASAPI/Loopback), pycaw (Standardgeräte, Teams-Sitzungen) |
| `audio/routing.py`, `routeguard.py` | Gerätewahl nach der Anruf-App (Aufnahme und Wiedergabe), Folgen und Warnungen während der Aufnahme (0.4.3) |
| `audio/finalize.py` | FLAC/Opus, Mix, Laden/Resampling |
| `calendar/` | Graph (MSAL, DPAPI-Cache), `.ics`, Terminauswahl, Offline-Cache |
| `consent.py` | Einwilligungs-Gate |
| `asr/` | faster-whisper im Kindprozess (`worker.py`; seit 0.4 eine Sitzung je Aufnahme mit parallelen Spuren, `session.py`), Profile (`profiles.py`), Messung (`benchmark.py`), CUDA-DLL-Pfade, GPU-Prüfung und Modellwahl (`gpu.py`), Download mit Fortschritt (`download.py`), CPU-Rückfall |
| `speakers/` | sherpa-onnx-Diarisierung (seit 0.4 im eigenen Prozess, `worker.py`), Embeddings, Stimmprofile, Wort→Sprecher, Thread-Wahl (`threads.py`) |
| `transcript.py`, `summary.py`, `llm.py`, `llm_anthropic.py`, `apikey.py` | Zusammenführen/Markdown; Zusammenfassung über austauschbare Anbieter (Ollama, OpenAI-kompatibel, Claude); DPAPI-geschützter API-Schlüssel |
| `userfiles.py`, `versions.py` | Glossar, Korrekturliste, Prompt-Vorlagen; versionierte Ausgaben |
| `handoff.py` | Übergabe **nur** der Zusammenfassung (Ordner oder Graph) |
| `pipeline.py`, `jobs.py` | Verarbeitungsschritte, Hintergrund-Warteschlange |
| `controller.py` | Ablaufsteuerung der App (UI-unabhängig); **ein** Stopp-Pfad für Hand, Tastenkürzel, Overlay, Beenden und automatisches Ende |
| `autostop.py` | automatisches Ende: reine Zustandsmaschine (`AutoStopMonitor`) und Abfrage-Thread (`AutoStopRunner`); der Stopp läuft über `ui.post` → `Controller.stop` |
| `postcall.py` | Frage nach der Aufnahme und geführte Verarbeitungskette (fortsetzbar, abbrechbar) |
| `autostart.py` | „Mit Windows starten“ (HKCU-Run-Eintrag, Erkennung und Reparatur veralteter Einträge) |
| `library.py`, `setupcheck.py`, `hints.py` | Aufnahmeliste mit Stand je Schritt (zwischengespeichert), Umbenennen/Löschen; Einrichtungs-Checkliste; Fehlertexte → nächster Schritt (alles ohne Tk, getestet) |
| `ui/` | Hauptfenster (`mainwindow.py`, Hilfsfunktionen ohne Tk in `viewmodel.py`), gemeinsame Aktionen für Fenster und Tray (`actions.py`), Tk-Dialoge (inkl. Einstellungen mit Reitern, Übergabe-Vorschau), Overlay, pystray-Tray, App-Verdrahtung |
| `detect.py`, `hotkey.py` | Erinnerungslogik, großzügiger Abgleich der Anruf-App-Prozesse, globales Tastenkürzel (RegisterHotKey) |
| `detection.py` | Call-Erkennung im laufenden Programm (Modi, Prozessprüfung vor jeder Audio-Abfrage, nur das Kommunikationsgerät, Ruhezustand, Start/Stopp zur Laufzeit) |
| `audio/endpoints.py`, `audio/registry.py` | nur lesende Endpunkt-/Sitzungsabfragen ohne `IAudioClient`; Zähler aller Audio-API-Aufrufe, Liste offener PortAudio-Ressourcen mit Erzeugungsort, Leck-Wächter |
| `children.py`, `housekeeping.py`, `audiodiag.py` | Markierung, Überwachung und Aufräumen der Arbeitsprozesse; periodische Hygiene; Audio-Diagnose (`callrec audio-status`) |

Tests (laufen auch unter Linux/macOS; Windows-spezifisches ist gekapselt):

```powershell
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check src tests
.venv\Scripts\python -m mypy
```

`tests/test_integration_sherpa.py` prüft die echte Sprechertrennung und Wiedererkennung mit
synthetischer Sprache; es läuft nur, wenn `CALLREC_INTEGRATION_MODELS` auf einen Ordner mit
den Modellen und vorbereiteten Sprachdateien zeigt (siehe Docstring).

# Was ist neu

Diese Seite ordnet ein, was sich seit v0.7.1 geändert hat und an welcher
Stelle man es im Alltag bemerkt. Sie ersetzt nicht den
[Changelog](https://github.com/bl0rb/Weave/blob/main/services/ingest/CHANGELOG.md)
— dort stehen alle Einträge je Version, mit Migrationsnummern und API-Pfaden.
Hier steht, was man wissen muss, wenn man das Wiki zuletzt auf dem Stand von
v0.7.1 gelesen hat. Stand dieser Seite: **v0.7.42** (17. Dezember 2026); was
nach v0.7.17 kam, steht gesammelt unter [Seit v0.7.18](#seit-v0718).

## Was im Portal anders aussieht

- **„Teams“ heißen in der Oberfläche jetzt „Gruppen“** (seit v0.7.3). In den
  API-Feldern, Verträgen und der Datenbank bleibt es bei `team` und
  `read_teams`; nur Portal und Administration sprechen von Gruppen. Wo dieses
  Wiki „Gruppe“ sagt, ist dasselbe gemeint wie früher „Team“.
- **Eine Seite „Dokumente“ statt „Aufgaben“ und „Dokumente“** (v0.7.14). Die
  Ansicht hat Voreinstellungen — *Zu prüfen* (Standard), *Alle*, *Geparkt*,
  *Fehler*, *Von mir freigegeben* — und eine Filterleiste für Suche,
  Wissensbereich, Stand, Bewertung und Quelle. Die Filter stehen in der URL
  und lassen sich als Link weitergeben. Die Seite `/aufgaben` gibt es nicht
  mehr; „Prüfen und freigeben“ ist die Voreinstellung *Zu prüfen*.
- **Eine Übersicht als Startseite** mit zentraler Suche (Dateinamen,
  Confluence-Titel, Pfade) und Kennzahlen je Wissensbereich, Sync-Status,
  Wartezeit bis zur Prüfung und Freigaben je Woche.
- **Der Wissensbereich ist eine Verwaltungsseite:** Quellen mit „Jetzt
  synchronisieren“, Zugriff, Wartung (neu indizieren, ZIP-Export) und ein
  Link auf seine gefilterten Dokumente. Die Dokumentliste selbst wohnt unter
  „Dokumente“.
- **„Verbindungen“ ist ein eigener Navigationseintrag.** Confluence- und
  Website-Verbindungen samt ihren Importen stehen dort.
- **Eine Prüfansicht für alles** (v0.7.15): fertige Dokumente öffnen aus den
  Auftragsdetails in der Prüfansicht; die technischen Angaben stecken in einem
  Dialog „Technische Details“. Die Prüfung markiert Schwächen im Text und holt
  auf Wunsch eine Empfehlung vom Chat-Provider.
- **Die Administration ist in Bereiche gegliedert,** mit v0.7.42 sind es
  sechs: *Konten & Zugriffe* (Personen, Gruppen, Anmeldung, Wissensbereiche &
  Zugriff), *Bots & KI* (Bots, Chat & LLM, Suche & Modelle,
  Wissensgedächtnis, LLM-Zugänge), *Verarbeitung & Quellen* (Dokument-KI, OCR,
  Worker-Logs), *Betrieb & Sicherheit* (Sicherung & Wiederherstellung,
  Konfiguration, Technische Identitäten, Client-Zertifikate, Werkzeuge, Neu
  einlesen, Erscheinungsbild), *Benchmark* (seit v0.7.40) und *Systemstatus*.
- Der VL-Benchmark ist entfernt (v0.7.7); VL-Verbindungen bleiben als
  Verarbeitungsprofil nutzbar.

## Neue Quellen

- **Websites und Intranetseiten** (v0.7.17): eine Website-Verbindung (ohne
  Anmeldung, HTTP Basic oder Bearer-Token) und ein Import mit Startadresse und
  Umfang — nur diese Seite, ihr Bereich oder die ganze Website — samt
  verlinkten PDF-/Office-Dokumenten und Aktualisierungsrhythmus. Adressen im
  privaten Netz bleiben gesperrt, bis ein Administrator sie an der Verbindung
  freigibt. Der Chat zeigt zu solchen Quellen Abrufdatum und, bei
  Rechtsquellen, den ausgewiesenen Stand.
- **Quellenkatalog** (v0.7.17): kuratierte Einträge wie einzelne Gesetze, die
  jeder in einen eigenen Wissensbereich übernehmen kann; nur Administratoren
  pflegen den Katalog.
- **Meeting-Transkripte als `.vtt`** (v0.7.12) aus Teams, Zoom, Webex oder
  Google Meet, mit optionalen Aufräum-Anweisungen in freier Sprache, die der
  zentrale Chat-Provider auf das Transkript anwendet.
- **Mehrere synchronisierte Confluence-Importe je Verbindung** (v0.7.7). Ein
  Import ist jetzt eine Konfiguration mit Umfang, Ziel-Wissensbereich und
  Zeitplan; vorher hatte eine Verbindung genau einen Auto-Sync, und ein
  zweiter Import änderte still, was synchronisiert wurde. Abgebrochene
  Importläufe nehmen seit v0.7.12 von selbst wieder auf.

## Neues im Chat

- **Wissensgedächtnis** (v0.7.9, Opt-in): Zusammenfassungen je Dokument und
  Übersichten je Wissensbereich, aus denen Bots Fragen wie „Was weißt du?“
  oder „Welche Dokumente gibt es zu Y?“ beantworten — mit Quellen, nur im
  Rahmen der Leserechte. Ab v0.7.10 lenkt das Gedächtnis auch die reguläre
  Suche auf die passenden Dokumente. Details in [[Chat-und-Bots]].
- **Je Bot einstellbar:** eine Einstiegsfrage vor der ersten Wissensantwort,
  gesperrte Themen mit fester Antwort, ein Hinweistext neben dem Eingabefeld
  und ob die Quellenleiste gezeigt wird (v0.7.14, v0.7.15).
- **Quellen auf Knopfdruck:** „Quellen anzeigen“ unter jeder Antwort, und es
  werden nur die Quellen gelistet, die die Antwort als `[N]` zitiert.
- **Bots als Dokument** (v0.7.12): jeder Bot lässt sich als YAML/JSON
  exportieren und mit Probelauf wieder importieren; Geheimnisse und Freigaben
  wandern nie mit.
- **„API-Zugang“ im Chat ist standardmäßig aus** (v0.7.14). Der Betreiber
  schaltet die Selbstbedienung für persönliche Tokens mit
  `SELF_SERVICE_API_TOKENS_ENABLED` wieder ein; früher ausgestellte Tokens
  bleiben gültig.

## Weave auf dem Desktop

Seit v0.7.8 gibt es eine Tray- beziehungsweise Menüleisten-App für macOS und
Windows ([bl0rb/WeaveDesktop](https://github.com/bl0rb/WeaveDesktop)):
Tastenkürzel, Bot wählen, fragen, Antwort mit Quellen — oder alle lesbaren
Wissensbereiche durchsuchen. Die Anmeldung läuft über das SSO der
Organisation, das Sitzungstoken liegt im Schlüsselbund des Betriebssystems.
Aus dem Web-Chat heraus lässt sich die App mit einem Klick einrichten
(„Desktop-App einrichten“); dabei wandert nur die Serveradresse, nie ein
Zugangsdatum. Betreiberseitig braucht es `NATIVE_LOGIN_ENABLED` in Weave-API
und die öffentliche API-Adresse; siehe [[Betrieb]].

## Für Betreiber

- **Service-Credential statt persönlichem Admin-Token** für den
  Registry-Sync von Knowledge: `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` wird vor dem
  ersten Start erzeugt, der zyklische Schritt der Erstinbetriebnahme entfällt
  ([[Erste-Schritte]]). Der erste Administrator lässt sich über
  Bootstrap-Variablen automatisch anlegen.
- **S3 als Objektspeicher** (v0.7.11) für Originale, Bilder und Markdown,
  mit Migration in beide Richtungen im laufenden Betrieb; optional mit
  serverseitiger Verschlüsselung (v0.7.12). **Sicherungen nach S3** und
  Wiederherstellung aus dem Bucket (v0.7.16).
- **Laufende Konfiguration in der Oberfläche** (v0.7.16): jede Einstellung
  mit maskierten Geheimnissen, Verbindungstests für Datenbank, Redis, S3 und
  Sicherungsverzeichnis, Export als `.env` oder JSON.
- **Lizenz:** ab v0.7.9 MIT mit Commons Clause — nutzen, ändern und selbst
  betreiben bleibt frei, verkaufen oder als Dienstleistung anbieten nicht.
  Versionen bis v0.7.8 bleiben unter reiner MIT-Lizenz.
- **Gruppen-IDs statt Gruppennamen zwischen den Diensten** (Dezember 2026,
  harter Schnitt): Freigaben, Bot-Berechtigungen, Anmeldedaten und Dokumente
  nennen eine Gruppe nur noch über ihre feste ID aus Weave-Ingest. Eine
  Gruppe umzubenennen ändert damit keine Rechte mehr. Freigaben,
  Anmeldungen und in Ingest verwaltete Bots stellen sich innerhalb weniger
  Minuten von selbst um. **Von Hand** umzustellen sind: Bot-Dateien
  (`bots/*.yaml`: `permissions.teams` und der Suchfilter `team`), ein in der
  Bot-Verwaltung gespeicherter Suchfilter „Team“ und Dokumente **ohne**
  Wissensbereich, die bis zur erneuten Freigabe oder Zuordnung zu einem
  Bereich für Gruppenmitglieder ohne Administratorrechte unsichtbar sind.
  Die IDs liefert `GET /api/v1/directory/teams`; Einzelheiten im
  [Betriebshandbuch, Abschnitt 3.4](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#34-upgrade-hinweis-team-ids-statt-teamnamen-harter-schnitt).
- **Eigener Hostname je öffentlichem Dienst** (Dezember 2026): Ingest-
  Oberfläche, Ingest-API, Weave-API, Chat und MCP brauchen je einen eigenen
  Hostnamen hinter TLS; Ports oder Pfade trennen Cookies nicht. Mit
  `https://` heißen die Sitzungs-Cookies `__Host-…`, nach dem Update meldet
  sich jeder einmal neu an
  ([Betriebshandbuch, Abschnitt 6.4](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#64-öffentliche-hostnamen-cookies-und-interner-transport)).
- **Identitätsbestätigung vor Sicherung und Wiederherstellung** (Dezember
  2026): Konten mit lokalem Passwort geben es vor dem Start erneut ein;
  Konten nur mit Anmeldung über einen Identitätsanbieter melden sich dort
  über „Beim Identitätsanbieter erneut anmelden" neu an (gilt 5 Minuten, nur
  in derselben Sitzung). Der Identitätsanbieter muss dafür `max_age`
  unterstützen und `auth_time` liefern; siehe [[Betrieb]].
- Neue Architekturentscheidungen: [ADR-0008](https://github.com/bl0rb/Weave/blob/main/docs/adr/0008-besitz-freigaben-metadaten.md)
  (Besitz und Freigaben für Wissensbereiche und Bots) und
  [ADR-0009](https://github.com/bl0rb/Weave/blob/main/docs/adr/0009-wissensgedaechtnis.md)
  (Wissensgedächtnis).

## Seit v0.7.18

Was zwischen v0.7.18 und v0.7.42 für Anwender und Betreiber spürbar
dazugekommen ist, knapp; Einzelheiten und alle übrigen Einträge im
[Changelog](https://github.com/bl0rb/Weave/blob/main/services/ingest/CHANGELOG.md).

### Zugang und Rechte

- **Portal und Chat nur mit ausdrücklicher Freigabe** (v0.7.31): Wer kein
  Administrator ist, braucht an mindestens einem Wissensbereich eine eigene
  oder eine Gruppenfreigabe; sonst erscheint „Kein Zugriff auf
  Wissensbereiche“. Öffentliche Bereiche allein genügen nicht.
- **LLM-Zugang je Wissensbereich** (v0.7.40, harter Schnitt): Ohne
  genehmigten Zugang durchsucht der Chat einen Bereich nicht. Besitzer
  tragen einen eigenen Endpunkt ein oder beantragen den zentralen,
  Administratoren genehmigen unter **Bots & KI → LLM-Zugänge**. Nach dem
  Update ist kein Bereich genehmigt. Siehe [[Chat-und-Bots]].
- **„Nur im Chat“** (v0.7.36): ein Bereich, den nur der Weave-Chat im Browser
  beantwortet, nicht Such-API, MCP oder Webhooks.
- **Einladungslinks** (v0.7.39): Besitzer laden per Link als Leser oder
  Mitglied ein; Zugang gibt es erst nach ihrer Bestätigung.
- **Technische Identitäten** (`wti_…`) können seit v0.7.41 je nach Befugnis
  auch chatten und Dokumente lesen oder hochladen; für externe
  MCP-Anbindungen gibt es seit v0.7.38 mTLS mit Client-Zertifikaten.

### Quellen, Dokumente und Prüfung

- **REST-APIs als Quelle** (v0.7.33): **Verbindungen → APIs** und **Quelle
  hinzufügen → API / Schnittstelle**, mit einer Vorlage für Serviceware
  Knowledge. **Automatische Freigabe** gibt es für Confluence-Importe seit
  v0.7.20, inzwischen auch für Website- und API-Importe.
- **Word und PowerPoint** (`.docx`, `.pptx`) werden seit v0.7.39 direkt
  gelesen statt per OCR. Uploads gehen seit v0.7.38 über eine Ablagefläche,
  auch als ganze Ordner; Profile erscheinen als Auswahlkarten, und
  **Erweiterte Optionen aktivieren** in den eigenen Einstellungen zeigt alle
  Profile. **Profile vergleichen** (v0.7.38) verarbeitet ein Dokument mit
  drei Profilen und übernimmt das gewählte Ergebnis.
- **Prüfaufgaben, Feedbacks, Änderungen** (v0.7.26): Bewertungen aus dem
  Chat, Fragen ohne Treffer, fällige Prüftermine und mögliche Widersprüche
  werden Prüfaufgaben für Besitzer und Mitglieder eines Bereichs; dazu ein
  Versionsvergleich Abschnitt für Abschnitt und Themen-Abos unter
  **Änderungen**.
- **Dokumente:** Ansicht „Im Chat“ (v0.7.22), Fehlerursache in der Liste
  (v0.7.30) und **Erneut verarbeiten** für fehlgeschlagene Dokumente
  (v0.7.39).
- **Wissensbereiche:** Größe und Dokumentzahl auf jeder Karte, ein
  **Glossar** interner Abkürzungen (beide v0.7.38), **Wissenskarten** als
  Schalter des Besitzers (v0.7.29) und seit v0.7.42 die Einstufung
  **„Weitergabe an Kunden“** für Bereich und Dokument. Wie Schlagwörter und
  Metadaten an ein Dokument kommen, steht in
  [[Wissensbereiche-und-Freigaben]].
- **Anmeldung:** Ist ein Unternehmens-Anbieter eingerichtet, steht seine
  Schaltfläche seit v0.7.38 oben, „Lokal anmelden“ darunter. Portal und Chat
  zeigen seit v0.7.40 nur noch die gewählte Sprache.

### Im Chat und über die API

- Antworten lassen sich als *Hilfreich*, *Falsch* oder *Prüfung anfordern*
  bewerten, und ein Zitat öffnet die belegte Textstelle (v0.7.26); Antworten
  aus mehreren Bereichen sind je Bereich eingefärbt (v0.7.22).
- **Anschlussfragen** sind seit v0.7.40 standardmäßig aus und kommen, wenn
  ein Bot sie einschaltet, nur noch aus den gefundenen Quellen.
- **Such-API** (v0.7.42): `POST /v1/search` der Weave-API filtert nach
  `tags`, `document_type`, `language`, `source` und Einstufung, lässt laut
  Frontmatter ungültige Dokumente weg und meldet je Treffer Einstufung,
  Gültigkeit und Prüfstand. Chat und Agenten suchen wie bisher.

### Für Betreiber

- Helm-Chart `weave` mit CNPG-Hochverfügbarkeit (v0.7.27), S3 Vectors als
  optionaler Vektorindex (v0.7.26), geführter Embedding-Wechsel (v0.7.34),
  **Neu einlesen** aller Dokumente und Verbindungen (v0.7.25),
  **Erscheinungsbild** mit eigenen Farben und Logo (v0.7.25),
  Versionsübersicht im **Systemstatus** (v0.7.39) und der Bereich
  **Benchmark** mit Messungen (v0.7.40).
- Die Upgrade-Hinweise der harten Schnitte von v0.7.37 bis v0.7.42 stehen
  samt Reihenfolge im Betriebshandbuch, Abschnitte 3.4 bis 3.7; eingeordnet
  auf [[Betrieb]].
- Neue Architekturentscheidungen:
  [ADR-0010](https://github.com/bl0rb/Weave/blob/main/docs/adr/0010-s3-vectors-index.md)
  (S3 Vectors),
  [ADR-0011](https://github.com/bl0rb/Weave/blob/main/docs/adr/0011-llm-zugang-je-wissensbereich.md)
  (LLM-Zugang je Wissensbereich),
  [ADR-0012](https://github.com/bl0rb/Weave/blob/main/docs/adr/0012-technische-identitaeten-als-principal.md)
  (technische Identitäten) und
  [ADR-0013](https://github.com/bl0rb/Weave/blob/main/docs/adr/0013-such-statistik.md)
  (Such-Statistik).

Die Betriebsseite dieses Wikis nennt die zugehörigen Abschnitte des
Betriebshandbuchs: [[Betrieb]].

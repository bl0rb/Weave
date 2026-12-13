# Wissensportal

Das Portal trennt Verarbeitung und Veröffentlichung. `document.processed` bestätigt nur authentifiziert, dass ein Job verarbeitet wurde; die Antwort `awaiting_release` bedeutet, dass noch kein Index-Lauf erfolgt. Regulär indexiert Knowledge ausschließlich `document.released`.

Eine Freigabe ist ein unveränderlicher Snapshot: Pro Job gibt es genau eine Freigabe. Sie darf nur der Dokument- oder Wissensbereichseigentümer oder ein Admin auslösen. Qualitätsstufe C kann nach ausdrücklicher Bestätigung trotz Qualitätswarnung freigegeben werden. Die Bewertung C und die ursprüngliche Empfehlung bleiben unverändert; der signierte Freigabeauftrag enthält `quality_override: true`. Andere Quality-Blocks, Passwortschutz und fehlende Berechtigungen bleiben Sperren. Bei Confluence muss der Import abgeschlossen sein, damit abschließende Links und Hierarchiemetadaten enthalten sind. Für Dokumente ohne Collection zunächst im Portal einen Wissensbereich wählen und die Quelle dort erneut hinzufügen. Eine nachträgliche Zuordnung beliebiger Altaufträge ist noch nicht Teil dieser Oberfläche. Bereits indexierte Legacy-Daten bleiben unverändert.

Der Delivery-Status (`pending`, `sent`, `failed`) beschreibt nur die Zustellung des Webhooks, niemals den Abschluss der Indexierung. Der Chat bleibt eine separate, über `WEAVE_CHAT_PUBLIC_URL` verlinkte Oberfläche.

## Wann ist der Inhalt in der KI-Suche verfügbar?

Nach der Freigabe zeigt das Dokument den Fortschritt automatisch an. **Für KI verfügbar** erscheint erst, wenn Knowledge genau diese Freigabe und ihren Snapshot-Hash bestätigt und die Textabschnitte samt Embeddings vollständig gespeichert sind. Die Abschlusszeit und Anzahl der Textabschnitte stehen im Freigabebereich. Der Status erscheint auch in den Dokumentlisten und in **Verarbeitung**.

Bei ausstehender Indexierung aktualisiert sich die Anzeige alle fünf Sekunden, bei stabilen Zuständen alle 30 Sekunden. Hintergrund-Tabs pausieren; beim Öffnen wird erneut geprüft. Vorschau und Eingaben bleiben dabei unverändert. Ein leerer, ersetzter oder fehlerhafter Index wird gesondert angezeigt. Bei **Indexstatus nicht verfügbar** fehlt gerade die Rückmeldung; eine ältere Bestätigung bleibt dann nicht grün stehen.

Die Abfrage läuft über die bestehende Ingest-Anmeldung. Nur sichtbare Dokumente werden geprüft; der Browser erhält keine Dienst-Zugangsdaten. Die Verbindung nutzt die bereits vorhandene Knowledge-Adresse und den gemeinsamen Webhook-Schlüssel mit einem eigenen Signaturverfahren. Neue Tokens oder eine erneute Freigabe bestehender Dokumente sind nicht nötig. Für dieses Feature Ingest-Backend, Knowledge-API und Ingest-Frontend aktualisieren; die Worker können weiterarbeiten. Details: [Vertrag zum Indexierungsstatus](../contracts/indexing-status.md).

## Betriebskonfiguration

Ingest API und Worker verwenden `PORTAL_KNOWLEDGE_BASE_URL` (im Compose-Stack `http://weave-knowledge:8000`) und `PORTAL_KNOWLEDGE_WEBHOOK_SECRET`. Knowledge verwendet denselben Wert als `WEAVE_INGEST_WEBHOOK_SECRET`. `WEBHOOK_PRIVATE_HOST_ALLOWLIST` enthält nur Einträge der Form `host:port` (ein Eintrag ohne Port verhindert den Start); `weave-knowledge:8000` muss enthalten sein, z. B. `["n8n:5678", "weave-knowledge:8000"]`. Fehlt der Portal-Secret, bleibt die Portal-Publikation deaktiviert, während Ingest weiter startet. Im Kubernetes-Chart wird der gemeinsame Wert über ein vorhandenes Secret referenziert.

Knowledge benötigt außerdem das vor dem Deployment erzeugte Service-Credential `WEAVE_KNOWLEDGE_INGEST_API_TOKEN`. Der Konfigurationsrenderer spiegelt es für Ingest nach `KNOWLEDGE_INGEST_API_TOKEN`; API und beide Worker von Knowledge erhalten es als `WEAVE_INGEST_API_TOKEN`. Ein persönlicher Admin-Token ist nicht erforderlich. Dieser Lesezugang ist vom Webhook-Signaturschlüssel unabhängig. Bei Rotation Ingest und alle drei Knowledge-Container mit identischem neuem Wert neu erstellen:

```sh
docker compose --env-file deploy/.env -f deploy/docker-compose.weave.yml -f deploy/docker-compose.local.yml up -d --no-deps weave-knowledge weave-knowledge-worker weave-knowledge-worker-background
```

Der Portal-Konfigurationshinweis prüft in dieser Ausbaustufe nur das Vorhandensein von Zieladresse und Signaturschlüssel. Er ist kein Nachweis, dass der Rückabruf mit dem Dienst-Token oder die Indexierung erfolgreich ist.

Confluence-Zugangsdaten sind weiterhin nur für den jeweiligen Eigentümer nutzbar. Die optionale tägliche Aktualisierung verwendet den Umfang des zuletzt gestarteten Imports dieser Verbindung. Sie gilt noch nicht getrennt je Startseite. Neue Dokumentversionen müssen erneut geprüft und freigegeben werden; Ausnahme ist ein Import, der ausdrücklich mit automatischer Freigabe (`auto_release`, Standard: aus) gestartet wurde. Er gibt alle fertigen Dokumente jedes Laufs und jeder Synchronisierung ohne Sichtung frei, nur die Prüfungen der manuellen Freigabe (Freigaberecht, Qualitätsblock, Bestätigung bei Qualitätsstufe C) gelten weiter. Hat ein Prüfer eine Seite übersprungen oder geparkt, bevor die automatische Freigabe sie erreichte, bleibt sie in der Prüfung; eine spätere geänderte Version erbt diese Entscheidung nicht (nur ein Admin-Re-Ingest behält sie). Eine Freigabe, die ein Worker-Ausfall verhindert hat, holt der Publikations-Tick nach etwa 5 bis 10 Minuten nach (siehe [Betrieb](betrieb.md), „Verpasste automatische Freigaben“). Individuelle Confluence-Seitenrechte werden nicht automatisch übertragen.

Individuelle Confluence-Seitenrechte werden nicht automatisch als Weave-ACL übernommen. Die unten beschriebene Rücknahme entfernt Inhalte aus Knowledge, nicht aus der Importhistorie oder bereits gespeicherten Chat-Antworten.

## Confluence synchronisieren und fehlende Seiten entfernen

In der Importhistorie (`/imports`) und im einzelnen vergangenen Lauf startet
**Jetzt synchronisieren** einen inkrementellen Sync mit genau dessen Quelle,
Startseite und Optionen. Das funktioniert auch ohne aktivierten Scheduler.
Nur der Quelleigentümer kann deren Zugangsdaten nutzen; parallel aktive Läufe
derselben Quelle verhindern einen weiteren Sync.

Nach vollständigen Syncs werden zuvor importierte, nicht mehr gefundene Seiten
gemeldet. Verglichen wird nur derselbe Startbereich dieser Verbindung. Bei
abgeschnittenen Crawls, Zeitlimits oder Abruffehlern entsteht kein pauschaler
Löschvorschlag. Explizite HTTP-404/410-Antworten melden nur die konkret betroffene
früher importierte Seite. Confluence kann fehlende Berechtigungen ebenfalls als
404 melden: **Nicht mehr in Confluence gefunden** ist deshalb kein Beweis für
eine Löschung beim Quellsystem.

Im Laufdetail kann der Eigentümer **Aus Wissen entfernen** bestätigen. Das
entfernt alle noch zuordenbaren Versionen und OCR-Anhänge dieser Seite aus
Knowledge. Neuere Sync-Ergebnisse und aktive Läufe verhindern veraltete
Löschaktionen. Die Importhistorie und Freigabe-Snapshots bleiben zu
Nachvollziehbarkeitszwecken erhalten; die zurückgezogenen Jobs können nicht
erneut freigegeben werden. Wieder aufgetauchte Seiten erhalten beim nächsten
Sync einen neuen Job und benötigen eine neue Freigabe.

**Löschung ausstehend** bedeutet noch nicht gelöscht. Die Datenbank-Outbox
wiederholt fehlgeschlagene Zustellungen über den bestehenden Publication-Tick.
Erst nach bestätigter Entfernung steht **Aus Wissen entfernt**. Knowledge
entfernt Dokumenttext und Chunks und behält ausschließlich den Widerrufsbeleg
zur Job-ID, damit verspätete Freigabe-Events keine Inhalte wiederherstellen.
Details: [document.withdrawn](../contracts/events/document.withdrawn.md).

## Websites, Intranet und Quellenkatalog

Neben Dateien und Confluence lassen sich Webseiten anbinden. Die Begriffe sind dieselben wie bei Confluence: Eine **Verbindung** (Verbindungen › Websites) hält Basis-Adresse und Zugangsdaten (keine, HTTP Basic oder Bearer-Token; Formular-Login, SSO/OAuth, Kerberos/NTLM und rein per JavaScript gerenderte Seiten werden nicht unterstützt und sind im Dialog so gekennzeichnet). Eine **Quelle** entsteht unter **Quelle hinzufügen › Website / Intranet** aus Startadresse, erlaubtem Seitenumfang (nur diese Seite, Bereich unter der Startadresse, gesamte Website), optional verlinkten Dokumenten (PDF/Office, über das gewählte Verarbeitungsprofil) und einem Aktualisierungsrhythmus; sie ist immer genau einem Wissensbereich zugeordnet, in den nur dessen Eigentümer und Mitglieder importieren dürfen. Links auf andere Hosts werden nie verfolgt, `robots.txt` wird beachtet, und es gelten die Importgrenzen (`IMPORT_MAX_PAGES`, `IMPORT_MAX_DEPTH`, Byte-Caps) wie bei Confluence.

Abrufe laufen über denselben SSRF-geschützten Fetcher wie Confluence: Adressen im privaten Netz sind gesperrt, bis ein Admin an der Verbindung **Internes Ziel freigeben** setzt; die Freigabe gilt nur für den Host dieser Verbindung. Zugangsdaten werden verschlüsselt gespeichert, nur an den eigenen Origin gesendet und erscheinen weder in importierten Inhalten noch in Fehlermeldungen oder Protokollen.

Jede abgerufene Seite wird wie eine Confluence-Seite zu einem Dokument (Frontmatter `source`, `site`, `fetched_at`; bei als **Rechtsquelle** gekennzeichneten Importen zusätzlich `legal_status`, sofern die Seite einen Stand wie „Zuletzt geändert durch …“ ausweist). Der Chat zeigt zu solchen Quellen den Link, den Abrufstand und ggf. den Rechtsstand. Die Aktualisierung übernimmt nur geänderte Seiten als neue Dokumentversion; neue Stände brauchen wie immer eine Freigabe, außer die Quelle nutzt ausdrücklich die automatische Freigabe. Unter **Wissensbereich › Quellen** sind Herkunft, Umfang, Rhythmus, letzter erfolgreicher Abruf und eine lesbare Fehlermeldung je Quelle sichtbar.

Der **Quellenkatalog** (Wissensbereiche › Quellenkatalog) enthält kuratierte, wiederverwendbare Einträge – etwa einzelne Gesetze auf „Gesetze im Internet“ (vier Beispiele werden mit der Migration angelegt), kommunale Satzungen oder Herstellerdokumentation – mit Kategorie, Suche und empfohlenem Umfang. Nur Admins pflegen Einträge; ein Eintrag ist eine Vorlage und gewährt keine Leserechte: **In Wissensbereich übernehmen** öffnet die Quellenauswahl, in der Umfang und Ziel-Wissensbereich bestätigt werden. Fehlt eine Verbindung für den Host des Eintrags, wird eine Verbindung ohne Zugangsdaten automatisch angelegt und geprüft. Ein Katalogeintrag importiert nie eine ganze Domain.

Das **Glossar** im Quellenkatalog sammelt interne Abkürzungen der Organisation (eine Installation = ein Kunde, das Glossar gilt installationsweit). Jede Person mit Portalzugang schlägt Einträge vor (Abkürzung, Bedeutung, optionaler Hinweis) und sieht den Status ihrer eigenen Vorschläge; persönliche API-Tokens können nicht vorschlagen. Admins als Verantwortliche des Quellenkatalogs geben Vorschläge frei, lehnen sie ab, bearbeiten oder löschen Einträge. Freigegebene Einträge sind für alle durchsuchbar. Dieselbe Abkürzung darf mehrere freigegebene Bedeutungen haben; nur exakt gleiche Paare aus Abkürzung und Bedeutung werden abgewiesen. Unter **Wissensbereich › Glossar** wählt die Eigentümerin oder der Eigentümer eines Bereichs einzelne freigegebene Einträge aus und kann je Eintrag eine eigene Bedeutung festlegen, die in diesem Bereich Vorrang hat; alle, die den Bereich sehen, lesen sein Glossar. Der Bot erhält je Chat-Antwort die Einträge der Bereiche, die er für diese Anfrage durchsuchen darf, gruppiert nach Bereich (siehe [`/api/v1/internal/glossary`](../contracts/technical-identities.md#dienst-token-matrix)); eine abweichende Bedeutung erklärt er je Bereich. Ein abgelehnter oder gelöschter Eintrag fällt aus allen Bereichen heraus.

## API-Quellen (REST-Schnittstellen)

Neben Dateien, Confluence und Websites lässt sich jede REST-Schnittstelle mit JSON-Antworten anbinden, etwa eine Wissensdatenbank, ein Ticket- oder Produktkatalog. Jeder Datensatz wird zu einem Dokument (Markdown, Frontmatter-Metadaten, Tags); referenzierte oder angehängte Dateien werden zu Anhängen und auf Wunsch per OCR als eigene Dokumente verarbeitet. Es gilt dasselbe Modell wie bei Confluence: Verbindung → Quelle → Lauf → Prüfen und freigeben. Nichts wird indiziert, bevor es freigegeben ist, außer die Quelle nutzt ausdrücklich die automatische Freigabe. Eine Schritt-für-Schritt-Anleitung für Serviceware Knowledge (sabio) steht in [integrations/serviceware-knowledge.md](integrations/serviceware-knowledge.md).

**Verbindung** (Verbindungen › APIs). Sie hält die Basis-URL, die einen Pfad enthalten darf (z. B. `https://kb.example.com/sabio-web/services`), die Anmeldung und eine Testabfrage. Eine **Vorlage** füllt Name, URL-Hinweis, erlaubte Anmeldearten und Standardwerte vor; mitgeliefert werden „Serviceware Knowledge (sabio)“ und „Benutzerdefiniert“. Anmeldearten:

- keine, **HTTP Basic** (Benutzername und Passwort) oder **Bearer-Token**;
- **API-Schlüssel** als Header oder Query-Parameter mit frei wählbarem Namen und optionalem Präfix (z. B. `Token `). Ein Schlüssel im Query-Parameter wird erst beim Senden angehängt und steht nie in gespeicherten Adressen, Fehlermeldungen oder Links;
- **Token-Login**: Benutzername und Passwort werden an einen Anmelde-Endpunkt geschickt, das zurückgegebene Sitzungstoken wird als Header mitgesendet. Antwortet die Schnittstelle mit HTTP 401, meldet sich Weave einmal neu an und wiederholt die Anfrage einmal; bleibt es bei 401, bricht der Lauf mit „Anmeldung abgelehnt (HTTP 401)“ ab;
- **OAuth2 Client Credentials** (z. B. Keycloak): Token-URL (nur `https`), optionaler Scope, Client-ID als Benutzername und Client-Secret. Client-ID und Secret gehen als HTTP Basic an die Token-URL; das Token wird bis kurz vor Ablauf (`expires_in` minus 30 s, bei kurzlebigen Tokens höchstens die halbe Laufzeit) wiederverwendet.

Anmelde- und Token-Aufrufe folgen keiner Weiterleitung („Anmeldung fehlgeschlagen (Weiterleitung)“). Erhaltene Tokens bleiben nur im Speicher des Laufs und werden weder gespeichert noch protokolliert. **Verbindung testen** meldet sich an, führt die Testabfrage aus und prüft HTTP 2xx sowie, wenn eine Testabfrage konfiguriert ist, dass die Antwort JSON ist; ein Erfolgsfeld der Antwort wertet der Test nicht aus. Unter **Erweitert (JSON)** lässt sich die vollständige Verbindungskonfiguration bearbeiten, etwa ein eigener Anmelde-Request oder zusätzliche Header. Das Geheimnis (Passwort, Token, Schlüssel oder Client-Secret) liegt ausschließlich verschlüsselt an der Verbindung; in keine Konfiguration gehört ein Geheimnis. Wie bei Confluence sieht und nutzt nur der Eigentümer seine Verbindung.

**Quelle** (Quelle hinzufügen › API / Schnittstelle). Sie beschreibt, welche Datensätze importiert werden und wie sie abgebildet werden. Kernfelder stehen im Formular, die vollständige Konfiguration unter **JSON bearbeiten**:

- **Listenabfrage**: Methode (`GET` oder `POST`), Pfad relativ zur Basis-URL, Query-Parameter, JSON-Body, Paginierung (`none`, `offset`, `page`, `cursor` oder `next_url` aus dem Body bzw. dem `Link`-Header, mit Seitengröße bis 1000 – das Formular zeigt das Maximum der Schnittstelle an, bei Sabio 100), der Pfad zur Liste der Einträge, zur ID, zum Titel und optional zu einem Versionsfeld. Paginiert wird, bis eine Seite leer ist, dieselben IDs wie die vorige Seite liefert, die Gesamtzahl erreicht ist oder kein Cursor bzw. Folge-Link mehr kommt. Ein Folge-Link auf einen anderen Host ist ein Fehler. Paginierung im Body setzt eine `POST`-Listenabfrage voraus.
- **Detailabfrage** (Pflicht): ein zweiter Aufruf je Datensatz mit dem Platzhalter `{id}`, der in Pfad und Query URL-kodiert eingesetzt wird. IDs wie `.` oder `..`, leere IDs, IDs mit Steuerzeichen oder über 512 Zeichen werden mit einem Hinweis übersprungen. Antwortet die Detailabfrage mit einem der **Überspring-Status** (`skip_statuses`, Standard `[404, 410]`), gilt der Datensatz als nicht verfügbar und wird als übersprungen vermerkt, nicht als Fehler.
- **Abbildung**: Wurzel des Datensatzes in der Antwort, Titel, ein bis zehn Inhaltspfade (Werte werden mit Leerzeile verbunden) im Format HTML, Markdown oder Text, ein Änderungsfeld, Tags (bis 30 je Datensatz) und bis zu 40 Metadatenfelder (Schlüssel in Kleinbuchstaben, nicht reserviert). Ein **Erfolgsfeld** (z. B. `success` im Antwort-Umschlag) wird bei jeder Listen-, Detail- und Metadaten-Antwort geprüft. Eine **Link-Vorlage** (`http(s)`, Platzhalter `{id}` und `{base_url}`) ergibt den Link auf die menschenlesbare Seite des Datensatzes; ohne sie hat das Dokument keinen Link.
- **Anhänge**: Datei-IDs aus einem HTML-Attribut im Inhalt (z. B. `data-sabio-file-id`), aus einer Liste im Datensatz oder aus einer Nachschlage-Abfrage je Teil-ID, optional ein Metadaten-Aufruf je Datei und ein Download-Aufruf, auch zweistufig (der erste Aufruf liefert eine Download-Adresse). Eine mit `/` beginnende Download-Adresse wird standardmäßig an die Basis-URL angehängt (`download_url_base: base_url`, so bei Sabio); mit `origin` wird sie gegen die Host-Wurzel aufgelöst. Schlägt eine Nachschlage-Abfrage fehl, werden die übrigen Anhänge trotzdem gespeichert; eine Aktualisierung wertet den Datensatz dann als unverändert und holt fehlende Dateien beim nächsten erfolgreichen Abruf nach. Ebenso holt die nächste Aktualisierung Dateien nach, deren Download vorübergehend fehlschlug oder am Byte-Limit des Laufs scheiterte (als neue Version des Datensatzes); scheitert eine Datei dreimal in Folge, bleibt der Datensatz danach unverändert, bis sich Inhalt oder Anhangsliste ändern. Absichtlich übersprungene Dateien (nicht unterstützter Typ, Größenlimit, dauerhafter Fehler) lösen keine neue Version aus. Höchstens 50 Anhänge je Datensatz (einstellbar bis 200), höchstens `IMPORT_ATTACHMENT_MAX_BYTES` je Datei. Dateien ohne Endung erhalten eine Endung aus dem Medientyp. Verweise im Inhalt zeigen nach dem Import auf die gespeicherte Datei (`artifacts/<Dateiname>`); wird eine Datei nicht gespeichert, bleibt nur der Linktext stehen.

Pfade werden in einer einfachen Punkt-Schreibweise angegeben: `data.result`, `data["sabio-auth-token"]`, `items[0]`, `fragments[*].content` (der Stern liefert alle Werte), `$` für die Wurzel; Filter oder Ausdrücke gibt es nicht. Weil die Quellkonfiguration für Mitglieder des Wissensbereichs sichtbar ist, werden Header-, Query- und Parameternamen sowie Feldnamen im Request-Body abgelehnt, die nach Zugangsdaten aussehen (`auth`, `token`, `key`, `secret`, `passw`, `session`, `cookie`, `signature`, `jwt`), ebenso Header oder Parameter mit dem Namen des API-Schlüssel- bzw. Token-Headers der Verbindung.

**Umfang einer Quelle.** Eine Quelle ist genau eine Listenabfrage in genau einem Wissensbereich. Methode, Pfad, Query, Body und zusätzliche Header (etwa `Accept-Language`) bestimmen sie gemeinsam: Unterschiedliche Filter (etwa eine Sprache je Quelle) ergeben unterschiedliche Quellen, dieselbe Abfrage im selben Bereich aktualisiert die vorhandene Quelle. Abbildung, Detail- und Anhang-Einstellungen einer bestehenden Quelle lassen sich ändern; eine geänderte Listenabfrage wird abgelehnt („Listen-Abfrage ändern = neue Quelle anlegen“). Mehrere Quellen derselben Verbindung im selben Wissensbereich teilen sich den Stand je Datensatz-ID; sie dürfen sich deshalb nur in der Listenabfrage unterscheiden. Eine abweichende Detailabfrage (Methode, Pfad, Query, Body, Header), Abbildung (Inhalts-, Titel-, Änderungs-, Tag- und Metadatenpfade, Format, Link-Vorlage, Anhangs-HTML-Attribut, Titelpfad der Liste), ein abweichendes Versionsfeld der Liste oder abweichende Anhang-Einstellungen (ein- oder ausgeschaltet, Nachschlage-, Metadaten- und Download-Abfragen, Pfade, Höchstzahl) werden beim Speichern und beim Start eines Laufs mit HTTP 409 abgelehnt, weil gleiche IDs sich sonst gegenseitig überschreiben; solche Importe gehören in einen anderen Wissensbereich oder auf eine eigene Verbindung.

**Vorschau.** **Vorschau** ruft die erste Listenseite (höchstens 10 Einträge) und für höchstens 3 Datensätze Detail und Umwandlung ab und zeigt Gesamtzahl, Titel, Markdown-Anfang, Metadaten, Tags und die erkannten Anhänge. Anhänge werden dabei nur aus den Daten des Datensatzes aufgelistet, ohne Metadaten-, Nachschlage- oder Download-Aufrufe. Die Vorschau sendet höchstens 6 Anfragen einschließlich der Anmeldung, bricht nach 45 Sekunden mit den bis dahin gewonnenen Beispielen ab, legt nichts an und teilt sich die Wartezeit zwischen zwei Aufrufen mit **Verbindung testen**.

**Aktualisierung und Änderungserkennung.** Ein Lauf zählt zuerst alle IDs auf (bei großen Listen über mehrere Arbeitsschritte, fortsetzbar) und importiert danach die Datensätze. Ob sich ein Datensatz geändert hat, entscheidet genau ein Vergleichswert: das Versionsfeld der Liste, falls konfiguriert; sonst das Änderungsfeld des Datensatzes; sonst ein Hash über den Rohinhalt, den Titel, die Tags und die abgebildeten Metadaten (so fallen auch reine Titel-, Tag- oder Metadatenänderungen auf). Eine geänderte Abbildung (Inhalts-, Titel-, Änderungs-, Tag- oder Metadatenpfade, Format, Link-Vorlage) gilt für alle Datensätze als Änderung, auch mit Versionsfeld. Nur geänderte Datensätze werden zu einer neuen Dokumentversion, die wie immer eine Freigabe braucht. Ist ein Versionsfeld der Liste gesetzt, überspringt eine Aktualisierung unveränderte Datensätze ohne Detailabruf, sofern das bisherige Dokument noch existiert und – bei aktivierten Anhängen – der Anhangsstand bekannt ist; ein Neu-Import durch die Administration (Alles neu einlesen › Connections neu importieren) ruft dagegen alle Datensätze vollständig ab. Ohne Versionsfeld wird bei jeder Aktualisierung jeder Datensatz abgerufen; bei aktivierten Anhängen kommen je Datensatz die Anhangs-Abfragen hinzu (konfigurierte Anhangslisten und Datei-Metadaten), weil der Anhangsstand verglichen wird. Der Aktualisierungsrhythmus beträgt mindestens `IMPORT_API_MIN_INTERVAL_SECONDS` (Standard 3600 Sekunden); für große Schnittstellen wird täglich empfohlen.

**Nicht mehr gefundene Datensätze.** Fehlt bei einer Aktualisierung eine ID, die der letzte abgeschlossene Lauf derselben Quelle noch enthielt, wird der Datensatz wie bei Confluence als nicht mehr gefunden gemeldet. Das gilt nur nach einer vollständigen Aufzählung: nicht durch `IMPORT_API_MAX_ITEMS` abgeschnitten, ohne Änderung der gemeldeten Gesamtzahl zwischen den Listenseiten, ohne wiederholte Listenseite, ohne Seite ohne Liste und mit mindestens so vielen IDs wie der gemeldeten Gesamtzahl. Eine erste Listenseite ohne Liste am konfigurierten Pfad ist ein Konfigurationsfehler. Liefert eine andere API-Quelle derselben Verbindung im selben Wissensbereich den Datensatz weiterhin, gilt er nicht als fehlend, und **Aus Wissen entfernen** wird abgelehnt. IDs, die ein unvollständiger Lauf oder ein Lauf ohne Aktualisierung nicht bestätigen konnte, gibt er an den nächsten Lauf weiter; sie gehen also nicht verloren. Antwortet die Detailabfrage für einen bereits importierten Datensatz mit 404 oder 410, gilt er ebenfalls als nicht mehr gefunden, auch wenn die Aufzählung unvollständig war. Andere Überspring-Status (etwa 403) überspringen den Datensatz nur; sein bisheriger Import bleibt unverändert und wird nicht als fehlend gemeldet. Endet in einem Lauf jede Detailabfrage mit einem Überspring-Status (kein einziger Datensatz lesbar, etwa weil der Verbindung Leserechte entzogen wurden), meldet der Lauf keine fehlenden Datensätze, vermerkt den Grund und gibt die unbestätigten IDs an den nächsten Lauf weiter. Andere fehlgeschlagene Datensätze gelten nicht als fehlend. Gelöscht wird nie automatisch; der Eigentümer bestätigt im Laufdetail **Aus Wissen entfernen** (siehe [Confluence synchronisieren und fehlende Seiten entfernen](#confluence-synchronisieren-und-fehlende-seiten-entfernen)). Ein fehlender Datensatz kann gelöscht, abgelaufen oder nur nicht mehr lesbar sein.

**Netzwerk und Zugangsdaten.** Alle Abrufe laufen über denselben SSRF-geschützten Fetcher wie Confluence und Websites. Adressen im privaten Netz sind gesperrt, bis ein Admin an der Verbindung **Internes Ziel freigeben** setzt; bei API- und Website-Verbindungen gilt die Freigabe immer für genau `Host:Port` der Basis-URL, der Standardport wird mitgeschrieben (z. B. `kb.intern:443`). Zugangsdaten gehen nur an den Origin der Basis-URL (Schema, Host, Port). Bei einer Weiterleitung auf einen anderen Origin werden `Authorization`, Cookies und der API-Schlüssel- bzw. Token-Header entfernt, und eine Weiterleitung, die einen Request-Body an einen anderen Origin wiederholen würde (307/308), wird abgelehnt. Download-Adressen auf einem anderen Host (z. B. vorsignierte Speicher-URLs) werden ohne Zugangsdaten und nur ins öffentliche Internet abgerufen. Die OAuth-Token-URL erreicht ein privates Ziel nur, wenn ihr `Host:Port` in `IMPORT_PRIVATE_HOST_ALLOWLIST` steht oder sie denselben Origin wie die freigegebene Basis-URL hat; ändert ein Nicht-Admin die Token-URL oder die Basis-URL, erlischt die Freigabe. Fehlermeldungen enthalten nie Query-Strings oder Geheimnisse.

**Frontmatter.** Jedes Dokument trägt `title`, `source` (Link des Datensatzes oder Name der Verbindung), `api_source` (Name der Verbindung), `external_id`, `external_version` (Rohwert des Änderungsfelds, falls vorhanden), `fetched_at` (UTC), `content_hash` und `import_run`, danach die abgebildeten Metadatenfelder (Skalare oder Listen, je Wert höchstens 2000 Zeichen und 50 Einträge) und wie jeder Import `collection` und `collection_name`. Bei der Freigabe werden daraus `source_kind: api`, `source_url` (nur mit Link-Vorlage) und `fetched_at` übernommen; OCR-Anhänge erhalten dieselbe Herkunft. Im Portal erscheinen solche Dokumente mit der Herkunft „API“.

**Anzeige im Chat.** Mit Link-Vorlage zeigt die Quellenkarte **Quelle öffnen** und den Abrufstand. Ohne Link steht dort „API-Quelle · abgerufen am ‹Datum›“. Das Wissensgedächtnis führt solche Dokumente als „Datensatz“.

**Grenzen.** Höchstens `IMPORT_API_MAX_ITEMS` Datensätze je Lauf (Standard 5000; `IMPORT_MAX_PAGES` gilt für API-Quellen nicht), höchstens 10 000 Listenabfragen je Lauf, `IMPORT_FETCH_MAX_BYTES` je JSON-Antwort und `IMPORT_ATTACHMENT_MAX_BYTES` je Datei. Verarbeitet wird in Abschnitten zu höchstens `IMPORT_CHUNK_PAGES` Datensätzen; ein Abschnitt endet außerdem nach `IMPORT_CHUNK_BUDGET_SECONDS` (Standard 300 s, mindestens ein Datensatz) und gibt an eine Fortsetzung ab. Bekannte Einschränkung: Ein Lauf speichert alle IDs, die er gesehen hat, weil die Erkennung fehlender Datensätze sie braucht; bei sehr großen Quellen wächst der Laufzustand entsprechend.

## Migration

Vor dem Start des neuen Ingest-Images `alembic upgrade head` bis einschließlich
`0021_knowledge_withdrawals` ausführen. Zuerst Knowledge aktualisieren, danach
Ingest-API, Ingest-Worker und Frontend. Alte Knowledge-Versionen verstehen weder
den C-Override noch die Löschereignisse. Ein nicht unterstützter Löschauftrag
(HTTP 204 statt 200) wird deshalb nicht als erfolgreich zugestellt markiert.

## Ablauf für Fachbereiche

1. **Wissensbereich anlegen** öffnet direkt das Formular (`/knowledge/new`). Nach dem Speichern folgt die Quellenauswahl mit dem neuen Bereich bereits ausgewählt. Als Berechtigte sind die Mitglieder des eigenen Teams vorausgewählt. Zugriff für alle Teams erfordert eine ausdrückliche Bestätigung; ohne Teamzuordnung hilft die Administration.
2. **Quelle hinzufügen**: Dateien (auch einzelne `.eml`-E-Mails) hochladen oder eine bestehende Confluence-Verbindung und Startseite auswählen. Wähle ein Verarbeitungsprofil. Nach dem Upload ersetzt eine Abschlussansicht das Formular: **Weitere Quellen hinzufügen** behält den Wissensbereich bei; **Verarbeitung ansehen** öffnet den Fortschritt. Je nach Dokumentumfang und Auslastung kann die Verarbeitung einige Minuten dauern; die Seite muss nicht offen bleiben.
3. Unter **Prüfen und freigeben** den aufbereiteten Text lesen. Reicht die Qualität nicht aus, **Erneut verarbeiten** wählen. Erst die ausdrückliche Bestätigung und „Geprüften Stand freigeben“ speichern die Freigabe.
4. Den Fortschritt im Dokument verfolgen: **Freigegeben → Wird indiziert → Für KI verfügbar**. Die Anzeige aktualisiert sich automatisch und zeigt nach Abschluss Uhrzeit und Anzahl der durchsuchbaren Textabschnitte. Derselbe Status erscheint in der Dokumentliste des Wissensbereichs und unter **Verarbeitung**. Bearbeiten und erneutes Verarbeiten eines freigegebenen Auftrags werden mit HTTP 409 abgewiesen. Für geänderten Inhalt ist eine neue Dokumentversion notwendig.
5. **Chat** öffnet die bestehende Chatoberfläche mit derselben föderierten Weave-Anmeldung. Die Integration des Chats direkt in die Portaloberfläche folgt separat.

Im geöffneten Wissensbereich lädt **Alle als ZIP** sämtliche für den angemeldeten Nutzer sichtbaren, fertig verarbeiteten und nicht passwortgeschützten Markdown-Dateien. Das Download-Symbol in einer Dokumentzeile lädt nur dieses Markdown. Bei bereits freigegebenen Dokumenten wird immer der unveränderliche Freigabe-Snapshot exportiert; spätere lokale Änderungen können ihn nicht ersetzen. Doppelte Dateinamen werden im ZIP mit einem kurzen Dokumentbezug eindeutig gemacht. Der Export ändert weder Freigabe noch Indexierungsstatus.

Direktes Löschen freigegebener Aufträge bleibt gesperrt (HTTP 409). Fehlende Confluence-Seiten können über die oben beschriebene Rücknahme aus dem Wissen entfernt werden. Die vorhandenen OIDC-/Benutzer- und Verbindungseinstellungen bleiben unter **Administration** bzw. **Administration → Werkzeuge → Verbindungen** erreichbar. Eigene Confluence-Verbindungen sind außerdem direkt aus der Quellenauswahl erreichbar.

## Mehrfachauswahl, Überspringen und Sammelaktionen

In den Dokumentlisten (Prüfen und freigeben, geöffneter Wissensbereich) lässt sich jedes Dokument einzeln oder per Kopfzeilen-Checkbox die gesamte Seite auf einmal auswählen; die Werkzeugleiste zeigt „*n* ausgewählt" und bietet **Freigeben**, **Nicht freigeben**, **Parken** und **Löschen** für die ganze Auswahl. Eine Sammelfreigabe überspringt Dokumente, die als „nicht freigeben“ oder „geparkt“ markiert sind, statt sie stillschweigend freizugeben. Sammelfreigabe respektiert dieselben Regeln wie eine einzelne Freigabe — Qualitätsstufe C verlangt dieselbe ausdrückliche Bestätigung, und ein Dokument ohne Wissensbereich, ohne Freigabeberechtigung oder bereits freigegeben wird nicht abgelehnt, sondern übersprungen und in der Rückmeldung einzeln als Fehlergrund aufgeführt; der Rest der Auswahl läuft weiter. Sammel-Löschen lässt passwortgeschützte und bereits freigegebene Dokumente aus — die müssen einzeln behandelt werden — und ist wie jedes Löschen unwiderruflich.

**Nicht freigeben** (früher „Überspringen“) markiert ein Dokument, ohne es freizugeben oder zu löschen — für Duplikate, irrelevante Uploads oder Inhalte, die (noch) nicht in den Index sollen. Ein übersprungenes Dokument bleibt außerhalb der normalen Prüfliste, lässt sich aber jederzeit über **Nicht mehr überspringen** wieder aufnehmen und ist bis dahin weiterhin unter **Verarbeitung** sichtbar.

**Parken** stellt ein Dokument zurück, über das noch nicht entschieden ist: Es verschwindet aus der Liste „Zur Prüfung“ und ist unter **Geparkt** zu finden. In der Dokumentprüfung blättern **Zurück** und **Weiter** durch die Prüfwarteschlange („Dokument *n* von *m*“); nach einer Entscheidung geht es mit dem nächsten Dokument weiter. Offene Aufgaben und Fehler erscheinen gesammelt im Aufgaben-Eingang; **Fehler ansehen** öffnet den betroffenen Auftrag.

## Herkunft und Freigabe nachvollziehen

Die Dokumentprüfung zeigt unter **Herkunft**, woher ein Dokument stammt — Upload, Confluence-Seite (mit Link) oder Mail-Anhang — und nach einer Freigabe zusätzlich **Freigegeben von** mit dem Namen der freigebenden Person. Beides ist reine Anzeige aus bereits vorhandenen Daten (Jobquelle bzw. `DocumentRelease.owner`) und verändert keine Berechtigung.

## Ein Dokument oder einen Wissensbereich neu indizieren

**Neu indizieren** unterscheidet sich von **Erneut verarbeiten** (siehe unten): Es verarbeitet das Dokument nicht neu, sondern liefert denselben bereits freigegebenen Stand erneut an Knowledge aus und erzwingt dort einen Ersatz der bereits gespeicherten Textabschnitte statt eines Duplikat-Überspringens. Das ist sinnvoll nach einem Embedding-Wechsel oder wenn die letzte Zustellung zwar als „gesendet" gilt, aber der Index sichtbar veraltet oder unvollständig ist. Dokument- oder Wissensbereichseigentümer und Administratoren finden den Knopf in der Dokumentprüfung eines freigegebenen Dokuments; er fragt einmal nach Bestätigung und ist hervorgehoben, sobald die letzte Indizierung fehlgeschlagen ist. Für den ganzen Bereich auf einmal steht im geöffneten Wissensbereich **Wissensbereich neu indizieren**, das alle nicht zurückgezogenen Freigaben dieses Bereichs erneut einreiht.

Beide Aktionen laufen über dieselbe Zustell-Infrastruktur wie eine normale Freigabe (Outbox, Wiederholungen bei Fehlschlag); der Fortschritt ist an derselben Indizierungsanzeige ablesbar wie nach einer Freigabe. Für einen vollständigen Neuaufbau des gesamten Index — etwa nach einem Provider-Wechsel oder im Rahmen einer Notfallwiederherstellung — steht Administratoren unter **Administration → KI → Suche und Modelle → Embedding-Wechsel** „Alles neu berechnen" (mit Fortschritt und „Fehlende nachholen") und unter **Administration → Betrieb → Werkzeuge → Index-Wartung** „Index aus Freigaben neu aufbauen" zur Verfügung; beides bestätigungspflichtig und ratenbegrenzt. Details zur Notfallwiederherstellung samt der zugehörigen **Sicherung & Wiederherstellung**-Verwaltung (passphrase-verschlüsseltes Exportarchiv über Admin — als Download oder in einen S3-Bucket — oder `app/cli.py backup export|import`) stehen in [betrieb.md](betrieb.md) Abschnitt 12.

## Verarbeitung und Profilauswahl

**Verarbeitung** (`/processing`) steht direkt in der Portalnavigation. Die Seite zeigt wartende, laufende, verarbeitete und fehlgeschlagene Aufträge mit Suche und Statusfilter. Auch ältere Aufträge ohne Wissensbereich bleiben sichtbar. Aktive Aufträge werden bei sichtbarem Tab alle fünf Sekunden aktualisiert, sonst alle zwanzig Sekunden. Die Anzeige berücksichtigt die vorhandenen Eigentümer-/Teamrechte; Administratoren sehen alle Aufträge. „Verarbeitet“ bedeutet nicht „für die KI freigegeben“ oder „indexiert“.

Im normalen Quellenablauf werden nur diese Profile angeboten, sofern der Server sie liefert:

| Auswahl im Portal | Technisches Profil | Verwendung |
| --- | --- | --- |
| Standard – schnell | `ppocrv6_tiny_structurev3` | Kleine Modelle für Text, Layout und Tabellen |
| Gründlich – komplexe Dokumente | `ppocrv6_medium_structurev3` | Größere Modelle für anspruchsvolle Layouts; mehr Rechenzeit |
| Eingerichtete KI-Modelle | `vl:<connection_id>` | Nur aktivierte VL-Verbindungen aus **Administration → KI-Verbindungen** |

Ein KI-Modell verarbeitet jede Seite einzeln. Scheitert eine Seite auch nach
den automatischen Wiederholungen (bei Überlastung oder Netzfehlern), schlägt
ein PDF fehl; die Meldung nennt die Verbindung und die Seite. Ein Text ohne Layout als Ersatz entsteht
dann nicht. Im Profilvergleich gilt das je Variante.

Ein gesetzter Serverstandard wird übernommen, wenn er zu diesen angebotenen Optionen gehört; andernfalls wird das erste verfügbare Portalprofil vorausgewählt. Die Auswahl wird als `profile_id` beim Start genau des neuen Upload-Auftrags gespeichert. Für Confluence wird sie als `ocr_profile_id` mit `ocr_attachments=true` übergeben: Das Profil verarbeitet unterstützte Anhänge, die Seiteninhalte werden direkt aus Confluence übernommen. Die vollständige technische Profilauswahl bleibt unter **Administration → Werkzeuge → Verarbeitung testen** verfügbar.

## Qualitätsstufen

Nach der automatischen Verarbeitung bewertet die Qualitätsprüfung das Ergebnis mit einer Stufe:

- **Stufe A** – sehr gut lesbar, direkt geeignet.
- **Stufe B** – gut, aber mit Hinweisen; sorgfältig prüfen.
- **Stufe C** – Qualitätsmängel; eine bewusste Freigabe ist erst nach inhaltlicher Prüfung möglich.
- **Ohne Bewertung** – es liegt keine automatische Prüfung vor.

Die Stufe ergibt sich aus einem Gesamtwert, der sich aus mehreren Signalen zusammensetzt: OCR-Konfidenz (Stichprobengröße der gemessenen Werte), Strukturqualität, Textqualität (abzüglich eines Rauschanteils) sowie einer separaten, regelbasierten Feldprüfung (z. B. IBAN, Datum, verwaiste Labels), deren Auffälligkeiten unabhängig von der Stufe angezeigt werden. Ab einem Gesamtwert von 90 % vergibt die Prüfung Stufe A, ab 75 % Stufe B, darunter Stufe C.

Ein Dokument hat manchmal **keine Qualitätsstufe**, weil

- die Verarbeitung noch nicht abgeschlossen ist,
- die Verarbeitung fehlgeschlagen ist,
- es vor Einführung der automatischen Qualitätsprüfung verarbeitet wurde (ältere Dokumente),
- es über Confluence importiert wurde – Confluence-Importe durchlaufen keine OCR-Qualitätsprüfung.

Im Portal lassen sich Dokumentlisten überall nach Qualitätsstufe filtern (Alle · A · B · C · Ohne Bewertung), und die Dokumentprüfung erklärt die vergebene Stufe samt Signalen, Schwellenwerten und Gesamtwert unter „Warum Stufe X?“.

## Ein Dokument erneut prüfen (mit anderem Profil neu verarbeiten)

In der Dokumentprüfung können Dokument- oder Wissensbereichseigentümer und Administratoren **Erneut verarbeiten** wählen. Die Auswahl bietet dieselben verständlich benannten StructureV3-Profile und aktivierten KI-Verbindungen wie der Quellenablauf. Nach der Profilauswahl ersetzt **Neu verarbeiten** den bisherigen Entwurf. Die Abschlussansicht führt zur **Verarbeitung**; anschließend wird das neue Ergebnis erneut geprüft und ausdrücklich freigegeben.

Auch ein Qualitätsblock erlaubt eine erneute Verarbeitung. Bereits freigegebene Stände bleiben unveränderlich. Confluence-Seitentext wird direkt importiert und lässt sich nicht durch ein OCR-Profil neu aufbereiten; unterstützte Anhänge können nach abgeschlossenem Import erneut verarbeitet werden.

`GET /api/v1/portal/documents/{id}` liefert dafür `profile_id` und `can_reprocess`. `POST /api/v1/portal/documents/{id}/reprocess` erwartet `profile_id` und den `markdown_sha256` der geprüften Vorschau. Der Server prüft Eigentümer-/Adminrechte, den aktuellen Stand und die Profilverfügbarkeit, bevor er Ausgaben entfernt und genau diesen Auftrag erneut einreiht. Eine zwischenzeitliche Änderung oder Freigabe führt zu HTTP 409. Leserechte allein erlauben keine erneute Verarbeitung über den Portal-Endpunkt. Der Neustart erstellt keine Freigabe.

### Drei Profile vergleichen

Überall, wo **Erneut verarbeiten** angeboten wird (dieselben Personen, nur unveröffentlichte Entwürfe), öffnet **Profile vergleichen** die Seite `/reviews/<id>/benchmark`. Vorausgewählt sind drei verschiedene Profile: Standard, Gründlich und das nächste sichtbare Profil. Jede Auswahl lässt sich vor dem Start innerhalb der für dich sichtbaren Profilliste tauschen; mit **Erweiterte Optionen** (persönliche Einstellungen) gehören dazu alle für dich freigegebenen Profile. Bietet die sichtbare Liste weniger als drei Profile, ergänzt das Portal die Vorauswahl aus den übrigen vom Server erlaubten Profilen, damit der Vergleich immer mit drei startet.

Alle drei Varianten verarbeiten dieselbe gespeicherte Originaldatei als eigene, verborgene Aufträge: Sie erscheinen in keiner Liste, Zählung oder Statistik und lösen keine Webhooks aus, laufen aber wie jeder Verarbeitungsauftrag über die OCR-Warteschlange und belegen dort Worker-Plätze. Ein einzelnes Profil lässt sich weder abbrechen noch neu starten; ein neuer Vergleich löscht auch noch laufende Varianten, deren bereits begonnene Verarbeitung im Worker aber zu Ende läuft. Sobald alle Varianten fertig oder fehlgeschlagen sind, stehen die Ergebnisse abschnittsweise in drei Spalten nebeneinander. Abschnitte mit Unterschieden sind hervorgehoben, ein Abschnitt, der in einem Ergebnis fehlt, ist dort als „Abschnitt fehlt in diesem Ergebnis“ markiert, und **Nur Unterschiede** blendet gleiche Abschnitte aus. Je Variante stehen Status, Qualitätsstufe, Dauer und ein Hinweis, wenn das Ergebnis über die Ausweichverarbeitung entstand.

**Diese Version übernehmen** ersetzt die vollständige Extraktion des Dokuments an Ort und Stelle (Markdown, Qualitätsbewertung, Profil, ggf. Artefakte); das bisherige Profil bleibt als `previous_profile_id` erhalten. Bearbeitungsverlauf und eine Zurückstellen-/Nicht-freigeben-Entscheidung werden wie beim Neuverarbeiten zurückgesetzt, die beiden anderen Varianten gelöscht. Das übernommene Ergebnis trägt die Identität des Dokuments (`job_id`, Version, Wissensbereich) im Frontmatter, und ein am Dokument hinterlegter Webhook erhält wie nach dem Neuverarbeiten `job.finished` und `document.processed`. Hat sich das Dokument seit dem Start geändert, wurde es freigegeben oder läuft es gerade, lehnt der Server die Übernahme mit HTTP 409 ab. Pro Dokument gibt es einen offenen Vergleich: Ein neuer Vergleich ersetzt einen noch nicht übernommenen, und das Löschen des Dokuments löscht auch seine Vergleiche.

API: `POST /api/v1/portal/documents/{id}/benchmark` (`profile_ids` – genau drei verschiedene – und `markdown_sha256`, Antwort 202), `GET /api/v1/portal/documents/{id}/benchmark` (letzter Vergleich oder `null`; `sections` erst, wenn alle Varianten abgeschlossen sind) und `POST /api/v1/portal/documents/{id}/benchmark/adopt` (`variant_job_id`, `markdown_sha256`). `GET /api/v1/portal/documents/{id}` liefert `can_benchmark`. Der Server prüft die Profile gegen dieselbe Liste wie `/api/v1/paddle/capabilities`.

## Wissensbereiche administrieren

**Administration → Wissensbereiche** ist die Startansicht für Admins. Sie enthält alle Bereiche, einschließlich leerer Bereiche und Bereiche anderer Eigentümer. Neben den Berechtigten werden Eigentümer, Dokumentzahl und Bearbeitungsstände angezeigt. Admins können Namen, Beschreibung und berechtigte Teams über den bestehenden Collection-Endpunkt ändern. Eine leere Auswahl eingeschränkter Teams kann nicht gespeichert werden; der Wechsel von ausgewählten Teams zu **Alle angemeldeten Teams** verlangt eine ausdrückliche Bestätigung. Bestehende Teamnamen werden beim Bearbeiten erhalten, auch wenn sie nicht mehr in der aktuellen Teamliste stehen.

`GET /api/v1/portal/admin/collections` ist ausschließlich für Administratoren erreichbar. Zähler werden in SQL aggregiert und liefern keine Dokumentinhalte. `review_count` zählt fertige, nicht leere und nicht passwortgeschützte Dokumente ohne Freigabe, deren Import abgeschlossen ist und deren Qualitätsprüfung nicht blockiert. `released_count` zählt gespeicherte Freigaben unabhängig vom Zustellstatus. `GET /api/v1/portal/activity` liefert die Verarbeitungsliste mit der bestehenden Auftrags-Sichtbarkeit.

## Chat-Modell administrieren

Unter **Administration → Chat & LLM** pflegen Administratoren den OpenAI-kompatiblen Endpoint, Modellnamen, optionalen API-Key, Timeout und eine optionale globale Temperatur. Der Key wird verschlüsselt gespeichert und in der Oberfläche nur als „vorhanden“ angezeigt. Nach dem Speichern prüft **Verbindung testen** den echten `/chat/completions`-Pfad mit einer kleinen Anfrage. Aktivierte Änderungen gelten ab dem nächsten direkten Chat-Turn für alle Runtime-Replikate; ein Neustart ist nicht nötig. n8n-Bots verwenden weiterhin das im jeweiligen n8n-Flow konfigurierte Modell.

Unter **Weitere LLM-Endpunkte** legen Administratoren zusätzliche, benannte Endpunkte an (seit v0.7.1), etwa ein Modell mit nativen Tool-Aufrufen. Die ID besteht aus Kleinbuchstaben, Ziffern und Bindestrichen; der **Anzeigename** erscheint später in der Modellauswahl im Chat. Jeder Endpunkt lässt sich einzeln testen, deaktivieren und löschen — solange ein Bot ihn verwendet, verweigert Ingest das Löschen. Im Bot-Formular legt **LLM-Endpunkt** fest, womit der Bot antwortet (leer = zentraler Endpunkt); **Im Chat zur Auswahl anbieten** gibt Nutzern pro Chat die Wahl zwischen diesem und weiteren Endpunkten, **Alle aktiven Endpunkte** entspricht `['*']`. Ein Subagent im Agentenmodus kann einen eigenen Endpunkt nutzen; zur Wahl stehen nur Endpunkte mit Tool-Aufrufen. In YAML-Bots heißen die Felder `model.endpoint` und `model.endpoints`.

## Erscheinungsbild anpassen

Unter **Administration → Betrieb → Erscheinungsbild** legen Administratoren das Branding für Portal und Chat fest (seit v0.7.25). **Primärfarbe** (Schaltflächen, Links, aktive Navigation, Fokus) und **Akzentfarbe** (hinterlegte Flächen wie aktive Reiter) werden als Hex-Code eingegeben, z. B. `#1d6a53`; ohne Akzentfarbe gilt die Primärfarbe. Text- und Kontrastfarben für helles und dunkles Theme leitet Ingest daraus ab, die gespeicherte Palette wird im Reiter angezeigt. **Standard** setzt eine Farbe zurück.

**Logo** und **Lade-Animation** werden als SVG, GIF oder PNG hochgeladen (höchstens 1 MiB). Das Logo ersetzt das Weave-Zeichen überall, wo es erscheint (Seitenleiste des Portals, Antworten im Chat, Anmeldeseiten), und wird zum Symbol im Browser-Tab. Die Lade-Animation — ein animiertes SVG oder GIF — wird gezeigt, solange etwas läuft; ohne eigene Animation erscheint das Logo, ohne beides das bewegte Weave-Zeichen. Bei aktivierter Einstellung „Bewegung reduzieren“ zeigt die Oberfläche statt der Animation das Logo. Der Dateityp wird am Inhalt erkannt; SVG-Dateien mit Skripten, Event-Handlern, externen Verweisen oder DTD werden abgelehnt.

Ohne Einstellungen sieht alles aus wie bisher. Im Portal sieht der speichernde Admin die Änderung sofort, alle anderen beim nächsten Laden einer Seite; im Chat greift sie nach spätestens gut einer Minute (Zwischenspeicher in Ingest, weave-api und Chat). Lesend sind die Einstellungen ohne Anmeldung erreichbar (`GET /api/v1/branding` in Ingest, `GET /v1/branding` in weave-api), damit auch die Anmeldeseiten sie zeigen; geändert werden sie nur über die Admin-Endpunkte unter `/api/v1/auth/admin/branding`. Farben und Dateien sind Teil der Sicherung.

## Einzelne E-Mails

E-Mails werden als `.eml`-Datei über **Quelle hinzufügen → Dateien hochladen** verarbeitet. Nachrichtentext und unterstützte Anhänge werden in einem gemeinsamen Markdown-Ergebnis aufbereitet; nicht unterstützte oder fehlgeschlagene Anhänge erscheinen als übersprungene Abschnitte. Das gesamte Ergebnis bleibt bis zur manuellen Freigabe außerhalb des regulären RAG-Imports.

Die separate Mail-API `/api/v1/mail/*` und ihre Inbox-Oberfläche sind entfernt. Alte `/mail`-Lesezeichen führen zur Quellenauswahl, alte Mail-Detail-Links zur Verarbeitung. Bestehende Mail-Daten und zugehörige Aufträge werden durch diese Änderung nicht gelöscht. Einzelheiten: [E-Mail-Dateien hochladen](integrations/mail-ingestion.md).

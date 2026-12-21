# Betrieb

Diese Seite ordnet ein und verweist. Die maßgebliche Fassung ist
[docs/betrieb.md](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md)
im Repository — dort stehen die Variablentabellen, die Kommandos und die
stillen Fehlkonfigurationen. Was hier steht, ist die Reihenfolge, in der man
das liest, und die zwei Dinge, die man vorher wissen muss.

## Woraus der Stack besteht

Sechs Anwendungsdienste, jeder ein eigener Prozess mit eigenem Image:

- **Ingest** — Verarbeitung, Freigabe, Wissensportal. Besitzt Nutzer, Gruppen,
  OIDC-Verbindungen, Wissensbereiche und Bots und ist damit der
  Identitätsanbieter der Plattform.
- **Knowledge** — Indexierung: Chunking, Embeddings, Chunk-Store; optional
  das Wissensgedächtnis (Zusammenfassungen je Dokument und Bereich).
- **Retrieval** — hybride Suche. Ohne eigene Datenbank; er liest
  Knowledges Datenbank über eine reine `SELECT`-Rolle mit.
- **Runtime** — Bots, LLM-Aufrufe, Delegation an n8n.
- **Weave-API** — Gateway für Tokens, Sitzungen, Gespräche.
- **Tools** — MCP-Dienst und REST-Spiegel für rechtegebundene Suche.
  MCP-Clients wie VS Code können sich dort über das SSO der Organisation
  anmelden (Entra ID oder Keycloak).

Dazu zwei Weboberflächen (Wissensportal und Chat), eine Desktop-App
([bl0rb/WeaveDesktop](https://github.com/bl0rb/WeaveDesktop), eigenes
Repository mit eigenen Installern auf `desktop-v*`-Tags) und zwei **optionale**
CPU-Modelldienste, Embeddings und Reranker. Ohne sie läuft der Stack mit
Attrappen-Providern: er startet, indiziert und antwortet, nur eben mit
bedeutungslosen Vektoren und Platzhaltertext. Das ist die Voreinstellung und
Absicht — ohne Zutun geht kein Modellaufruf an einen externen Dienst, der Stack
lässt sich also bewerten, bevor Daten oder Budget das Haus verlassen.

Die Anwendungscontainer teilen sich ein Bridge-Netz (`weave_netbridge`);
PostgreSQL und Redis liegen nur in einem zweiten, internen Netz
(`weave_data`) mit den Diensten, die Daten halten. Getrennt werden die
Anwendungsdienste untereinander also nicht durch das Netz, sondern durch den
Bearer-Token, den jeder von ihnen verlangt; ein nicht gesetzter Token führt
zu `503`, nicht zu einer offenen Tür. Die Details dazu stehen im Abschnitt
[Network design](https://github.com/bl0rb/Weave#network-design) der
Wurzel-README.

## Die Konfiguration entsteht aus weave.yaml

`deploy/.env` wird **nicht von Hand bearbeitet**. Die Datei wird von
`scripts/weave_config.py` aus
[weave.yaml](https://github.com/bl0rb/Weave/blob/main/weave.yaml) erzeugt
— `render` schreibt sie, `check` prüft eine bestehende. Beide Befehle stehen
mit ihren Optionen in
[Abschnitt 11 von betrieb.md](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#11-deklarative-konfiguration-weaveyaml).

Der Grund ist nicht Bequemlichkeit. Mehrere Werte müssen über Dienstgrenzen
hinweg zeichengleich sein, teils unter unterschiedlichen Variablennamen. Wer
sie von Hand einträgt, erzeugt Abweichungen, die sich später als unerklärtes
401 oder 503 an einer Dienstgrenze zeigen — oder gar nicht, sondern nur als
leere Trefferliste. `render` berechnet jeden geteilten Wert genau einmal und
spiegelt ihn in alle betroffenen Variablen; `check` findet die Abweichung,
bevor sie im Betrieb auffällt.

Geheimnisse stehen nie im Klartext in `weave.yaml`. Ein Eintrag mit
`secret: true` trägt nur den Namen der Umgebungsvariable, aus der `render` den
Wert zur Laufzeit liest. `weave.yaml` ist deshalb committet, `deploy/.env` ist
gitignoriert. Wo die Geheimnisse selbst herkommen — direnv, Passwort-Manager,
CI-Secret-Store — ist offen.

Nach jeder Änderung an einem Geheimnis oder einem Endpunkt: `check` laufen
lassen. Die dahinterliegende Secrets-Strategie beschreibt
[ADR-0003](https://github.com/bl0rb/Weave/blob/main/docs/adr/0003-secrets-strategie.md).

## Zwei Dinge vor dem ersten produktiven Einsatz

Beide betreffen die ausgelieferte Konfiguration, nicht einen Fehler. Beide sind
im Abschnitt
[Network design](https://github.com/bl0rb/Weave#network-design)
der Wurzel-README belegt.

### Alle veröffentlichten Host-Ports binden an 0.0.0.0

Der Compose-Stack veröffentlicht fünf Host-Ports, je einen für einen Dienst,
den ein Client außerhalb des Stacks braucht: Wissensportal-Oberfläche (3000),
Ingest-API (8000), Chat-Oberfläche (3001), das Gateway Weave-API (8004) und
den MCP-Server von Tools (8008). Keiner der `ports:`-Einträge trägt eine
Bind-Adresse; auf einem erreichbaren Host sind damit alle fünf im Netz.
Knowledge, Retrieval, Runtime, Tools-REST, Embeddings, Reranker, PostgreSQL
und Redis haben keinen Host-Port; ein n8n, das die Tools-REST-Schnittstelle
ruft, tritt dem Netz `weave_netbridge` bei.

Wer den Stack nicht auf einem isolierten Host betreibt, setzt den Einträgen,
die nur lokal erreichbar sein müssen, ein `127.0.0.1:` voran oder stellt eine
Firewall davor. Dass die Dienste ihrerseits fail-closed einen Token
verlangen, ist die zweite Linie, nicht die erste.

Dass Ingest-API und Wissensportal **beide** für Nutzer erreichbar sein müssen,
ist kein Versehen: die Portal-Oberfläche proxyt nicht, der Browser ruft die API
direkt auf.

### Es gibt nirgends TLS oder einen Reverse Proxy

Der Compose-Stack enthält keinen Reverse Proxy, kein Ingress und keine
Zertifikatsbehandlung. Jeder veröffentlichte Port und jeder interne Sprung ist
einfaches HTTP. (Das Helm-Chart unter `deploy/charts/weave` rendert zwar
Ingresses, bringt aber weder Hostnamen noch Zertifikate mit; jeder Ingress
ist ab Werk aus.) TLS vor dem Stack zu terminieren, ist Aufgabe des Betreibers;
[deploy/README.md](https://github.com/bl0rb/Weave/blob/main/deploy/README.md)
führt das unter „Production Notes“ als einen der Schritte auf.

Praktisch heißt das: so wie ausgeliefert setzt der Stack einen abgeschotteten
Host voraus. Für einen direkt erreichbaren Host fehlen ihm die Bindung an
`127.0.0.1` und die TLS-Terminierung; beides muss der Betreiber ergänzen.

## Mehrere Repliken im Cluster (ab v0.7.0)

Seit v0.7.0 hält kein Dienst mehr Zustand, den nur er kennt. Ingest legt
Originale, Ergebnisse und Bilder in seiner PostgreSQL-Datenbank ab statt auf
einem gemeinsamen Dateivolume; Backend- und Worker-Pods teilen sich keine
Dateien mehr, jeder hat nur ein flüchtiges Arbeitsverzeichnis. Damit lässt sich
jeder Dienst im Helm-Chart auf mehrere Repliken stellen, per HPA nach CPU oder
— für den OCR-Pool, als Schalter — per KEDA (ab 2.14) nach der Summe aus
wartenden und laufenden OCR-Aufträgen. Ab Werk ist jedes Autoscaling aus.
Eingeschaltet baut es langsam ab: Worker höchstens einen Pod alle zwei
Minuten nach zehn Minuten niedriger Last, Webdienste einen Pod je Minute nach
fünf Minuten. Die OCR-HPA nach CPU verlangt ein CPU-Limit
(`ingestWorker.resources.limits.cpu`). Kann ein Dienst mehr als eine Replik
haben, bekommt er ein PodDisruptionBudget, ein `kubectl drain` räumt dann
einen Pod nach dem anderen. Zum Einsparen von Knoten räumen
Cluster-Autoscaler und Karpenter Knoten mit OCR-Pods ab Werk nicht. Jeder
Pod hat ab Werk CPU- und
Speicher-Requests, an denen eine CPU-HPA misst; Startwerte und ihre Summe
stehen in `docs/betrieb.md` §13.

Drei Dinge, die man dazu wissen sollte:

- **OCR hat einen eigenen Worker-Pool.** Lange OCR-Aufträge laufen auf der
  Queue `weave.ingest.ocr`; Confluence-Import, Webhooks und Freigaben auf
  `weave.ingest.default` in einem zweiten Pool. Ein Import wartet so nie
  hinter einem Scan, im Helm-Chart wie im Compose-Stack
  (`weave-ingest-worker` und `weave-ingest-worker-io`).
- **Einzelne Dokumente überholen Massen-Starts.** Ein Upload von bis zu drei
  Dateien im Portal, eine Neuverarbeitung oder ein Profilvergleich läuft auf
  der interaktiven Spur
  `weave.ingest.ocr.interactive`. Jeder OCR-Worker bedient beide Spuren
  abwechselnd: Startet jemand einen Wissensbereich mit 500 Dokumenten, ist
  ein einzelnes Dokument trotzdem spätestens am zweiten frei werdenden Platz
  dran.
- **Abgebrochene Aufträge kommen von selbst wieder.** Jeder laufende Auftrag
  meldet sich alle 30 Sekunden in der Datenbank. Bleibt das Lebenszeichen zwei
  Minuten aus, stellt der Reaper den Auftrag beim nächsten Publication-Tick
  (alle 30 Sekunden) neu ein — nach einem Absturz also nach etwa zwei Minuten.
  Beim Herunterskalieren oder Update darf ein laufender OCR-Auftrag im
  Helm-Pfad ab Werk zu Ende laufen (Abschaltfrist 1830 Sekunden). Mit
  Modell-Cache auf ReadWriteOnce (Recreate) sind es nur 120 Sekunden, in
  denen der Auftrag weiter Lebenszeichen sendet; dann kommt er nach etwa
  dreieinhalb bis viereinhalb Minuten wieder. Der Auftrag beginnt von
  vorn, mit demselben Profil, auch über eine VL-Verbindung. Ein Abbruch durch
  Update, Herunterskalieren oder Drain zählt dabei nicht als Absturz; erst
  mehr als sechs solche Abbrüche in Folge beenden den Auftrag. Geht derselbe
  Auftrag dagegen mehr als dreimal hintereinander durch einen Absturz
  verloren, gilt er als fehlgeschlagen; auf den schweren Profilen
  (`ppocrv6_medium…`, `ppocrv6_small…`) schon beim zweiten Absturz, mit dem
  Hinweis, es mit einem kleineren Profil erneut zu versuchen.
- **Zu lange Aufträge scheitern sichtbar.** Braucht ein Auftrag länger als das
  Zeitlimit (Vorgabe 25 Minuten), endet er als fehlgeschlagen, mit dem Limit
  in der Meldung. Ein PDF wird dann nicht mehr still als einfacher Text ohne
  Layout fertig. Diesen Ersatzweg (pypdf) nimmt Weave nur noch, wenn die
  Texterkennung selbst scheitert, und vermerkt das jedes Mal als Warnung im
  Worker-Log. Reagiert die Texterkennung auch nach dem harten Limit (Vorgabe
  30 Minuten) nicht, endet der Auftrag sofort als fehlgeschlagen („Hard time
  limit … exceeded“) und Celery beendet den Prozess; der Auftrag wird nicht
  erneut eingestellt, weil er nur wieder am Limit enden würde. Das gilt für
  den üblichen Prefork-Pool; GPU-Worker mit `CELERY_WORKER_POOL=solo` kennen
  keine Zeitlimits.
- **Das Chart rechnet die Datenbankverbindungen nach.** Maximale Repliken
  (bei Autoscaling `maxReplicas`) mal Verbindungen je Pod, summiert über
  Ingest, Knowledge, Retrieval und API, plus `postgresql.reservedConnections`
  (Standard 15) darf `postgresql.maxConnections` (Standard 270) nicht
  überschreiten. Worker-Pods mit langer Grace-Frist zählen bei RollingUpdate
  oder Autoscaling doppelt, weil drainende Pods ihre Verbindungen halten.
  Sonst bricht schon `helm template` ab und nennt die mitgezählten Dienste
  (ohne Zahlen), statt dass im Betrieb später Verbindungen fehlen.

Diese Chart-Version ist für **neue Installationen** gedacht: Dateien, die eine
ältere Version auf ihrem Volume abgelegt hat, werden nicht übernommen.
Einzelheiten und alle Stellschrauben:
[betrieb.md, Abschnitt 13](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#13-skalierung-im-cluster-helm);
die Entscheidungen dahinter und was bewusst auf später verschoben ist (S3,
Datenbankoptimierung):
[docs/plan-skalierung-datenbank.md](https://github.com/bl0rb/Weave/blob/main/docs/plan-skalierung-datenbank.md).

## Was seit v0.7.3 dazugekommen ist

Die Punkte, die den Betrieb betreffen, in der Reihenfolge, in der sie einem
begegnen. Die vollständige Liste je Version steht im
[Changelog](https://github.com/bl0rb/Weave/blob/main/services/ingest/CHANGELOG.md),
die fachliche Seite auf [[Was-ist-neu]].

- **Der Registry-Sync braucht keinen persönlichen Admin-Token mehr.**
  `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` ist ein dediziertes Service-Credential,
  das vor dem ersten Start erzeugt wird; der zyklische Schritt der
  Erstinbetriebnahme ist entfallen, und der erste Administrator lässt sich
  über Bootstrap-Variablen automatisch anlegen
  ([betrieb.md, Abschnitt 3](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#3-erstinbetriebnahme)).
  Alte Admin-Tokens, die noch als Service-Secret dienen, nach der Umstellung
  widerrufen.
- **S3 als Objektspeicher** (v0.7.11): mit `OBJECT_STORAGE_BACKEND=s3` gehen
  neue Originale, Bilder und Markdown in einen S3-kompatiblen Bucket;
  Migration in beide Richtungen läuft im Betrieb, unterbrechbar und
  wiederholbar, über `storage migrate`. Jedes Objekt kennt sein Backend, ein
  gemischter Bestand bleibt lesbar. Optional serverseitige Verschlüsselung
  per Header (v0.7.12). Sicherungen lassen sich seit v0.7.16 direkt in den
  Bucket schreiben und von dort wiederherstellen
  ([Abschnitt 6.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#61-objektspeicher-postgresql-oder-s3),
  [Abschnitt 12](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#12-desaster-recovery)).
- **Laufende Konfiguration in der Oberfläche** (v0.7.16): **Administration →
  Betrieb & Sicherheit → Konfiguration** zeigt, womit Ingest tatsächlich läuft
  — jede Einstellung mit „Angepasst“ oder „Standard“, Geheimnisse maskiert —,
  testet Datenbank, Redis, S3 und Sicherungsverzeichnis und exportiert als
  `.env` oder JSON ohne Klartext-Secrets. Die Seite ändert nichts; die Quelle
  bleibt `weave.yaml`
  ([Abschnitt 11.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#111-laufende-konfiguration-in-der-oberfläche)).
- **Wissensgedächtnis** (v0.7.9, Opt-in): `KNOWLEDGE_MEMORY_MODE` in
  `weave.yaml` auf `extractive` oder `llm`; Standard `off`. Knowledge bekommt
  eine neue Tabelle, und in Produktion braucht die Leserolle von Retrieval
  ein `GRANT SELECT` darauf, sofern die Default-Privilegien neue Tabellen
  nicht schon abdecken
  ([ADR-0009](https://github.com/bl0rb/Weave/blob/main/docs/adr/0009-wissensgedaechtnis.md)).
- **Desktop-App** (v0.7.8): in Weave-API `NATIVE_LOGIN_ENABLED` setzen (Standard
  aus), damit die App den Login auf einer lokalen Adresse entgegennehmen darf;
  `CHAT_PUBLIC_URL` für „Im Web öffnen“ und `WEAVE_API_PUBLIC_BASE_URL` für die
  Einrichtung per Klick aus dem Web-Chat. Serveradresse und Tastenkürzel
  lassen sich per MDM/Intune vorgeben.
- **Selbstbedienung für persönliche API-Tokens ist aus** (v0.7.14):
  `SELF_SERVICE_API_TOKENS_ENABLED` in Weave-API schaltet „API-Zugang“ im
  Chat wieder frei. Vorher ausgestellte Tokens bleiben gültig.
- **Confluence-Importe laufen von selbst weiter** (v0.7.12): ein Lauf, dessen
  Worker gestorben ist, wird vom Stale-Run-Reaper im Publication-Tick erneut
  eingereiht, sobald er zehn Minuten keinen Fortschritt gemeldet hat, und ab
  seinem gespeicherten Stand fortgesetzt;
  vorübergehende Confluence-Fehler (429, 5xx, Netz) werden mit Backoff
  wiederholt. `IMPORT_MAX_RECOVERIES` (Standard 5) begrenzt das je Lauf.
- **Website-Quellen** (v0.7.17) laufen über denselben SSRF-geschützten
  Fetcher wie Confluence. Adressen im privaten Netz sind gesperrt, bis ein
  Administrator sie an genau dieser Verbindung freigibt; `robots.txt` wird
  beachtet, die Importgrenzen gelten wie bei Confluence.
- **Bots exportieren und importieren** (v0.7.12): Bot-Dokumente ohne
  Geheimnisse und Freigaben, für Versionierung und Übertragung zwischen
  Umgebungen
  ([Abschnitt 9.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#91-bots-exportieren-und-importieren)).
- **Getrennte Signaturschlüssel für Delegation und n8n** (v0.7.37, harter
  Schnitt): `WEAVE_DELEGATION_SECRET` signiert nur noch Delegations-Tokens,
  Aufrufe an n8n signiert der neue `WEAVE_N8N_WEBHOOK_SECRET`
  ([Abschnitt 9.0](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#90-schlüsseltrennung-n8n-harter-schnitt)).
- **Versionsübersicht** (v0.7.39): jeder Dienst meldet sein Release
  (`WEAVE_VERSION`) im Health-Check; **Administration → Systemstatus** listet
  sie, und das Portal warnt, wenn eine Installation gemischte Versionen
  fährt.
- **LLM-Zugang je Wissensbereich** (v0.7.40, harter Schnitt): nach dem Update
  ist kein Bereich für ein Sprachmodell genehmigt, der Chat durchsucht keinen,
  bis ein Administrator unter **Administration → Bots & KI → LLM-Zugänge**
  genehmigt
  ([Abschnitt 3.5](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#35-upgrade-hinweis-llm-zugang-je-wissensbereich-harter-schnitt)).
- **Technische Identitäten für Chat und Dokumente** (v0.7.41): `wti_…`-Tokens
  bekommen Befugnisse (`search`, `chat`, `documents:read`, `documents:write`)
  und Bots; bestehende behalten nur `search`
  ([Abschnitt 3.6](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#36-upgrade-hinweis-technische-identitäten-für-chat-und-dokumente)).
  mTLS für externe MCP-Anbindungen gibt es seit v0.7.38
  ([Abschnitt 9.2](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#92-mtls-für-externe-mcp-anbindungen)).
- **Such-API, Einstufung und Such-Statistik** (v0.7.42): `POST /v1/search`
  lässt laut Frontmatter ungültige Dokumente weg, jeder Wissensbereich startet
  als „Nur intern“, und zwei Knowledge-Migrationen sperren beim Start kurz
  bzw. bauen Volltext-Indexe
  ([Abschnitt 3.7](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#37-upgrade-hinweis-such-api-einstufung-und-such-statistik)).
- **Lizenz:** ab v0.7.9 MIT mit Commons Clause. Nutzen, ändern und selbst
  betreiben, auch innerhalb der Organisation, bleibt frei; verkaufen oder als
  Hosting-, Beratungs- oder Supportleistung anbieten nicht. Versionen bis
  v0.7.8 bleiben unter reiner MIT-Lizenz
  ([LICENSE](https://github.com/bl0rb/Weave/blob/main/LICENSE)).

Migrationen laufen wie immer beim Update automatisch mit. Die Reihenfolge beim
Ausrollen hängt am Release und steht in dessen Upgrade-Hinweis im
Betriebshandbuch; für v0.7.42 zuerst Knowledge (Index-Worker vorher
anhalten), dann Ingest, Retrieval samt Reranker und Runtime, Weave-API
zuletzt (Abschnitt 3.7).

## Nach dem Update auf v0.7.1

Zwei einmalige Aufräumschritte, beide gefahrlos wiederholbar:

- **Altbestand ohne Wissensbereich zuordnen.** Dokumente aus der Zeit vor den
  Wissensbereichen tragen keinen Bereich und damit keine Freigaben; neue Bots
  schliessen sie seit v0.7.1 aus. `python -m app.cli reconcile-collections`
  in Weave-Knowledge (zuerst mit `--dry-run`) ordnet sie dem Bereich ihres
  Auftrags zu
  ([betrieb.md, Abschnitt 3.2](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#32-altbestand-ohne-wissensbereich)).
- **Verwaiste Dokumente zurückziehen.** `POST /api/v1/admin/knowledge/orphans`
  gleicht den Wissensindex mit Ingest ab und meldet Dokumente, deren Auftrag
  oder Bereich nicht mehr existiert; erst Probelauf, dann Anwenden
  ([betrieb.md, Abschnitt 3.3](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#33-verwaiste-dokumente-aus-dem-wissensindex-zur%C3%BCckziehen)).

Die neue Migration `0045_llm_endpoints` läuft wie jede andere beim Update
automatisch mit; dafür ist nichts zu tun.

## Welche Frage steht wo

| Frage | Wo sie beantwortet wird |
|---|---|
| Welche Werte sind Pflicht, welche geteilt? | betrieb.md, Abschnitte [4](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#4-pflichtwerte) und [5](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#5-geteilte-werte) |
| Warum funktioniert etwas, ohne dass ein Fehler erscheint? | betrieb.md, [Abschnitt 6 „Stille Fallen“](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#6-stille-fallen) |
| In welcher Reihenfolge nehme ich den Stack in Betrieb? | betrieb.md, [Abschnitt 3](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#3-erstinbetriebnahme) — alle Geheimnisse entstehen vor dem ersten Start, der erste Administrator optional per Bootstrap-Variablen |
| Ist der Wert aus `weave.yaml` beim Container angekommen? | betrieb.md, [Abschnitt 11.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#111-laufende-konfiguration-in-der-oberfläche) — die laufende Konfiguration in der Administration, mit Verbindungstests |
| PostgreSQL oder S3 als Objektspeicher, und wie wechsle ich? | betrieb.md, [Abschnitt 6.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#61-objektspeicher-postgresql-oder-s3) |
| Wie komme ich von den Attrappen zu echten Modellen? | betrieb.md, [Abschnitt 7](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#7-echte-provider), inklusive Umstellung bei bereits befüllter Datenbank |
| Wie richte ich die Anmeldung ein? | betrieb.md, [Abschnitt 8](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#8-anmeldung-einrichten); Hintergrund in [ADR-0006](https://github.com/bl0rb/Weave/blob/main/docs/adr/0006-foederierte-anmeldung.md) |
| Wie hängen n8n und MCP an den Rechten des Fragenden? | betrieb.md, [Abschnitt 9](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#9-n8n-und-mcp) und [contracts/n8n-flow.md](https://github.com/bl0rb/Weave/blob/main/contracts/n8n-flow.md) |
| Wie melde ich VS Code per SSO am MCP-Dienst an? | [docs/integrations/vscode-mcp-sso.md](https://github.com/bl0rb/Weave/blob/main/docs/integrations/vscode-mcp-sso.md) — Entra ID und Keycloak, mit den Einstellungen beim Anbieter |
| Wie sichere ich und stelle wieder her? | betrieb.md, [Abschnitt 12 „Desaster-Recovery“](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#12-desaster-recovery) — die Sicherung kommt als verschlüsseltes Archiv in den Browser oder in einen S3-Bucket |
| Wie übertrage ich Bots in eine andere Umgebung? | betrieb.md, [Abschnitt 9.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#91-bots-exportieren-und-importieren) und [contracts/bot-document.md](https://github.com/bl0rb/Weave/blob/main/contracts/bot-document.md) |
| Wie schalte ich das Wissensgedächtnis ein, und was kostet es? | [ADR-0009](https://github.com/bl0rb/Weave/blob/main/docs/adr/0009-wissensgedaechtnis.md); Einstellungen und Kennzahlen unter Administration → Bots & KI → Wissensgedächtnis |
| Was braucht die Desktop-App vom Server? | [README von bl0rb/WeaveDesktop](https://github.com/bl0rb/WeaveDesktop#readme) und der Abschnitt oben |
| Wie betreibe ich mehrere Repliken im Cluster? | betrieb.md, [Abschnitt 13](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#13-skalierung-im-cluster-helm) |
| Wie messe ich Wartezeiten, Fehler und Speicher ohne Monitoring-Stack? | Administration → Benchmark → Messungen misst, was Ingest erreicht; alle Abfragen und Befehle in betrieb.md, [Abschnitt 13.1](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#131-messen-ohne-monitoring-stack); den Skalierungstest mit `scripts/scale_test.py` beschreibt [Abschnitt 13.2](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#132-skalierungstest) |
| Läuft die Kette wirklich durch? | betrieb.md, [Abschnitt 10 „Selbsttest“](https://github.com/bl0rb/Weave/blob/main/docs/betrieb.md#10-selbsttest) |
| Welche Verbindungen muss die Firewall zulassen? | Zuerst [Network design](https://github.com/bl0rb/Weave#network-design) in der Wurzel-README — das ist das plattformweite Bild. [docs/firewall-requirements.md](https://github.com/bl0rb/Weave/blob/main/docs/firewall-requirements.md) hat die feinere Verbindungsmatrix, **aber** einen engeren Geltungsbereich: sie stammt aus der Zeit vor dem Monorepo und beschreibt nur den Ingest-Dienst mit seinen eigenen Compose-Dateien, nicht den Plattform-Stack unter `deploy/` |
| Warum ist die Architektur so? | [docs/adr/](https://github.com/bl0rb/Weave/tree/main/docs/adr) — Queue-Topologie (0001), Auth (0002), Secrets (0003), Datenhaltung (0004), das geteilte Read-Model von Retrieval (0005), Ingest als Identitätsanbieter (0006), zentrale Chat- und Bot-Konfiguration (0007), Besitz und Freigaben (0008), Wissensgedächtnis (0009), S3 Vectors als optionaler Vektorindex (0010), LLM-Zugang je Wissensbereich (0011), technische Identitäten als eigener Principal (0012), Such-Statistik (0013) |
| Was gilt als Sicherheitslücke, und wie melde ich sie? | [SECURITY.md](https://github.com/bl0rb/Weave/blob/main/SECURITY.md) — dort auch das kurz gefasste Sicherheitsmodell und der Geltungsbereich |
| Welches Schema darf sich nicht ändern? | [contracts/](https://github.com/bl0rb/Weave/tree/main/contracts), insbesondere [chunk-store.md](https://github.com/bl0rb/Weave/blob/main/contracts/chunk-store.md) — weil Retrieval direkt auf Knowledges Tabellen liest, ist das Schema ein Vertrag zwischen zwei Diensten |

Für die inhaltliche Seite — was ein Wissensbereich ist, wer was sieht, warum
ein verarbeitetes Dokument noch kein auffindbares ist — siehe
[[Wissensbereiche-und-Freigaben]] und [[Rechte-und-Sichtbarkeit]].

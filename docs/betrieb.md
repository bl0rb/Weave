# Weave — Betriebshandbuch

Was gesetzt werden muss, damit die sechs Dienste zusammenspielen — und welche
falschen Werte nichts kaputt machen, sondern nur dafür sorgen, dass es leise
nicht funktioniert.

Erhoben aus den `config.py` der sechs Dienste und an einem laufenden Stack
gegengeprüft. Diese Datei ist die maßgebliche Fassung.

---

## 1. Die sechs Dienste

| Dienst | Port | Datenbank | Aufgabe |
|---|---|---|---|
| Weave-Ingest | 8000 | `weave_ingest` | OCR, Markdown + Frontmatter, Quality-Gate, besitzt die Collections |
| Weave-Knowledge | 8001 | `weave_knowledge` | Chunking, Embeddings, schreibt den Chunk-Store, spiegelt die Collection-Registry |
| Weave-Retrieval | 8002 | liest `weave_knowledge` | Hybride Suche, Lese-Autorität für Collections. Einziger Dienst ohne eigene DB (ADR-0005) |
| Weave-Runtime | 8003 | keine | Intent-Router, Bots aus YAML und aus Ingests Bot-Verwaltung, LLM, n8n, stellt Delegations-Token aus |
| Weave-API | 8004 | `weave_api` | Gateway: Tokens, Sitzungen, Gespräche. Identitäten kommen aus Ingest (ADR-0006), hier liegt nur ihr Spiegel |
| Weave-Tools | 8008 (MCP) / 3001 (Chat); REST nur intern | keine | MCP-Dienst mit rechte-gebundener Suche; Chat-Oberfläche |

Im Compose-Stack (`deploy/docker-compose.weave.yml`) veröffentlichen nur Ingest
(8000, Portal 3000), Weave-API (8004), der MCP-Server (8008) und der Chat (3001)
einen Host-Port. Im Container hören alle Dienste auf 8000; Knowledge, Retrieval,
Runtime und der REST-Teil von Weave-Tools sind nur im Compose-Netz erreichbar
(siehe Abschnitt 10).

Dieselben sechs Dienste noch einmal, aus Betreibersicht: wo etwas eingestellt
wird, worauf es gebaut ist, und womit man sich bei ihm ausweist.

| Dienst | Verwaltung | Technik | Ausweis am Dienst |
|---|---|---|---|
| Weave-Ingest | **Eigene Oberfläche** — `/admin` für Nutzer, Teams, OIDC-Verbindungen, Worker-Logs, OCR-Profil (das dort angezeigte Zeitlimit ist das wirksame Celery-Soft-Limit, `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS`, Vorgabe 25 min, hart 30 min; in der Oberfläche nicht änderbar), VL-Verbindungen, Chat & LLM (ADR-0007) und die **n8n-Bot-Verwaltung**; `/connections` für Webhooks, Wissensbereichsverwaltung unter `/admin`, technische Werkzeuge ebenfalls dort. Alles Übrige `deploy/.env` | FastAPI · SQLAlchemy + Alembic · Celery (Redis-DB 0) · PaddleOCR/PP-StructureV3 im eigenen Worker-Image · Next.js 16 + React 19 | Sitzungs-Cookie (undurchsichtig, in der DB nur als sha256) **oder** Personal-Token `pd_…`. Passwörter bcrypt mit Konto-Sperre; beliebig viele OIDC-Verbindungen (Auth-Code + PKCE); Herkunftsprüfung gegen CSRF auf jeder schreibenden Route |
| Weave-Knowledge | Keine Oberfläche, nur `deploy/.env`. Collections kommen per Registry-Sync aus Ingest, werden hier nie gepflegt | FastAPI · SQLAlchemy + Alembic · Celery (Redis-DB 1) · pgvector | Zwei Eingänge, zwei Verfahren: der Webhook prüft HMAC-SHA256 über den **rohen** Rumpf (er nimmt Schreibzugriffe an — ein Bearer würde nichts darüber sagen, ob der Rumpf unterwegs verändert wurde), die Lese-Endpunkte verlangen `KNOWLEDGE_API_TOKEN` als Bearer. Ohne gesetzten Wert `503`. `/health` bleibt frei |
| Weave-Retrieval | Keine Oberfläche, nur `deploy/.env` | FastAPI · SQLAlchemy auf einer reinen `SELECT`-Rolle · pgvector + tsvector · RRF · Cross-Encoder über HTTP | Dienst-Token `RETRIEVAL_API_TOKEN` als Bearer, konstante-Zeit-Vergleich, `503` wenn nicht gesetzt |
| Weave-Runtime | **Zwei Quellen, eine Liste:** YAML-Dateien im Volume `runtime_bots`, bei jedem Aufruf frisch von der Platte gelesen, plus die in Ingest gepflegten n8n-Bots, bei jedem Aufruf frisch über `/api/v1/internal/bots` geholt. Gleiche `id` heißt: der zentrale Eintrag gewinnt. Eine Änderung wirkt auf beiden Wegen ohne Neustart. Eigene Oberfläche hat der Dienst keine; alles Übrige `deploy/.env` | FastAPI · httpx · SSE · PyYAML. Ohne Datenbank | `RUNTIME_API_TOKEN` als Bearer. Stellt seinerseits Delegations-Token aus: HMAC-SHA256, fünf Minuten, mit dem erlaubten Collection-Umfang darin |
| Weave-API | `python -m app.cli create-user` / `create-token` im Container; keine Oberfläche. Identitäten kommen seit ADR-0006 ohnehin aus Ingest | FastAPI · SQLAlchemy + Alembic · authlib + joserfc | Personal-Token (in der DB nur als sha256) oder Sitzungs-Cookie. Angemeldet wird föderiert über Ingest — ersatzweise ein eigener OIDC-Anbieter. `INTROSPECTION_SERVICE_TOKEN` ist der Hauptschlüssel zur Token-Auflösung |
| Weave-Tools | Keine Oberfläche für Einstellungen, beide Teile nur `deploy/.env` | MCP-Dienst: FastAPI + `mcp`. Chat: Next.js 16 + React 19, spricht ausschließlich mit 8004; Quelle `services/chat`, Image und Compose-Dienst heißen weiter `weave-tools-frontend` | **Zwei getrennte Ausweise pro Aufruf:** `X-Tools-Service-Token` beantwortet „darf dieses Deployment hier überhaupt anfragen", `Authorization` „wessen Rechte gelten für genau diesen Aufruf". Nie im selben Header, sonst ginge beides zusammen nicht |

Der MCP-Transport läuft als **eigener Container** (`weave-tools-mcp`, Port
`TOOLS_MCP_PORT`, Vorgabe `8008`) aus demselben Image wie `weave-tools-backend`,
nur mit anderem Startkommando (`app.mcp_server:mcp_app`) — er ist in Compose und
im Helm-Chart standardmäßig aktiv. Er verlangt bewusst **kein**
`TOOLS_API_TOKEN`: das gilt nur für den REST-Spiegel; der MCP-Endpunkt prüft
stattdessen dieselben Delegations- und Introspektions-Token wie die REST-Seite
(`WEAVE_DELEGATION_SECRET`, `INTROSPECTION_SERVICE_TOKEN`,
`TOOLS_INTROSPECTION_TOKEN`). Details und die Helm-Abschaltung
(`toolsBackend.mcp.enabled`) in `services/tools/README.md`.

Für die beiden optionalen Modelldienste gilt dasselbe Muster: Einstellungen nur
über `deploy/.env`, Ausweis über `Authorization: Bearer` gegen
`EMBEDDINGS_API_TOKEN` bzw. `RERANKER_API_TOKEN` (ohne gesetzten Wert `503`,
`/health` bleibt frei). Technisch FastAPI mit onnxruntime + tokenizers
beziehungsweise sentence-transformers + torch.

Alle `.env`-Werte entstehen aus `weave.yaml` (Abschnitt 11) — von Hand
bearbeitet wird die Datei nicht.

Weave-Retrieval liest die Datenbank von Weave-Knowledge read-only mit, weil
pgvector-Ähnlichkeit und tsvector-Ranking als SQL *in* der Datenbank laufen
müssen. Knowledge schreibt, Retrieval liest über eine Rolle mit ausschließlich
`SELECT`. Das Schema ist dadurch ein Vertrag: `contracts/chunk-store.md`.

Dazu kommen zwei **optionale** CPU-Modelldienste (`services/embeddings` und
`services/reranker`, neben `services/tools` und `services/chat`), die Knowledge/Retrieval anstelle der
Attrappen-Provider ansprechen können:

| Dienst | Port | Datenbank | Aufgabe |
|---|---|---|---|
| Weave-Embeddings | 8006 | keine | OpenAI-kompatibles `/v1/embeddings` für `intfloat/multilingual-e5-small` (CPU, onnxruntime) |
| Weave-Reranker | 8007 | keine | Cohere/Jina-kompatibles `/rerank` für `gte-multilingual-reranker-base` (CPU, onnxruntime) |

Beide starten wie jeder andere Dienst hier und beantworten `/health` sofort —
aber standardmäßig ruft sie niemand auf: Knowledge/Retrieval bleiben auf den
Attrappen-Providern, bis das in Abschnitt 7 beschrieben umgestellt wird.

---

## 2. Lokal starten

Die Compose-Datei zieht die Images aus `ghcr.io/bl0rb/`. Sie entstehen beim
Release: ein Tag `vX.Y.Z` baut und veröffentlicht alle elf
(`.github/workflows/release.yml`). Wer einen ungetaggten Stand fahren will
oder lokal etwas ändert, nimmt das Override — es baut jeden Dienst aus
diesem Repository (`services/<dienst>`) statt ihn zu ziehen.

```bash
# Secrets exportieren (Abschnitt 4 und 11), dann aus weave.yaml rendern --
# eine deploy/.env.example gibt es nicht, deploy/.env wird nie von Hand gepflegt
python scripts/weave_config.py render    # im Repo-Wurzelverzeichnis; schreibt deploy/.env

cd deploy
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml up -d --build
```

Das Worker-Image bringt PaddleOCR mit und ist mehrere GB groß; beide
Ingest-Worker hängen hinter einem Profil, damit der Rest in Minuten hochkommt.
Seit P3-21 trennt Compose sie wie das Helm-Chart: `weave-ingest-worker`
bedient die OCR-Spuren (`weave.ingest.ocr` und die interaktive Spur
`weave.ingest.ocr.interactive`) mit `INGEST_WORKER_CONCURRENCY` (Vorgabe 1)
Plätzen und hat 120 s Stop-Frist; `weave-ingest-worker-io` bedient
`weave.ingest.default` (Importe, Freigaben an Knowledge, Webhooks, die
Tick-Ketten) mit `INGEST_IO_WORKER_CONCURRENCY` (Vorgabe 2) Plätzen,
`WORKER_IO_MEMORY_LIMIT` (Vorgabe 1g) Speicher und 360 s Stop-Frist, ohne
Modell-Volume. Eine Freigabe wartet so nicht mehr hinter einer laufenden OCR.
Beide nutzen je Kindprozess einen kleinen DB-Pool (2 Verbindungen, wie im
Chart). Nach dem Update `up -d` ausführen, damit der neue Dienst startet;
er braucht etwa 1 GB zusätzlichen Speicher:

```bash
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  --profile ocr up -d weave-ingest-worker weave-ingest-worker-io
```

Beenden mit `down` (Daten bleiben in den Volumes), `down -v` löscht auch die
Datenbanken. Ist Port 3000 belegt, `FRONTEND_PORT` umsetzen — sonst bricht der
Start des ganzen Stacks ab.

---

## 3. Erstinbetriebnahme

Die Service-Credentials werden vor dem ersten Start durch CI/CD oder einen
Secret-Manager bereitgestellt. Ein persönlicher Admin-Token ist für Knowledge
nicht mehr erforderlich.

1. **Secrets einmalig erzeugen und speichern**, etwa mit `openssl rand -hex 32`
  — **jedes einzeln**: `render` und `check` lehnen denselben Wert für zwei
  verschiedene Geheimnisse ab. Die Dienst-Token bilden eine feste
  Matrix, ein Token je Aufrufer und Zieldienst, gültig nur auf dessen Routen
  (`contracts/technical-identities.md`, Abschnitt „Dienst-Token-Matrix“).
  `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` etwa ist das Token von Knowledge
  gegenüber Ingest. `weave_config.py render` spiegelt es für Ingest nach
  `KNOWLEDGE_INGEST_API_TOKEN`; Knowledge erhält denselben Wert im Container
  als `WEAVE_INGEST_API_TOKEN`. Es erlaubt ausschließlich Registry-Lesen,
  freigegebene Snapshots, Widerspruchsmeldungen und die interne
  Steuerungsebene (Embedding-, Gedächtnis- und Chat-Provider-Projektion),
  keine Benutzerverwaltung oder Entwürfe.
2. **Erstadmin anlegen:** `BOOTSTRAP_ADMIN_USERNAME`,
  `BOOTSTRAP_ADMIN_EMAIL` und die Secret-Quelle `WEAVE_BOOTSTRAP_ADMIN_PASSWORD`
  vor dem Rendern setzen. Im Container heißt das Passwort
  `BOOTSTRAP_ADMIN_PASSWORD`. Nach den Migrationen legt Ingest den ersten
  Admin an, sofern noch kein Benutzer existiert. Wiederholungen ändern weder
  Benutzer noch Passwörter. Eine Setup-Seite gibt es nicht mehr:
  ohne diese Variablen entsteht kein Admin; teilweise gesetzte Bootstrap-Werte
  führen zu einem Startfehler.
3. **Deployment starten.** Bei Helm `secrets.existingSecret` verwenden. Das
  referenzierte Secret enthält je Ziel-Variable einen Schlüssel (so wie
  `render` sie in `deploy/.env` schreibt), z.B. `KNOWLEDGE_INGEST_API_TOKEN`
  und `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` mit identischem Inhalt.
  Die Ingest-Worker erhalten daraus nur Datenbank-, Redis-, S3-Passwort,
  `SECRET_KEY` und den Veröffentlichungs-HMAC-Schlüssel, kein Dienst-Token.
  Secrets nicht als Build-Argumente oder in Helm-Werte im Git schreiben.
  Bei Rotation die betroffenen Pods/Container neu erzeugen; ein Compose-
  `restart` übernimmt keine geänderten Umgebungsvariablen. Alte Admin-PATs
  nach erfolgreicher Umstellung widerrufen und nicht als neues Service-Secret
  wiederverwenden. Bootstrap-Passwörter anschließend aus dem Deployment entfernen.
4. **Ein Dokument im Wissensportal freigeben.** Für den Index reicht
   Verarbeiten nicht: nur eine Freigabe erzeugt den unveränderlichen Snapshot
   und damit das `document.released`-Event, das Knowledge regulär indiziert
   (`contracts/events/document.released.md`). `document.processed` wird nur
   mit `awaiting_release` quittiert. Die Zustellung läuft über Ingests eigenen
   internen Veröffentlichungskanal (`PORTAL_KNOWLEDGE_BASE_URL`, signiert mit
   `WEAVE_KNOWLEDGE_WEBHOOK_SECRET`); beide Werte rendert `weave.yaml` bereits
   — eine Webhook-Verbindung in der Oberfläche braucht es dafür **nicht**.
   Benutzerdefinierte Webhooks bleiben davon unberührt: sie bedienen fremde
   Konsumenten, nicht den Index.
5. **Anmeldung für die Chat-Oberfläche.** Im Normalfall ist hier nichts zu tun:
   wer sich in Ingest anmelden kann, kann seit ADR-0006 auch chatten. Nur für
   einen Betrieb ohne föderierte Anmeldung wird in Weave-API von Hand ein
   rein tokenbasierter Nutzer angelegt; der Token wird genau einmal angezeigt:
   ```bash
   docker compose exec weave-api python -m app.cli create-user --username alice --team legal
   ```

---

### 3.1 Mehrere Teams und Rechteentzug

Ingest speichert Mitgliedschaften in `user_teams`; die Migration übernimmt
bestehende `users.team_id`-Zuordnungen. In der Benutzerverwaltung lassen sich
mehrere Teams auswählen. Das bisherige `team_id` bleibt das primäre Team:
Die Besitzerfreigabe von Jobs, Collections, Importen und Benchmarks richtet
sich weiterhin nach dem primären Team des Besitzers, nicht nach allen seinen
zusätzlichen Mitgliedschaften. Eine zusätzliche Mitgliedschaft erweitert
Leserechte des Mitglieds, veröffentlicht aber nicht dessen alte Dokumente.
Ein bewusster Wechsel des primären Teams verändert dagegen wie bisher diese
Besitzerfreigaben. Schreib- und Verwaltungsrechte bleiben separat geschützt.

Handoff, Gateway, Runtime und Tools übertragen `teams` als vollständige Liste.
Bei vorhandener Liste ist `[]` verbindlich, kein Fallback auf `team`. OIDC im
Gateway übernimmt alle nichtleeren String-Werte des konfigurierten Claims und
aktualisiert sie bei jedem Login. Föderierte Ingest-Benutzer werden zusätzlich
bei jedem autorisierten Gateway-Zugriff und jeder Personal-Token-Introspection
über `/api/v1/auth/handoff/identity/{user_id}` mit `X-Weave-Handoff-Secret`
aktualisiert. Ingest-Ausfall: Zugriff scheitert mit 503 statt alte Rechte zu nutzen.

Bereits ausgestellte n8n-Delegationstokens behalten ihren signierten Umfang
bis `exp` (standardmäßig 300 Sekunden ab Ausstellung). Sie werden nicht live
introspektiert. Für dringenden globalen Widerruf das Delegations-Secret auf
Runtime und Tools koordiniert rotieren. Neue Turns erhalten aktuelle Rechte.
Beim Upgrade zuerst Migrationen und die empfangenden Services Ingest,
Retrieval und Tools ausrollen, danach Gateway und Runtime.

### 3.2 Altbestand ohne Wissensbereich

Dokumente, die Knowledge vor den Wissensbereichen oder über den alten
`document.processed`-Weg indiziert hat, tragen kein `collection_slug`. Sie
haben keine Freigaben; ein Bot mit `include_uncollected` findet sie, begrenzt
nur durch das Hauptteam des Hochladenden (ADR 0008, Nachtrag F41). Einmal nach
dem Update, Ingest und Knowledge müssen laufen:

```bash
# Zuerst ansehen: wie viele, welchem Bereich würden sie zugeordnet?
docker compose -f docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli reconcile-collections --dry-run
# Dann zuordnen -- gefahrlos wiederholbar, fasst nur Zeilen ohne Bereich an:
docker compose -f docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli reconcile-collections
```

Der Befehl fragt Ingest (`GET /api/v1/collections/registry/jobs`, derselbe
Token wie der Registry-Abgleich), zu welchem Bereich der Job jedes Dokuments
gehört, und setzt `collection_slug` direkt. Inhalt und Vektoren bleiben, eine
neue Freigabe entsteht nicht; ab sofort gelten die Freigaben des Bereichs.
Exit-Code `!= 0`, wenn Ingest nicht erreichbar war — einfach erneut starten.

Die letzte Zeile nennt, wie viele Dokumente ohne Bereich bleiben. Diese sind
für **neue** Bots standardmäßig ausgeschlossen (`include_uncollected = false`).
Bestehende Bots und YAML-Bots ohne eigene Angabe beziehen sie weiter ein,
damit nach dem Update keine Antworten wegfallen. Werden sie nicht mehr
gebraucht, unter *Administration › Bots* „Dokumente ohne Wissensbereich
einbeziehen“ je Bot abschalten bzw. in der YAML `include_uncollected: false`
setzen. Wer ein solches Dokument weiter braucht, lädt es in einen Bereich hoch
und gibt es dort frei.

### 3.3 Verwaiste Dokumente aus dem Wissensindex zurückziehen

Seit ADR 0008 zieht Ingest jeden gelöschten Job aus Knowledge zurück, und ein
gelöschter Wissensbereich hinterlässt eine Slug-Sperre. Was vorher gelöscht
wurde (Altbestand vor dem Freigabe-Gate, Jobs gelöschter Bereiche), kann noch
im Index liegen. `POST /api/v1/admin/knowledge/orphans` gleicht den
Dokumentbestand von Knowledge mit Ingest ab und meldet als verwaist:

| Grund | Bedeutung |
|---|---|
| `job_missing` | Der Job existiert in Ingest nicht mehr |
| `collection_deleted` | Der Slug ist gesperrt, der Bereich wurde gelöscht |
| `collection_unknown` | Der Slug gehört zu keinem Bereich in Ingest |
| `withdrawn` | Für den Job ist schon ein Rückzug vermerkt, das Dokument liegt aber noch vor |

Erst Probelauf, dann Anwenden — als Admin mit persönlichem API-Token (`pd_…`):

```bash
# 1. Probelauf (Standard): zählt nur, ändert nichts
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{}' "$INGEST_URL/api/v1/admin/knowledge/orphans"
# 2. Anwenden: `orphans` aus dem geprüften Probelauf als expected_orphans
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"dry_run": false, "expected_orphans": 42}' "$INGEST_URL/api/v1/admin/knowledge/orphans"
```

- Die Antwort nennt `scanned`, `orphans`, `by_reason`, `already_pending`,
  `queued` und die ersten 100 Treffer in `items`. Weicht die Zahl beim
  Anwenden vom Probelauf ab, kommt `409` mit der neuen Zahl — Probelauf
  wiederholen.
- Anwenden legt je Treffer einen Rückzug in `knowledge_withdrawals` an; ein
  schon zugestellter wird erneut eingereiht, ein ausstehender nur gezählt.
  Zugestellt wird über den Publikations-Tick des Ingest-Workers (bis 100
  Rückzüge je Tick). Fortschritt: Probelauf wiederholen — `orphans` sinkt
  auf 0. Beliebig oft wiederholbar.
- Ein zurückgezogener Job lässt sich nicht erneut freigeben: Knowledge sperrt
  seine Job-ID dauerhaft. Darum vor dem Anwenden `items` prüfen, besonders
  `collection_unknown`.
- `409` während einer Wiederherstellung (mitten im Import sähe jedes Dokument
  verwaist aus), `503`, wenn der Wissensdienst nicht konfiguriert ist oder
  sein Bestand nicht vollständig gelesen werden konnte — dann wird nichts
  zurückgezogen.
- Knowledges eigener Registry-Abgleich löscht bewusst keine Dokumente: Eine
  leere oder unvollständige Registry-Antwort würde sonst den Index
  unwiderruflich leeren. Zurückgezogen wird nur über Ingest.

### 3.4 Upgrade-Hinweis: Team-IDs statt Teamnamen (harter Schnitt)

Zwischen den Diensten steht für ein Team jetzt überall die stabile
Weave-Ingest-Team-ID (`teams.id`), nie mehr der Name: `read_teams` der
Registry, Team und Teams der Identität (Anmeldung, Weave-API, MCP-OAuth),
`permissions.teams` der Bots, `team` im Dokument-Frontmatter, `team`/`teams`
im Delegations-Token und die Team-Filter von Weave-Retrieval. Ein Team
umzubenennen ändert damit an Rechten nichts mehr. Teamnamen werden nicht mehr
als Team erkannt; es gibt keinen Parallelbetrieb.

**Von selbst, innerhalb weniger Minuten:** der Registry-Spiegel in Knowledge
(nächster Sync, spätestens nach `COLLECTION_SYNC_TICK_SECONDS`), die
Identitäten in Weave-API (bei der nächsten Anfrage aus Ingest neu gelesen),
die von Ingest verwalteten Bots samt Freigaben (Runtime liest sie je Anfrage)
und Delegations-Tokens (laufen nach höchstens 300 s ab).

**Nicht von selbst — Betreiber muss handeln:**

- **Dokumente ohne Wissensbereich.** Bereits indizierte Dokumente ohne
  Wissensbereich behalten in `documents.team` den alten Teamnamen. Für sie
  zählt nur dieses Feld; es passt auf keine Team-ID mehr, also sind sie für
  Teammitglieder ohne Administratorrechte unsichtbar, bis sie neu freigegeben
  oder einem Wissensbereich zugeordnet werden. Gehört der Job in Ingest
  bereits zu einem Bereich, ordnet `python -m app.cli reconcile-collections`
  in Knowledge das Dokument ohne Neufreigabe zu (Abschnitt 3.2); ab dann
  gelten die Freigaben des Bereichs. Sonst das Dokument in einen Bereich
  hochladen und dort freigeben; eine neue Freigabe schreibt die Team-ID ins
  Frontmatter.
- **Dateibasierte Runtime-Bots** (`bots/*.yaml`): `permissions.teams` und
  `retrieval.filters.team` (auch in Subagenten) auf Team-IDs umstellen.
  Ein Teamname dort passt auf niemanden: Der Bot ist dann für Teams
  geschlossen bzw. der Filter findet nichts. Die Bot-Verwaltung in Ingest
  zeigt unbekannte IDs an, ordnet sie aber keinem Team zu.
- **Team-Filter verwalteter Bots**: Ein in *Administration › Bots*
  gespeicherter Filter „Team“ mit altem Namen wird unverändert angezeigt und
  muss einmal neu ausgewählt werden.
- **Lokal per CLI angelegte Weave-API-Konten** (`app.cli create-user
  --team`): Der dort angegebene Wert muss eine Team-ID sein.
- **n8n-Flows**, die `user.team`/`teams` oder Token-Felder mit Teamnamen
  vergleichen (`contracts/n8n-flow.md`).

Team-IDs liefert Weave-Ingest `GET /api/v1/directory/teams` (Admin oder
Besitzer eines Bereichs bzw. Bots, z. B. mit persönlichem API-Token):

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$INGEST_URL/api/v1/directory/teams" | jq '.items[] | {id, name}'
```

### 3.5 Upgrade-Hinweis: LLM-Zugang je Wissensbereich (harter Schnitt)

Mit Migration `0080_collection_llm_access` darf kein LLM mehr einen Wissensbereich
auswerten, der weder einen eigenen Zugang noch eine Genehmigung für den globalen
hat (ADR-0011). **Nach dem Update ist kein bestehender Bereich genehmigt:** Der Chat
durchsucht keinen Wissensbereich, bis ein Admin sie unter Administration → Bots & KI →
LLM-Zugänge genehmigt (alle auswählen, „Ausgewählte genehmigen“) oder Besitzer einen
eigenen Zugang eintragen. Dokumente ohne Wissensbereich sind nicht betroffen.

Reihenfolge: zuerst Weave-Ingest, dann direkt die Bereiche genehmigen, dann
Weave-Runtime, Weave-Knowledge und Weave-API. Eine neue Runtime gegen ein altes Ingest
beantwortet keine Wissensfragen (`503`), weil sie den Zugang nicht abfragen kann. Das
Zurückrollen von Ingest (Downgrade auf `0079`) löscht Genehmigungen und hinterlegte
Schlüssel.

Durchgesetzt wird der Zugang von Runtime und Knowledge: Bis sie aktualisiert sind, nutzen
sie weiter für jeden Bereich den globalen. Beide verbinden sich mit den Adressen der
Besitzer selbst; wer eigene Egress-Regeln betreibt, muss diese Ziele auf 443 freigeben.

Eine Genehmigung umfasst höchstens 2000 Bereiche je Anfrage. Das Wissensgedächtnis baut
Bereiche ohne Zugang extraktiv auf und holt Zusammenfassungen und Wissenskarten von selbst
nach, sobald der Bereich einen Zugang hat; ein manueller Neuaufbau ist nicht nötig.

### 3.6 Upgrade-Hinweis: technische Identitäten für Chat und Dokumente

Technische Identitäten (`wti_…`) gelten jetzt auch an Weave-API (Suche, Chat) und an
Dokument-APIs von Weave-Ingest, begrenzt durch Scopes, Wissensbereiche und Bots
(`contracts/technical-identities.md`, ADR-0012). Migration `0081_technical_identity_scopes`
gibt jeder bestehenden Identität nur den Scope `search`: Für sie ändert sich an Weave-Tools
nichts, die Suche am Gateway kommt hinzu, Chat und Dokumente bleiben gesperrt, bis ein Admin sie freigibt.

- **Reihenfolge:** zuerst Weave-Ingest und Weave-Retrieval, dann Weave-Tools und
  Weave-Runtime, zuletzt Weave-API. Scopes ohne `search` oder mit `chat` erst vergeben,
  wenn alle Dienste aktuell sind: ein älteres Weave-Tools kennt Scopes nicht und lässt
  jede aktive Identität suchen.
- **Kein neues Geheimnis.** Weave-API fragt Ingest mit seinem bestehenden Token
  (`WEAVE_API_INGEST_TOKEN`). Neu ist nur die Vorgabe `api.TECHNICAL_IDENTITY_CACHE_SECONDS`
  (45 s, 0–60); Compose liest dafür dieselbe Zeile wie Weave-Tools.
- **Erreichbarkeit.** Upload und Dokumentabruf laufen gegen Weave-Ingest selbst. Im
  Cluster braucht eine externe Integration dafür `ingress.ingestBackend`, für Suche und
  Chat `ingress.api`.
- **Zurückrollen von Ingest** (Downgrade auf `0080`) bricht ab, solange eine Identität
  keinen Scope `search` hat, weil das alte Release ihn ihr sonst gäbe.
- **Kontrolle:** `GET /v1/me` mit dem `wti_`-Token zeigt die wirksamen Rechte. Jeder Aufruf
  steht im Log, in Weave-API als `gateway call: kind=technical …`, in Weave-Ingest als
  `document api call: kind=technical …`, in Weave-Tools als `tools call: kind=technical …`.
- **Gespräche** einer Identität bleiben gespeichert, bis sie sie löscht; eine automatische
  Löschfrist gibt es in Weave-API auch für Personen nicht.

### 3.7 Upgrade-Hinweis: Such-API, Einstufung und Such-Statistik

`POST /v1/search` bekommt Zeitbudget, Schwelle, Filter und mehr Angaben je Treffer.
Wissensbereiche und Dokumente haben eine Einstufung („Weitergabe an Kunden“), technische
Identitäten eigene Such-Vorgaben und ein eigenes Rate-Limit, und Weave-API führt eine
Such-Statistik. Die Schnittstelle beschreibt die [API-Referenz](api-referenz.md#post-v1search).
Es gibt kein neues Geheimnis, keine neue Umgebungsvariable und keine Neu-Indizierung.

**Was sich ohne Zutun ändert:**

- `POST /v1/search` findet keine Dokumente mehr, deren Gültigkeit abgelaufen ist oder noch
  nicht begonnen hat. Das betrifft alle mit `valid_from`, `valid_until` oder `valid_to` im
  Frontmatter, etwa Importe aus Serviceware Knowledge. Chat, MCP und Tool-REST suchen wie bisher.
- Jeder Wissensbereich steht auf „Nur intern“ (`internal`). Eine Suche nur nach Inhalten für
  Kunden (`max_classification: "public"`) findet nichts, bis Besitzer Bereiche oder Dokumente
  umstellen.

#### Migrationen

Sie laufen beim Start des jeweiligen Dienstes.

| Dienst | Migration | Wirkung | Sperren |
|---|---|---|---|
| Knowledge | `0015_document_metadata` | Spalten für Einstufung, Prüfung und Gültigkeit; füllt die Gültigkeit aus dem gespeicherten Frontmatter | sperrt `documents` und `collections`, auch für Suchen, bis sie fertig ist (Sekunden; lokal 20.000 Dokumente: unter 2 s). **Wartet vorher auf laufende Index-Aufträge, und so lange warten auch alle Suchen** |
| Knowledge | `0016_chunks_fts_languages` | zwei Volltext-Indexe für deutsche und englische Wortformen | Index-Aufträge und Rückzüge warten, Suchen laufen weiter. Lokal 20 s je Index bei 150.000 Abschnitten, je etwa 70 MB |
| Ingest | `0082_classification` | Einstufung je Bereich und Dokument; legt je aktueller Freigabe einen Auftrag an, der die Werte an Knowledge schickt | kurz auf `collections` und `jobs` |
| Ingest | `0083_identity_search_settings` | Such-Vorgaben, Rate-Limit und Fragen-Speicherung je technischer Identität | kurz auf `technical_identities` |
| Weave-API | `0012_search_statistics` | vier neue Tabellen für die Such-Statistik | keine auf bestehende Tabellen |

**Die Indexe vorab aufbauen** (empfohlen ab etwa 100.000 Abschnitten): Das sperrt nichts, und
`0016` hat danach nichts mehr zu tun. Vor dem Update, als Datenbankbenutzer von Knowledge und
außerhalb einer Transaktion; aus `deploy/`:

```bash
docker compose -f docker-compose.weave.yml exec postgres psql -U weave -d weave_knowledge \
  -c "CREATE INDEX CONCURRENTLY ix_chunks_fts_german ON chunks USING GIN (to_tsvector('german', text))" \
  -c "CREATE INDEX CONCURRENTLY ix_chunks_fts_english ON chunks USING GIN (to_tsvector('english', text))"
```

Die Namen müssen genau so lauten. Einen abgebrochenen Aufbau ersetzt die Migration selbst.

Ohne Vorab-Aufbau kann der Start großer Installationen länger dauern, als die Prüfungen warten:
im Chart startet die Startup-Probe den Pod nach etwa einer Stunde neu, in Compose gilt der Container nach
etwa 190 s als ungesund. Die Daten nehmen keinen Schaden: Postgres baut den begonnenen Index zu Ende,
und der nächste Start macht dort weiter. Nichts von Hand löschen. In Compose bricht `docker compose up -d`
dann mit `dependency failed to start` ab. Sobald `weave-knowledge` gesund ist, denselben Befehl noch einmal
ausführen, sonst bleiben die Index-Worker aus.

#### Reihenfolge

Vorher die Datenbanken sichern. Ein einzelnes `helm upgrade` mit einem gemeinsamen Tag tauscht alle
Dienste gleichzeitig; wer die Reihenfolge einhalten will, setzt `<dienst>.image.tag` nacheinander,
in Compose die `*_TAG`-Werte.

1. **Index-Worker von Knowledge anhalten und laufende Aufträge enden lassen** (Compose:
   `docker compose -f docker-compose.weave.yml stop weave-knowledge-worker weave-knowledge-worker-background`;
   Helm: `kubectl -n <namespace> scale deploy -l 'app.kubernetes.io/instance=<release>,app.kubernetes.io/component in (knowledge-worker, knowledge-worker-background)' --replicas=0`,
   das nächste `helm upgrade` stellt die Zahl wieder her, außer bei
   `autoscaling.knowledgeWorker.enabled`, siehe Schritt 2). Sonst wartet `0015` auf sie und hält die
   Suche an. Neue Freigaben bleiben in der Warteschlange.
2. **Weave-Knowledge samt Workern.** Es hat die längste Migration, und alle folgenden Dienste bauen
   auf den neuen Spalten und Indexen auf. Danach prüfen, dass beide Index-Worker laufen. Mit
   `autoscaling.knowledgeWorker.enabled` bleibt `knowledge-worker` bei 0, weil eine HPA von dort nicht
   hochskaliert: `kubectl -n <namespace> scale deploy -l 'app.kubernetes.io/instance=<release>,app.kubernetes.io/component=knowledge-worker' --replicas=1`.
3. **Weave-Ingest, Backend und alle Worker.** Es schickt danach die Einstufungen und Prüftermine.
4. **Weave-Retrieval und der Reranker.** Vor Weave-API, weil ein älteres Retrieval unbekannte Felder
   ohne Fehler übergeht.
5. **Weave-Runtime.** Formuliert Fragen um (`query_rewrite`).
6. **Weave-API.** Zuletzt: Es benutzt die neuen Routen aller anderen.
7. **Erst jetzt** Einstufungen ändern sowie Such-Vorgaben und `max_classification` an technischen
   Identitäten setzen. Ein älteres Weave-API ignoriert die Grenze, ein noch laufendes älteres Ingest
   vererbt eine Ausnahme nicht an neue Versionen.

**Was in der Zwischenzeit geschieht**

| Zustand | Wirkung |
|---|---|
| Knowledge neu, Ingest alt | nichts; alles gilt als `internal` |
| Ingest neu, Knowledge alt | Freigaben laufen weiter. Die Aufträge mit den neuen Werten bleiben stehen und werden höchstens alle 4 Minuten wiederholt, bis Knowledge sie annimmt |
| Retrieval neu, Knowledge noch nicht migriert | Suchen laufen; alles gilt als `internal` und unbegrenzt gültig (Log: `Weave-Knowledge has not run migration 0015 yet`). Suchen mit `language` sind ohne die Indexe sehr langsam (lokal 4 bis 9 s bei 150.000 Abschnitten) |
| Weave-API neu, Retrieval alt | `min_score`, `mode`, `dedupe`, `language`, Kürzung und `valid_at` wirken still nicht. Suchen mit `timeout_ms`, die länger dauern, kommen leer mit `degraded: "timeout"`. Mit `max_classification` `public` oder `internal` kommt **kein** Treffer (Log: `dropped … hits above max_classification`) |
| Weave-API neu, Runtime alt | `query_rewrite` sucht mit der ursprünglichen Frage |
| Weave-API neu, Ingest alt | keine Vorgaben je Identität, Such-Statistik nur für Administratoren, sonst `503` |

#### Zurückrollen

Ein älteres Image startet nicht gegen eine neuere Datenbank (`Can't locate revision identified by …`).
Deshalb zuerst mit dem **neuen** Image zurückstufen, dann sofort das alte starten; startet das neue
Image dazwischen noch einmal, migriert es wieder nach oben. Umgekehrte Reihenfolge, also Weave-API
zuerst. Meist genügt das schon: Neue Versionen der übrigen Dienste arbeiten mit einem älteren
Weave-API zusammen.

```bash
docker compose -f docker-compose.weave.yml exec weave-api alembic downgrade 0011_technical_principals
docker compose -f docker-compose.weave.yml exec weave-ingest-backend alembic downgrade 0081_technical_identity_scopes
docker compose -f docker-compose.weave.yml exec weave-knowledge alembic downgrade 0014_retrieval_read_grants
```

- **Weave-API:** löscht die Such-Statistik.
- **Ingest:** löscht alle Einstufungen und Such-Vorgaben. Es bricht ab, solange eine nicht
  widerrufene Identität die Grenze `public` oder `internal` hat, weil sie danach mehr fände. Welche
  das sind (Datenbank `weave_ingest`):

  ```sql
  SELECT name FROM technical_identities
  WHERE revoked_at IS NULL
    AND search_defaults->'filters'->>'max_classification' IN ('public', 'internal');
  ```
- **Knowledge:** entfernt Spalten und Indexe; die Gültigkeit füllt ein späteres Upgrade wieder aus
  dem Frontmatter. Vorher die Index-Worker anhalten wie oben. Bleibt Weave-Retrieval neu, scheitert
  je Prozess noch die erste Suche mit `502`, danach läuft es ohne Neustart weiter.
  **Einstufungen und Prüftermine der Dokumente fehlen danach in Knowledge**, obwohl das Portal sie
  zeigt: Ein vertrauliches Dokument in einem Bereich für Kunden gilt in der Suche wie der Bereich.
  Wurde Knowledge ohne Ingest zurückgestuft oder aus einer Sicherung wiederhergestellt, deshalb nach
  dem neuen Upgrade „Index aus Freigaben neu aufbauen“ anstoßen
  (`POST /api/v1/admin/knowledge/rebuild`) und warten, bis `knowledge_metadata_updates` leer ist.
- **Retrieval und Runtime** haben keine eigene Datenbank; das alte Image genügt.

#### Danach prüfen

```sql
-- weave_knowledge: beide Indexe fertig?
SELECT i.indexrelid::regclass AS index, i.indisvalid AS fertig FROM pg_index i
WHERE i.indexrelid IN (to_regclass('ix_chunks_fts_german'), to_regclass('ix_chunks_fts_english'));

-- weave_knowledge: welche Dokumente POST /v1/search wegen ihrer Gültigkeit nicht mehr findet
SELECT collection_slug, original_filename, valid_from, valid_until FROM documents
WHERE status = 'INDEXED'
  AND (valid_until < date_trunc('day', now(), 'UTC')
       OR valid_from >= date_trunc('day', now(), 'UTC') + interval '1 day')
ORDER BY collection_slug, original_filename;

-- weave_ingest: noch nicht an Knowledge übertragene Einstufungen und Prüftermine
SELECT count(*) AS offen, count(*) FILTER (WHERE attempts > 0) AS schon_versucht,
       min(requested_at) AS aeltester, max(error_message) AS beispiel
FROM knowledge_metadata_updates;
```

`offen` muss auf 0 fallen. Ingest überträgt höchstens 100 Aufträge je 30 Sekunden, 5.000
Dokumente dauern also etwa 25 Minuten; neue Änderungen kommen zuerst dran. Bleibt die Zahl stehen,
nennt `beispiel` den Grund. Eine Änderung am Wissensbereich selbst braucht keine solchen
Aufträge, sie kommt mit dem Registry-Abgleich.

```bash
curl -s 'https://weave.example.com/health?deep=1'
curl -s -H "Authorization: Bearer $WTI_TOKEN" https://weave.example.com/v1/me
curl -s -X POST https://weave.example.com/v1/search \
  -H "Authorization: Bearer $WTI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"query": "Kündigungsfrist", "timeout_ms": 2000, "filters": {"max_classification": "public"}}'
```

Die Suche muss `api_version: 2` und in `trace` `degraded: null` melden; `results` ist leer, solange
nichts für Kunden freigegeben ist. Im Log von Weave-API weisen diese Warnungen auf Dienste
unterschiedlichen Stands oder eine beschädigte Einstellung hin: `dropped … hits above
max_classification`, `unusable search default … ignored`, `unreadable max_classification, public hits
only`, `unusable rate limit ignored`.

**Eine Suche im Log finden:** `X-Request-Id` aus der Antwort steht in Weave-API in der Zeile
`search: request_id=…` (Trefferzahl, `degraded`, Dauer), bei technischen Identitäten in
`gateway call: …` und bei jeder Fehlerantwort in `request failed: request_id=… route=… status=…`.
Die Frage steht in keiner dieser Zeilen.

#### `GET /health?deep=1` nicht als Probe verwenden

Liveness- und Readiness-Proben und jede Überwachung, die Pods neu startet, bleiben bei `GET /health`.
`deep=1` fragt auch nach Einbettungen und Reranker; ein langsamer Reranker würde sonst gesunde Pods
neu starten. Externe Anbieter kostet das wenig: Weave-Retrieval fragt sie höchstens zweimal je Minute
und Pod, und nur, solange jemand den Endpunkt aufruft.

#### Such-Statistik: Aufbewahrung und Sicherungen

Weave-API speichert jede angenommene Suche über `POST /v1/search` in `weave_api`
([ADR 0013](adr/0013-such-statistik.md)): Tag, Wissensbereiche, technische Identität, Ergebnis, Dauer,
gefundene Dokumente und Score-Stufen. Personen zählen nur als Summe.

- **30 Tage, fest.** Gelöscht wird beim Start und danach stündlich; jede Abfrage filtert zusätzlich nach
  Datum. Eine Einstellung dafür gibt es nicht.
- **Datenbank-Sicherungen halten die Zeilen länger.** Dort bleiben sie, samt gespeicherter Fragen, bis die
  Sicherung gelöscht wird. Die Aufbewahrung der Sicherungen von `weave_api` danach ausrichten. Das Archiv
  aus Abschnitt 12 enthält die Such-Statistik nicht.
- **Fragetexte** speichert Weave nur für Identitäten, bei denen ein Admin es einschaltet, nur von Suchen
  ohne Treffer und nur maskiert. Namen erkennt die Maskierung nicht zuverlässig.
- **Wechsel von `SECRET_KEY` der Weave-API:** Personen können ihre früheren Suchen nicht mehr bewerten und
  zählen bis zu 30 Tage lang doppelt. Zahlen gehen nicht verloren.
- **Größe und Verbindungen:** Je Suche entsteht eine Zeile, dazu eine je durchsuchtem Bereich und je Treffer.
  Aufrufer, die Hunderte Bereiche ohne Eingrenzung durchsuchen, lassen die Tabellen schnell wachsen.
  Speichern und Aufräumen belegen kurzzeitig bis zu drei Datenbankverbindungen je Prozess. Die Übersicht
  eines Administrators über alle Bereiche dauerte lokal bei 300.000 Suchen 4,7 s.

Kontrolle in `weave_api`; der älteste Tag darf höchstens 29 Tage zurückliegen:

```sql
SELECT min(day) AS aeltester_tag, count(*) AS suchen, count(question) AS gespeicherte_fragen
FROM search_events;
```

#### Rate-Limit, Reranker und Verbindungen

Ein eigenes Rate-Limit je technischer Identität (1 bis 6000 je Minute, Suche und Chat zusammen) hebt nur die
Grenze, nicht die Leistung:

- **Der Reranker ist der Engpass.** Er bewertet ab Werk eine Suche nach der anderen
  (`RERANKER_MAX_CONCURRENT=1`) und braucht etwa 43 ms je Kandidat (Abschnitt 7.1). Mit `top_k` 10 sind das
  rechnerisch höchstens rund 140 Suchen je Minute, mit 20 rund 70, für alle Aufrufer und den Chat zusammen.
- **Darüber** wartet eine Suche bis zu 1,5 s auf einen Platz; danach kommen die Treffer ohne Reranking, mit
  `degraded: "rerank_error"`, und mit `min_score` gar keine.
- **Ein Limit von mehreren Hundert** deshalb nur mit `rerank: false` als Vorgabe der Identität oder mit einem
  schnelleren Reranker (GPU oder gehostet). Ein knappes `timeout_ms` entlastet ihn nicht zuverlässig: Eine
  begonnene Bewertung läuft zu Ende, nur wartende Anfragen verfallen mit ihrem Aufrufer.
- **Viele gleichzeitige Gespräche** brauchen mehr als eine Replik von Weave-API und Weave-Retrieval. Unter
  Last verbraucht schon das Warten im Prozess das Zeitbudget.
- **Load Balancer:** Weave-API hält ungenutzte Verbindungen 75 s offen. Die Leerlaufzeit des Load Balancers
  oder Ingress davor muss darunter liegen (üblich sind 60 s), sonst kann er eine Anfrage auf eine gerade
  geschlossene Verbindung schicken.

#### Messwerte (lokal, keine Zusage)

Gemessen auf einem Entwickler-Mac: echtes Weave-API und Weave-Retrieval, Postgres 16, künstliche Dokumente in
zehn Bereichen, `top_k` 10, jede Frage neu. **Einbettung und Reranker waren Attrappen mit fester Wartezeit**
(20 ms; CPU-Reranker 43 ms je Kandidat, schneller Reranker 120 ms je Suche). Auf einer echten Installation ist
noch nichts gemessen.

| Gesamtdauer in Weave-API, Median / p95 in ms | 20.000 Abschnitte | 100.000 Abschnitte |
|---|---|---|
| ohne Reranking, ein Aufrufer | 101 / 124 | 171 / 211 |
| ohne Reranking, 4 gleichzeitig | 233 / 277 | 282 / 531 |
| schneller Reranker, ein Aufrufer | 244 / 298 | 311 / 374 |
| schneller Reranker, 4 gleichzeitig | 338 / 420 | nicht gemessen |
| CPU-Reranker, ein Aufrufer | 588 / 631 | 653 / 730 |
| CPU-Reranker, 4 gleichzeitig | 676 / 744 | nicht gemessen |
| dieselbe Frage innerhalb von 5 s | 9 / 10 | 10 / 11 |

Ohne Reranking bestimmt die Vektorsuche die Dauer. Sie vergleicht alle Abschnitte der durchsuchten Bereiche
(der HNSW-Index wird dabei nicht benutzt), wächst also mit dem Bestand; eine Suche in einem von zehn Bereichen
war deutlich schneller. Suchen mit `language` brauchten bei 60.000 Abschnitten rund 0,15 s für gewöhnliche
Wörter und über 1 s für ein Wort, das in der Hälfte der Abschnitte steht.

## 4. Pflichtwerte

Ohne diese startet der Dienst nicht oder verweigert fail-closed die Arbeit.

| Dienst | Variable | Wofür |
|---|---|---|
| Ingest | `SECRET_KEY` | Verschlüsselt gespeicherte Zugangsdaten und signiert den OIDC-State. Immer Pflicht (mindestens 32 Zeichen, mindestens 8 verschiedene, kein Platzhalter), sonst startet Ingest nicht. Wechsel nur nach Abschnitt 12, „Schlüsselwechsel Ingest-SECRET_KEY“ |
| Ingest | `REDIS_URL` | Celery-Broker für alle Ingest-Hintergrundaufgaben (OCR, Importe, Freigaben, Webhooks, Tick-Ketten), dazu die Ratenbegrenzung — logische DB `0` |
| Ingest | `CORS_ORIGINS` | Erlaubte Frontend-Herkunft, zugleich CSRF-Schutz |
| Knowledge | `WEAVE_INGEST_BASE_URL` | Woher Markdown und Registry geholt werden |
| Ingest | `KNOWLEDGE_INGEST_API_TOKEN` | Token von Knowledge: Registry, freigegebene Snapshots, Widerspruchsmeldungen, interne Steuerungsebene (Quelle `WEAVE_KNOWLEDGE_INGEST_API_TOKEN`) |
| Knowledge | `WEAVE_INGEST_API_TOKEN` | Derselbe Wert wie Ingests `KNOWLEDGE_INGEST_API_TOKEN` |
| Ingest | `API_INGEST_TOKEN` | Token von Weave-API: nur Release-Bilder, Qualitätssignale, die Introspektion technischer Identitäten und die Bereiche, die eine Person besitzt (Such-Statistik) (Quelle `WEAVE_API_INGEST_TOKEN`) |
| API | `INGEST_SERVICE_TOKEN` | Derselbe Wert wie Ingests `API_INGEST_TOKEN` |
| Ingest | `RETRIEVAL_INGEST_TOKEN` | Token von Retrieval: nur `/internal/retrieval-provider` (Quelle `WEAVE_RETRIEVAL_INGEST_TOKEN`) |
| Retrieval | `INGEST_API_TOKEN` | Derselbe Wert wie Ingests `RETRIEVAL_INGEST_TOKEN` |
| Ingest + Knowledge | `KNOWLEDGE_ADMIN_TOKEN` | Bearer auf Knowledges internen Admin-Routen (Reindex, Inventar, Statistik, Gedächtnis). Ohne Wert: `503` (Quelle `WEAVE_KNOWLEDGE_ADMIN_TOKEN`) |
| Ingest + Knowledge | `WEAVE_INGEST_WEBHOOK_SECRET` (Knowledge) / `PORTAL_KNOWLEDGE_WEBHOOK_SECRET` (Ingest) | Knowledge prüft eingehende Events per HMAC, Ingest signiert damit über den internen Veröffentlichungskanal `document.released`, `document.metadata`, `document.withdrawn` und den Registry-Hinweis `collection.updated`. Ohne Wert: Knowledge `503` — dieser Endpunkt schreibt in den Index —, Ingest veröffentlicht nichts. Nie als Header oder Bearer verwendet (Quelle `WEAVE_KNOWLEDGE_WEBHOOK_SECRET`) |
| Knowledge *(sobald die Lese-API genutzt wird)* | `KNOWLEDGE_API_TOKEN` | Service-Auth für `/documents` und `/collections`. Ohne Wert: `503`; Indizierung, Webhook und `/health` laufen weiter |
| Retrieval | `RETRIEVAL_API_TOKEN` | Token von Weave-API (alle Routen außer `/memory`). Eine Route, für die kein Aufrufer-Token gesetzt ist, antwortet `503` |
| Retrieval | `RUNTIME_RETRIEVAL_TOKEN` | Token von Runtime: `/search`, `/collections`, `/collections/lookup`, `/memory` (Quelle `WEAVE_RUNTIME_RETRIEVAL_TOKEN`) |
| Retrieval | `TOOLS_RETRIEVAL_TOKEN` | Token von Tools: `/search`, `/collections`, `/collections/lookup` (Quelle `WEAVE_TOOLS_RETRIEVAL_TOKEN`) |
| Runtime | `RUNTIME_API_TOKEN` | Nimmt nur Aufrufe des Gateways an, nicht auf `/internal/bot-configs` |
| Ingest + Runtime | `INGEST_RUNTIME_TOKEN` | Token von Ingest: nur `GET /internal/bot-configs` (Quelle `WEAVE_INGEST_RUNTIME_TOKEN`) |
| Runtime | `RETRIEVAL_API_TOKEN` | Runtimes eigenes Token gegenüber Retrieval (Quelle `WEAVE_RUNTIME_RETRIEVAL_TOKEN`) |
| Runtime | `WEAVE_DELEGATION_SECRET` | Signiert Delegations-Token. Ohne Wert wird keines ausgestellt. Nie in n8n hinterlegen |
| Runtime | `WEAVE_N8N_WEBHOOK_SECRET` | Signiert die Anfrage an n8n (`X-Weave-Signature`). Leer oder gleich `WEAVE_DELEGATION_SECRET`: kein n8n-Aufruf |
| Ingest + Runtime | `CHAT_CONFIG_SERVICE_TOKEN` | Schützt die interne Projektion der zentralen Chat-Konfiguration samt entschlüsseltem Provider-Key (ADR-0007) und die verwalteten Bots. Ein geteilter Wert: Ingest prüft, nur Runtime ruft |
| API | `INTROSPECTION_SERVICE_TOKEN` | Erlaubt anderen Diensten, Tokens prüfen zu lassen |
| API | `SECRET_KEY` (`WEAVE_API_SECRET_KEY`) | Signiert den OIDC-Login-State. Zufällig, mindestens 32 Zeichen — sonst startet Weave-API nicht |
| Tools | `TOOLS_API_TOKEN` | Service-Auth der REST-Oberfläche |
| Tools | `WEAVE_DELEGATION_SECRET` | Prüft Delegations-Token. Ohne Wert: `503` |
| Tools | `INTROSPECTION_SERVICE_TOKEN` | Fragt Weave-API, wem ein Token gehört |
| Ingest + Tools | `TOOLS_INTROSPECTION_TOKEN` | Schützt Ingests Introspektion technischer Identitäten (`wti_…`-Token). Ein geteilter Wert: Ingest prüft, Tools weist vor (Weave-API fragt dieselbe Route mit `API_INGEST_TOKEN`) |
| Tools | `RETRIEVAL_API_TOKEN` | Sucht im Auftrag des Aufrufers — Tools' eigenes Token (Quelle `WEAVE_TOOLS_RETRIEVAL_TOKEN`) |
| Weave-Embeddings *(sobald genutzt)* | `EMBEDDINGS_API_TOKEN` | Ohne Wert: `503` auf jeden `/v1/embeddings`-Aufruf, der Dienst selbst startet trotzdem |
| Weave-Reranker *(sobald genutzt)* | `RERANKER_API_TOKEN` | Ohne Wert: `503` auf jeden `/rerank`-Aufruf, der Dienst selbst startet trotzdem |

---

## 5. Geteilte Werte

Diese müssen in mehreren Diensten **zeichengleich** stehen. Häufigste
Fehlerquelle beim Aufsetzen, und die Symptome zeigen selten auf die Ursache.

| Wert | Wer | Bei Abweichung |
|---|---|---|
| `WEAVE_DELEGATION_SECRET` | Runtime (stellt aus), Tools (prüft) | Jeder n8n- und MCP-Aufruf scheitert. Fehlt er ganz, verweigern beide Seiten hart statt unsigniert zu arbeiten |
| `INTROSPECTION_SERVICE_TOKEN` | API (prüft), Tools (weist vor) | MCP kann niemanden identifizieren, jede Anfrage wird abgewiesen |
| `TOOLS_INTROSPECTION_TOKEN` | Ingest (prüft), Tools (weist vor) | Weave-Tools löst technische Identitäten nicht auf — jede Integration mit `wti_…`-Token bekommt dort 401 |
| `RETRIEVAL_API_TOKEN` | Retrieval (prüft), API | Retrieval antwortet 401, die API meldet 502 — sieht aus wie ein Ausfall |
| `WEAVE_RUNTIME_RETRIEVAL_TOKEN` | Retrieval (`RUNTIME_RETRIEVAL_TOKEN`, prüft), Runtime (`RETRIEVAL_API_TOKEN`) | Chat-Antworten ohne Wissen, Runtime meldet Retrieval als nicht erreichbar |
| `WEAVE_TOOLS_RETRIEVAL_TOKEN` | Retrieval (`TOOLS_RETRIEVAL_TOKEN`, prüft), Tools REST und MCP (`RETRIEVAL_API_TOKEN`) | Jede Tools-Suche scheitert mit 502 |
| `RUNTIME_API_TOKEN` | Runtime (prüft), API | Jeder Chat endet in 502 |
| `WEAVE_INGEST_RUNTIME_TOKEN` | Runtime (prüft), Ingest (weist vor), beide `INGEST_RUNTIME_TOKEN` | Die Bot-Verwaltung zeigt nur die in Ingest gepflegten Bots |
| `CHAT_CONFIG_SERVICE_TOKEN` | Ingest (prüft), Runtime (weist vor) | Direkte Chats scheitern mit 503/502 |
| `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` | Ingest (`KNOWLEDGE_INGEST_API_TOKEN`, prüft), Knowledge und Knowledge-Worker (`WEAVE_INGEST_API_TOKEN`) | Keine Indizierung neuer Freigaben, Registry-Abgleich und Steuerungsebene stehen |
| `WEAVE_API_INGEST_TOKEN` | Ingest (`API_INGEST_TOKEN`, prüft), API (`INGEST_SERVICE_TOKEN`) | Quellbilder im Chat fehlen, Qualitätssignale bleiben im Postausgang, jeder Aufruf mit `wti_…`-Token an Weave-API endet in 503 |
| `WEAVE_RETRIEVAL_INGEST_TOKEN` | Ingest (`RETRIEVAL_INGEST_TOKEN`, prüft), Retrieval (`INGEST_API_TOKEN`) | Retrieval sucht mit den Umgebungs-Vorgaben statt der Admin-Einstellungen |
| `WEAVE_KNOWLEDGE_ADMIN_TOKEN` | Knowledge (prüft), Ingest (weist vor), beide `KNOWLEDGE_ADMIN_TOKEN` | Reindex, Statistik, Wissensgedächtnis-Kennzahlen und Verwaisten-Bereinigung in der Ingest-Administration antworten 503 |
| `WEAVE_KNOWLEDGE_WEBHOOK_SECRET` | Ingest (`PORTAL_KNOWLEDGE_WEBHOOK_SECRET`, signiert über den internen Veröffentlichungskanal — keine Webhook-Verbindung), Knowledge und Knowledge-Worker (`WEAVE_INGEST_WEBHOOK_SECRET`, prüft) | Events werden mit 401 abgewiesen — Dokumente erscheinen nie im Index. Nur HMAC-Schlüssel, nie Bearer |
| `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL` | Knowledge (indiziert), Retrieval (sucht) | **Kein Fehler.** Vektorsuche liefert kommentarlos nichts |
| `EMBEDDING_DIMENSION` | Knowledge (Spaltenbreite), Retrieval | Ändern heißt: Migration *und* vollständiger Reindex |
| `EMBEDDING_API_KEY` ↔ `EMBEDDINGS_API_TOKEN` | Knowledge/Retrieval (senden), Weave-Embeddings (prüft) | Nur relevant, wenn `EMBEDDING_BASE_URL` auf Weave-Embeddings zeigt — sonst `401` von jedem Embed-Aufruf |
| `RERANK_API_KEY` ↔ `RERANKER_API_TOKEN` | Retrieval (sendet), Weave-Reranker (prüft) | Nur relevant, wenn `RERANK_BASE_URL` auf Weave-Reranker zeigt — sonst **kein Fehler**, nur `rerank_error` im Trace (der Reranker degradiert leise, siehe Abschnitt 7) |

Ohne Klartext prüfen — Fingerabdrücke vergleichen:

```bash
for c in weave_runtime weave_tools_backend weave_tools_mcp; do
  echo -n "$c: "
  docker exec $c printenv WEAVE_DELEGATION_SECRET | shasum | cut -c1-8
done
# Drei gleiche Zeilen = gut.
```

---

## 6. Stille Fallen

Bei allen folgenden Fehlern stürzt nichts ab und es erscheint keine
Fehlermeldung — es funktioniert nur nicht, oder schlimmer: scheinbar doch.

**`EMBEDDING_MODEL` — die Suche findet nie etwas.**
Die Vektorsuche vergleicht ausschließlich Chunks, deren gespeicherter
Modellname exakt dem konfigurierten entspricht. Weicht Retrieval von Knowledge
ab, ist das Ergebnis eine leere Liste, kein Fehler. Der Volltextpfad
funktioniert derweil weiter und verschleiert das.

**`EMBEDDING_PROVIDER` — der Index enthält Attrappen.**
Voreinstellung ist `fake`. Produktiv vergessen heißt: der Dienst indiziert
klaglos weiter, aber mit bedeutungslosen Pseudo-Vektoren. Gilt genauso für
`LLM_PROVIDER`: bleibt er auf `fake`, antwortet jeder Bot mit Platzhaltertext.

**`DATABASE_URL` — der Dienst schreibt in eine Datei im Container.**
Bei Knowledge und Retrieval ist ein SQLite-Pfad die Voreinstellung
(`sqlite:///./weave_knowledge.db` bzw. `sqlite:///./weave_retrieval.db`):
fehlt `DATABASE_URL`, startet der Dienst still gegen eine leere Datei. Ingest
fällt nicht mehr auf SQLite zurück: ohne `DATABASE_URL` und ohne die
vollständige Kombination `POSTGRES_HOST`/`POSTGRES_DB`/`POSTGRES_USER` startet
es nicht. Nach dem Start einmal `printenv DATABASE_URL` im Container lesen.

**`KNOWLEDGE_API_TOKEN` — die Lese-API antwortet `503`.**
`GET /api/v1/documents`, `/documents/{id}` und `/collections` geben den
indizierten Bestand heraus, vorbei an der Team-Prüfung, durch die jede Suche
geht. Ohne gesetzten Wert antworten sie deshalb `503` statt `200` — das ist ein
geschlossenes Deployment, kein kaputtes: kein Dienst der Plattform ruft diese
Routen auf, sie sind für Betrieb und Fehlersuche da. Setz den Wert, wenn du sie
brauchst, und lass ihn sonst leer. `/health` und der signaturgeprüfte
Webhook-Eingang sind davon unberührt.

**`RETRIEVAL_BASE_URL` — Antworten aus dem falschen Bestand.**
Zeigt der Wert bei Weave-Tools auf eine falsche, aber erreichbare
Retrieval-Instanz, kommen ohne jede Warnung Treffer aus einem anderen Korpus.

**`REDIS_URL` — Aufträge verschwinden.**
Jeder Dienst hat laut ADR-0001 eine eigene logische Redis-Datenbank
(Ingest `0`, Knowledge `1`). Kopierte URLs lassen Warteschlangen kollidieren.
Bei Ingest kommt hinzu: fällt Redis aus, gibt das Rate-Limit still auf.

**`CORS_ORIGINS` — Anmelden ist unmöglich.**
Steuert nicht nur CORS, sondern die Herkunftsprüfung gegen CSRF. Fehlt die
echte Adresse, werden *alle* schreibenden Anfragen mit 403 abgewiesen, auch der
Login. Erwartet wird ein JSON-Array:
`CORS_ORIGINS='["https://app.example.com"]'`

Lokal hängt der Wert an `FRONTEND_PORT`: wer nur den Port verschiebt, weil 3000
belegt ist, bekommt im Browser `Disallowed CORS origin` (Preflight 400) und
danach ein 401 ohne CORS-Header — die Konsole zeigt dann einen
Access-Control-Fehler, obwohl das eigentliche Problem der Port ist. Beide Werte
zusammen setzen: `FRONTEND_PORT=3002 CORS_ORIGINS='["http://localhost:3002"]'`.
`weave_config.py check` meldet diesen Widerspruch.

**`PUBLIC_API_URL` — Downloads zeigen ins Leere.**
Stimmt der Wert nicht mit der von außen erreichbaren Adresse überein, schlägt
der OIDC-Login mit Redirect-Mismatch fehl und Download-Links in
Webhook-Payloads zeigen falsch. Ingest selbst merkt nichts davon.

**`TRUSTED_PROXY_IPS` — hinter einem Proxy teilen sich alle ein Limit.**
Ingest liest `X-Forwarded-For`/`-Proto` nur, wenn die direkte TCP-Gegenstelle
in `TRUSTED_PROXY_IPS` steht (IPs oder CIDR, z. B. der Pod-CIDR des
Ingress-Controllers; `TRUSTED_PROXY_HOPS` = Anzahl anhängender Proxys,
Standard 1). Leer heißt: hinter Ingress oder Load Balancer zählt jeder
Anmeldeversuch auf **einen** gemeinsamen Ratelimit-Eimer — eine Flut von
außen sperrt alle Anmeldungen. Nie weiter fassen als den
Proxy-Bereich selbst: alles darin kann sich seine Client-IP aussuchen. Das
Session-Cookie ist `Secure` und heißt `__Host-weave_ingest_session`, sobald
`PUBLIC_API_URL` mit `https://` beginnt (Abschnitt 6.4).
Weave-API nutzt dieselben Proxy-Einstellungen für die anonymen OIDC- und
Ingest-Loginrouten. Login und Callback teilen je Client das Budget
`RATE_LIMIT_PER_MINUTE`. Ein öffentliches HTTPS-`WEAVE_API_PUBLIC_BASE_URL`
erzwingt dort zusätzlich sichere Cookies.

**`OIDC_ISSUER` — SSO ist unsichtbar statt kaputt.**
OIDC gilt genau dann als aktiviert, wenn Issuer *und* Client-ID gesetzt sind.
Ist nur eines gefüllt, antworten alle Anmelderouten mit 404. Ebenso: eine leere
`OIDC_POST_LOGIN_ALLOWED_URLS` lässt jedes `return_to` still ins Leere laufen.

**`PADDLE_DEFAULT_PROFILE` — ein Tippfehler fällt nie auf.**
Ein unbekannter Profilname wird kommentarlos auf die Voreinstellung
zurückgesetzt. Nach einer Änderung die `profile`-Angabe im erzeugten
Frontmatter kontrollieren.

**`WORKER_TMP_DIR` — Platz für laufende Aufträge.**
Originale, Ergebnisse und Bilder liegen in PostgreSQL oder — mit
`OBJECT_STORAGE_BACKEND=s3` — in einem S3-Bucket (Abschnitt 6.1). Ein
Worker kopiert das Original pro Auftrag in ein eigenes Verzeichnis unter
`WORKER_TMP_DIR` und löscht es danach wieder; ein gemeinsames Volume zwischen
API und Worker gibt es nicht. Das Verzeichnis braucht pro gleichzeitigem
Auftrag etwa das Dreifache der Uploadgröße.

### 6.1 Objektspeicher: PostgreSQL oder S3

`OBJECT_STORAGE_BACKEND` (Ingest-Backend und -Worker) legt fest, wohin
**neue** Originale, Anhänge/Bilder und erzeugtes Markdown (Ergebnis,
Bearbeitungsstände, Freigabe-Snapshots) gehen:

- `db` (Standard): PostgreSQL, Binärdaten in 4-MiB-Blöcken, Markdown in den
  Textspalten.
- `s3`: ein S3-kompatibler Bucket (AWS S3, MinIO, Ceph RGW) unter
  `<S3_KEY_PREFIX>objects/<id>`. PostgreSQL hält nur noch Metadaten und
  Verweise.

| Variable | Bedeutung |
|---|---|
| `S3_BUCKET` | Pflicht bei `s3` (und für jede Migration). Der Bucket muss existieren. |
| `S3_ENDPOINT_URL` | Leer = AWS. MinIO/Ceph z. B. `http://minio:9000`. |
| `S3_REGION` | z. B. `eu-central-1`. |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | Leer = Standard-Credential-Kette (IAM-Rolle, IRSA). Das Secret kommt über `WEAVE_INGEST_S3_SECRET_ACCESS_KEY`. |
| `S3_KEY_PREFIX` | Standard `weave-ingest/`. Jede Instanz braucht ihr eigenes Präfix: `storage sweep` hält fremde Schlüssel unter dem Präfix für verwaist. Schlüssel sind zufällig und nie aus der Objekt-ID abgeleitet, eine Wiederherstellung teilt also keine Schlüssel mit der Quelle. |
| `S3_ADDRESSING_STYLE` | `auto`, `path` (meist für MinIO) oder `virtual`. |
| `S3_SSE` | Leer (Standard) = kein Verschlüsselungs-Header, es gilt die Default-Verschlüsselung des Buckets. `aws:kms` oder `AES256` setzt `x-amz-server-side-encryption` auf jedem Schreibzugriff (Originale, Markdown, Wiederherstellung, `storage migrate`). Nötig, wenn Bucket-Policy oder SCP den Header im Request prüfen. |
| `S3_KMS_KEY_ID` | Nur mit `S3_SSE=aws:kms`: KMS-Schlüssel für `x-amz-server-side-encryption-aws-kms-key-id`. Leer = der AWS-verwaltete Schlüssel `aws/s3`. Prüft eine Policy die Key-ID, den Wert genau so eintragen wie in der Policy (in der Regel die vollständige ARN). |

Benötigte Rechte: `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` und
`s3:ListBucket` (für `storage sweep`, den Verbindungstest und die Liste der
Sicherungen in S3) auf dem Präfix. Mit
`S3_SSE=aws:kms` zusätzlich `kms:GenerateDataKey` (Schreiben) und
`kms:Decrypt` (Lesen und mehrteilige Uploads) auf dem Schlüssel.

**Vor dem Umstellen in der Oberfläche testen:** Admin → „Betrieb & Sicherheit“
→ „Konfiguration“ → „S3-Verbindung testen“. Die Werte im Formular werden nicht
gespeichert; der Test prüft den Bucket (`HeadBucket`) und schreibt, liest und
löscht ein Testobjekt unter `<S3_KEY_PREFIX>healthcheck/` — mit
`S3_SSE`/`S3_KMS_KEY_ID`, falls gesetzt. Ein leeres Secret-Feld nimmt das
gerade konfigurierte Secret. Jeder Schritt zeigt seine Fehlermeldung
(z. B. `AccessDenied` beim Schreiben, wenn eine Policy den SSE-Header
verlangt). Läuft der Test durch, steht darunter ein `.env`-Block mit
`OBJECT_STORAGE_BACKEND=s3` und den getesteten Werten zum Kopieren. Er nutzt
die Variablennamen des Ingest-Dienstes: in `weave.yaml` gehören die Werte in
den Ingest-Block, das Secret über `WEAVE_INGEST_S3_SECRET_ACCESS_KEY` (Abschnitt 11),
in Helm in die Values. Ein eingetipptes Secret steht im Block im Klartext —
in den Secret-Store, nicht ins Repository. Danach Backend und Worker neu
starten; bestehende Daten ziehen erst mit `storage migrate` um (unten).

Den Header setzt die Anfrage, die ein Objekt anlegt: `PutObject` bzw. bei
Objekten über der Part-Größe (8 MiB)
`CreateMultipartUpload`. Die einzelnen Parts erben die Verschlüsselung.

#### Verschlüsselungszwang nachbauen (AWS)

So lässt sich eine Bucket-Policy, die jeden Upload ohne SSE-KMS-Header und
passende Key-ID ablehnt, selbst prüfen. Eine SCP mit denselben
Condition-Keys verhält sich gleich.

```bash
REGION=eu-central-1
BUCKET=weave-sse-test-$RANDOM
KEY_ARN=$(aws kms create-key --region $REGION --query KeyMetadata.Arn --output text)
aws s3api create-bucket --bucket $BUCKET --region $REGION \
    --create-bucket-configuration LocationConstraint=$REGION

cat > policy.json <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "DenyWithoutKms", "Effect": "Deny", "Principal": "*",
   "Action": "s3:PutObject", "Resource": "arn:aws:s3:::$BUCKET/*",
   "Condition": {"StringNotEquals": {"s3:x-amz-server-side-encryption": "aws:kms"}}},
  {"Sid": "DenyOtherKey", "Effect": "Deny", "Principal": "*",
   "Action": "s3:PutObject", "Resource": "arn:aws:s3:::$BUCKET/*",
   "Condition": {"StringNotEquals": {"s3:x-amz-server-side-encryption-aws-kms-key-id": "$KEY_ARN"}}}
]}
JSON
aws s3api put-bucket-policy --bucket $BUCKET --policy file://policy.json

# Gegenprobe: ohne Header AccessDenied, mit Header erfolgreich.
echo probe > probe.txt
aws s3api put-object --bucket $BUCKET --key probe --body probe.txt
aws s3api put-object --bucket $BUCKET --key probe --body probe.txt \
    --server-side-encryption aws:kms --ssekms-key-id $KEY_ARN
```

Dann Weave gegen den Bucket prüfen (`OBJECT_STORAGE_BACKEND=s3`,
`S3_BUCKET=$BUCKET`, `S3_REGION=$REGION`, Rolle mit den Rechten oben):

1. Ohne `S3_SSE`: ein Dokument hochladen. Der Upload scheitert mit
   `AccessDenied` im Log von Backend bzw. Worker (Verhalten wie 0.7.11).
2. `S3_SSE=aws:kms` und `S3_KMS_KEY_ID=$KEY_ARN` setzen, Backend und Worker
   neu starten.
3. Ein kleines Dokument **und** eine Datei über 8 MiB hochladen (die zweite
   geht als Multipart-Upload) und bis „fertig“ verarbeiten lassen; damit ist
   auch das Markdown geschrieben.
4. Optional `storage migrate --to s3` aus einem `db`-Bestand und eine
   Wiederherstellung — beide schreiben über denselben Weg.
5. Kontrolle: jedes Objekt trägt den Schlüssel.

```bash
for key in $(aws s3api list-objects-v2 --bucket $BUCKET --prefix weave-ingest/objects/ \
        --query 'Contents[].Key' --output text); do
    aws s3api head-object --bucket $BUCKET --key $key \
        --query '[ServerSideEncryption, SSEKMSKeyId]' --output text
done
```

Aufräumen: Bucket leeren und löschen, KMS-Schlüssel mit
`aws kms schedule-key-deletion --key-id $KEY_ARN --pending-window-in-days 7`
zur Löschung vormerken.

Jedes Objekt merkt sich sein Backend. Nach einer Umstellung bleiben alte
Daten lesbar; ein gemischter Bestand ist ein gültiger Zustand. Umziehen
(beide Richtungen, unterbrechbar und wiederholbar — jedes Objekt wird
einzeln übertragen und festgeschrieben):

```bash
# 1. OBJECT_STORAGE_BACKEND auf das Ziel setzen (S3_* bleiben in beiden
#    Richtungen gesetzt), Backend und Worker neu starten -- sonst landen
#    neue Daten weiter im alten Backend; `migrate` verweigert dann.
# 2. In einem Ingest-Backend-Container:
python -m app.cli storage migrate --to s3      # PostgreSQL -> S3
python -m app.cli storage migrate --to db      # S3 -> PostgreSQL
# 3. Kontrolle: im alten Backend darf nichts mehr stehen.
python -m app.cli storage status
```

Nach `--to s3` ist der Platz in PostgreSQL erst nach `VACUUM` (bzw.
`VACUUM FULL` für `stored_object_chunks`) wieder frei. Nach `--to db`
löscht die Migration die S3-Schlüssel selbst. Wer ein Objekt gerade liest,
während es umzieht, liest an derselben Stelle im neuen Backend weiter.
Objekte, deren Bytes fehlen, überspringt die Migration (`skipped` in der
Ausgabe, Details in den Zeilen davor); sie bleiben, wo sie sind, und
erscheinen weiter in `storage status`.

Löschungen in S3 und eine laufende Sicherung schließen sich über eine
PostgreSQL-Sperre aus: während eines Exports lässt die Garbage Collection
S3-Objekte liegen (der nächste Durchlauf danach räumt sie ab), `migrate --to
db` und `storage sweep` warten.

Die Sicherung (Abschnitt „Sicherung & Wiederherstellung“) nimmt S3-Objekte
mit ins Archiv; die Wiederherstellung schreibt sie in das Backend, das das
Ziel konfiguriert hat. S3-Schlüssel ohne Datenbankzeile (abgebrochene
Transaktionen, ersetzte Datenbank nach einer Wiederherstellung) entfernt:

```bash
python -m app.cli storage sweep    # nur Schlüssel älter als 1 h unter dem Präfix
```

`sweep` betrachtet nur `<S3_KEY_PREFIX>objects/`. Sicherungsarchive unter
`<S3_KEY_PREFIX>backups/` (Abschnitt 12) und Testobjekte unter
`healthcheck/` fasst er nicht an.

Ein Downgrade der Datenbank unter `0052_markdown_objects` verweigert, solange
Markdown in S3 liegt — vorher `storage migrate --to db`.

### 6.2 Datenbank-Upgrades: Vorprüfung und kontrollierter Abbruch

Ingest `0067_integrity_constraints` und Knowledge `0011_document_status_check`
erzwingen Rollen, Status und Pflichtfelder in der Datenbank (CHECK, NOT NULL).
Vorher prüfen sie den Bestand. Bricht die Prüfung ab, startet der Container
nicht; das Log nennt Tabelle, Spalte, Anzahl und Beispielwerte, und die
Datenbank bleibt **unverändert** auf der vorherigen Revision. Zeilen korrigieren
oder entfernen, dann neu starten.

- Automatisch korrigiert wird nur Eindeutiges: die andere Schreibweise
  desselben Werts (alte Server-Defaults schrieben z. B. `user`/`pending`, die
  Anwendung `USER`/`PENDING`) und `managed_bots.retrieval_filters` NULL → `{}`.
- `0067` löscht die verwaisten Tabellen `openwebui_connections`/`openwebui_pushes`
  samt verschlüsselter API-Keys. Wer die frühere Open-WebUI-Anbindung genutzt
  hat: diese Keys in Open WebUI widerrufen.
- Upgrades von vor v0.7 (`0043_stored_objects`) übernehmen Originale und
  Artefakte aus den alten Blob-Spalten in `stored_objects`.
- Downgrades verweigern, wenn sie Daten verlieren oder Rechte erweitern würden:
  unter `0043` bei vorhandenen gespeicherten Objekten, unter `0036` bei
  eingeschränkten Bots ohne Team-Freigabe, unter `0024` bei Team-Lesern.

Bereits früher migrierte Installationen: Wer `0043` mit einer älteren Version
durchlaufen hat, hat die Originale aus `jobs.upload_content` verloren (nur aus
einer Sicherung von vor dem Upgrade oder dem alten Upload-Volume rettbar).
Wer `0050` mit einer älteren Version durchlaufen hat, kann eine automatische
Synchronisation haben, die der alte Planer nie ausgeführt hätte (ihre Vorlage
lag in einem gelöschten Bereich). Prüfen und betroffene Synchronisationen in
der Oberfläche abschalten:

```sql
SELECT s.id, s.source_id, s.scope_value, s.collection_id
FROM import_syncs s
WHERE s.enabled AND EXISTS (
  SELECT 1 FROM import_runs r
  WHERE r.source_id = s.source_id AND r.sync_id IS NULL AND r.status = 'FINISHED'
    AND r.created_at < s.created_at
    AND r.created_at > (SELECT max(r2.created_at) FROM import_runs r2
                        WHERE r2.sync_id = s.id AND r2.created_at < s.created_at));
```

### 6.3 Dokument-Linien: Umstellung und manuelle Korrektur

Ingest `0068_job_lineage` gibt jeder Dokumentversion die Linien-Identität
`jobs.lineage_id` (Job-ID der ersten Version, eindeutig je Version). Knowledge
`0012_document_lineage` übernimmt sie als `documents.lineage_id` und lässt je
Linie und Wissensbereich nur eine durchsuchbare Version zu: Waren bisher mehrere
Versionen einer Linie `INDEXED`, bleibt die höchste, die älteren werden
`SUPERSEDED` (Chunks gelöscht). Mehrdeutiges wird **nicht** repariert:
Die Migration bricht vor jeder Änderung ab und nennt die Zeilen.

**Umstellung (ein Wartungsfenster, harter Schnitt, kein Parallelbetrieb):**

1. Ingest-Worker stoppen (alle Pools; einen eigenen Beat-Prozess gibt es
   nicht, die Tick-Ketten laufen im Worker — keine Zustellung während des Fensters;
   ein abgewiesenes Event wäre endgültig `failed`).
2. Knowledge (API und Worker) aktualisieren. Die API braucht Redis
   (`REDIS_URL`, wie der Worker) für den Replay-Schutz; ohne Redis antwortet
   `/api/v1/events/ingest` mit `503`.
3. Ingest (Backend, Worker) aktualisieren und starten.
4. Kontrolle: `SELECT lineage_id, coalesce(collection_slug,''), count(*) FROM
   documents WHERE status = 'INDEXED' GROUP BY 1, 2 HAVING count(*) > 1;`
   liefert keine Zeile. Wer S3 Vectors nutzt: `python -m app.cli s3vectors sync
   --prune` (Vektoren der in Schritt 2 ersetzten Versionen).

Freigaben, die im Fenster dennoch `failed` wurden, im Portal erneut senden.

**Ingest `0068` bricht ab** bei einer Gabelung (zwei Jobs mit derselben
`document_version` in einer Linie) oder einer Kette ohne erste Version
(Zyklus). Mit dem Eigentümer klären, welche Version gilt, dann genau die
genannten Jobs korrigieren:

```sql
-- Gabelung: die nicht geltende Version wird eine eigene Linie (oder, falls nie
-- freigegeben, in der Oberfläche gelöscht).
UPDATE jobs SET previous_job_id = NULL, document_version = 1 WHERE id = '<job-id>';
-- Zyklus: die älteste Version wird erste Version.
UPDATE jobs SET previous_job_id = NULL WHERE id = '<job-id>';
```

**Knowledge `0012` bricht ab** bei einer Job-ID, die keine UUID ist, einer
Job-ID in zwei Schreibweisen, einer Kette mit einem hier nie eingegangenen
Vorgänger (nicht freigegebene oder zurückgezogene Zwischenversion: die erste
Version kennt nur Ingest), einem Zyklus oder einer doppelten Version. Diese
Dokumente nicht von Hand umschreiben, sondern aus Ingest neu zustellen lassen:

```sql
-- In weave_knowledge, je genannter Job-ID; die Freigabe-ID steht im Frontmatter.
BEGIN;
DELETE FROM ingest_events
 WHERE event_key IN (SELECT 'release:' || (frontmatter->>'_weave_release_id')
                       FROM documents WHERE source_job_id IN ('<job-id>', ...));
DELETE FROM documents WHERE source_job_id IN ('<job-id>', ...);  -- Chunks per CASCADE
COMMIT;
```

Danach Knowledge erneut starten (Upgrade läuft durch), Ingest aktualisieren und
unter Administration den Wissensindex neu aufbauen
(`POST /api/v1/admin/knowledge/rebuild`). Der Neuaufbau stellt nur aktuelle
Freigaben zu -- keine zurückgezogenen und keine, zu denen eine neuere Version
derselben Linie freigegeben ist.

### 6.4 Öffentliche Hostnamen, Cookies und interner Transport

**Jeder öffentliche Dienst braucht einen eigenen Hostnamen hinter TLS.**
Öffentlich sind genau fünf: Ingest-Oberfläche, Ingest-API, Weave-API, Chat
und MCP (`weave-tools-mcp`). Jeder bekommt einen eigenen Hostnamen, auf dem
keine andere Anwendung läuft. Browser trennen Cookies nur nach Host, nicht
nach Port oder Pfad: Zwei Dienste unter einem Hostnamen (auch auf
verschiedenen Ports oder unter verschiedenen Pfaden) sehen gegenseitig ihre
Sitzungs-Cookies. Das Helm-Chart verweigert das Rendern, wenn zwei
eingeschaltete Ingresses denselben Host nennen.

Mit `https://`-Adressen (`PUBLIC_API_URL` bei Ingest,
`WEAVE_API_PUBLIC_BASE_URL` bei Weave-API, `APP_BASE_URL` beim Chat) tragen
die Sitzungs-Cookies das Präfix `__Host-` und die kurzlebigen Flow-Cookies
`__Secure-`; der Browser nimmt sie dann nur über TLS an, und ein
Nachbar-Subdomain kann sie nicht setzen oder überdecken:

| Dienst | Sitzung | Flow-Cookies |
|---|---|---|
| Ingest | `__Host-weave_ingest_session` | `__Secure-weave_ingest_oidc_state` |
| Weave-API | `__Host-weave_api_session` | `__Secure-weave_api_oidc_state`, `__Secure-weave_api_ingest_state` |
| Chat | `__Host-weave_api_token`, `__Host-weave_api_token_kind` | `__Secure-weave_sso_pkce`, `__Secure-weave_sso_conversation` |

Mit reinen `http://`-Adressen heißen sie ohne Präfix (`weave_ingest_session`
usw.). Das Sprach-Cookie der Ingest-Oberfläche heißt jetzt
`weave_ingest_lang` (vorher teilte es sich den Namen mit dem Chat). Beim
Update mit `https://`-Adressen gehen damit bestehende Sitzungen verloren
(einmal neu anmelden), und eine nur im Browser-Cookie gespeicherte
Sprachwahl der Ingest-Oberfläche greift einmal nicht mehr.

`WEAVE_API_PUBLIC_BASE_URL` muss bei Weave-API und beim Chat **gleich**
sein: Der Chat reicht die Sitzung unter dem Namen weiter, den er aus seinem
eigenen Wert ableitet (`__Host-weave_api_session` bei `https://`), Weave-API
sucht sie unter dem aus ihrem Wert. Ist sie nur beim Chat gesetzt, endet
jeder Aufruf nach der Anmeldung mit 401. Im Helm-Chart sind das die
Schlüssel `config.api.WEAVE_API_PUBLIC_BASE_URL` und
`config.chat.WEAVE_API_PUBLIC_BASE_URL`; das Chart bricht das Rendern ab,
wenn sie (oder ein anderer geteilter Wert aus `weave.yaml`, Liste
`sharedConfig` in `values.generated.yaml`) auseinanderlaufen.

**Compose mit einem Host und reinem HTTP** (Ports `3000`, `8000`, `8004`,
`8008`, `3001`) ist nur für die lokale Evaluierung gedacht.

**Ingest-API und Weave-API: nur öffentliche Routen nach außen.** Der
Helm-Ingress der Ingest-API veröffentlicht nur eine feste Liste öffentlicher
`/api/v1`-Präfixe; eigene `paths`, die `/api/v1/internal` oder
`/api/v1/quality` (nur per Dienst-Token) wieder abdecken, bricht das Rendern
ab. Der Ingress von Weave-API veröffentlicht nur `/v1` und `/health`. Compose
dagegen veröffentlicht die Ports `8000` (Ingest-Backend) und `8004`
(Weave-API) direkt mit **allen** Routen, auch den internen, nur per
Dienst-Token geschützten. Restrisiko: Wer diese Ports erreicht, kann
mitgelesene oder erratene Dienst-Tokens dort ausprobieren. In Produktion die
beiden Ports an `127.0.0.1` binden oder per Firewall sperren und einen
TLS-Reverse-Proxy mit Pfad-Allowlist davorsetzen.

**Interner Transport: Klartext-HTTP mit statischen Tokens.** Die Dienste
sprechen untereinander unverschlüsseltes HTTP und weisen sich mit statischen
Bearer-Tokens ohne Ablauf aus (ADR-0002); mTLS oder ein Service-Mesh gibt es
nicht. Wer Zugriff auf das interne Netz hat (in Compose `weave_netbridge`, dem
auch andere Stacks per Name beitreten können; im Cluster jeder Pod, den keine
NetworkPolicy aussperrt), kann Tokens und Daten im Transit mitlesen und die
Tokens wiederverwenden, bis sie von Hand gewechselt werden (Abschnitt 12).
Begrenzt wird das durch die Netzwerk-Isolation, die Token-Matrix (ein Token
öffnet nur die Routen eines Aufrufers bei einem Ziel) und die
NetworkPolicies des Charts — die nur wirken, wenn das CNI-Plugin sie
durchsetzt. Dieses Restrisiko ist **nur unter Bedingungen** tragbar
(ADR-0002, Abschnitt „Restrisiko“): wirksam
isolierte interne Netze, keine unnötig öffentlich erreichbaren internen
Dienste, dienstbezogene Secrets nach geringsten Rechten und ein
funktionsfähiger manueller Schlüsselwechsel (Abschnitt 12). Kein
Service-Mesh, kein zusätzliches mTLS, keine automatische Rotation. Die
tatsächliche Netzwerk-Isolation ist eine verbindliche Abnahmevoraussetzung
je Installation; ist eine Bedingung nicht erfüllt, gilt die Akzeptanz für
diese Installation nicht.

---

## 7. Echte Provider

Voreingestellt laufen Embeddings, LLM und Reranker als Attrappen: die Kette
funktioniert vollständig, ohne Schlüssel und ohne Kosten.

| Wofür | Variablen | Wo |
|---|---|---|
| Embeddings | `EMBEDDING_PROVIDER=openai`, `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSION`. Sobald ein Admin unter **Ingest → Administration → Suche und Modelle** einmal speichert, gelten dessen Werte; Knowledge und Retrieval holen sie über `/api/v1/internal/retrieval-provider` und behalten bei Ausfall die zuletzt geladenen | Knowledge **und** Retrieval, zeichengleich (eine einzige `x-embedding-env`-Compose-Variable, siehe `deploy/docker-compose.weave.yml`) |
| Sprachmodell | Primär **Ingest → Administration → Chat & LLM**; `CHAT_CONFIG_SERVICE_TOKEN` zwischen Ingest/Runtime. `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_DEFAULT_MODEL` bleiben der Standalone-Fallback | Ingest verwaltet, Runtime führt aus |
| Reranker | `RERANK_PROVIDER=api`, `RERANK_BASE_URL`, `RERANK_API_KEY`, `RERANK_MODEL`; ebenso zentral überschreibbar unter **Suche und Modelle** | nur Retrieval |

**`SEARCH_TOP_K` darf `RERANKER_MAX_DOCUMENTS` nicht überschreiten.** Sobald
`RERANK_PROVIDER=api` gesetzt ist, schickt Weave-Retrieval alle `top_k`
Kandidaten an den Rerank-Dienst. Liegt deren Zahl über dessen Obergrenze,
antwortet er mit 413 — und weil ein Reranker-Fehler abgefangen wird, fällt
**jede** Suche still auf die unrerankte Reihenfolge zurück. Sichtbar nur an
`rerank_error` im Trace. Wer `SEARCH_TOP_K` anhebt, muss
`RERANKER_MAX_DOCUMENTS` mitziehen.

`SEARCH_TOP_K`/`SEARCH_FINAL_K` lassen sich zentral unter **Ingest →
Administration → Suche und Modelle → Trefferzahl** überschreiben (leer = die
Umgebungswerte; `final_k` nur zusammen mit `top_k`, sonst würde es still auf das
Umgebungs-`SEARCH_TOP_K` gekürzt). Jeder Wert greift einzeln für jede Suche, die ihn nicht
selbst mitschickt, etwa über die Such-API, Weave-Tools oder Bots ohne eigene
Werte: Bleibt `top_k`/`final_k` im Bot-Editor leer („Zentraler Standard“, Standard
für neue Bots), gilt der zentrale Wert; bestehende Bots behalten ihre
gespeicherten Werte. Ein Aufrufer (oder Bot), der nur `final_k` schickt,
bekommt als Kandidatenzahl das Größere aus zentralem `top_k` und seinem
`final_k`; abgelehnt (400) wird nur ein ausdrücklich geschicktes `top_k` unter
`final_k`. Dieselbe Grenze gilt auch dort: `top_k` (und ein so angehobenes
`final_k`) nicht über `RERANKER_MAX_DOCUMENTS`. Beim schrittweisen Update
Weave-Retrieval zuerst aktualisieren: Ein älteres Weave-Retrieval lehnt ein
`final_k` ohne `top_k` über seinem `SEARCH_TOP_K` noch mit 400 ab.

Der Reranker **degradiert leise**: fällt er aus, liefert die Suche die
unrerankte Reihenfolge zurück statt zu scheitern. Das ist gewollt, heißt aber,
dass eine kaputte Konfiguration nur an schlechteren Ergebnissen auffällt — im
Trace steht `rerank_error`.

Unter Last antwortet Weave-Reranker früh mit 503: Eine Anfrage wartet höchstens
`RERANKER_QUEUE_WAIT_SECONDS` (Vorgabe 1,5 s) auf ihren Platz, bewertet werden
`RERANKER_MAX_CONCURRENT` (Vorgabe 1) Anfragen zugleich. So bleibt innerhalb von
Retrievals Rerank-Budget (3,5 s) Zeit für dessen einen Retry. Eine Anfrage, die
den Platz erst mehr als Wartezeit plus 0,5 s nach ihrem Eingang bekommt (etwa
nach einem langsamen Modellstart), wird nicht mehr bewertet: Ihr Aufrufer hat
schon aufgegeben. Ein Retry, der seinen Platz spät innerhalb seiner eigenen
Wartezeit bekommt, wird dagegen noch bewertet, auch wenn Retrieval kurz darauf
aufgibt; der Reranker kennt das Restbudget des Aufrufers nicht. Ein Anteil von `rerank_error` über etwa 2 % der
Agenten-Turns (`max_parallel` 3) spricht für mehr Reranker-Kapazität.

Ein **Modellwechsel bei Embeddings** macht den bestehenden Index unbrauchbar,
weil die alten Vektoren in einem anderen Raum liegen. Danach gehört ein
vollständiger Reindex dazu. In der Oberfläche führt *Administration › KI ›
Suche und Modelle* durch die Reihenfolge (Abschnitt „Embedding-Wechsel“):

1. **Modell speichern.** Nach Bestätigung startet die Neuberechnung sofort.
   Kann der Wissensdienst sie nicht annehmen, bleibt die Konfiguration
   trotzdem gespeichert und Schritt 2 bietet den Start an.
2. **Neuberechnung.** Weave-Knowledge zählt Textabschnitte und Wissenskarten
   indizierter Dokumente, die schon einen Vektor des konfigurierten Modells
   tragen. Bis alles umgestellt ist, findet die Suche den Rest nur über die
   Volltextsuche, und Karten ohne neuen Vektor fehlen. Es läuft immer nur eine
   Neuberechnung (Sperre in Knowledge, `409` für einen zweiten Start); ein Lauf,
   der noch mit einem inzwischen ersetzten Modell rechnet, wird vom nächsten
   Start abgelöst. Dokumente, deren Abschnitte oder Karten dabei scheitern,
   merkt sich der Lauf; „Fehlgeschlagene erneut versuchen“ rechnet nur sie und
   alles noch nicht Umgestellte nach. Ändert sich nur Provider oder Endpoint
   bei gleichem Modellnamen, sehen die Zähler das nicht; die Anzeige vergleicht
   deshalb zusätzlich mit der Konfiguration des letzten vollständigen Laufs und
   bietet „Neuberechnung starten“ an. Bricht ein Lauf ab (etwa ein unbrauchbarer
   Provider), steht der Grund in der Anzeige.
3. **Wissensgedächtnis.** Zusammenfassungen und Bereichsübersichten haben keine
   Vektoren und bleiben gültig, ein Neuaufbau ist nicht nötig. Die Karten
   bettet Schritt 2 mit ein; scheitert das, behalten sie ihre alten Vektoren
   und zählen als nicht umgestellt, bis Schritt 2 sie nachholt (ohne neuen
   LLM-Aufruf). Baut das Gedächtnis gerade Bereiche nach, verweist die Anzeige
   auf den Tab *Wissensgedächtnis*; im Modus `off` spielt es keine Rolle.
4. **Fertig,** sobald kein Abschnitt und keine Karte mehr auf einem anderen
   Modell steht, der letzte Lauf ohne Fehler endete und das Gedächtnis nichts
   mehr nachbaut.

Die Anzeige fragt alle 10 s nach, nur solange ein Lauf aktiv ist oder das
Gedächtnis nachbaut (die Abfragen zählen gegen die gemeinsame Ratenbegrenzung
von Ingest). Stirbt der Worker mitten im Lauf, gilt der Lauf nach
`REINDEX_STALE_SECONDS` (Standard 300 s, für Knowledge-API und -Worker gleich
setzen) ohne Herzschlag als verwaist: die Anzeige erlaubt dann einen neuen
Start, und die erneut zugestellte Aufgabe übernimmt ihn von vorn. Sofort
erneut zugestellt wird sie nur, wenn allein ein Kindprozess starb. Endet der
ganze Worker-Container, geschieht das erst nach dem Redis-`visibility_timeout`
(Knowledge ab Werk 7200 s, `CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS`;
mindestens längster Embedding-Retry-Countdown plus Index-Limit, sonst liefe
ein Retry doppelt).

Zeitlimits in Knowledge (beide Werte in `weave.yaml`, Dienst knowledge):
`index_document` stoppt nach `INDEX_TASK_SOFT_TIME_LIMIT_SECONDS` (ab Werk
1800 s, inklusive der Wartezeit auf Lineage- und Zeilensperre; hartes Limit
60 s später). Das Dokument endet
dann `failed` mit dem Grund `indexing exceeded the time limit`; ein schon
indiziertes behält seinen bisherigen Index (seine Wiederholungszähler gehen
auf 0, sonst stieße die Wiederholungs-Nachsteuerung es endlos neu an). Nach
einem harten Kill bleibt ein neues Dokument `pending`. Ein Retry läuft genau
einmal, solange er innerhalb von etwa einer halben Stunde nach seiner
Fälligkeit einen freien Worker-Platz bekommt. `post_index` und `delete_vectors` haben nur ein
hartes Limit von 600 s, der `collection_sync_tick` ein weiches von
Lock-TTL minus einem Intervall (ab Werk 120 s), `reindex_all` keines.

Knowledge-API und Knowledge-Worker dürfen in beliebiger Reihenfolge
ausgerollt werden (Compose ersetzt erst die API, dann den Worker; Helm beide
parallel). Die API übergibt den Lauf in Nachrichten-Headern statt als
Argumente: Ein noch alter Worker rechnet dann wie bisher alles neu, nur ohne
Sperre und Laufzustand (die Zähler stimmen trotzdem, der Lauf erscheint nach
`REINDEX_STALE_SECONDS` als „hängt“). Ein neuer Worker mit einer noch alten
API rechnet ebenfalls wie bisher. Die Tabelle `reindex_state` legt die
Migration `0009_reindex_state` beim Start der Knowledge-API an.

Ohne Oberfläche: `python -m app.cli reindex` in Weave-Knowledge (ohne Sperre,
also nicht parallel zu einem Lauf aus der Oberfläche starten). Ändert sich die
Dimension, braucht es vorher eine Migration; das Feld ist in der Oberfläche
deshalb gesperrt.

Der Stack startet deshalb bewusst **immer** mit `fake`/`none` — auch nach
einem `git pull`, der diese beiden Modelldienste neu hinzufügt. Ein
automatischer Wechsel würde einen bestehenden Index beim nächsten
Container-Neustart still unbrauchbar machen (andere Vektoren, gleicher
Modellname), ohne dass irgendetwas das meldet. Umstellen ist daher immer eine
bewusste, hier dokumentierte Handlung.

### 7.1 Die vorgegebenen Modelle — was fastembed NICHT kann

Beide Modelldienste (`weave-embeddings`, `weave-reranker`, in diesem Repository
unter `services/embeddings` und `services/reranker`) laden ein fest
vorgegebenes Modell. Bevor dort Code entstand, wurde
experimentell geprüft, ob `fastembed` — die Bibliothek, mit der man CPU-Modelle
in diesem Stack normalerweise am schnellsten einbindet — sie unterstützt:

```pycon
>>> from fastembed import TextEmbedding
>>> [m['model'] for m in TextEmbedding.list_supported_models() if 'e5' in m['model']]
['intfloat/multilingual-e5-large']          # NICHT die vorgegebene -small-Variante

>>> from fastembed.rerank.cross_encoder import TextCrossEncoder
>>> [m['model'] for m in TextCrossEncoder.list_supported_models()]
['Xenova/ms-marco-MiniLM-L-6-v2', 'Xenova/ms-marco-MiniLM-L-12-v2',
 'BAAI/bge-reranker-base',                   # NICHT die vorgegebene -v2-m3-Variante
 'jinaai/jina-reranker-v1-tiny-en', 'jinaai/jina-reranker-v1-turbo-en',
 'jinaai/jina-reranker-v2-base-multilingual']
```

(gegengeprüft mit `fastembed==0.8.0`, unverändert gegenüber Weave-Tools' eigener
Dokumentation). Beide vorgegebenen Modelle fehlen — fastembed kennt aus der
e5-Familie nur das größere `-large`, und aus den Cross-Encodern nur das
kleinere `bge-reranker-base`. Ein nicht gelistetes, fest vorgegebenes Modell
wird deshalb **nicht** gegen ein von fastembed unterstütztes ersetzt, sondern
läuft über einen anderen Unterbau:

| Dienst | Modell | Unterbau (statt fastembed) | Dimension/Art | Gewichte | Grobe CPU-Laufzeit |
|---|---|---|---|---|---|
| weave-embeddings | `intfloat/multilingual-e5-small` | eigener ONNX-Export des Modells + `onnxruntime` | **384** | ~448 MiB (`onnx/model.onnx`) | ~1,3 ms/Satz (Apple-Silicon-Laptop, 10 Threads, Batch 32 kurzer Sätze) |
| weave-reranker | `Alibaba-NLP/gte-multilingual-reranker-base` (ONNX-Export `onnx-community/gte-multilingual-reranker-base`) | `onnxruntime` (CPU), wie weave-embeddings | Cross-Encoder | ~341 MB (`onnx/model_int8.onnx`) | ~43 ms/Dokument (4-vCPU-Sandbox, 20 Dokumente) |

Volle Herleitung, Messmethode und die genaue Byte-Zahl in
`services/embeddings/README.md` ("Modellwahl") und
`services/reranker/README.md` ("Modellwahl und Laufzeit"). Der Reranker ist
inzwischen bewusst vom vorgegebenen `bge-reranker-v2-m3` auf das kleinere,
schnellere gte-Modell umgestellt; `bge-reranker-v2-m3` bleibt per
`RERANKER_MODEL=onnx-community/bge-reranker-v2-m3-ONNX` wählbar.

### 7.2 Der `input_type`-Vertrag

`intfloat/multilingual-e5-small` erwartet ein Textpräfix, das sich je nach
Verwendung unterscheidet: `"query: "` vor einer Suchanfrage, `"passage: "` vor
einem indizierten Text. Zwei Modellnamen dafür (der sonst übliche Weg) sind
hier unbrauchbar: Weave-Knowledge speichert den Modellnamen pro Chunk, und
Weave-Retrieval sucht nur Chunks mit *exakt* diesem Namen — zwei Namen für
dasselbe Modell hießen, eine Suche fände den passenden Chunk nie. Deshalb
tragen beide Weave-Clients (schon vorhanden, nichts zu konfigurieren) ein
zusätzliches Feld `input_type` im Request an `weave-embeddings`:
Weave-Knowledge sendet beim Indizieren immer `"passage"`, Weave-Retrieval beim
Suchen immer `"query"` — der `model`-Name bleibt in beiden Fällen exakt
derselbe. Fehlt das Feld (jeder gewöhnliche OpenAI-Client), verhält sich
`weave-embeddings` wie `"passage"`. Details: `services/embeddings/README.md`.

### 7.3 Beide Modelldienste starten

```bash
# Je einen Token einmal erzeugen und in der Secret-Quelle speichern -- siehe
# Abschnitt 4/5 und 11, nicht wiederverwenden. render spiegelt WEAVE_EMBEDDING_API_KEY nach EMBEDDING_API_KEY (Knowledge,
# Retrieval, Ingest) und EMBEDDINGS_API_TOKEN (weave-embeddings),
# WEAVE_RERANK_API_KEY nach RERANK_API_KEY und RERANKER_API_TOKEN:
export WEAVE_EMBEDDING_API_KEY=$(openssl rand -hex 32)
export WEAVE_RERANK_API_KEY=$(openssl rand -hex 32)
python scripts/weave_config.py render   # im Repo-Wurzelverzeichnis

cd deploy
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  up -d weave-embeddings weave-reranker
```

Auf `warm: true` warten, statt den reinen HTTP-Status zu vertrauen — beide
`/health`-Antworten sind während des ersten Modell-Downloads trotzdem `200`:

```bash
# kein Host-Port: im eigenen Container fragen (Python, kein curl im Image)
get() { docker compose -f deploy/docker-compose.weave.yml exec "$1" python -c "import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).read().decode())" http://localhost:8000/health; }
while sleep 5; do get weave-embeddings; get weave-reranker; done   # Strg+C beendet
```

`weave-embeddings` lädt beim allerersten Start ~448 MiB, `weave-reranker`
~341 MB (`onnx/model_int8.onnx`, Abschnitt 7.1) — je nach Netz Sekunden bis mehrere Minuten. **Die Dimension aus
`/health` lesen, nicht hart eintragen:**

```bash
docker compose -f deploy/docker-compose.weave.yml exec weave-embeddings \
  python -c "import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).read().decode())" http://localhost:8000/health
# {"status":"ok","model":"intfloat/multilingual-e5-small","dimension":384,"threads":10,"warm":true}
```

Dieser `dimension`-Wert (hier: `384`) ist der, den `EMBEDDING_DIMENSION` gleich
bekommt — nicht blind der Wert aus dieser Anleitung, falls `EMBEDDINGS_MODEL`
inzwischen auf ein anderes e5-Modell (`-base`, `-large`) geändert wurde.

In `weave.yaml` die `value`-Einträge setzen (die `EMBEDDING_*`-Werte unter
`shared:`, die `RERANK_*`-Werte unter `services.retrieval.settings`) und neu
rendern (`python scripts/weave_config.py render`); `deploy/.env` nicht von
Hand ändern. `EMBEDDING_API_KEY` und `RERANK_API_KEY` kommen aus den oben
exportierten Secrets:

```bash
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=http://weave-embeddings:8000
EMBEDDING_MODEL=intfloat/multilingual-e5-small
EMBEDDING_DIMENSION=384                          # aus GET /health gelesen, siehe oben

RERANK_PROVIDER=api
RERANK_BASE_URL=http://weave-reranker:8000
RERANK_MODEL=onnx-community/gte-multilingual-reranker-base
```

Ab hier trennt sich der Weg — je nachdem, ob `weave_knowledge` schon Inhalt hat.

### 7.4 Embeddings umstellen — leere Datenbank

"Leer" heißt hier konkret: **noch nie migriert** (frisches `pgdata`-Volume,
oder eine gerade erst angelegte `weave_knowledge`-Datenbank). Das ist NICHT
dasselbe wie "migriert, aber noch keine Dokumente" — dieser Fall gehört in
7.5, auch ohne eine einzige Zeile Daten. Prüfen:

```bash
docker compose -f docker-compose.weave.yml exec postgres \
  psql -U weave -d weave_knowledge -c '\dt'
# "Did not find any relations." -> wirklich leer, weiter unten in diesem Abschnitt.
# Zeilen wie "documents", "chunks" -> Abschnitt 7.5, auch wenn beide 0 Zeilen haben.
```

Ist die Datenbank wirklich leer, genügt ein normaler (Neu-)Start — kein
Handgriff sonst nötig:

```bash
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  up -d weave-knowledge weave-knowledge-worker weave-knowledge-worker-background weave-retrieval
```

Warum das reicht: `entrypoint.sh` führt bei jedem Containerstart automatisch
`alembic upgrade head` aus, bevor uvicorn startet
(`RUN_ALEMBIC_ON_STARTUP=true`, Vorgabe). Für eine frische Datenbank läuft
dabei `0001_init.py` zum ersten Mal — und diese Migration liest
`settings.embedding_dimension` (also die gerade gesetzte `EMBEDDING_DIMENSION`)
in genau diesem Moment und legt `chunks.embedding` direkt als `vector(384)`
an (siehe `services/knowledge/backend/alembic/versions/0001_init.py`). Es gibt
nichts Vorhandenes zu reindizieren. Weiter mit der Gegenprobe (7.6).

### 7.5 Embeddings umstellen — befüllte Datenbank

Gilt auch, wenn `weave_knowledge` bereits migriert ist, aber noch 0 Dokumente
enthält — die Spaltenbreite steckt bereits im Schema, nicht in den Daten.

pgvector kann die Breite einer bestehenden `vector(N)`-Spalte nicht per
`ALTER ... TYPE` ändern, ohne die alten Werte zu verwerfen — es gibt keinen
sinnvollen Cast von `vector(1536)` (oder was auch immer die vorherige
Attrappen-/Provider-Dimension war) nach `vector(384)`. Alte Vektoren sind
ohnehin wertlos (anderes Modell, anderer Vektorraum), also braucht es eine
neue Migration, die die Spalte neu anlegt, statt zu casten:

```bash
cd services/knowledge/backend
# Ueber das eigene .venv dieses Repos, nicht global installiert -- ohne
# --autogenerate braucht keiner der beiden Befehle eine DB-Verbindung, nur
# den Inhalt von alembic/versions/.
.venv/bin/alembic heads          # aktuelle Revision -- als down_revision unten eintragen
.venv/bin/alembic revision -m "widen chunks.embedding to 384 dimensions"
```

Den erzeugten Dateiinhalt unter `alembic/versions/<hash>_widen_chunks_...py`
durch Folgendes ersetzen (`down_revision` auf den Wert aus `alembic heads`
setzen, `NEW_DIMENSION` auf den aus `/health` gelesenen Wert):

```python
"""widen chunks.embedding to a new model's dimension (invalidates existing vectors)"""

from alembic import op

revision = "<neue id, wie von alembic vergeben>"
down_revision = "0003_collections"   # <- durch den echten Wert aus `alembic heads` ersetzen
branch_labels = None
depends_on = None

NEW_DIMENSION = 384  # muss exakt EMBEDDING_DIMENSION aus der .env entsprechen


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return  # SQLite speichert embedding als JSON -- keine Spaltenbreite anzupassen

    op.drop_index("ix_chunks_embedding_hnsw", table_name="chunks")
    # Kein Cast zwischen unterschiedlichen vector(N)-Breiten moeglich --
    # bestehende Werte sind ohnehin aus dem falschen Modell, also NULL statt
    # eines fehlschlagenden impliziten Casts.
    op.execute(f"ALTER TABLE chunks ALTER COLUMN embedding TYPE vector({NEW_DIMENSION}) USING NULL")
    op.create_index(
        "ix_chunks_embedding_hnsw", "chunks", ["embedding"],
        postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    # embedding_model zuruecksetzen, damit kein Chunk/Dokument einen alten
    # Modellnamen neben einem NULL-Vektor stehen hat -- der reindex-Schritt
    # unten setzt beides ohnehin neu.
    op.execute("UPDATE chunks SET embedding_model = NULL")
    op.execute("UPDATE documents SET embedding_model = NULL")


def downgrade() -> None:
    raise NotImplementedError("kein automatisches Downgrade -- aus Backup wiederherstellen")
```

Danach, in dieser Reihenfolge:

```bash
# 1. Bei lokalem Build: Image neu bauen, damit die neue Migrationsdatei
#    mit hineinkommt. Bei einem Registry-Deployment: neues Image mit
#    dieser Datei bauen/pushen und WEAVE_KNOWLEDGE_TAG entsprechend setzen.
cd deploy
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  up -d --build weave-knowledge weave-knowledge-worker weave-knowledge-worker-background weave-retrieval
# `up -d` startet die Container neu (neue .env-Werte aus 7.3 UND die neue
# Migration greifen erst dadurch) -- entrypoint.sh fuehrt `alembic upgrade
# head` automatisch aus, BEVOR uvicorn wieder Verbindungen annimmt.

# 2. Migration bestaetigen:
docker compose -f docker-compose.weave.yml exec weave-knowledge alembic current
docker compose -f docker-compose.weave.yml exec postgres \
  psql -U weave -d weave_knowledge -c '\d chunks'
# erwartet: "embedding | vector(384)"

# 3. Reindex -- embedet ALLE Chunks jedes Dokuments mit status=indexed neu,
#    mit dem jetzt konfigurierten Provider (kein --only-model noetig, die
#    Migration hat embedding_model oben bereits ueberall auf NULL gesetzt):
docker compose -f docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli reindex
```

`reindex` bricht bei einem einzelnen fehlgeschlagenen Dokument nicht ab
(zählt es nur als Fehler und macht weiter) und beendet sich mit Exit-Code
`!= 0`, wenn am Ende mindestens eines fehlgeschlagen ist — für ein Skript/CI
prüfbar, siehe `services/knowledge/backend/app/cli.py`.

### 7.6 Gegenprobe

```bash
# kein Host-Port: aus weave-runtime, mit dessen eigenem Retrieval-Token
docker compose -f deploy/docker-compose.weave.yml exec \
  -e Q="<ein Satz aus einem bereits indizierten Dokument>" weave-runtime \
  python -c "import json,os,urllib.request as u; r=u.Request('http://weave-retrieval:8000/api/v1/search', data=json.dumps({'query': os.environ['Q']}).encode(), headers={'Authorization': 'Bearer ' + os.environ['RETRIEVAL_API_TOKEN'], 'Content-Type': 'application/json'}); print(u.urlopen(r, timeout=30).read().decode())"
```

Erwartet: mindestens ein Treffer mit `scores.vector` als Zahl ungleich `null`
(nicht nur `scores.fulltext`) — das beweist, dass die Vektorsuche tatsächlich
Kandidaten liefert, nicht nur der Volltextpfad durchträgt (siehe Abschnitt 6,
"`EMBEDDING_MODEL` — die Suche findet nie etwas"). Reranker separat prüfen:
mit `RERANK_PROVIDER=api` sollte `scores.rerank` gesetzt sein und
`trace.rerank_error` `false`; steht es auf `true`, siehe Abschnitt 4/5 für die
`RERANK_API_KEY`/`RERANKER_API_TOKEN`-Prüfung.

### 7.7 Nebenläufigkeit und Wiederholungen (Vorfall 2026-09-22)

Ein Burst gleichzeitiger Freigaben ließ Weave-Knowledges Celery-Worker ohne
Obergrenze parallel gegen den ressourcenlimitierten Embeddings-Pod feuern und
hat ihn OOMKilled. Zwei voneinander unabhängige Begrenzungen fangen das jetzt
ab:

- **`weave-embeddings`** begrenzt selbst, wie viele `/v1/embeddings`-Aufrufe
  gleichzeitig kodieren: `EMBEDDINGS_MAX_CONCURRENT_REQUESTS` (Vorgabe `1`)
  serialisiert Anfragen, `EMBEDDINGS_QUEUE_TIMEOUT_SECONDS` (Vorgabe `90`)
  begrenzt die Wartezeit auf einen freien Platz, danach `503` mit
  `Retry-After`. Suchanfragen von Weave-Retrieval (`input_type: "query"`,
  höchstens `EMBEDDINGS_QUERY_LANE_MAX_INPUTS` = 8 Texte) haben eine eigene,
  reservierte Spur: `EMBEDDINGS_QUERY_MAX_CONCURRENT` (Vorgabe `1`) solcher
  Anfragen kodieren neben der Indizierung und warten höchstens
  `EMBEDDINGS_QUERY_QUEUE_TIMEOUT_SECONDS` (Vorgabe `1.0`) auf ihren Platz,
  danach `503` mit `Retry-After: 1`. Retrieval wartet höchstens 2,5 s und
  versucht es nach 0,2 s einmal erneut; scheitert auch das, antwortet es still
  nur aus dem Volltext (`trace.embedding_error`) und fragt den Dienst 10 s
  lang nicht mehr an. Mit `EMBEDDINGS_QUERY_MAX_CONCURRENT=0` warten
  Suchanfragen wieder hinter den Passagen, ein Indizierungs-Burst kann die
  Vektorsuche dann zeitweise abschalten. Die Spur kostet einen zusätzlichen
  kleinen Encode parallel (Speicher des Pods im Blick behalten). Details:
  `services/embeddings/README.md`.
- **`weave-knowledge`** begrenzt die Anzahl paralleler Celery-Worker-Prozesse
  über `CELERY_WORKER_CONCURRENCY` (Vorgabe `2`, siehe
  `docker-compose.weave.yml`/Helm-Chart) — bewusst ein anderer Variablenname
  als Weave-Ingests eigener OCR-Worker (`INGEST_WORKER_CONCURRENCY`), da beide
  sonst denselben Wert aus demselben `.env`-Pool lesen würden.
  `EMBEDDING_REQUEST_TIMEOUT_SECONDS` (Vorgabe `180`) muss dafür spürbar über
  `EMBEDDINGS_QUEUE_TIMEOUT_SECONDS` liegen, sonst schneidet der Client eine
  bereits wartende, aber noch bedienbare Anfrage vorzeitig ab.
  `EMBEDDING_MAX_ATTEMPTS` (Vorgabe `6`, Backoff 30s/2min/10min/30min/60min)
  steuert, wie geduldig ein Dokument einen vorübergehend überlasteten oder
  neustartenden Embeddings-Pod übersteht, bevor es endgültig auf `failed`
  gesetzt wird. Details: `services/knowledge/README.md`.

**Wartezeit und Rechendauer messen.** `weave-embeddings` und `weave-reranker`
schreiben je bedienter Anfrage eine INFO-Zeile mit `queue_ms` (Wartezeit auf
einen Platz) und `encode_ms` bzw. `score_ms` (Modellrechnung); dieselben Werte
stehen im Antwort-Header `Server-Timing`. Eine wegen Auslastung abgewiesene
Anfrage (`503`, `busy`) schreibt eine WARNING mit ihrem `queue_ms`; ein `503`,
weil das Modell noch lädt, wird nicht geloggt. Embeddings nennt zusätzlich die
Spur: `lane=query` für Suchanfragen mit höchstens
`EMBEDDINGS_QUERY_LANE_MAX_INPUTS` Texten bei eingeschalteter Query-Spur,
`lane=shared` für alles andere. p50 und p95 der Wartezeit der Query-Spur aus
der letzten Stunde, über alle Repliken:

```bash
kubectl -n <namespace> logs -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=embeddings \
    --since=1h --tail=-1 --max-log-requests=20 \
  | grep 'embeddings encoded lane=query' | grep -o 'queue_ms=[0-9.]*' | cut -d= -f2 | sort -n \
  | awk '{v[NR]=$1} END {if (!NR) exit; p=int(NR*0.95); if (p<NR*0.95) p++; print "n=" NR, "p50=" v[int((NR+1)/2)], "p95=" v[p]}'
```

`--tail=-1` ist nötig, weil `kubectl logs` mit Label-Selektor sonst nur die
letzten 10 Zeilen je Pod liefert. Für `encode_ms` `queue_ms` im `grep -o`
ersetzen; für den Reranker `component=reranker` und `rerank scored`; in
Compose `docker compose -f deploy/docker-compose.weave.yml logs --since 1h
weave-embeddings` statt `kubectl … logs`. Die Perzentile zählen nur bediente
Anfragen: Eine Anfrage der Query-Spur wartet höchstens
`EMBEDDINGS_QUERY_QUEUE_TIMEOUT_SECONDS` (1 s), danach wird sie abgewiesen.
Eine gesättigte Spur zeigt sich deshalb vor allem in der Abweisungsrate:
Zeilen mit `busy, rejected lane=query` geteilt durch diese plus die Zeilen
`encoded lane=query` im selben Fenster. Beim Reranker zählen
`grep -cE 'busy, rejected|not scored'` als Abweisungen. Liegt p95 der
Query-Spur über 500 ms oder die Abweisungsrate über 1 %, warten Suchen auf
ihren Slot (Gate für P5-09, `EMBEDDINGS_QUERY_MAX_CONCURRENT`); ein hohes
`queue_ms` bei `lane=shared` während eines Reindex ist dagegen gewollt.

**Dokument hängt in `pending`.** Geht die Index-Nachricht eines freigegebenen
Dokuments verloren (Redis ohne Persistenz neu gestartet, ein Versand nach dem
Commit gescheitert), schickt der `collection_sync_tick` sie neu ab: Ein
Dokument im Status `pending`, das noch keinen Versuch hinter sich hat
(`index_attempts` und `embedding_attempts` beide 0) und sich seit 1 Stunde
nicht verändert hat, wird erneut eingereiht, höchstens 50 je Tick. Der
Durchlauf läuft nur, wenn die Queue `weave.knowledge.index` leer ist (unter
Dauerlast also nie) und Redis ihre Länge liefert; sonst wartet er auf den
nächsten Tick. Jeder Versand setzt die Stunde neu. Ein doppelter Versand ist
harmlos. Der Tick wartet auf PostgreSQL höchstens 2 s auf eine gesperrte
Zeile (`lock_timeout`), ein laufender Index-Auftrag hält ihn also nicht auf.
Vor dem Rollout lohnt ein Blick auf Altbestände ohne Freigabe-Metadaten: Sie
bleiben Leerläufe und würden stündlich erneut eingereiht.

```sql
-- Knowledge-Datenbank: hängende und Alt-Dokumente ohne Freigabe-Metadaten
SELECT status, (frontmatter::jsonb ? '_weave_release_id') AS mit_freigabe, count(*)
FROM documents
WHERE status = 'PENDING' AND index_attempts = 0 AND embedding_attempts = 0
GROUP BY 1, 2;
```

Zeilen `mit_freigabe = false` sind solche Altbestände; sie lassen sich mit
`UPDATE documents SET status = 'FAILED', error = 'legacy document without
release metadata' WHERE …` aus dem Durchlauf nehmen.

### 7.8 Optionaler Vektorindex: Amazon S3 Vectors

Nur für Betrieb auf AWS und standardmäßig aus. Mit `VECTOR_BACKEND=pgvector`
(Vorgabe) läuft die Vektorsuche wie bisher in Postgres; es gibt keinen
Netzwerkzugriff zu AWS und keinen boto3-Import. Mit `s3vectors` spiegelt
Weave-Knowledge die Chunk-Embeddings zusätzlich in einen S3-Vectors-Index,
und Weave-Retrieval holt dort die Kandidaten für das Vektor-Bein. Postgres
bleibt maßgeblich: Chunks, Embeddings, Volltext, Metadaten und Berechtigungen
liegen weiter dort, und jeder S3-Treffer wird in Postgres mit derselben
`apply_filters()`-Abfrage nachgeprüft. Entscheidung und Begründung: ADR-0010;
Datensatzform: `contracts/chunk-store.md`, Abschnitt „Optionaler Vektorindex“.

**Einstellungen** (`weave.yaml`). Die Verbindungswerte sind geteilt, weil
beide Dienste denselben Index meinen müssen. Der Schalter ist ein eigener
Schlüssel pro Dienst; Compose-Datei und Chart reichen ihn im Container als
`VECTOR_BACKEND` weiter:

| `weave.yaml`-Schlüssel | Dienst | Vorgabe | Bedeutung |
|---|---|---|---|
| `KNOWLEDGE_VECTOR_BACKEND` | Knowledge (API + Worker) | `pgvector` | `s3vectors` = Index schreiben |
| `RETRIEVAL_VECTOR_BACKEND` | Retrieval | `pgvector` | `s3vectors` = Index abfragen |
| `S3VECTORS_BUCKET` | beide | leer | Vector Bucket, Pflicht bei `s3vectors`; wird außerhalb von Weave angelegt |
| `S3VECTORS_INDEX` | beide | `weave-chunks` | Index im Bucket |
| `S3VECTORS_REGION` | beide | leer | **Setzen.** Leer heißt: botocore liest nur `AWS_DEFAULT_REGION` und die Region des AWS-Profils, weder `AWS_REGION` noch die Instanz-Metadaten. Ohne Region scheitert jeder Aufruf (`NoRegionError`). Leer geht nur, wo `AWS_DEFAULT_REGION` injiziert wird (EKS mit IRSA), nicht bei EKS Pod Identity oder bloßer Node-Rolle. Im Compose-Stack nie, `check` meldet es dort |
| `S3VECTORS_ENDPOINT_URL` | beide | leer | nur für Tests/Emulatoren |
| `S3VECTORS_ACCESS_KEY_ID` / `S3VECTORS_SECRET_ACCESS_KEY` | beide | leer | beide leer = Standard-Credential-Chain (IAM-Rolle, IRSA, Instance Profile). Das Geheimnis kommt aus `WEAVE_S3VECTORS_SECRET_ACCESS_KEY` |
| `S3VECTORS_OVERFETCH` | Retrieval | `4` | fragt `top_k × Faktor` Kandidaten ab (1–20). Der Bereich wird bei **jedem** Backend beim Start geprüft, auch bei `pgvector` |
| `S3VECTORS_MAX_TOP_K` | Retrieval | `100` | Obergrenze für `topK`; mindestens `SEARCH_TOP_K × S3VECTORS_OVERFETCH`. Muss bei **jedem** Backend ≥ 1 sein |
| `S3VECTORS_FALLBACK_PGVECTOR` | Retrieval | `true` | bei S3-Fehler pgvector statt leerem Vektor-Bein |

**IAM.** Weave-Knowledge braucht `s3vectors:PutVectors`, `DeleteVectors`,
`ListVectors`, `GetIndex`, `GetVectors` und für `init` zusätzlich
`CreateIndex`. Weave-Retrieval braucht `s3vectors:QueryVectors` und
`GetVectors`, denn eine gefilterte Abfrage verlangt beides. Auf EKS geht das
per IRSA über `serviceAccount.annotations` des Charts
(`eks.amazonaws.com/role-arn`). Alle Workloads des Charts teilen sich einen
ServiceAccount, die Rolle braucht also beide Rechtemengen. Auf EC2 mit
Compose genügt ein Instance Profile; aus einem Container heraus braucht IMDSv2
dafür ein Hop-Limit von mindestens 2. Die Zugangsdaten kommen dann aus den
Instanz-Metadaten, die Region nicht: `S3VECTORS_REGION` trotzdem setzen.

**Einschalten (Reihenfolge verbindlich).** Ein leerer oder halb gefüllter
Index ist für `QueryVectors` kein Fehler. Der Fallback greift dann nicht, die
Vektortreffer fehlen still, und die Volltextsuche verdeckt das. Deshalb:

```bash
# 1. Nur Knowledge umstellen (API und Worker), Retrieval bleibt auf pgvector.
#    Die Werte entweder in weave.yaml eintragen oder beim Rendern exportieren:
KNOWLEDGE_VECTOR_BACKEND=s3vectors S3VECTORS_BUCKET=<bucket> \
  S3VECTORS_REGION=<region> python scripts/weave_config.py render
docker compose -f deploy/docker-compose.weave.yml up -d weave-knowledge weave-knowledge-worker weave-knowledge-worker-background

# 2. Index anlegen bzw. Dimension/Metrik eines bestehenden prüfen, dann
#    den Bestand schreiben. sync wiederholen, bis er mit Exit-Code 0 endet.
docker compose -f deploy/docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli s3vectors init
docker compose -f deploy/docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli s3vectors sync
docker compose -f deploy/docker-compose.weave.yml exec weave-knowledge \
  python -m app.cli s3vectors status --count-vectors

# 3. Erst jetzt Retrieval umstellen.
KNOWLEDGE_VECTOR_BACKEND=s3vectors RETRIEVAL_VECTOR_BACKEND=s3vectors \
  S3VECTORS_BUCKET=<bucket> S3VECTORS_REGION=<region> \
  python scripts/weave_config.py render
python scripts/weave_config.py check
docker compose -f deploy/docker-compose.weave.yml up -d weave-retrieval
```

Im Cluster gilt dieselbe Reihenfolge: erst `config.knowledge`, dann
`kubectl exec` in einen Knowledge-Pod für `init`/`sync`, erst danach
`config.retrieval`. Abschalten geht umgekehrt: erst Retrieval, dann
Knowledge. `check` meldet Retrieval auf `s3vectors`, solange Knowledge auf
`pgvector` steht, außerdem einen fehlenden Bucket, eine leere Region (in der
`deploy/.env`, also für Compose), ein halbes Schlüsselpaar, ein leeres
`RETRIEVAL_VECTOR_BACKEND` (Retrieval startet damit nicht; Compose ersetzt es
durch `pgvector`, das Helm-Chart nicht), `S3VECTORS_OVERFETCH` außerhalb
1–20 oder `S3VECTORS_MAX_TOP_K` unter 1 (beides bei jedem Backend) und, bei
Retrieval auf `s3vectors`, ein `S3VECTORS_MAX_TOP_K` unter
`SEARCH_TOP_K × S3VECTORS_OVERFETCH`. `init` und `sync` verweigern mit Exit-Code 2, solange
`VECTOR_BACKEND` in diesem Container nicht `s3vectors` ist.

**Laufender Betrieb.** Knowledge schreibt nach jedem erfolgreichen
Index-/Reindex-Commit und löscht Vektoren ersetzter oder zurückgezogener
Chunks nach dem Commit. Das geschieht best effort: Ein S3-Fehler erscheint als
Warnung im Knowledge-Log (mit Dokument-ID) und lässt nie eine Indizierung
scheitern. Verpasste Schreib- oder Löschvorgänge kosten nur Recall, weil
Retrieval nachprüft. `sync --prune` regelmäßig laufen lassen (z. B. nächtlich
als Cronjob) repariert sie und entfernt überzählige Vektoren.

**Fehler und Fallback.** Eine S3-Abfrage hat ein festes Budget von ca. 3 s
(1 s Connect, 2 s Read, keine Retries). Nach einem Fehler fragt Retrieval
S3 Vectors 30 s lang gar nicht. Mit `S3VECTORS_FALLBACK_PGVECTOR=true` läuft
dann die normale pgvector-Suche, sonst bleibt das Vektor-Bein leer und nur
die Volltextsuche antwortet. `trace.vector_backend` in der Suchantwort zeigt,
wer geantwortet hat (`pgvector`, `s3vectors`, `pgvector-fallback`,
`s3vectors-error`). Für die Gegenprobe aus 7.6 sollte dort `s3vectors`
stehen.

**Kosten und Latenz.** Jede Suche kostet einen Roundtrip zu AWS plus eine
Nachprüfungsabfrage in Postgres. S3 Vectors rechnet nach gespeicherten
Vektoren, Schreib- und Abfragevolumen ab, und ein `sync` schreibt den ganzen
Bestand. Die Embeddings bleiben zusätzlich in Postgres gespeichert; der
Speicherbedarf dort sinkt also nicht. Ob sich das lohnt, hängt vom Bestand
ab. Für kleine Installationen ist pgvector meist schneller und billiger.

**Modell- oder Dimensionswechsel (7.4/7.5).** Ein Index hat eine feste
Dimension und Metrik und wird nie umdimensioniert. Vor dem Reindex einen
**neuen** `S3VECTORS_INDEX` setzen (Knowledge und Retrieval, geteilt), dann
`init`, dann `reindex` bzw. `sync`. Den alten Index danach in AWS löschen.
`init` gegen den alten Indexnamen bricht mit einer klaren Meldung ab, weil die
Dimension nicht passt.

---

## 8. Anmeldung einrichten

Es gibt zwei Wege, und du entscheidest dich für einen.

### 8.1 Empfohlen: eine Anmeldung für alles

Weave-Ingest ist der Identitätsdienst der Plattform (ADR-0006). Dort verwaltet
ein Administrator lokale Benutzer, Teams **und** beliebig viele
OIDC-Verbindungen — mit Oberfläche und Testknopf. Weave-API führt dann keine
eigene Kontenwelt: Wer sich bei Ingest anmelden kann, kann sich am Chat
anmelden, egal womit.

Vier Werte müssen zusammenpassen:

| Variable | Dienst | Wert (lokal) |
|---|---|---|
| `HANDOFF_CALLBACK_URL` | Ingest | `http://localhost:8004/v1/auth/ingest/callback` |
| `INGEST_LOGIN_URL` | API | `http://localhost:3000/login` (Ingest-Frontend, Port `FRONTEND_PORT`) |
| `INGEST_API_URL` | API | `http://weave-ingest-backend:8000` |
| `WEAVE_HANDOFF_SECRET` | beide | einmal erzeugen, geteilt; `render` schreibt es als `HANDOFF_SECRET` (Ingest) und `INGEST_HANDOFF_SECRET` (API) |

Dazu im Chat `WEAVE_API_INGEST_LOGIN_ENABLED=true` (zeigt den Knopf) und in
`OIDC_POST_LOGIN_ALLOWED_URLS` die eigene Rücksprungadresse
(`CHAT_APP_BASE_URL` + `/api/auth/sso/callback`). `weave_config.py check` prüft
die ganze Kette — jede halbe Konfiguration versagt sonst leise.

Für die Desktop-App gehört dazu `NATIVE_LOGIN_ENABLED=true` (API) und — damit sie
Unterhaltungen im Web-Chat verlinken kann — `CHAT_PUBLIC_URL` (API) mit demselben Wert
wie `CHAT_APP_BASE_URL`. Leer heißt: kein Web-Link in der App.

Beachte die beiden Adressarten: `INGEST_LOGIN_URL` ist die **Seite im Browser**
(das Frontend), `INGEST_API_URL` die **containerinterne** Adresse, unter der
Weave-API den Code einlöst. In einer echten Installation sind das verschiedene
Namen.

Der Ablauf: Der Chat schickt zur Ingest-Anmeldeseite. Ist dort schon eine
Sitzung offen, geht es sofort weiter — sonst meldet sich die Person an, mit
Passwort oder einem beliebigen OIDC-Anbieter. Zurück kommt ein **Einmal-Code**,
den Weave-API server-zu-server gegen das geteilte Secret einlöst. Der Code
reist durch eine URL und ist deshalb absichtlich für sich genommen wertlos:
einmalig, eine Minute gültig, ohne Secret nicht einlösbar.

Die Anmeldeseite richtet sich nach den aktivierten OIDC-Verbindungen: Ist
mindestens eine aktiv (etwa Entra ID), steht ihr Knopf als Hauptweg oben,
darunter ein einzelner Knopf **Lokal anmelden**, der das Passwort-Formular auf
derselben Seite aufklappt. Ohne aktive Verbindung — oder wenn die Liste nicht
geladen werden kann — ist das Passwort-Formular sofort sichtbar. Lokale Konten
bleiben damit immer erreichbar, auch wenn der IdP ausfällt.

Zwei Dinge, die still schiefgehen:

- **Das Team entscheidet über die Collections.** Weave-API liest bei jeder
  Anmeldung Team und Admin-Rechte neu aus Ingest. Dienstübergreifend zählt
  die Team-ID (`teams.id`), nicht der Name: Die Team-ID muss in
  `read_teams` der Collection stehen — sonst meldet sich jemand erfolgreich
  an und findet nichts. Freigaben in der Oberfläche setzen die ID von selbst.
- **Der Anzeigename folgt einer Umbenennung nicht.** Verknüpft wird über die
  Ingest-Benutzer-ID; existiert in `weave_api` schon ein Konto mit demselben
  Namen (etwa aus `app.cli create-user`), bekommt das neue einen Zähler
  angehängt. Wer den Namen behalten will, löscht vorher das alte Konto.
- **Abmelden gilt nur lokal.** Wer sich aus dem Chat abmeldet, bleibt bei
  Ingest angemeldet — der nächste Klick auf „Mit Weave anmelden" führt ohne
  Rückfrage wieder hinein. Das ist bei einer gemeinsamen Anmeldung überall so;
  wirklich abmelden heißt, das auch bei Ingest zu tun.

### 8.2 Alternative: OIDC direkt am Gateway

Entweder das oder die Anmeldung über Weave-Ingest (8.1), nie beides (ADR 0006).
Ist die Ingest-Anmeldung konfiguriert, bleibt OIDC direkt am Gateway
abgeschaltet, und bestehende direkt angemeldete Konten sind gesperrt: Ihre
Teams kämen ungeprüft aus dem IdP und würden sonst gleichnamige Freigaben in
Ingest erben.

| Variable | Bedeutung |
|---|---|
| `OIDC_ISSUER` | Basis-URL des Providers. Zusammen mit der Client-ID schaltet sie OIDC frei |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Zugangsdaten der registrierten Anwendung |
| `OIDC_REDIRECT_URL` | Muss beim Provider zeichengleich hinterlegt sein |
| `OIDC_POST_LOGIN_ALLOWED_URLS` | Erlaubte Rücksprungziele |

Nach erfolgreichem Login hängt das Gateway einen **einmaligen Übergabe-Code** an
die Rücksprung-Adresse. Wer dort einen fremden Eintrag unterbringt, bekommt
diesen Code und damit eine gültige Sitzung — deshalb gehört in
`OIDC_POST_LOGIN_ALLOWED_URLS` ausschließlich, was du selbst kontrollierst. Die
Prüfung vergleicht Schema, Host und Port exakt und lehnt Backslashes,
Steuerzeichen und kodierte Pfadsprünge ab, weil Browser URLs anders lesen als
Python.

Konten werden **ausschließlich über den OIDC-Subject** verknüpft, nie über die
E-Mail-Adresse: sonst könnte sich jemand mit derselben Adresse bei einem anderen
Provider auf ein bestehendes Konto aufschalten.

### 8.3 Teams und Rollen aus den Token-Gruppen

Gilt für die OIDC-Verbindungen in Ingest (8.1), eingestellt pro Verbindung
unter `/admin/konten` → Anmeldung. Beides liest denselben **Gruppen-Claim**
(Vorgabe `groups`) aus dem ID-Token; fehlt er dort, ergänzt Ingest ihn aus
dem Userinfo-Endpunkt. Ausgewertet wird bei jedem Login, nicht laufend.

**Gruppen aus Token übernehmen** macht aus jeder Gruppe ein Team. Fehlende
Teams werden angelegt (ein führender `/` aus Keycloak-Gruppenpfaden fällt
weg), ein noch nicht verknüpftes Team gleichen Namens wird übernommen.
Danach bleibt das Team über die Gruppe verknüpft und darf umbenannt werden.
Mitgliedschaften aus dem Token kommen hinzu und gehen wieder; von Hand
vergebene bleiben unangetastet.

**Zugriffsgruppe** begrenzt, wer sich über die Verbindung überhaupt anmelden
darf: Ist sie eingetragen, kommen nur Mitglieder dieser Gruppe sowie der
Admin- und Bot-Admin-Gruppe hinein. Alle anderen landen wieder auf der
Login-Seite und sehen dort den **Text bei abgewiesener Anmeldung** der
Verbindung (leer = Standardtext; am besten steht darin, wo der Zugriff
beantragt wird). Es wird kein Konto angelegt oder verändert, aber: Wer die
Gruppe verlässt und sich erneut anmeldet, verliert dabei alle Sitzungen und
persönlichen API-Token — ein Token aus Mitgliedszeiten läuft nicht weiter.
Jede Abweisung steht als Warnung im Auth-Log. Fehlt der Gruppen-Claim, wird
ebenfalls abgewiesen (bei Entra ID: Overage, siehe unten). Leer gelassen darf
sich jeder anmelden, den der IdP durchlässt. Eine Ausnahme wie bei der
Admin-Gruppe: Der letzte aktive Admin wird nie ausgesperrt (nur eine Warnung
im Auth-Log), damit ein vertippter Gruppenname von innen korrigierbar bleibt.

Die Zugriffsgruppe gilt auch für **MCP-Token** vom IdP
(`/api/v1/internal/mcp-oauth/introspect`): Der Access-Token muss dafür denselben
Gruppen-Claim tragen wie das ID-Token (Keycloak: Group-Membership-Mapper
auch für den Access-Token; Entra: Gruppen-Claim im Access-Token der
MCP-App-Registrierung), sonst gilt er als inaktiv — mit Warnung im Auth-Log,
die den Grund nennt (Claim fehlt oder kein Mitglied). **Technische
Identitäten** (`wti_…`) sind davon unberührt: Sie gehören zu keinem Konto
und keinem IdP, ihre Rechte sind allein die eingetragenen Scopes,
Wissensräume und Bots.
Ebenso unberührt bleibt die lokale Anmeldung mit Passwort.

**Admin-Gruppe** und **Bot-Admin-Gruppe** leiten die Rolle ab:

| Im Token | Rolle |
|---|---|
| Admin-Gruppe | `admin` |
| nur Bot-Admin-Gruppe | `bot_admin` — verwaltet alle Bots unter `/admin/ki`, sonst nichts |
| keine der beiden | `user` |

Regeln, damit der IdP nichts kaputtmacht:

- **Von Hand vergebene Rollen werden nur angehoben, nie abgesenkt.** Eine Rolle,
  die aus der Gruppe kam (in der Benutzerliste „aus Login-Gruppe"), fällt
  dagegen wieder weg, wenn die Person die Gruppe verlässt — auf `user`, auch
  wenn sie vorher von Hand `bot_admin` war. Wer die Rolle in der
  Benutzerverwaltung selbst setzt, pinnt sie: Der IdP senkt sie danach nicht
  mehr ab.
- **Der letzte aktive Admin bleibt Admin**, auch wenn er die Gruppe verlässt
  (Warnung im Worker-Log).
- **Fehlt der Claim, zählt das als „keine Gruppe“** (mit Warnung im Worker-Log).
  Nichts ändert sich, weder Teams noch Rolle, bei zu vielen Gruppen (Entra ID:
  Overage, `_claim_names`) und wenn der Userinfo-Endpunkt nicht antwortet.

Zwei Dinge, die still schiefgehen:

- **Der Entzug wirkt erst beim nächsten Login.** Wer aus der Admin-Gruppe
  entfernt wird, behält die Rolle in laufenden Sitzungen. Sofort geht es nur
  über die Benutzerverwaltung (Rolle setzen oder Konto deaktivieren).
- **Entra liefert Gruppen-IDs, keine Namen.** Admin- und Bot-Admin-Gruppe dann
  als Object-ID eintragen, und neue Teams heißen zunächst wie die ID. Keine
  Gruppe eintragen, die Nutzer selbst anlegen oder der sie selbst beitreten
  können — deren Mitglieder würden Admin.

### 8.4 Einrichtung beim IdP: Keycloak und Entra ID

Für beide gilt: Redirect-URI ist
`{PUBLIC_API_URL}/api/v1/auth/oidc/{slug}/callback` (`slug` = Kürzel der
Verbindung in Ingest), zeichengleich beim IdP hinterlegt. Scopes bleiben
`openid profile email`. Nach dem Speichern den Testknopf der Verbindung
drücken, dann einmal mit einem Testkonto anmelden und im Worker-Log
(`/admin/verarbeitung` → Worker-Logs) nach `oidc group sync` / `oidc role
sync` sehen — dort steht auch, wenn der Claim fehlt.

**Keycloak**

| Wo | Einstellung |
|---|---|
| Ingest: Issuer | `https://<host>/realms/<realm>` |
| Client → Settings | *Client authentication* an (vertraulicher Client), nur *Standard flow* |
| Client → Credentials | Client-Secret nach Ingest kopieren |
| Client → Client scopes → `<client>-dedicated` → *Add mapper* → *By configuration* → **Group Membership** | *Token Claim Name* `groups`, *Full group path* **aus**, *Add to ID token* an, *Add to userinfo* an |
| Ingest: Verbindung | *Gruppen aus Token übernehmen* an, Gruppen-Claim `groups`, Admin-Gruppe z. B. `weave-admins`, Bot-Admin-Gruppe `weave-bot-admins` |

*Full group path* aus liefert `weave-admins` statt `/weave-admins`. Bleibt er
an, musst du die Admin- und Bot-Admin-Gruppe **mit** führendem `/` eintragen
(`/weave-admins`), denn verglichen wird der Wert genau so, wie er im Token
steht; nur der Teamname lässt den `/` weg. Mit Pfaden bleiben gleichnamige
Untergruppen (`/vertrieb/nord`, `/service/nord`) unterscheidbar, ohne heißen
beide `nord` und landen im selben Team — bei verschachtelten Gruppen also an
lassen.

**Microsoft Entra ID**

| Wo | Einstellung |
|---|---|
| Ingest: Issuer | `https://login.microsoftonline.com/<tenant-id>/v2.0` |
| Ingest: Verbindung | *E-Mail als Benutzername* an (`preferred_username` ist bei Entra ein UPN) |
| App-Registrierung → Authentifizierung | Plattform *Web*, Redirect-URI wie oben |
| App-Registrierung → Zertifikate & Geheimnisse | Geheimer Clientschlüssel nach Ingest kopieren; Ablaufdatum notieren — danach schlägt jeder Login fehl |
| App-Registrierung → Tokenkonfiguration → *Gruppenanspruch hinzufügen* | **Der Anwendung zugewiesene Gruppen**, im ID-Token als *Gruppen-ID* |
| Unternehmensanwendung → Benutzer und Gruppen | Die Gruppen zuweisen, die Weave sehen soll (inklusive Admin- und Bot-Admin-Gruppe) |
| Ingest: Verbindung | Gruppen-Claim `groups`, Admin- und Bot-Admin-Gruppe als **Object-ID** der Entra-Gruppe |

Warum *der Anwendung zugewiesene Gruppen* statt *Sicherheitsgruppen*: Entra
schreibt höchstens 200 Gruppen ins Token, darüber nur einen Verweis auf
Graph (Overage). Den liest Ingest nicht — Teams und Rolle bleiben dann
unverändert (8.3). Mit zugewiesenen Gruppen stehen nur die für Weave
relevanten im Token, und die Grenze ist praktisch nie erreicht. Das Zuweisen
von Gruppen an eine Unternehmensanwendung braucht Entra ID P1; ohne P1 bleibt
nur *Sicherheitsgruppen*, mit dem Overage-Risiko bei Konten in vielen Gruppen.

Teams aus Entra heißen zunächst wie die Object-ID. Einmal in der
Teamverwaltung umbenennen genügt — die Verknüpfung hängt an der ID, nicht am
Namen.

Nur Rollen, keine Teams? Dann statt Gruppen **App-Rollen** nutzen:
Unter App-Registrierung → App-Rollen z. B. `Weave.Admin` und `Weave.BotAdmin`
anlegen (zulässige Mitgliedertypen: Benutzer/Gruppen) und unter
Unternehmensanwendung → Benutzer und Gruppen zuweisen. Entra schreibt sie als
`roles` ins ID-Token; in Ingest Gruppen-Claim `roles`, Admin-Gruppe
`Weave.Admin`, Bot-Admin-Gruppe `Weave.BotAdmin` und *Gruppen aus Token
übernehmen* **aus** — sonst würden die App-Rollen zu Teams.

---

## 9. n8n und MCP

Beide bekommen exakt die Leserechte des Menschen, der gerade fragt — über ein
kurzlebiges, signiertes Delegations-Token mit eingebettetem Collection-Umfang.

| Variable | Dienst | Bedeutung |
|---|---|---|
| `WEAVE_DELEGATION_SECRET` | Runtime, Tools | Signiert und prüft das Token. Zeichengleich, sonst geht nichts. Nie in n8n |
| `WEAVE_N8N_WEBHOOK_SECRET` | Runtime, n8n-Flows | Signiert bzw. prüft die Anfrage an n8n. Eigener Wert, nie gleich dem Delegations-Schlüssel |
| `DELEGATION_TOKEN_TTL_SECONDS` | Runtime | Gültigkeit, Vorgabe 300 Sekunden |
| `TOOLS_BASE_URL` | Runtime | Wird dem Flow mitgegeben, damit er zurückfindet |
| `N8N_ALLOWED_BASE_URLS` | Runtime | Erlaubte Webhook-Adressen. Leer heißt: n8n-Bots abgeschaltet |
| `TOOLS_API_TOKEN` | Tools | Muss im Flow als eigene Zugangsdaten hinterlegt werden — ein Service-Geheimnis gehört nicht in einen Payload |

### 9.0 Schlüsseltrennung n8n (harter Schnitt)

Früher signierte `WEAVE_DELEGATION_SECRET` auch die Anfrage an n8n — wer den
Wert in n8n lesen konnte, konnte sich Delegations-Token für beliebige Teams
ausstellen. Seit der Schlüsseltrennung gibt es zwei unabhängige Signaturschlüssel:

| Schlüssel | Dürfen ihn kennen | Niemals |
|---|---|---|
| `WEAVE_DELEGATION_SECRET` | Runtime, Tools REST, Tools MCP | n8n, Task-Runner, jeder andere Dienst |
| `WEAVE_N8N_WEBHOOK_SECRET` | Runtime, n8n samt Task-Runnern | Tools, jeder andere Dienst |

Es gibt keinen Übergangsmodus, keine automatische Migration, keine
Schlüsselhistorie und keinen Rückweg zu alten Schlüsseln. Ein Upgrade ist ein
kontrollierter Ausfall mit vollständiger Neukonfiguration nach dem Ablauf unten.

**Vertrag v3.** Mit demselben Schnitt gilt nur noch Vertrag v3
(`contracts/n8n-flow.md`): Runtime signiert jede n8n-Anfrage mit Zeitstempel,
Event-ID und Bot-ID (`X-Weave-Signature: v3=…`), Tools nimmt nur
Delegations-Token im Format v2 mit `typ`, `iss`, `aud`, `iat` und höchstens
`DELEGATION_TOKEN_TTL_SECONDS` Laufzeit an. Ältere Signaturen und Token werden
abgelehnt, ohne Umschalter. Zusätzlich gilt für den Schnitt:

- `DELEGATION_TOKEN_TTL_SECONDS` ist bei Runtime und Tools gleich und liegt
  zwischen 1 und 300; sonst startet der Dienst nicht.
- Runtime, Tools, n8n und alle n8n-Worker haben synchronisierte Uhren (NTP);
  n8n nimmt Anfragen nur im Fenster ±60 s an.
- Vor Schritt 8 prüft jeder Flow nach Vertrag v3 und reserviert die Event-ID
  atomar in einem Speicher, den alle n8n-Worker teilen (Referenz:
  `docs/integrations/n8n-rag-openai.workflow.json`, Redis `INCR`). Ein Flow
  ohne diese Prüfung bleibt deaktiviert. Weave kann das in n8n nicht prüfen.

**Feste Schlüssel.** Beide Schlüssel gehören nicht zur
generischen Konfiguration. Namen, Quelle und Empfänger sind im Code fest:

| | Quelle | Empfänger |
|---|---|---|
| Compose | `render` liest genau `WEAVE_DELEGATION_SECRET` und `WEAVE_N8N_WEBHOOK_SECRET` aus der Shell und schreibt sie als zwei feste Zeilen in `deploy/.env`; die Compose-Datei verlangt sie per `${NAME:?}` | `weave-runtime` beide, `weave-tools-backend` und `weave-tools-mcp` nur den Delegations-Schlüssel |
| Helm | der Eintrag gleichen Namens im Plattform-Secret (`secrets.values` bzw. `secrets.existingSecret`) | Runtime beide, Tools REST und MCP nur den Delegations-Schlüssel, per festem `secretKeyRef` (`weave.signingKeyEnv`), nie `optional` |
| n8n | außerhalb von Weave | n8n samt Workern und Task-Runnern nur `WEAVE_N8N_WEBHOOK_SECRET` |

`weave.yaml` nennt keinen der beiden Namen und darf es nicht: Als Eintrag,
Ziel (`targets[].var`) oder Eingabe (`env_var`) lehnen `render`, `check` und
`helm-values` sie ab. Ebenso sind sie im Chart an jeder generischen Stelle
reserviert, in jeder Schreibweise: in `secrets.<dienst>`, als Schlüssel in
`config.<dienst>` und in den wertgesteuerten `secretKeyRef`-Schlüsseln von
DB-Bootstrap und CNPG-Backup. Jeder Variablenname aus `config.<dienst>` und
`secrets.<dienst>` muss ein schlichter Bezeichner sein (`A–Z a–z 0–9 _`, nicht
mit Ziffer beginnend). Kein Template bietet `envFrom` oder frei wählbare
Zusatz-Umgebungen an. Werte aus `config.<dienst>` und `internalUrls` gibt das
Chart wörtlich weiter: Ein `$(NAME)` darin löst Kubernetes nicht auf (das Chart
schreibt `$$(NAME)`), sonst könnte ein generisches Feld einen Schlüssel aus
derselben Container-Umgebung unter anderem Namen weiterreichen, etwa als
Tools-Adresse in jedem Webhook an n8n.

**Unterstützte Produktivwege** sind genau drei: `deploy/.env` (Compose), die
Helm-Werte (`secrets.create`) und die vollständige Quelldatei eines
`existingSecret`. Dienste, die einzeln mit eigenen `.env`-Dateien laufen, sind
Entwicklerbetrieb: `check --service-env …` prüft dann die Signaturschlüssel
nicht und sagt das in der Ausgabe; eine solche Prüfung ist keine Freigabe.

**Was technisch abgelehnt wird.** `render`, `check` und das Helm-Template
lehnen ab: einen fehlenden, leeren oder nur aus Leerzeichen bestehenden
Schlüssel, einen kürzeren als 32 Zeichen, einen Platzhalter (`changeme`,
`placeholder`, `example`), andere Zeichen als `A–Z a–z 0–9 _ - + / = . : , @ %`
und zwei gleiche oder einander enthaltende Schlüssel. Helm nimmt für beide nur
Strings an (YAML-`null`, Zahl oder Liste: Abbruch). Jeder vorhandene Wert wird
geprüft, auch ein alter oder ungültiger, und auch wenn Runtime und Tools aus
sind. Pflicht ist ein Schlüssel in Helm, sobald ein Empfänger läuft (Runtime:
beide, Tools: Delegations-Schlüssel); `render` verlangt immer beide.

`check` liest die Datei, aus der die Schlüssel kommen (`deploy/.env` bzw.
`--env-file`), und akzeptiert sie nur in **einer unterstützten Form**: jede
Zeile ist leer, ein Kommentar mit `#` in Spalte 1 oder `NAME=wert` ab Spalte 1
— der Wert einzeilig, ohne führendes Anführungszeichen oder Leerzeichen. Nur so
lesen Compose, pydantic-settings (Runtime, Tools) und `kubectl create secret
--from-env-file` jede Zeile gleich. Alles andere (Anführungszeichen um Wert oder
Namen, mehrzeilige Werte, `export`, Einrückung, `\r`, kein UTF-8) meldet `check`
als **nicht überprüfbar**. Außerdem meldet `check`:

- jede Schlüsselzeile, die nicht genau `NAME=wert` ist, Kleinschreibung,
  doppelte Definitionen, einen fehlenden Schlüssel;
- einen in der Shell exportierten abweichenden Wert (Compose zieht ihn der
  Datei vor), auch einen leeren;
- einen Schlüsselwert in einer anderen Zeile der Datei oder in einem weiteren
  Export dieser Shell, gleich in welchem Format — jeder Leser dieses Namens
  erhielte den Schlüssel.

`render` schreibt nichts, wenn die fertige Datei diese Prüfung nicht bestünde;
die letzte gültige Datei bleibt dann Byte für Byte unverändert. Mit
`secrets.create` bricht das Helm-Rendern ab, wenn ein Schlüsselwert irgendwo
sonst in den Werten steht, etwa unter `secrets.values.RETRIEVAL_API_TOKEN` oder
in einem `config.<dienst>`-Wert. Bei `existingSecret` sieht das Chart keine
Werte: Kopien unter anderem Namen deckt dort nur `check --keys-only` an der
Quelle aller Einträge auf (Schritt 4).

`check --keys-only --env-file <datei>` prüft nur diesen Signaturschlüssel-Teil der einen
Datei, braucht keine `weave.yaml` und nennt bei Erfolg den geprüften Umfang.

**Meldungen.** Keine Meldung von `render`, `check`, `helm-values` oder des
Charts gibt einen Wert oder einen frei eingegebenen Namen aus — auch keinen
alten, ungültigen oder an falscher Stelle eingetragenen. Sie nennen feste
Texte, die beiden festen Namen, Pfade des Chart-Schemas, Dateipfade,
Zeilennummern (bei `weave.yaml` und geprüften Dateien) und Fingerabdrücke.

**Vertrauensgrenze.** Was nicht geprüft werden kann: Ob ein Wert früher n8n
bekannt war, sieht man ihm nicht an; zwei verschiedene Werte beweisen keinen
Wechsel. Dass beide Schlüssel neu sind, stellt allein dieser Ablauf sicher. Den
Inhalt eines `existingSecret` oder externen Stores, n8n-Credentials, Task-Runner
und die Umgebung laufender Prozesse sieht kein Weave-Werkzeug — dafür gelten
Schritte 3, 4 und 6 an der Quelle bzw. im Prozess. Bei `existingSecret` sieht
das Chart auch keinen Schlüsselwert, der versehentlich als `config.*`-Wert
eingetragen wurde (Schritt 6, Fingerabdrücke je Replikat). Wer im Cluster Secrets,
Deployments oder Pods direkt ändern darf (`kubectl edit`, `patch`, eigene
Manifeste, Mutating Webhooks), kann jede Verteilung umgehen. Das Chart verhindert
nur Fehlkonfigurationen über seine eigenen Werte. Solche Rechte gehören zu den
Personen, die diesen Ablauf verantworten.

**Prüfskript.** Schritt 7 verwendet ein Skript, das nur die
Standardbibliothek braucht. Es läuft in den Containern, nie mit Werten auf der
Kommandozeile. Es stellt Prüftoken für eine Testidentität ohne Sammlungen aus und
gibt Token nur über eine Pipe direkt an den prüfenden Container weiter. Es gibt
weder Token noch Schlüssel aus, nur das Ergebnis. Einmal in der Shell setzen, die
den Ablauf ausführt:

```bash
KEYCHECK=$(cat <<'PY'
import base64, hashlib, hmac, json, os, secrets, sys, time, urllib.error, urllib.request
def tok(key, now, ttl):
    body = {'v': 2, 'typ': 'delegation', 'iss': 'weave-runtime', 'aud': 'weave-tools', 'sub': 'schluessel-abnahme',
            'username': 'schluessel-abnahme', 'team': None, 'teams': [], 'subject': None, 'collections': [], 'bot': None,
            'iat': now, 'exp': now + ttl}
    b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b'=').decode()
    p = b64(json.dumps(body, sort_keys=True, separators=(',', ':')).encode())
    return p + '.' + b64(hmac.new(key.encode(), p.encode(), hashlib.sha256).digest())
mode, base = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else 'http://127.0.0.1:8000')
need = {'neu', 'webhook', 'fremd'}
if mode == 'mint':
    now = int(time.time())
    ttl = int(os.environ.get('DELEGATION_TOKEN_TTL_SECONDS', '300'))
    if not 1 <= ttl <= 300:
        sys.exit('ungueltige Delegations-TTL')
    print('webhook', tok(os.environ['WEAVE_N8N_WEBHOOK_SECRET'], now, ttl))
    print('fremd', tok(secrets.token_urlsafe(48), now, ttl))
    # Identische Claims, Positivkontrolle zuletzt: Ablauf waehrend der Serie macht die Abnahme ungueltig.
    print('neu', tok(os.environ['WEAVE_DELEGATION_SECRET'], now, ttl)); sys.exit()
def call(url, token, body=None):
    h = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
    if mode == 'rest':
        h['X-Tools-Service-Token'] = os.environ.get('TOOLS_API_TOKEN', '')
    else:
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=body and json.dumps(body).encode(), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
ok, seen = True, set()
for line in sys.stdin:
    name, token = line.split()
    seen.add(name)
    if mode == 'rest':
        status, _ = call(base + '/api/v1/tools/collections', token)
        accepted, refused, detail = status == 200, status == 401, f'HTTP {status}'
    else:
        status, raw = call(base + '/mcp', token, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                                  'params': {'name': 'list_collections', 'arguments': {}}})
        result = json.loads(raw).get('result', {}) if status == 200 else {}
        accepted = status == 200 and result.get('isError') is False
        # MCP meldet eine Ablehnung nur als generischen Tool-Fehler ohne Daten;
        # zuordenbar ist er, weil 'neu' im selben Lauf angenommen werden muss.
        refused = status == 401 or (result.get('isError') is True and len(result.get('content', [])) == 1
                                    and 'structuredContent' not in result)
        detail = f'HTTP {status}, isError={result.get("isError")}'
    # neu: angenommen; webhook/fremd: als ungueltiges Token abgelehnt.
    # Alles andere (503, Retrieval-Fehler, ...) ist keine Abnahme.
    good = accepted if name == 'neu' else refused
    ok = ok and good
    print(f'{mode} {name}: {"angenommen" if accepted else "abgelehnt" if refused else "unklar"} ({detail})'
          f' -> {"OK" if good else "FEHLER"}')
if seen != need:
    ok = False
    print(f'{mode}: unvollstaendig -- erwartet {sorted(need)}; erhalten {sorted(seen)} -> FEHLER')
sys.exit(0 if ok else 1)
PY
)
FP='import hashlib, os, sys; v = os.environ.get(sys.argv[1]); print(sys.argv[1], "sha256:" + hashlib.sha256(v.encode()).hexdigest()[:12] if v else "(fehlt)")'
```

`$FP` gibt je Variable nur einen Fingerabdruck aus (12 Hex-Zeichen von SHA-256),
nie den Wert.

**Ablauf (Compose und Helm).** Die Sperre aus Schritt 1 gilt durchgehend bis
Schritt 8. Schlägt eine Prüfung fehl, **bleibt der Verkehr gesperrt**: Ursache
beheben und ab dem betroffenen Schritt wiederholen — sobald Schritt 5 gelaufen
ist, immer ab Schritt 2. Nur ein in Schritt 2 entfernter bzw. auf null skalierter Dienst
wird in Schritt 5 sicher neu erzeugt; Helm startet Pods bei geänderten
Secret-Daten nicht von selbst neu. Ist unklar, welcher Wert wo gilt, ab Schritt 2 wiederholen und in
Schritt 3 zwei frische Schlüssel erzeugen. Reconciler, die
Deployments zurücksetzen könnten (Argo CD Auto-Sync, Flux, CI-Deployjobs, ein
zweites `render`), für die gesamte Dauer anhalten.

**Compose: Zielprojekt festlegen (vor Schritt 1).** Alle Docker-Befehle unten
wählen Container über das Projekt-Label, einzelne Dienste zusätzlich über das
Dienst-Label; ein anderes
Compose-Projekt mit gleich benannten Diensten auf demselben Docker-Kontext
bleibt so unberührt. Voraussetzung: Die Installation ist genau ein
Compose-Projekt. Standardname ist `weave-ingest` (`name:` in der
Compose-Datei), `-p` bzw. `COMPOSE_PROJECT_NAME` beim ersten `up` ersetzen ihn.

```bash
docker context show   # der Kontext dieser Installation
docker compose ls -a  # Zeile, deren CONFIG FILES auf .../deploy/docker-compose.weave.yml zeigt
PROJ=<NAME aus dieser Zeile>; PF="label=com.docker.compose.project=${PROJ:?}"
CF=<CONFIG FILES aus dieser Zeile>   # kommagetrennt, samt jeder Override-Datei
docker ps -a --filter "${PF:?}" --format '{{.Label "com.docker.compose.service"}} {{.Names}}' | sort
# Zielinventar: genau die Container dieser Installation, sonst nicht weiter
```

`PROJ`, `PF` und `CF` gelten bis Schritt 8; jeder Befehl bricht ohne sie ab
(`${…:?}`). In einer neuen Shell alle drei neu setzen. `CF` notieren: Nach
Schritt 2 zeigt `docker compose ls` das Projekt nicht mehr. Schritt 5 und 8
starten mit genau diesen Dateien; eine Override-Datei, die etwa `pgdata` auf
einen Host-Pfad legt, gilt so auch für die neu erzeugten Container.

**Unterstützter Betriebsvertrag.** Dieser Ablauf gilt für die dokumentierten
Standardinstallationen: Compose mit `deploy/docker-compose.weave.yml` und
Helm mit `deploy/charts/weave`. Er stoppt, startet und prüft nur deren
Dienste. Eigene Overrides mit zusätzlichen Diensten, Sidecars, externe Clients,
n8n und von Hand verwaltete Ressourcen verantwortet der Betreiber: Er sperrt
sie vor Schritt 1, Schritt 5 startet sie nicht, und er nimmt sie erst nach
Schritt 8 wieder in Betrieb. Weave erkennt solche Abweichungen nicht
automatisch. Kein Befehl dieses Ablaufs löscht ein Volume, eine PVC oder
Daten, und keiner wählt Container außerhalb des Zielprojekts bzw. der
Ziel-Release.

**Voraussetzung Redis-Persistenz (vor Schritt 1).** Läuft Redis noch ohne
AOF, etwa mit älterer Konfiguration und nur `dump.rdb` auf dem Volume, startet
es nach dem Stopp mit der aktuellen Konfiguration leer. Deshalb
am laufenden Redis prüfen. Steht `aof_enabled:0`, beginnt der
Schnitt **nicht**. Zuerst die Migration AV-02 aus `deploy/README.md` am
laufenden Redis ausführen, dann so lange prüfen, bis die Erwartung gilt.
Dieselbe Funktion `RDS` prüft in Schritt 5 den Bestand nach dem Start.

```bash
# Compose: Passwort per stdin, nie als Argument; alter Redis-Container hat es nicht in der Umgebung
RDS() { printf 'AUTH %s\nINFO persistence\nINFO keyspace\n' "$(sed -n 's/^REDIS_PASSWORD=//p' deploy/.env)" \
  | docker exec -i "$(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=redis)" redis-cli \
  | tr -d '\r' | grep -E '^(aof_enabled|aof_rewrite_in_progress|aof_last_bgrewrite_status|aof_last_write_status):|^db[0-9]+:'; }
RDS   # Ausgabe ins Abnahmeprotokoll
# Helm mit redis.bundled.persistence.enabled=true (ohne Persistenz gibt es keinen Redis-Bestand zu erhalten):
kubectl -n <namespace> exec "$(kubectl -n <namespace> get pods -o name \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=redis | head -n1)" -- \
  sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli INFO persistence; REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli INFO keyspace' \
  | tr -d '\r' | grep -E '^(aof_enabled|aof_rewrite_in_progress|aof_last_bgrewrite_status|aof_last_write_status):|^db[0-9]+:'
```

Erwartet: `aof_enabled:1`, `aof_rewrite_in_progress:0`,
`aof_last_bgrewrite_status:ok`, `aof_last_write_status:ok`, dazu je befüllter
Redis-Datenbank eine Zeile `dbN:keys=…`. Diese `db`-Zeilen notieren. Ein
externes Redis (`redis.mode=external`) verantwortet der Betreiber.

1. **Verkehr sperren.** Regulärer Verkehr darf Runtime, Tools REST und Tools MCP
   nicht mehr erreichen, weder von außen noch intern:
   - **n8n:** alle Workflows deaktivieren, die Weave aufrufen oder Tools nutzen.
     n8n samt Workern und Task-Runnern anhalten oder vom Weave-Netz trennen
     (Compose: `docker network disconnect weave_netbridge <n8n-container>`).
     Deaktivierte Flows allein sperren keine direkten Tools-Clients.
   - **Zugänge von außen:** Routen des Reverse-Proxys, Load-Balancers bzw. der
     Firewall zu Chat/API (Runtime), Tools REST und MCP schließen (z. B.
     Wartungsseite), ebenso direkt veröffentlichte Ports (Compose:
     `TOOLS_MCP_PORT` — Runtime und Tools REST haben keinen
     Host-Port mehr; Schritt 5 veröffentlicht ihn wieder. Docker-Portregeln umgehen Host-Firewalls wie ufw: dort in der Kette
     `DOCKER-USER` oder vorgelagert sperren). Helm: die Route des
     MCP-Ingress am Ingress-Controller bzw. Proxy schließen; die neuen Werte
     aus Schritt 3 schalten `ingress.toolsMcp` bis Schritt 8 ab. Runtime und
     Tools REST haben keinen Ingress, sie sperrt die NetworkPolicy unten.
   - **Compose, intern:** Im Weave-Netz rufen `weave-api` (Chat) und
     `weave-ingest-backend` (Bot-Verwaltung, Systemstatus) Runtime bzw. Tools
     auf. Beide anhalten und entfernen: Wie jeder Dienst der Compose-Datei
     haben sie `restart: always` und kämen mit einem Neustart des
     Docker-Daemons zurück. Ihre Daten liegen in Postgres bzw. im benannten
     Volume `backups` und bleiben erhalten; Schritt 8 erzeugt die Container
     neu. Damit sind auch `API_PORT` und `BACKEND_PORT` zu. Eigene Clients im
     Weave-Netz (Overrides, Sidecars) ebenso anhalten oder abtrennen. Schritt 5
     startet sie nicht. Der Betreiber nimmt sie erst nach Schritt 8 wieder in
     Betrieb (Betriebsvertrag oben).

     ```bash
     for s in weave-api weave-ingest-backend; do
       for c in $(docker ps -aq --filter "${PF:?}" --filter "label=com.docker.compose.service=$s"); do
         docker stop "$c" && docker rm "$c"
       done
     done
     docker ps -a --filter "${PF:?}" --format '{{.Label "com.docker.compose.service"}}' | sort | uniq -c
     # Inventar des Projekts: weave-api und weave-ingest-backend fehlen, die uebrigen Dienste sind da
     ```
   - **Helm, im Cluster:** zusätzlich jeden eingehenden Verkehr zu den
     betroffenen Pods sperren. Die Prüfungen in Schritt 6/7 laufen per `exec`
     über `127.0.0.1` und sind davon nicht betroffen. Die Policy wählt die Pods
     über Labels aus und gilt deshalb auch für die in Schritt 5 neu erzeugten
     Pods. Wirksam ist sie nur, wenn das Netzwerk-Plugin NetworkPolicies
     durchsetzt. NetworkPolicies addieren sich: Die des Charts
     (`networkPolicy.enabled`) lassen `weave-api` und `weave-ingest-backend` zu
     Runtime und Tools REST durch, die Sperre allein hielte sie also nicht auf.
     Deshalb vorher diese Chart-Policies löschen und in den Werten aus
     Schritt 3 bis Schritt 8 `networkPolicy.enabled=false` setzen
     (`kubectl -n <namespace> delete networkpolicy <release>-weave-runtime
     <release>-weave-tools-backend`, bei mTLS (9.2) auch
     `<release>-weave-tools-mcp`; bei abweichendem `fullnameOverride` die
     Namen aus `kubectl get networkpolicy`). Verbindungen vom eigenen Knoten lässt Kubernetes immer zu
     (Kubelet-Proben). Zugriffe, die mit der Knotenadresse ankommen
     (Ingress-Controller mit `hostNetwork`, NodePort/LoadBalancer mit SNAT),
     deshalb an ihrer Quelle schließen.

     ```bash
     kubectl -n <namespace> apply -f - <<'YAML'
     apiVersion: networking.k8s.io/v1
     kind: NetworkPolicy
     metadata:
       name: schluessel-cutover-sperre
     spec:
       podSelector:
         matchExpressions:
           - {key: app.kubernetes.io/instance, operator: In, values: ["<release>"]}
           - {key: app.kubernetes.io/component, operator: In, values: [runtime, tools-backend, tools-mcp]}
       policyTypes: [Ingress]
     YAML
     ```

   - **Sperre prüfen:** von jeder Stelle aus, an der reguläre Clients sitzen
     (Internet, n8n, MCP-Clients, andere Pods bzw. Container), darf keine
     Verbindung zu Runtime, Tools REST oder MCP mehr zustande kommen. Kommt
     eine zustande, wird nicht weitergemacht.
   - Unter `umask 077` nur die Fingerabdrücke der bisherigen Schlüssel für den Vergleich in Schritt 6 notieren.
2. **Die ganze Anwendung stoppen (Compose und Helm).** Kein Anwendungsprozess,
   der je einen alten Schlüssel oder eine Kopie davon in einem anderen
   Credential erhalten haben kann, läuft weiter — auch nicht Retrieval,
   Knowledge, Worker oder Oberflächen.

   Compose: **das ganze Projekt mit `docker compose down` entfernen,
   einschließlich Postgres und Redis** — ein kontrollierter Ausfall der
   gesamten Installation. Es gibt keine Einstufung
   einzelner Container per `inspect` und damit keinen Fall, in dem ein
   Lesefehler über das Schicksal eines Containers entscheidet. Bleibt ein
   Container übrig, zeigt ihn das Inventar. `-p` ohne Compose-Datei: Compose
   wählt dann jeden Container und das Netz über das Projekt-Label, auch
   zusätzliche Replikate und Dienste, die die Datei nicht mehr kennt; die neue
   Compose-Datei würde den neuen Webhook-Schlüssel verlangen und bei einer
   Altinstallation scheitern. Damit Compose keine Datei findet, läuft der
   Befehl in einem leeren Verzeichnis ohne `COMPOSE_FILE`. Entfernen statt nur
   stoppen: `restart: always` startet gestoppte Container beim nächsten
   Daemon-Neustart wieder. `down` ohne `-v` lässt alle benannten Volumes
   (`pgdata`, `redisdata`, `backups`, `runtime_bots`, Modell-Caches) stehen;
   jeder Dienst der Compose-Datei mit Daten hält sie dort, keiner nutzt ein
   anonymes Volume. `-t 120` gibt Postgres und Redis Zeit für ein sauberes Herunterfahren.

   Einmalcontainer desselben Projekts (`docker compose run`, Label
   `com.docker.compose.oneoff=True`) übergeht `down`. Sie werden deshalb vorher
   über Projekt- und Einmal-Label gestoppt und entfernt. Scheitert das bei
   einem, läuft `down` nicht.

   ```bash
   ok=1
   for c in $(docker ps -aq --filter "${PF:?}" --filter label=com.docker.compose.oneoff=True); do
     docker stop -t 120 "$c" && docker rm "$c" || ok=
   done
   [ -n "$ok" ] && (D=$(mktemp -d) && cd "$D" && env -u COMPOSE_FILE docker compose -p "${PROJ:?}" down -t 120) \
     || echo "FEHLER: down -- nicht weiter"
   docker ps -a --filter "${PF:?}" --format '{{.Label "com.docker.compose.service"}} {{.Names}}'
   # Erwartet: keine Zeile, sonst nicht weiter (Ursache klaeren, down wiederholen)
   docker volume ls --filter "label=com.docker.compose.project=${PROJ:?}"   # unveraendert vorhanden
   ```

   Scheitert `down` (Exit ≠ 0) oder bleibt ein Container übrig, geht es nicht
   weiter: Der Verkehr bleibt gesperrt, die Ursache wird geklärt und `down`
   wiederholt. Ein Fehlschlag entfernt nie mehr als dieses Projekt; er kann
   nur Container stehen lassen, und das zeigt das Inventar. Hängt noch ein
   fremder Container im Netz `weave_netbridge` (Schritt 1: n8n und eigene
   Clients abtrennen), meldet `down` das Netz als belegt: abtrennen und
   wiederholen.

   Helm: **die ganze Anwendung anhalten, ohne zu rendern** — `kubectl scale`,
   kein `helm upgrade`, `helm template` oder `helm rollback` mit den alten
   Werten. So wird kein alter Schlüssel erneut verteilt oder geprüft, und das
   Chart muss keinen alten Wert annehmen. Postgres und Redis laufen weiter;
   PVCs, Datenbank und Redis-Daten bleiben unberührt.

   - **Reconciler zuerst anhalten:** Argo CD Auto-Sync bzw. Self-Heal, Flux
     (`flux suspend helmrelease …`), CI-Deployjobs, Operatoren, die diese
     Deployments verwalten. Sie würden die Replikate sonst zurücksetzen.
   - **Autoscaler:** Ein HPA skaliert ein Deployment mit null Replikaten nicht
     hoch. Ein KEDA-`ScaledObject` (`autoscaling.ingestWorker.engine=keda`)
     schon — es wird pausiert.
   - **Jobs:** ein laufender DB-Bootstrap-Job (`component=db-bootstrap`) hält
     keinen Signaturschlüssel; er läuft zu Ende oder wird gelöscht.
   - **Externes n8n** samt Workern und Task-Runnern bleibt nach Schritt 1
     angehalten bzw. getrennt.

   ```bash
   NS=<namespace>; REL=<release>
   kubectl config current-context   # der Cluster dieser Installation
   helm -n "$NS" status "$REL"      # genau diese Release in genau diesem Namespace
   APP="app.kubernetes.io/instance=$REL,app.kubernetes.io/component notin (postgres,redis,db-bootstrap)"
   for so in $(kubectl -n "$NS" get scaledobjects.keda.sh -l "app.kubernetes.io/instance=$REL" -o name 2>/dev/null); do
     kubectl -n "$NS" annotate "$so" autoscaling.keda.sh/paused-replicas=0 --overwrite
   done
   kubectl -n "$NS" scale deploy -l "$APP" --replicas=0
   # Timeout >= längste Grace-Frist + 60 s: OCR-Pool bis 1830 s (RollingUpdate)
   kubectl -n "$NS" wait pod -l "$APP" --for=delete --timeout=32m
   kubectl -n "$NS" get deploy,pods -l "app.kubernetes.io/instance=$REL"
   # Erwartet: jedes Deployment ausser postgres/redis mit 0/0, und
   # ausschliesslich postgres- und redis-Pods (bei CNPG: die Cluster-Pods des Operators)
   kubectl -n "$NS" get pvc -l "app.kubernetes.io/instance=$REL"   # alle "Bound", unveraendert
   SEL="app.kubernetes.io/instance=$REL,app.kubernetes.io/component in (runtime,tools-backend,tools-mcp)"
   ```

   Laufen danach wieder Pods mit altem Schlüssel an, hat ein Reconciler,
   Autoscaler oder Operator die Replikate zurückgesetzt: ihn anhalten und
   diesen Schritt wiederholen. Die Wirksamkeit dieses Stopps in einem echten
   Cluster ist eine eigene Abnahme (Live-Gate), kein Ergebnis der Tests.
3. **Zwei neue, unabhängige Schlüssel erzeugen und konfigurieren.** Zwei
   getrennte Aufrufe, nie ein alter Wert, nie einer aus dem anderen abgeleitet.
   Die Werte erscheinen weder im Terminal noch in der Shell-Historie:

   ```bash
   export WEAVE_DELEGATION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
   export WEAVE_N8N_WEBHOOK_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
   ```

   Von dort über stdin in den Secret-Speicher übernehmen, nie als Argument (z. B.
   `printf %s "$WEAVE_DELEGATION_SECRET" | <store-cli> …`). Dann **beide alten
   Werte in jeder Quelle ersetzen**, aus der ein Prozess sie lesen kann:
   Secret-Speicher, CI-Variablen, jede Shell, die `render` oder `docker compose`
   ausführt (auch `.envrc`/direnv), Einzeldienst-`.env`-Dateien des
   Entwicklerbetriebs, `existingSecret`
   bzw. externer Store, Helm-Werte-Dateien. Den alten Wert danach nirgends
   aufbewahren, auch nicht als Backup. Verteilen:
   - Compose: in dieser Shell `python3 scripts/weave_config.py render`. Die
     Compose-Datei gibt den Webhook-Schlüssel nur an `weave-runtime`, den
     Delegations-Schlüssel an `weave-runtime`, `weave-tools-backend` und
     `weave-tools-mcp`.
   - Helm `secrets.create`: eine Werte-Datei `<neue-werte.yaml>`, geschützt
     abgelegt (0600, nicht im Repository) oder per Prozess-Substitution direkt
     aus dem Secret-Speicher, nie per `--set`. Sie setzt `secrets.values` mit
     beiden Schlüsseln als Strings; `ingress.toolsMcp.enabled` und
     `networkPolicy.enabled` bleiben `false` bis Schritt 8. Ist mTLS an (9.2),
     bricht das Rendern damit ab; dann bis Schritt 8 zusätzlich
     `ingress.toolsMcp.clientCertificates.enabled=false` und
     `config.tools.MCP_CLIENT_CERT_TRUSTED_PROXIES` leer (`[]`). Helm legt jede Revision samt Werten als Release-Secret im
     Namespace ab: Die alten Schlüssel bleiben dort für jeden lesbar, der
     Secrets im Namespace lesen darf, bis die Revision verfällt
     (`--history-max`). Kein Verifizierer nimmt sie nach dem Schnitt an; deshalb
     nie `helm rollback` auf eine solche Revision (siehe „Fehlgeschlagene
     Abnahme“).
   - Helm `existingSecret`: beide Einträge im Secret bzw. externen Store
     ersetzen. `<neue-werte.yaml>` enthält dann nur die Schalter.
   - n8n: nur `WEAVE_N8N_WEBHOOK_SECRET`, in n8n und in jedem Worker, Task-Runner
     bzw. jeder Credential, aus der ein Flow liest. `WEAVE_DELEGATION_SECRET`
     darf dort unter keinem Namen vorkommen. Die Workflows bleiben aus.
4. **Die geplante Konfiguration prüfen.** Erst bei „OK“ weiter.

   ```bash
   python3 scripts/weave_config.py check                                     # Compose: deploy/.env und diese Shell
   python3 scripts/weave_config.py check --keys-only --env-file <quelle.env>  # Quelle eines existingSecret, mit allen Einträgen
   # Helm: dieselben effektiven Werte wie `helm upgrade --reset-then-reuse-values -f <neue-werte.yaml>`
   # (`helm template` kennt den Schalter nicht): die Vorgaben des neuen Charts, darueber die
   # bisher gesetzten Werte und die neue Datei. Ausgabe verworfen, sie enthaelt
   # bei secrets.create die Schluessel. Exit 0 = alle Pruefungen des Charts bestanden.
   # Mit autoscaling.ingestWorker.engine=keda zusaetzlich
   # --api-versions keda.sh/v1alpha1/ScaledObject (helm template sieht den Cluster nicht).
   helm template <release> deploy/charts/weave -n <namespace> \
     -f <(helm get values <release> -n <namespace> -o yaml) -f <neue-werte.yaml> > /dev/null && echo OK
   ```

5. **Alle betroffenen Dienste mit der neuen Konfiguration starten.** Der
   reguläre Verkehr bleibt gesperrt. Jeder Container wird neu erzeugt; ein
   `restart` übernimmt keine Umgebungsvariablen. Die Images der freigegebenen
   Version mit Schlüsseltrennung müssen vorher bereitstehen (Compose: `pull` bzw. beim
   Quellbau `build` mit denselben Dateien aus `CF`): `up` nimmt sonst ein
   zwischengespeichertes älteres Image mit gleichem Tag.

   Compose, zuerst die Datenhaltung: mit allen Dateien aus `CF` (Basis und
   Overrides) auf denselben Volumes starten, auf „healthy“ warten und den
   Redis-Bestand prüfen.

   ```bash
   COMPOSE_PATH_SEPARATOR=, COMPOSE_FILE="${CF:?}" docker compose -p "${PROJ:?}" --env-file deploy/.env \
     up -d --wait --no-deps postgres redis && RDS
   ```

   Erwartet: `aof_enabled:1` und jede vor dem Schnitt notierte `dbN`-Zeile.
   Die Schlüsselzahl darf durch Ablaufzeiten kleiner sein. Fehlt eine Zeile
   oder scheitert der Start, geht es nicht weiter: Kein Anwendungsdienst
   startet, der Verkehr bleibt gesperrt, die Ursache wird geklärt.

   Dann **genau die Standard-Anwendungsdienste** der Compose-Datei. Die Liste
   ist fest. Dienste aus eigenen Overrides startet dieser Ablauf nicht, ebenso
   wenig die internen Aufrufer `weave-api` und `weave-ingest-backend` (erst
   Schritt 8). `--no-deps` verhindert, dass sie als Abhängigkeiten mitstarten.

   ```bash
   COMPOSE_PATH_SEPARATOR=, COMPOSE_FILE="${CF:?}" docker compose -p "${PROJ:?}" --env-file deploy/.env \
     up -d --force-recreate --no-deps weave-ingest-worker weave-ingest-worker-io weave-ingest-frontend weave-knowledge \
     weave-knowledge-worker weave-knowledge-worker-background weave-retrieval weave-embeddings \
     weave-reranker weave-runtime weave-tools-backend weave-tools-mcp weave-tools-frontend
   docker ps -a --filter "${PF:?}" --format '{{.Label "com.docker.compose.service"}}' | sort | uniq -c
   # Erwartet: postgres, redis und genau diese dreizehn Dienste, kein weiterer Container des Projekts
   # Postgres und Redis laufen auf ihren bisherigen Volumes: Dokumente und Bots sind wieder da.
   # Helm: rendert ausschliesslich die neuen Werte. Jedes Deployment des Charts
   # setzt seine Replikatzahl selbst, der Upgrade hebt den Stopp aus Schritt 2 auf.
   # --reset-then-reuse-values (Helm ab 3.14) statt --reuse-values: --reuse-values nimmt die
   # Vorgaben der ALTEN Chart-Version, neue Pflichtwerte fehlen dann und das Rendern bricht ab.
   helm upgrade <release> deploy/charts/weave -n <namespace> --reset-then-reuse-values -f <neue-werte.yaml>
   for so in $(kubectl -n "$NS" get scaledobjects.keda.sh -l "app.kubernetes.io/instance=$REL" -o name 2>/dev/null); do
     kubectl -n "$NS" annotate "$so" autoscaling.keda.sh/paused-replicas-
   done
   kubectl -n <namespace> get deploy -l "$SEL" -o name | xargs -n1 kubectl -n <namespace> rollout status
   # Helm mit Redis-Persistenz: die Redis-Pruefung aus der Voraussetzung wiederholen, gleiche Erwartung
   ```

   Reconciler erst wieder einschalten, wenn ihre Quelle (Git, CI-Variablen) die
   neuen Werte enthält — sonst stellen sie die alte Konfiguration wieder her.

6. **Verteilung in jedem Replikat prüfen.** Gezählt wird jeder tatsächliche
   Container bzw. Pod einzeln, auch skalierte und per Autoscaler hinzugekommene:

   ```bash
   # Compose
   for s in weave-runtime weave-tools-backend weave-tools-mcp; do
     for c in $(docker ps -q --filter "${PF:?}" --filter "label=com.docker.compose.service=$s"); do
       for k in WEAVE_DELEGATION_SECRET WEAVE_N8N_WEBHOOK_SECRET; do
         printf '%s %s ' "$s" "$c"; docker exec "$c" python -c "$FP" "$k"
       done
     done
   done
   # Helm
   for comp in runtime tools-backend tools-mcp; do
     for p in $(kubectl -n <namespace> get pods -o name -l "app.kubernetes.io/instance=<release>,app.kubernetes.io/component=$comp"); do
       for k in WEAVE_DELEGATION_SECRET WEAVE_N8N_WEBHOOK_SECRET; do
         printf '%s ' "$p"; kubectl -n <namespace> exec "$p" -c "$comp" -- python -c "$FP" "$k"
       done
     done
   done
   kubectl -n <namespace> get deploy,rs,hpa -l "$SEL"   # je Deployment genau ein ReplicaSet, READY = gewuenscht
   ```

   Inventar und Image-Identität (für das Abnahmeprotokoll):

   ```bash
   # Compose: jeder Container ist in Schritt 5 entstanden
   docker ps -a --filter "${PF:?}" --format '{{.CreatedAt}}  {{.Label "com.docker.compose.service"}}  {{.Image}}' | sort
   for c in $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-runtime) \
            $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-tools-backend) \
            $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-tools-mcp); do
     docker image inspect -f '{{join .RepoDigests " "}}' "$(docker inspect -f '{{.Image}}' "$c")"
   done
   # Helm: Image-Digest je Pod
   kubectl -n <namespace> get pods -l "$SEL" \
     -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[*].imageID}{"\n"}{end}'
   ```

   Erwartet: Runtime zeigt beide neuen Fingerabdrücke, Tools und MCP den neuen
   Delegations-Fingerabdruck und beim Webhook-Schlüssel „(fehlt)“. Kein Prozess
   zeigt einen Fingerabdruck aus Schritt 1, und es läuft kein Container bzw.
   Pod, der in der Liste fehlt. Die Image-Digests gehören zur freigegebenen
   Version mit Schlüsseltrennung; ein anderer Digest ist ein Fehlschlag. In n8n, jedem Worker und Task-Runner: nur der
   neue Webhook-Fingerabdruck, keine Variable oder Credential mit dem
   Delegations-Fingerabdruck.
7. **Token über REST und MCP prüfen**, je Runtime-Replikat gegen jedes Tools-
   und MCP-Replikat:

   ```bash
   # Compose
   for r in $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-runtime); do
     for c in $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-tools-backend); do
       docker exec "$r" python -c "$KEYCHECK" mint | docker exec -i "$c" python -c "$KEYCHECK" rest || echo "FEHLER $c"
     done
     for c in $(docker ps -q --filter "${PF:?}" --filter label=com.docker.compose.service=weave-tools-mcp); do
       docker exec "$r" python -c "$KEYCHECK" mint | docker exec -i "$c" python -c "$KEYCHECK" mcp || echo "FEHLER $c"
     done
   done
   # Helm
   I='app.kubernetes.io/instance=<release>,app.kubernetes.io/component'
   for r in $(kubectl -n <namespace> get pods -o name -l "$I=runtime"); do
     for mode in rest:tools-backend mcp:tools-mcp; do
       for p in $(kubectl -n <namespace> get pods -o name -l "$I=${mode#*:}"); do
         kubectl -n <namespace> exec "$r" -c runtime -- python -c "$KEYCHECK" mint \
           | kubectl -n <namespace> exec -i "$p" -c "${mode#*:}" -- python -c "$KEYCHECK" "${mode%%:*}" || echo "FEHLER $p"
       done
     done
   done
   ```

   Erwartet in jeder Zeile `-> OK` und kein `FEHLER`. Ein legitim ausgestelltes
   Token (`neu`) wird angenommen. Dieselben Claims mit dem Webhook-Schlüssel
   (`webhook`) und mit einem zufälligen Testschlüssel (`fremd`) müssen abgelehnt werden. Über REST zeigt das
   HTTP 401, jedes andere Ergebnis (503, `unklar`) ist keine Abnahme. Über MCP
   kommt eine Ablehnung nur als generischer Tool-Fehler ohne Daten an
   („Error executing tool …“; mit MCP-OAuth: HTTP 401). Beides allein beweist
   keine Signaturprüfung — auch ein Fehler beim Auflösen des Umfangs endet als
   401 bzw. Tool-Fehler. Auf das Token zurückführen lässt sich die Ablehnung,
   weil `neu` mit derselben Identität im selben Lauf gegen dasselbe Replikat
   als letzte Probe angenommen wird. Läuft es vorher ab, die Serie frisch
   ausstellen und vollständig wiederholen. Den Austausch der produktiven
   Altgeneration belegen die Fingerabdrücke aus Schritt 6.
8. **Erst nach vollständiger Abnahme freigeben.** Stimmen Schritt 6 und 7 in
   jeder Zeile, jeden Flow auf den Webhook-Schlüssel und die
   v3-Prüfung mit gemeinsamem Replay-Speicher umstellen (Beispiel:
   `docs/integrations/n8n-rag-openai.workflow.json`), n8n wieder
   verbinden, Zugänge öffnen (Compose: `COMPOSE_PATH_SEPARATOR=, COMPOSE_FILE="${CF:?}"
   docker compose -p "${PROJ:?}" --env-file deploy/.env up -d --no-deps
   weave-api weave-ingest-backend`; Helm: `kubectl -n <namespace> delete
   networkpolicy schluessel-cutover-sperre`, `ingress.toolsMcp.enabled` und
   `networkPolicy.enabled` — bei mTLS auch `clientCertificates` und
   `MCP_CLIENT_CERT_TRUSTED_PROXIES` — per `helm upgrade … --reset-then-reuse-values` wieder
   einschalten), Workflows aktivieren, mit einem
   Bot-Turn prüfen. Danach Schritt 6 noch einmal ausführen, weil der
   Autoscaler inzwischen Replikate ergänzt haben kann. Weicht etwas ab, sofort
   wieder sperren (Schritt 1).

**Unterbrochen oder unklar.** Es gibt keinen gespeicherten Zwischenstand und
keine Wiederaufnahme. Die Sperre aus Schritt 1 bleibt bestehen; ein
abgebrochener Ablauf wird ab Schritt 2 vollständig wiederholt. In einer neuen
Shell vorher `umask 077` und bei Compose `PROJ`/`PF`/`CF` setzen und das Zielinventar erneut prüfen und den
Block „Prüfskript“ (`KEYCHECK`, `FP`) sowie bei Compose die Funktion `RDS` aus der
Voraussetzung erneut ausführen. Ist unklar,
welcher Wert in welcher Quelle gilt — etwa weil nur ein Teil der Quellen
umgestellt wurde —, dabei in Schritt 3 zwei frische Schlüssel erzeugen; nie
einen Wert aus einem halben Lauf weiterverwenden.

**Fehlgeschlagene Abnahme: kein Code-Rollback (Compose und Helm).** Für
diesen ersten Schnitt der Schlüsseltrennung gibt es keinen Rollback auf eine
frühere Version, weder automatisch noch von Hand. Jede
frühere Version hat einen verwundbaren Verifizierer; der Schnitt geht nur
vorwärts. Scheitert Schritt 4, 6 oder 7 oder die Prüfung nach Schritt 8:

- Der reguläre Verkehr bleibt gesperrt (Schritt 1; nach Schritt 8 sofort
  wieder sperren).
- Die Anwendung bleibt gestoppt bzw. wird nach Schritt 2 vollständig
  gestoppt (Compose: `down`, Helm: `kubectl scale`).
- Beide neuen Schlüssel bleiben gültig, solange kein Verdacht besteht, dass
  einer offengelegt wurde; Schritt 3 entfällt dann. Bei Verdacht ab Schritt 1
  mit zwei frischen Schlüsseln.
- Die Ursache wird behoben. Danach läuft der Ablauf mit der korrigierten
  Version ab Schritt 2 erneut und wird mit Schritt 6 und 7 vollständig geprüft.
- Nie wird eine Version von vor der Schlüsseltrennung oder eine frühere Version gestartet,
  nie `helm rollback` (bei `secrets.create` stellt es die alten Secret-Daten
  wieder her), nie ein alter Schlüssel, eine alte `deploy/.env`, ein
  Secret-Backup oder eine Helm-Revision von vor dem Schnitt zurückgespielt
  (falls doch: Ablauf ab Schritt 1 mit zwei frischen Schlüsseln), nie der
  Delegations-Schlüssel nach n8n kopiert.

Rollbacks künftiger regulärer Releases nach diesem Schnitt regelt dieser
Abschnitt nicht.

> Stand: Teil 1 und Teil 2 der Schlüsseltrennung sind implementiert. Die Freigabe setzt die erfolgreiche Live-Abnahme voraus.

Die Regel dahinter: Der erlaubte Umfang wird immer serverseitig aus der
Identität abgeleitet. Ein Collection-Name aus einem Tool-Argument oder einer
Modell-Ausgabe kann nur einschränken, nie erlauben. Und was ein Flow als Quelle
zurückmeldet, ist eine Behauptung — Weave prüft jede gemeldete Quelle gegen den
signierten Umfang und verwirft, was nicht passt (im Trace als `dropped_sources`).

Die Webhook-Allowlist greift **beim Zusammenstellen der Bot-Liste**, nicht beim
ersten Aufruf — und zwar für beide Quellen gleich: für die YAML-Dateien auf der
Platte wie für die in Ingest gepflegten Einträge. Weder eine
Konfigurationsdatei noch ein Administrator soll den Dienst in beliebige Netze
rufen lassen können.

n8n-Bots werden seit v0.1.0 zentral in Ingest gepflegt (Administration →
Bots): Webhook-Adresse, optionales Flow-Token, Timeout, Streaming, erlaubte
Teams und Wissensbereiche. Runtime holt die aktivierten Einträge mit
`CHAT_CONFIG_SERVICE_TOKEN` pro Anfrage und schneidet ihren Umfang weiterhin
mit den Rechten des Fragenden. Das Flow-Token liegt Fernet-verschlüsselt in
Ingest und verlässt es nur über diese interne Route.

Die Liste ist **ganz oder gar nicht**: sind `CHAT_CONFIG_BASE_URL` und
`CHAT_CONFIG_SERVICE_TOKEN` gesetzt und Ingest antwortet nicht oder liefert
Unbrauchbares, scheitert die gesamte Bot-Liste — auch die lokalen YAML-Bots.
Das ist gewollt (nie eine halb alte, halb neue Definition), heißt aber:
`/v1/bots` und jeder Chat-Turn hängen an der Erreichbarkeit von Ingest. Sind
beide Werte leer, läuft Runtime eigenständig nur mit den YAML-Bots.

### 9.1 Bots exportieren und importieren

Jeder Bot — verwaltet oder YAML-Konfigurationsbot — lässt sich in der
Administration → Bots über „Exportieren“ als Bot-Dokument herunterladen
(`<id>.bot.yaml`, Format siehe `contracts/bot-document.md`; per API
`GET /api/v1/auth/admin/bots/{id}/export?format=yaml|json`). Zwei Dinge
stehen nie in der Datei: das n8n-Bearer-Token (ersetzt durch den Platzhalter
`${WEAVE_SECRET}`) und die Freigaben an Personen und Teams. Die Datei eignet
sich damit für Versionierung, Übertragung zwischen Umgebungen und Backups —
nicht als Ersatz für `BOTS_DIR`: eine unveränderte Exportdatei dort lehnt
Runtime beim Laden ab und nennt den Platzhalter.

„Importieren“ prüft die Datei zuerst (Dry-Run) und zeigt Vorhaben
(neu anlegen, überschreiben, blockiert), Hinweise (fehlendes Secret,
nicht übernommene Felder, zurückgesetzte Freigaben) und Fehler (unbekannte
Wissensbereiche oder LLM-Endpoints, Schemafehler, fremde `schema_version`).
Erst der zweite Schritt speichert. Ein vorhandener Bot gleicher ID wird nur mit
„Bestehenden Bot überschreiben“ ersetzt; dabei bleibt sein gespeichertes
Bearer-Token erhalten, solange die Webhook-URL gleich bleibt. Nach dem Import
sind Freigaben und — bei einem neuen n8n-Bot — das Token im Bot-Editor zu
ergänzen; bis dahin können den Bot nur Besitzer und Administratoren nutzen
(sofern er nicht `permissions.public: true` mitbringt).

### 9.2 mTLS für externe MCP-Anbindungen

Externe Systeme nutzen den MCP-Server von Weave über eine **technische
Identität** (Administration › Betrieb & Sicherheit › Technische Identitäten).
Ihre Scopes entscheiden, was sie darf: `search` für Weave-Tools und
`/v1/search`/`/v1/collections` an Weave-API, `chat` für den Chat mit den
freigegebenen Bots, `documents:read`/`documents:write` für die Dokument-APIs
von Weave-Ingest (`contracts/technical-identities.md`). Pro Anbindung
ist die Authentifizierung wählbar:

| Modus | Was der Client vorlegt |
|---|---|
| Bearer (Vorgabe, alle bestehenden Anbindungen) | `Authorization: Bearer wti_…` — unverändert wie bisher |
| mTLS | nur das ausgewählte Client-Zertifikat; das Token wird nicht akzeptiert |
| Bearer + mTLS | beides: das ausgewählte Zertifikat und das Token |

Die Zertifikate liegen zentral unter Administration › Betrieb ›
Client-Zertifikate: nur das **öffentliche** Zertifikat (PEM), nie den privaten
Schlüssel — die Oberfläche lehnt ihn ab. Abgelaufene Zertifikate lassen sich
nicht hochladen; die Liste markiert ablaufende (30 Tage) und abgelaufene.
Ein Zertifikat, das noch eine Anbindung auswählt, lässt sich nicht löschen.
Widerrufen heißt: Anbindung auf ein neues Zertifikat umstellen oder
widerrufen — CRL/OCSP prüft Weave nicht. Wie bei Bearer wirkt eine Änderung
nach spätestens `TECHNICAL_IDENTITY_CACHE_SECONDS`. Nur der MCP-Server sieht
Client-Zertifikate: Anbindungen mit mTLS oder Bearer + mTLS bekommen an
Weave-API, Weave-Ingest und der REST-Oberfläche von Weave-Tools `401`.

**Wo TLS endet.** Weave-Tools spricht selbst nur HTTP. Ein Rand-Proxy (Helm:
ingress-nginx; Compose: der eigene Proxy des Betriebs) fordert beim
TLS-Handshake ein Client-Zertifikat an — optional, damit Bearer-Anbindungen
auf demselben Host weiter funktionieren — und reicht es an `weave-tools-mcp`
weiter. Weave-Tools berechnet den SHA-256-Fingerabdruck selbst, Weave-Ingest
vergleicht ihn mit dem Zertifikat der Anbindung. Den Header übernimmt
Weave-Tools **nur** von den Adressen in `MCP_CLIENT_CERT_TRUSTED_PROXIES`
(und, falls gesetzt, mit passendem `X-Weave-Proxy-Secret`); von allen anderen
verwirft es ihn. Leer (Vorgabe) heißt: mTLS-Anbindungen scheitern,
Bearer-Anbindungen laufen unverändert.

| Variable | Dienst | Bedeutung |
|---|---|---|
| `MCP_CLIENT_CERT_HEADER` | Tools MCP | Header mit dem Zertifikat. Vorgabe `ssl-client-cert` (ingress-nginx, URL-kodiertes PEM); Traefik: `x-forwarded-tls-client-cert`. Base64-DER wird ebenso verstanden |
| `MCP_CLIENT_CERT_TRUSTED_PROXIES` | Tools MCP | JSON-Liste von IPs/CIDRs des Proxys, wie `weave-tools-mcp` ihn sieht |
| `MCP_CLIENT_CERT_PROXY_SECRET` | Tools MCP (nur Compose) | Optional, mindestens 32 Zeichen. Der Proxy sendet es als `X-Weave-Proxy-Secret` |

**Der Proxy muss den Header immer überschreiben** — auch mit einem leeren
Wert, wenn der Client kein Zertifikat vorlegt. Reicht er einen vom Client
gesendeten Header durch, kann sich jeder als mTLS-Anbindung ausgeben.

**Helm.** `ingress.toolsMcp.clientCertificates.enabled=true` mit
`caSecret: <namespace>/<secret>` (ingress-nginx verlangt es auch bei
`optional_no_ca`; es kann die hochgeladenen Zertifikate oder ihre CA
enthalten). Das Chart setzt die vier `auth-tls-*`-Annotationen selbst
(`verifyClient` `optional_no_ca` oder `optional`, nie `on`) und rendert eine
NetworkPolicy, die `tools-mcp` nur noch für den Namespace des
Ingress-Controllers (`controllerNamespace`), `ingest-backend` und
`additionalFrom` öffnet. In `config.tools` gehört
`MCP_CLIENT_CERT_TRUSTED_PROXIES` mit der Pod-CIDR des Ingress-Controllers.
Ohne `tls`, `caSecret` oder diese Variable bricht das Rendern ab, ebenso
umgekehrt, wenn die Variable gesetzt ist, `clientCertificates` aber nicht.

Unter Helm gibt es kein `MCP_CLIENT_CERT_PROXY_SECRET`: allein die
NetworkPolicy hält andere Pods aus derselben Pod-CIDR davon ab, den Header
selbst zu setzen. Sie und ein CNI, das sie durchsetzt, sind daher eine
Sicherheitsvoraussetzung. Mit `networkPolicy.enabled=false` bricht das
Rendern ab, es sei denn, `clientCertificates.externalNetworkPolicy=true`
bestätigt eine gleichwertige eigene Policy.

Die `auth-tls-*`-Annotationen wirken nur am Ingress dieses Charts und nur
unter ingress-nginx. Das Rendern bricht daher auch ab, wenn
`clientCertificates` an ist, aber `ingress.toolsMcp.enabled=false` (es sei
denn, `clientCertificates.externalIngress=true` bestätigt einen eigenen
Ingress, der das Zertifikat prüft und den Header immer selbst setzt), oder
wenn `ingress.toolsMcp.className` gesetzt ist und kein ingress-nginx nennt (es
sei denn, `clientCertificates.nonNginxController=true`). Eine leere
`className` setzt voraus, dass die Default-IngressClass ingress-nginx ist.

Beim Einschalten beachten: interne Aufrufer, die `tools-mcp` bisher direkt
über den Service erreicht haben (etwa n8n mit Bearer-Token), sind danach auf
Netzwerkebene ausgesperrt, bis sie unter `additionalFrom` stehen.

**Compose.** Einen TLS-Proxy vor `weave-tools-mcp` stellen, den veröffentlichten
Port nur für ihn binden (`127.0.0.1:8008:8000` oder gar nicht veröffentlichen),
`MCP_CLIENT_CERT_TRUSTED_PROXIES` auf seine Adresse setzen und
`MCP_CLIENT_CERT_PROXY_SECRET` verwenden — über das Bridge-Gateway sehen alle
lokalen Clients dieselbe Adresse. Beispiel nginx:

```nginx
ssl_verify_client optional_no_ca;
location / {
    proxy_pass http://127.0.0.1:8008;
    proxy_set_header ssl-client-cert $ssl_client_escaped_cert;
    proxy_set_header X-Weave-Proxy-Secret "<MCP_CLIENT_CERT_PROXY_SECRET>";
}
```

`weave-tools-mcp` läuft mit `uvicorn --no-proxy-headers`, damit
`FORWARDED_ALLOW_IPS` den geprüften TCP-Peer nicht umschreiben kann. Die
REST-Spiegelung (`weave-tools-backend`) liest nie ein Zertifikat: mTLS- und
Bearer-+-mTLS-Anbindungen funktionieren nur über MCP. ADR-0002 lehnt mTLS nur
zwischen den Diensten ab; dieses mTLS endet am Rand und betrifft nur externe
Clients.

Reihenfolge beim Update: erst Ingest (Migration 0075), dann Tools. Ein altes
Tools mit neuem Ingest lässt Bearer-Anbindungen laufen und mTLS-Anbindungen
scheitern; umgekehrt scheitern nur reine Zertifikat-Aufrufe.

---

## 10. Selbsttest

```bash
# 1 — Alle Dienste erreichbar
curl -s localhost:8004/health
curl -s 'localhost:8004/health?deep=1' # auch Einbettungen und Reranker
curl -s localhost:8000/api/v1/health   # Ingest hat einen eigenen Pfad
# Knowledge, Retrieval, Runtime, Tools: kein Host-Port -- im Container fragen
for s in weave-knowledge weave-retrieval weave-runtime weave-tools-backend; do
  docker compose -f deploy/docker-compose.weave.yml exec "$s" \
    python -c "import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).read().decode())" http://localhost:8000/health
done

# 2 — Gateway erreicht die Runtime (leere Liste = Bots werden nicht geladen)
curl -s -H "Authorization: Bearer $TOKEN" localhost:8004/v1/bots

# 3 — Was darf dieser Nutzer lesen?
curl -s -H "Authorization: Bearer $TOKEN" localhost:8004/v1/collections

# 4 — Eine echte Antwort samt Trace
curl -s -X POST localhost:8004/v1/chat \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"bot_id":"general-assistant","message":"Hallo"}'
```

Der `trace` sagt, wo es klemmt: `intent: conversational` bei einer Wissensfrage
heißt, der Router hat sie nicht erkannt. `guard.reason: no_collections` heißt,
der Nutzer hat kein Team oder keine freigegebene Collection.
`retrieval.candidates: 0` bei vorhandenen Dokumenten heißt fast immer, dass die
Embedding-Einstellungen von Knowledge und Retrieval nicht zusammenpassen.

| Symptom | Wahrscheinliche Ursache |
|---|---|
| Chat antwortet `502` | `RUNTIME_API_TOKEN` weicht zwischen API und Runtime ab |
| Bot findet nie etwas | Embedding-Modell oder -Provider unterscheiden sich |
| Antworten beginnen mit `[fake-llm]` | `LLM_PROVIDER` steht noch auf `fake` |
| Dokumente erscheinen nicht im Index | Meist fehlt schlicht die Freigabe im Wissensportal — sonst weicht `WEAVE_KNOWLEDGE_WEBHOOK_SECRET` ab (Knowledge-Log zeigt 401) |
| `/v1/bots` antwortet `502`, Runtime meldet sich `degraded` | `CHAT_CONFIG_BASE_URL`/`CHAT_CONFIG_SERVICE_TOKEN` gesetzt, aber Ingest nicht erreichbar: Runtime antwortet `503`, das Gateway macht daraus `502`. Es scheitert die ganze Liste, auch die YAML-Bots |
| Ein zentral gepflegter n8n-Bot taucht nicht auf | Er ist deaktiviert, oder seine Webhook-Adresse liegt außerhalb von `N8N_ALLOWED_BASE_URLS` (Default leer = kein n8n-Bot). Die Bot-Verwaltung markiert einen aktiven Bot, den Runtime verworfen hat, mit „Nicht im Chat“; das Runtime-Log nennt ihn unter `skipping managed bot` |
| Collections bleiben leer | Registry-Sync scheitert — der Ingest-Token gehört keinem Administrator |
| Tools REST antwortet `503`, MCP meldet `service misconfigured` | REST: `TOOLS_API_TOKEN` oder `WEAVE_DELEGATION_SECRET` nicht gesetzt. MCP: `WEAVE_DELEGATION_SECRET` fehlt (Werkzeugfehler; ist MCP-OAuth an, schon HTTP `503`); mit MCP-OAuth zusätzlich `MCP_OAUTH_RESOURCE_URL` oder `TOOLS_INTROSPECTION_TOKEN` leer (dann HTTP `503`) |
| „Mit Weave anmelden" endet mit `404` | `/v1/auth/ingest/*` am Gateway: `INGEST_LOGIN_URL` oder `INGEST_API_URL` leer; `/api/v1/auth/handoff/*` in Ingest: `HANDOFF_CALLBACK_URL` leer (8.1, `weave_config.py check` meldet beides) |
| Login schlägt mit `403` fehl | Frontend-Adresse fehlt in `CORS_ORIGINS` |
| SSO-Routen (`/v1/auth/oidc/*`) antworten `404` | Nur eines von Issuer und Client-ID gesetzt — oder die Ingest-Anmeldung (8.1) ist konfiguriert, die OIDC direkt am Gateway abschaltet |

---

## 11. Deklarative Konfiguration (`weave.yaml`)

Die Abschnitte 4 und 5 oben sind von Hand erhoben — jemand hat die neun
`config.py`/`.env.example`-Dateien gelesen und in eine Tabelle übertragen.
`weave.yaml` im Repo-Wurzelverzeichnis macht diese Tabelle maschinenlesbar
und **erzeugt** daraus `deploy/.env`, statt dass sie nur Referenz für
Handarbeit bleibt: Handarbeit an der `.env`-Datei entfällt damit vollständig.

Die Datei kennt zwei Blöcke:

- **`shared`** — Werte, die mehrere Dienste **zeichengleich** brauchen: die
  Einträge aus Abschnitt 5 (Delegations-Secret, Introspection-Token,
  die Dienst-Token der Token-Matrix, Webhook-Secret, sowie Embedding-Modell und
  -Dimension als eigene Zeile), die zwei bedingten Paare
  (`EMBEDDING_API_KEY`/`EMBEDDINGS_API_TOKEN`,
  `RERANK_API_KEY`/`RERANKER_API_TOKEN`), plus die Postgres-/Redis-
  Zugangsdaten, die zwar nicht in Abschnitt 5 stehen, aber strukturell
  genauso geteilt sind. Jeder Eintrag trägt einen Kommentar, wer den Wert
  braucht und was bei Abweichung passiert — dieselbe Information wie in
  Abschnitt 5, jetzt am Wert selbst statt in einer separaten Tabelle.
- **`services`** — je Dienst dessen eigene Einstellungen (Ports, Timeouts,
  Provider-Defaults, OIDC, …).

Geheimnisse stehen **nie im Klartext** in `weave.yaml`: ein Eintrag mit
`secret: true` trägt nur den Namen einer Umgebungsvariable (`env_var:`), aus
der `render`/`check` den tatsächlichen Wert zur Laufzeit lesen. Die Datei
selbst darf bedenkenlos committet werden.

```bash
# Einmalig: jedes Pflicht-Geheimnis als Umgebungsvariable setzen (direnv,
# Passwort-Manager, `export $(cat secrets.env | xargs)`, ein CI-Secret-Store
# — wie, ist egal). Ohne einen dieser Pflichtwerte nennt `render` alle fehlenden
# Variablen auf einmal und bricht ab, statt eine Teil-Datei zu schreiben:
export WEAVE_POSTGRES_PASSWORD=... WEAVE_REDIS_PASSWORD=... \
       WEAVE_RETRIEVAL_DB_PASSWORD=... WEAVE_INGEST_DB_PASSWORD=... \
       WEAVE_KNOWLEDGE_DB_PASSWORD=... WEAVE_API_DB_PASSWORD=... \
       INTROSPECTION_SERVICE_TOKEN=... RETRIEVAL_API_TOKEN=... \
       RUNTIME_API_TOKEN=... WEAVE_KNOWLEDGE_WEBHOOK_SECRET=... \
       WEAVE_INGEST_SECRET_KEY=... WEAVE_KNOWLEDGE_INGEST_API_TOKEN=... \
       TOOLS_API_TOKEN=... TOOLS_INTROSPECTION_TOKEN=... \
       CHAT_CONFIG_SERVICE_TOKEN=... WEAVE_API_SECRET_KEY=... \
       WEAVE_API_INGEST_TOKEN=... WEAVE_RETRIEVAL_INGEST_TOKEN=... \
       WEAVE_KNOWLEDGE_ADMIN_TOKEN=... WEAVE_INGEST_RUNTIME_TOKEN=... \
       WEAVE_RUNTIME_RETRIEVAL_TOKEN=... WEAVE_TOOLS_RETRIEVAL_TOKEN=...
# Jeder Wert einzeln erzeugt: `render` lehnt denselben Wert für zwei
# verschiedene Geheimnisse ab (nennt nur Zeilen und Fingerabdruck).
# Delegations- und n8n-Webhook-Schlüssel: zwei eigene, zufällige Werte
# (je `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`, nie
# gleich, mindestens 32 Zeichen -- Abschnitt 9.0):
export WEAVE_DELEGATION_SECRET=... WEAVE_N8N_WEBHOOK_SECRET=...

python scripts/weave_config.py render
# -> schreibt deploy/.env. Jeder geteilte Wert wird genau einmal berechnet
#    und in jede betroffene Variable gespiegelt — bei zwei unterschiedlich
#    benannten Zielen (z.B. EMBEDDING_API_KEY vs. EMBEDDINGS_API_TOKEN)
#    ausdrücklich als zwei Zeilen mit demselben Wert, nie als zwei separat
#    einzutragende Werte.

python scripts/weave_config.py check
# -> prüft eine bestehende .env (Default: deploy/.env) auf genau die
#    Widersprüche aus Abschnitt 4-7:
#      - fehlende Pflichtwerte (klar benannt: welcher Dienst, welche Variable)
#      - geteilte Werte, die auseinanderlaufen (Fingerabdrücke statt
#        Klartext in der Ausgabe — sicher genug, um sie in einen Chat oder
#        ein Ticket zu kopieren)
#      - SEARCH_TOP_K > RERANKER_MAX_DOCUMENTS, sobald RERANK_PROVIDER=api
#      - eine EMBEDDING_DIMENSION, die nicht zum konfigurierten Modell passt
#      - S3 Vectors (Abschnitt 7.8): Retrieval auf s3vectors, Knowledge
#        nicht; fehlender Bucket; halbes Schlüsselpaar
#      - CORS_ORIGINS, die den lokalen FRONTEND_PORT nicht enthalten
#      - die Kette der Ingest-Anmeldung (Abschnitt 8.1)
#      - Geheimnisse unter 32 Zeichen oder mit Platzhalter, derselbe Wert
#        für zwei Geheimnisse, die Signaturschlüssel (Abschnitt 9.0)
#      - eine von `render` erzeugte .env, die nicht mehr zu weave.yaml
#        passt (Zeilen von Hand ergänzt oder weave.yaml neuer)
#    Exit-Code ungleich 0 bei jedem Befund.

python scripts/weave_config.py helm-values
# -> schreibt deploy/charts/weave/values.generated.yaml: dieselben Werte
#    für das Helm-Chart, von Geheimnissen nur die Namen (deploy/README.md).
```

`check` lässt sich mit wiederholtem `--service-env DIENST=PFAD` auch gegen
einzelne, von Hand gepflegte `.env`-Dateien richten — für den Betrieb ohne
docker compose (jeder Dienst als eigener `uvicorn`-Prozess mit seiner
eigenen `.env`, siehe die `.env.example`-Kopfzeilen der einzelnen Dienste),
wo Werte am ehesten unbemerkt auseinanderlaufen, weil jeder Prozess seine
eigene Datei liest statt derselben `deploy/.env`. Das ist Entwicklerbetrieb: Die
Signaturschlüssel prüft `check` in dieser Form nicht und sagt das in der Ausgabe
(9.0).

Tests unter `scripts/tests/` (reine Standardbibliothek + PyYAML + pytest,
keine Abhängigkeit zu einem der neun Dienste):

```bash
services/tools/.venv/bin/python -m pytest scripts/tests -q
```

### 11.1 Laufende Konfiguration in der Oberfläche

Admin → „Betrieb & Sicherheit“ → „Konfiguration“ zeigt, womit Weave Ingest
gerade tatsächlich läuft — nützlich, wenn unklar ist, ob ein Wert aus
`weave.yaml` beim Container angekommen ist:

- **Verbindungstests** für Datenbank (inklusive Migrationsstand), Redis,
  S3 (mit der laufenden Konfiguration) und das Sicherungsverzeichnis
  (`BACKUP_DIR` beschreibbar, freier Platz). Jeder Schritt mit Ergebnis,
  Fehlermeldung und Dauer.
- **S3-Verbindung testen** mit anderen Werten, ohne etwas zu speichern
  (Abschnitt 6.1).
- **Laufende Konfiguration (Umgebung):** jede Einstellung aus
  `app/core/config.py`, nach Bereichen gruppiert, mit Markierung
  „Angepasst“ (weicht vom Standard ab) oder „Standard“. Secrets (Passwörter,
  Tokens, API-Schlüssel, `SECRET_KEY`) erscheinen nur maskiert,
  `DATABASE_URL` ohne Passwort.
- **Manuelle Einstellungen:** was Administratoren in der Oberfläche
  gespeichert haben (Laufzeit-Einstellungen, Chat-Provider, Embeddings &
  Reranking, Wissensgedächtnis, Branding, VL-Verbindungen, OIDC-Anbieter).
  Verschlüsselte Schlüssel erscheinen nur als `has_…`.
- **Speicherbelegung:** Größe der Datenbank, Anzahl und Größe der Objekte in
  der Datenbank und in S3 (aus den Metadaten, ohne Bucket-Listing), unter
  PostgreSQL zusätzlich die zehn größten Tabellen.
- **Export** als `.env` (nur Werte, die vom Standard abweichen; Secrets als
  auskommentierte Zeilen ohne Wert) oder als JSON (Umgebung und manuelle
  Einstellungen). Kein Export enthält ein Secret im Klartext.

Die Seite ändert nichts: Die Konfiguration bleibt bei `weave.yaml` bzw. den
Helm-Values. Gilt nur für Weave Ingest; die anderen Dienste zeigt sie nicht.
API: `GET /api/v1/admin/config`, `GET /api/v1/admin/config/storage`, `POST /api/v1/admin/config/checks/{database|redis|s3|backup_dir}`,
`GET /api/v1/admin/config/export?format=env|json` (nur Administratoren).

## 12. Desaster-Recovery

Weave Ingest exportiert und importiert alle bestehenden Daten (Nutzer,
Wissensbereiche, Aufträge, Verbindungen samt Zugangsdaten, Dateien) in ein
einzelnes Archiv, das als Ganzes mit einer Passphrase verschlüsselt und
gegen Veränderung geschützt ist — über Admin → „Betrieb & Sicherheit“ →
„Sicherung & Wiederherstellung" (als Download oder in einen S3-Bucket) oder
gleichwertig per CLI
(`python -m app.cli backup export|import`, siehe `app/cli.py`).

**Nicht enthalten:** Chat-Unterhaltungen und Such-Statistik (Weave-API), lokale,
dateibasierte Bot-YAMLs, Modell-Caches, Redis-Inhalte (wartende Queue-Nachrichten, Ratenbegrenzung, Sperren, Replay-Schutz) und
der Wissensindex selbst. Nach einer Wiederherstellung werden alle
Veröffentlichungen, die nicht aus dem Wissensindex zurückgezogen und nicht
durch eine neuere Version überholt sind, automatisch erneut über die
bestehende Publikations-Outbox eingereiht — unabhängig davon, ob ihre
Auslieferung schon bestätigt war; zusätzlich reiht Ingest für sie eine
Metadaten-Aktualisierung (`document.metadata`, z. B. Einstufung und
Prüftermine) ein, weil Weave-Knowledge eine wiederholte Freigabe eines
Dokuments, das es schon hat, ignoriert. Die eigentliche Neuindizierung
läuft danach von selbst, sobald ein Ingest-Worker läuft (ohne laufenden
Worker bleibt sie ausstehend; der Wiederherstellungsbericht sagt das
ausdrücklich).

### Archivformat 2

Ein Archiv (`<Zeitstempel>-<ID>.weave-backup`) ist vollständig
verschlüsselt und authentisiert: Aus der Passphrase wird mit
PBKDF2-HMAC-SHA256 (600.000 Iterationen, fest) ein Schlüssel abgeleitet;
der Inhalt (eine unkomprimierte tar-Datei mit gzip-komprimierten
Tabellen) liegt in 1-MiB-Abschnitten unter AES-256-GCM (STREAM-Konstruktion,
Bibliothek `cryptography`). Jede Änderung — ein gekipptes Byte, ein
fehlender, vertauschter oder angehängter Abschnitt, ein veränderter
Archivkopf — lässt die Prüfung scheitern. Eine Wiederherstellung
entschlüsselt und prüft deshalb **zuerst das ganze Archiv** in eine private
Zwischendatei (`BACKUP_DIR/incoming`, Rechte 0600) und fasst die Datenbank
erst danach an. Ein verändertes Archiv, eine falsche Passphrase oder ein
Archiv im alten Format werden mit einer Fehlermeldung abgelehnt, ohne dass
ein Lauf angelegt oder etwas geändert wird. Die eigentliche Einspielung läuft
in einer einzigen Transaktion: Scheitert sie, bleibt der vorherige
Datenbestand unverändert. Es läuft höchstens eine Wiederherstellung
gleichzeitig (Datenbanksperre, gilt auch für die CLI und über alle Pods).
In der Oberfläche läuft zudem höchstens ein Lauf (Export, Export nach S3
oder Wiederherstellung) zugleich, und während eines Re-Ingest (Admin →
„Betrieb & Sicherheit“ → „Neu einlesen“) lehnt sie jeden Start mit `409` ab.

**Harter Schnitt:** Archive im alten Format 1 (`*.weave-backup.tar.gz`, nur
die Zugangsdaten verschlüsselt, ohne Integritätsschutz) werden nicht mehr
eingespielt. Der Code löscht oder verändert vorhandene alte Archive nicht.
Manuelle Schritte beim Update:

1. Direkt nach dem Update eine neue Sicherung im Format 2 erstellen (Download
   oder S3) und ihre Passphrase sicher ablegen.
2. Alte Archive nur so lange aufbewahren wie nötig. Ein Archiv im Format 1
   lässt sich nur noch mit dem vorherigen Release (vor diesem Update)
   wiederherstellen: eine Installation dieses Releases aufsetzen, das
   Archiv dort einspielen, die Installation aktualisieren und sofort eine
   Sicherung im Format 2 erstellen.
3. Die Passphrase muss mindestens 12 Zeichen lang sein — in der Oberfläche,
   über die API und jetzt auch in der CLI (`backup export` bricht sonst ab).
4. S3: Objekte mit der alten Endung `.weave-backup.tar.gz` unter
   `<S3_KEY_PREFIX>backups/` erscheinen nicht mehr in der Liste „Sicherungen
   in S3“ und lassen sich dort nicht mehr löschen; nicht mehr benötigte alte
   Archive von Hand (bzw. per Lifecycle-Regel) entfernen.
5. Platz für Wiederherstellungen über die Oberfläche: Während des Uploads
   liegen das gepufferte Archiv (`TMPDIR`) und die geprüfte Zwischendatei
   (kleiner als das Archiv) gleichzeitig auf dem flüchtigen Speicher des
   Pods, also bis zu 2 × `BACKUP_MAX_UPLOAD_BYTES`; danach nur noch die
   Zwischendatei. Die CLI braucht zusätzlich zur Archivdatei einmal deren
   Größe unter `BACKUP_DIR/incoming`.

### Regelmäßige Sicherung

In Admin → „Betrieb & Sicherheit“ → „Sicherung & Wiederherstellung" unter
„Sicherung erstellen“ eine Passphrase (zweimal,
mindestens 12 Zeichen) vergeben und „Sicherung erstellen" klicken. Der Browser
lädt das Archiv direkt herunter: Der Server erzeugt es während des Downloads
aus einem einheitlichen Datenbankstand und bewahrt **keine** Kopie auf — die
Liste darunter ist nur noch der Verlauf. **Die Passphrase wird
nirgends auf dem Server gespeichert** — sie getrennt vom Archiv selbst
aufbewahren (Passwort-Manager, Tresor), sonst ist das Archiv im Notfall
wertlos. Die Mindestlänge von 12 Zeichen gilt für Oberfläche, API und CLI.

Sicherung und Wiederherstellung sind nur in einer Browser-Sitzung eines
Administrators möglich (nicht mit API-Tokens). Einen Lauf starten (Export,
Export nach S3, Wiederherstellung) verlangt eine Bestätigung der Identität:

- **Konto mit lokalem Passwort:** höchstens 15 Minuten nach der Anmeldung
  und mit erneuter Eingabe dieses Passworts (Fehleingaben zählen zur
  Login-Sperre).
- **Konto ohne lokales Passwort (nur OIDC):** eine erneute Anmeldung beim
  Identitätsanbieter aus genau dieser Browser-Sitzung („Beim
  Identitätsanbieter erneut anmelden" im Sicherungs-Tab), höchstens
  5 Minuten vor dem Start. Weave fordert dazu
  `prompt=login` und `max_age=0` an und wertet den Claim `auth_time` des
  signierten ID-Tokens aus: Er muss nach dem Start dieser erneuten
  Anmeldung liegen. Ein Identitätsanbieter, der `auth_time` nicht liefert
  oder die Anforderung ignoriert und nur seine bestehende SSO-Sitzung
  wiederverwendet, wird abgelehnt (Log: `oidc re-authentication refused`);
  ein Ausweichweg existiert nicht. Solche Administratoren brauchen ein
  Konto mit lokalem Passwort oder einen Identitätsanbieter, der `max_age`
  unterstützt. Vor der Freigabe mit jedem eingesetzten Identitätsanbieter
  prüfen.

Jeder Start und jedes Ende eines Laufs, jede abgelehnte Bestätigung der
Identität sowie jedes Löschen eines Archivs in S3 steht im Anwendungslog
(Logger `app.audit`, Zeilen mit `backup_audit`: Aktion, Ergebnis, Lauf,
Benutzer-ID und -Name, Ziel). Dieses Log ist der Prüfnachweis; der Verlauf
in der Oberfläche ist nur eine Anzeige und lässt sich nicht löschen.
Verlaufseinträge, deren Ersteller eine Wiederherstellung nicht
mehr enthält, zeigen keinen Ersteller mehr (statt des importierenden
Administrators).

**Helm mit `autoscaling.ingestBackend.enabled`:** Sicherung und
Wiederherstellung laufen im ingest-backend-Pod, der sie angenommen hat. Baut
die HPA diesen Pod währenddessen ab, endet der Lauf. Die HPA darum für die
Dauer des Laufs fixieren und danach zurücksetzen. Ein `helm upgrade` des
Release oder ein GitOps-Sync setzt den Wert ebenfalls zurück: beides bis zum
Ende des Laufs unterlassen bzw. Auto-Sync anhalten. Der HPA-Name weicht bei
einem Release-Namen, der `weave` enthält, oder mit `fullnameOverride` ab;
`kubectl -n "$NS" get hpa` zeigt ihn.

```bash
NS=<namespace>; HPA=<release>-weave-ingest-backend
kubectl -n "$NS" get hpa "$HPA"          # REPLICAS = aktuelle Zahl
kubectl -n "$NS" patch hpa "$HPA" --type merge -p '{"spec":{"minReplicas":<aktuelle Zahl>}}'
# ... Sicherung oder Wiederherstellung ...
kubectl -n "$NS" patch hpa "$HPA" --type merge -p '{"spec":{"minReplicas":<Wert aus values.yaml>}}'
```

Über die Oberfläche lassen sich Archive bis `BACKUP_MAX_UPLOAD_BYTES`
(Standard 2 GiB) wiederherstellen. Größere Archive — typisch beim Umzug
zwischen Installationen — direkt im Backend-Container importieren:

```bash
kubectl cp weave.weave-backup <namespace>/<ingest-backend-pod>:/scratch/
kubectl exec -it -n <namespace> <ingest-backend-pod> -- sh -c 'read -rs WEAVE_BACKUP_PASSPHRASE && export WEAVE_BACKUP_PASSPHRASE && python -m app.cli backup import --file /scratch/weave.weave-backup --admin-username <admin>'
```

Der zweite Befehl wartet auf die Passphrase (Eingabe unsichtbar); sie landet
so weder in der Shell-Historie noch in einer Prozessliste. `--admin-username`
muss ein Administrator der Zielinstallation sein. Platzbedarf: Archiv plus
einmal dessen Größe für die geprüfte Zwischendatei; beide danach entfernen
(die Zwischendatei entfernt die CLI selbst).

### Sicherung in S3

Ist `S3_BUCKET` gesetzt (Abschnitt 6.1), lässt sich beim Erstellen statt
„Als Datei herunterladen“ auch „In S3 speichern“ wählen — unabhängig davon,
ob `OBJECT_STORAGE_BACKEND` `db` oder `s3` ist. Der Server erzeugt das
Archiv im Hintergrund und lädt es direkt als mehrteiligen Upload nach
`<S3_KEY_PREFIX>backups/<Zeitstempel>-<ID>.weave-backup`; auf dem
Pod wird nichts zwischengespeichert. Fortschritt und Ablageort
(`s3://…`) stehen im Verlauf. Es gelten dieselben S3-Einstellungen
(Endpoint, Zugangsdaten, `S3_SSE`/`S3_KMS_KEY_ID`) und Rechte wie für den
Objektspeicher. Das Archiv ist mit der Passphrase verschlüsselt und
geschützt wie ein heruntergeladenes; die Passphrase gehört auch hier nicht in
denselben Bucket.

Der Bereich „Sicherungen in S3“ listet die Archive direkt aus dem Bucket —
also auch solche einer anderen Installation mit demselben Bucket und Präfix.
Von dort lässt sich ein Archiv wiederherstellen (Passphrase, bei nicht
frischem Ziel „Vorhandene Daten überschreiben“) oder endgültig löschen.
Zum Wiederherstellen liest der Pod das Archiv aus dem Bucket, prüft es
vollständig und legt nur die geprüfte Zwischendatei in sein
Sicherungsverzeichnis (`BACKUP_DIR/incoming`); dafür gilt dieselbe Grenze
`BACKUP_MAX_UPLOAD_BYTES` wie beim Hochladen. Größere Archive mit
`aws s3 cp` holen und per CLI importieren (oben). Aufbewahrung und Löschung
alter Archive regelt am besten eine Lifecycle-Regel auf
`<S3_KEY_PREFIX>backups/`. Der Verlauf selbst lässt sich nicht löschen;
ein Archiv im Bucket entfernt nur die Liste „Sicherungen in S3“.

Der Prozess, der einen Lauf ausführt, hält dafür eine PostgreSQL-Sitzungssperre.
Wird sein Pod unterwegs beendet, endet die Sitzung und mit ihr die Sperre:
Der Lauf gilt bei der nächsten Prüfung sofort als abgebrochen und blockiert
keine neuen Läufe mehr; ein noch laufender Lauf gilt nie wegen seiner Dauer
als abgebrochen. Zwischendateien abgebrochener Wiederherstellungen entfernt
der Pod beim nächsten Start. (`BACKUP_RUN_STALE_SECONDS` gibt es nicht mehr.)

### Notfall: Neuinstallation und Wiederherstellung

1. Weave Ingest frisch installieren (leere Datenbank, leerer Speicher-Ordner).
2. Den ersten Administrator über die `BOOTSTRAP_ADMIN_*`-Variablen anlegen
   (Abschnitt 3). Das muss **nicht** dieselbe
   Person sein, die die ursprüngliche Sicherung erstellt hat.
3. Als dieser Administrator zu Admin → „Betrieb & Sicherheit“ →
   „Sicherung & Wiederherstellung" → Wiederherstellung gehen. Eine frische
   Installation wird ohne weiteres
   Zutun als solche erkannt; ist das Ziel nicht frisch (z. B. ein zweiter
   Wiederherstellungsversuch), muss „Vorhandene Daten überschreiben"
   explizit gesetzt werden.
4. Archivdatei und Passphrase angeben, Wiederherstellung starten. Liegt das
   Archiv in S3: zuerst `S3_*` der neuen Installation auf denselben Bucket
   und dasselbe Präfix setzen, dann unter „Sicherungen in S3“ beim Archiv
   „Wiederherstellung starten“.
5. Warten, bis der Bericht erscheint. Alle exportierten Nutzer (inklusive
   ehemaliger Administratoren) werden mit ihren ursprünglichen Rollen und
   Passwort-Hashes wiederhergestellt. Stimmt Benutzername oder E-Mail-Adresse
   eines exportierten Kontos mit dem gerade anmeldenden Administrator
   überein, wird genau dieses Konto zum Administrator mit dessen aktuellem
   Passwort. Stimmte dabei der Benutzername überein, funktioniert die
   Anmeldung mit den gerade benutzten Zugangsdaten also weiter; traf der
   Treffer nur auf die E-Mail-Adresse zu, bleibt der archivierte
   Benutzername bestehen und für die Anmeldung ist dieser (nicht der zuletzt
   benutzte) erforderlich. Andernfalls bleibt das neu angelegte
   Administratorkonto zusätzlich bestehen.
6. **Danach erneut anmelden.** Die Wiederherstellung ersetzt die `users`-
   Tabelle vollständig, wodurch bestehende Sitzungen ungültig werden — der
   Wiederherstellungsbericht weist ausdrücklich darauf hin.
7. Der Wissensindex baut sich anschließend automatisch neu auf, sobald ein
   Ingest-Worker läuft (kein manueller Schritt nötig) — siehe oben. Nur ein
   Stand, den Weave-Knowledge seit der Sicherung zurückgezogen oder durch eine
   neuere Version ersetzt hat, endet als „Übergabe fehlgeschlagen“: am Dokument
   „Übergabe erneut versuchen“, bis es wieder „Für KI verfügbar“ ist. Bleiben
   danach einzelne Veröffentlichungen unerwartet unausgeliefert, lässt sich
   derselbe Neuaufbau manuell über Admin → „Betrieb & Sicherheit“ → „Werkzeuge" →
   „Index-Wartung" → „Index aus Freigaben neu aufbauen" erneut anstoßen. Steht
   stattdessen der bestehende Bestand in Zweifel (z. B. nach einem
   Embedding-Wechsel während der Wiederherstellung), berechnet „Alles neu
   berechnen" unter Admin → „Bots & KI“ → „Suche & Modelle“ → „Embedding-Wechsel"
   alle Chunks und Wissenskarten neu, statt nur Freigaben erneut einzureihen
   (die Weave-Knowledge für schon vorhandene Dokumente ignoriert).

### Was im Notfall sonst nötig ist

Ist die Passphrase bekannt, sind keine weiteren Geheimnisse neu zu
vergeben — alle `*_encrypted`-Spalten (OIDC-Client-Secrets,
Import-Zugangsdaten, API-Schlüssel der Modell-Provider, Webhook-Secrets,
Bot-Auth-Token) werden mit der Passphrase entschlüsselt und unter dem neuen
`SECRET_KEY` der frischen Installation wieder verschlüsselt (sie sind im
Archiv zusätzlich zur Archivverschlüsselung mit einem eigenen, aus der
Passphrase abgeleiteten Schlüssel verschlüsselt). Ist die
Passphrase verloren, ist das Archiv nicht mehr entschlüsselbar — dann bleibt
nur, alle darin enthaltenen Zugangsdaten (siehe obige Liste) auf den
jeweiligen Gegenstellen neu auszustellen und in der frischen Installation
erneut einzutragen.

### Schlüsselwechsel Ingest-SECRET_KEY

Weave-Ingest kennt genau einen `SECRET_KEY` (ADR-0003): keine Schlüsselliste,
keine automatische Rotation, kein Umschlüsseln im laufenden Betrieb. Alle
gespeicherten Zugangsdaten sind mit daraus abgeleiteten Schlüsseln
verschlüsselt; mit einem neuen Schlüssel lassen sie sich nicht mehr lesen.
Der Wechsel ist deshalb ein geplanter, manueller Vorgang mit Ausfallzeit.

**Weg A — über eine Sicherung (empfohlen).** Befehle aus `deploy/`, Compose;
in Kubernetes dieselben Befehle per `kubectl exec` im Ingest-Backend-Pod
(Abschnitt „Regelmäßige Sicherung“); dort das Archiv vor Schritt 2 mit
`kubectl cp` aus dem Pod holen und vor Schritt 5 wieder hineinkopieren, weil
der Pod ersetzt wird:

```bash
# 1. Sicherung mit Passphrase (mindestens 12 Zeichen) -- Eingabe unsichtbar
docker compose -f docker-compose.weave.yml exec weave-ingest-backend sh -c \
  'read -rs WEAVE_BACKUP_PASSPHRASE && export WEAVE_BACKUP_PASSPHRASE && python -m app.cli backup export --out /app/backend/storage/backups/schluesselwechsel.weave-backup'
# Das Archiv liegt im Volume `backups` und übersteht das Neuerstellen des
# Containers; zusätzlich eine Kopie sicher ablegen (docker compose cp ...).
# 2. Ingest stoppen (Backend und Worker): ab hier Ausfallzeit
docker compose -f docker-compose.weave.yml stop weave-ingest-backend weave-ingest-worker weave-ingest-worker-io
# 3. Neuen Schlüssel setzen: WEAVE_INGEST_SECRET_KEY=$(openssl rand -hex 32),
#    dann `python scripts/weave_config.py render` (Abschnitt 11). Helm: den
#    Wert im Secret des Releases ersetzen.
# 4. Ingest mit dem neuen Schlüssel starten
docker compose -f docker-compose.weave.yml up -d weave-ingest-backend weave-ingest-worker weave-ingest-worker-io
# 5. Einspielen -- --force, weil das Ziel nicht frisch ist; <admin> ist ein Administrator der Installation
docker compose -f docker-compose.weave.yml exec weave-ingest-backend sh -c \
  'read -rs WEAVE_BACKUP_PASSPHRASE && export WEAVE_BACKUP_PASSPHRASE && python -m app.cli backup import --file /app/backend/storage/backups/schluesselwechsel.weave-backup --admin-username <admin> --force'
```

Die Wiederherstellung entschlüsselt die Zugangsdaten mit der Passphrase und
verschlüsselt sie unter dem neuen `SECRET_KEY`. Folgen:

- **Alle Sitzungen sind ungültig**; alle Nutzer melden sich neu an.
- **Das Ziel wird vollständig aus dem Archiv überschrieben.** Was zwischen
  Schritt 1 und Schritt 5 geändert wurde, ist verloren — deshalb Ingest
  zwischen Sicherung und Stopp nicht mehr benutzen.
- **Ausfallzeit** von Schritt 2 bis zum Ende von Schritt 5; danach baut sich
  der Wissensindex aus den Freigaben neu auf (Abschnitt
  „Notfall: Neuinstallation und Wiederherstellung“, Punkt 7).
- Das Archiv danach löschen, wenn es nicht als reguläre Sicherung bleibt.

**Weg B — ohne Sicherung.** Neuen Schlüssel setzen, Ingest neu starten und
anschließend alle gespeicherten Zugangsdaten neu eintragen. Sitzungen und
API-Tokens bleiben hier gültig (sie werden ohne `SECRET_KEY` gehasht); nur
OIDC-Anmeldungen, die während des Wechsels laufen, scheitern an ihrem
signierten Status-Cookie und müssen neu begonnen werden. Betroffen sind:

- Client-Secrets der OIDC-Verbindungen (Anmeldung),
- Zugangsdaten der Import-Quellen (z. B. Confluence),
- API-Schlüssel der VL-Verbindungen (Vision-Modelle),
- der API-Schlüssel des zentralen Chat-Providers,
- die API-Schlüssel der eigenen LLM-Zugänge der Wissensbereiche (bis dahin
  sieht kein LLM diese Bereiche; jeder Besitzer trägt seinen neu ein),
- die API-Schlüssel für Embedding und Reranker in der zentralen
  Such-Konfiguration,
- die Auth-Tokens der verwalteten n8n-Bots,
- die Secrets der Webhook-Verbindungen.

Bis sie neu eingetragen sind, schlägt jede Funktion, die einen dieser Werte
braucht, mit einem Entschlüsselungsfehler fehl.

### Statisches Dienst-Token wechseln

Jedes Ziel erwartet je Aufrufer genau einen Wert
(`contracts/technical-identities.md`, „Dienst-Token-Matrix“); es nimmt nie
alten und neuen Wert gleichzeitig an. Neuen Wert für die eine
`weave.yaml`-Variable erzeugen
(`python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`), rendern
und **Aufrufer und Ziel gemeinsam** neu erstellen, z. B. für
`WEAVE_RUNTIME_RETRIEVAL_TOKEN`:

```bash
python scripts/weave_config.py render && python scripts/weave_config.py check
docker compose -f docker-compose.weave.yml up -d weave-runtime weave-retrieval
```

Bis beide Container mit dem neuen Wert laufen, antwortet das Ziel diesem
Aufrufer kurz mit `401`. In Helm das Secret ändern und beide Deployments neu
starten (`kubectl rollout restart`). Den Wechsel nach einem Verdacht auf
mitgelesene Tokens für **alle** Zeilen der Matrix durchführen (Abschnitt 6.4).

### REDIS_PASSWORD wechseln

Ein Passwort für Redis, Ingest und Knowledge (ADR-0001). Neuen Wert in der
Umgebungsvariable `WEAVE_REDIS_PASSWORD` setzen (der Eintrag
`REDIS_PASSWORD` in `weave.yaml` nennt nur sie, Abschnitt 11), rendern und
Redis samt allen Verbrauchern zusammen neu erstellen:

```bash
python scripts/weave_config.py render && python scripts/weave_config.py check
docker compose -f docker-compose.weave.yml up -d redis weave-ingest-backend weave-ingest-worker weave-ingest-worker-io weave-knowledge weave-knowledge-worker weave-knowledge-worker-background
```

Der Redis-Inhalt (Volume `redisdata`) bleibt erhalten. Bis alle Verbraucher
neu gestartet sind, scheitern deren Redis-Zugriffe (Aufträge, Ratenbegrenzung)
kurz mit Authentifizierungsfehlern. Helm: das Redis-Secret ändern und Redis
sowie alle Ingest- und Knowledge-Deployments neu starten.

---

## 13. Skalierung im Cluster (Helm)

Diese Chart-Version ist für **neue Installationen**: Es gibt kein
gemeinsames Dateivolume mehr (die früheren Werte `persistence.*` und das
PVC `ingest-storage` entfallen). Originale, Ergebnisse und Bilder liegen in
PostgreSQL oder S3 (Abschnitt 6.1); jeder Pod hat nur ein flüchtiges
`/scratch` (`emptyDir`).

| Stellschraube | Wirkung |
|---|---|
| `ingestWorker` | OCR-Pool, bedient die Queues `weave.ingest.ocr` und `weave.ingest.ocr.interactive` (P3-20). Mit `modelCache.enabled` lädt der initContainer `model-warmup` (`modelWarmup`, P3-23) vor dem Worker die Modelle des Standardprofils (oder `modelWarmup.profiles`) samt der kleineren Profile für einen erneuten Versuch in den Cache herunter; geladen wird die Pipeline weiter je Auftrag. Ein Fehler (auch ein unbekannter Profilname) steht als ERROR in dessen Log; der Pod startet nur mit `modelWarmup.required: true` nicht. Ohne Warmup bezahlte der erste Auftrag jedes neuen Pods den Download. In Compose einmalig: `docker compose -f docker-compose.weave.yml run --rm weave-ingest-worker python -m app.workers.model_warmup`. `scratch.sizeLimit` ≈ Concurrency × 3 × Uploadgröße + 1 GiB. `terminationGracePeriodSeconds` ab Werk leer = automatisch: 1830 s bei RollingUpdate (wirksames Celery-Hard-Limit plus 30 s, ein laufender Auftrag endet selbst), 120 s bei Recreate (Modell-Cache auf ReadWriteOnce, der ganze Pool stoppt auf einmal). Eine Zahl gewinnt. Drainende Pods behalten ihre Ressourcen (auch GPUs): ohne freie Kapazität bleiben neue Pods `Pending`, der Rollout läuft dann Pod für Pod und dauert ein Vielfaches; `helm upgrade --timeout` (Standard 5 min) bzw. Argo-/Flux-Fristen anpassen oder eine kürzere Zahl setzen. |
| `knowledgeWorker.terminationGracePeriodSeconds` | 300 s Warm-Shutdown, Pflichtwert; laufende Indexierungen samt Embedding-Backoff enden selbst. Compose: `stop_grace_period: 300s`. |
| `knowledgeWorkerBackground` | Eigener Pool für `reindex_all` und `build_memory` auf `weave.knowledge.background` (P3-11), 1 Replik, Concurrency `config.knowledge.KNOWLEDGE_BACKGROUND_WORKER_CONCURRENCY` (Vorgabe 1), `terminationGracePeriodSeconds` 120, Recreate, ohne Autoscaling, mit `safe-to-evict: "false"` und `karpenter.sh/do-not-disrupt: "true"` (beide per `null` unter `knowledgeWorkerBackground.podAnnotations` entfernbar). Keine Frist deckt einen stundenlangen Lauf: Ein abgebrochenes `reindex_all` wird nach dem `visibility_timeout` (7200 s) erneut zugestellt und übernimmt seinen Lauf; ein Build läuft mit dem nächsten Claim neu. `enabled: false` lässt `knowledgeWorker` beide Queues abarbeiten (wie vor P3-11). Compose: `weave-knowledge-worker-background`, `stop_grace_period: 120s`; der Dienst muss mitgestartet werden. |
| `runtime`, `api`, `retrieval`, `chat`: `terminationGracePeriodSeconds`, `preStopSleepSeconds` | Abschalten im Chat-Pfad. Ab Werk runtime 210/10, api 240/10, retrieval 30/5, chat 240/10 (Frist/Pause in Sekunden). Vor SIGTERM hält `preStop` (`sleep`) den Pod erreichbar, bis Endpoints und Ingress ihn ausgetragen haben; danach nimmt uvicorn bzw. Next.js nichts Neues mehr an und lässt laufende Antworten samt Chat-Streams zu Ende laufen. Die Pause zählt in die Frist und muss kleiner sein (sonst bricht das Rendern ab); 0 schaltet sie ab. 210 s decken einen Agenten-Turn (Recherche bis 120 s, Endantwort, Vorschläge 12 s); die api wartet mindestens so lange wie die runtime, von der sie streamt. n8n-Bots mit längerem `timeout_seconds` werden beim Rollout weiter abgebrochen. Prüfen mit dem p99 von `trace.timings_ms.total_ms` der Assistenten-Antworten der letzten 14 Tage (Tabelle `messages` in `weave_api`, `role = 'ASSISTANT'`): p99 plus runtime-Pause muss unter der runtime-Frist liegen (ab Werk p99 unter 200 s), und p99 plus etwa 15 s für den Titel plus api-Pause unter der api-Frist; sonst die Fristen anheben. Mit `strategy: Recreate` bei der runtime (`botsPersistence` ohne `ReadWriteMany`) entfällt deren Pause, und ein Upgrade hält den Chat an, bis laufende Turns enden. Ob Next.js unter `npm run start` offene Streams bei SIGTERM sauber abwartet, ist noch nicht im Cluster geprüft. Compose: `stop_grace_period` runtime 210 s, api 240 s, retrieval 30 s (ohne Pause; das Chat-Frontend gibt es nur im Helm-Pfad). Rollouts und Scale-in dieser Dienste dauern entsprechend länger. |
| `ingestWorkerIo` | Alles andere (Importe, Webhooks, Freigaben, Tick-Ketten samt Reaper) auf `weave.ingest.default`, `concurrency` 4, `terminationGracePeriodSeconds` 360. Es gelten dieselben Celery-Zeitlimits wie im OCR-Pool (25/30 min). Ein Import-Chunk endet nach `IMPORT_CHUNK_PAGES` Seiten (Standard 25) oder, an der nächsten Seitengrenze, nach `IMPORT_CHUNK_BUDGET_SECONDS` (Standard 300 s, höchstens 40 % des Soft-Limits, mindestens eine Seite) und gibt an eine Fortsetzung ab (Log `chunk time budget reached`). Bei API-Quellen zählt die Auflistung der Datensätze in dasselbe Budget. Ein Chunk belegt seinen Platz also höchstens etwa Budget plus eine Seite (eine Seite mit vielen langsamen Anhängen kann länger dauern); so lange wartet im schlechtesten Fall auch ein fälliger Tick, wenn alle vier Plätze belegt sind. Bei einem Rollout oder Herunterskalieren können die Ticks zusätzlich ruhen, bis der drainende Pod seinen letzten Chunk beendet hat (höchstens die Grace). Wer kürzere Tick-Verspätung braucht, senkt das Budget (`config.ingest.IMPORT_CHUNK_BUDGET_SECONDS`) und passt die Grace an (Budget plus 60 s). |
| `<workload>.resources` | Ab Werk hat jeder Pod CPU- und Speicher-Requests (Startwerte, siehe unten), die Nicht-OCR-Dienste außer `ingestWorkerIo`, `retrieval` und Postgres zusätzlich ein Speicherlimit. Ein CPU-Limit setzt das Chart nie. |
| `global.requireResources` | `true`: das Rendern bricht ab, sobald ein ausgerollter Pod (auch MCP, gebündelter Redis/Postgres, CNPG-Cluster samt Barman-Cloud-Sidecar `postgresql.cnpg.barmanCloudPlugin.sidecarResources`, `db-bootstrap`) kein `requests.cpu`, `requests.memory` oder `limits.memory` hat, und nennt den Pfad in `values.yaml`. Ab Werk `false`; mit den Vorgaben schlägt die Prüfung bei `ingestWorker.resources.limits.memory` an, weil das OCR-Speicherlimit erst nach einer Messung festgelegt wird. |
| `autoscaling.<workload>` | HPA nach CPU, ab Werk überall aus. Die HPA misst gegen `resources.requests.cpu`; ab Werk ist der Wert überall gesetzt. Fehlt er bei eingeschalteter HPA, bricht das Rendern ab und nennt das Feld (bei `toolsMcp`: `toolsBackend.mcp.resources.requests.cpu`); KEDA braucht ihn nicht. OCR-Pool mit `engine: hpa`: `ingestWorker.resources.limits.cpu` ist Pflicht, sonst bricht das Rendern ab — ohne Limit nutzt ein Auftrag mehrere Kerne, und die HPA skaliert schon für einen einzigen Auftrag mehrere Repliken hoch. Mit `limits.cpu` gleich `requests.cpu` hält ein Auftrag höchstens 2 Repliken. Empfohlen ist die OCR-HPA nach CPU erst, wenn die Modelle im initContainer laden (P3-23); bis dahin zählt sie das Laden beim Start als Last. |
| `autoscaling.<workload>.behavior` | Wie schnell HPA bzw. KEDA auf- und abbauen. Vorgaben: Worker (`ingestWorker`, `ingestWorkerIo`, `knowledgeWorker`) bauen erst nach 600 s niedriger Last ab, höchstens 1 Pod je 120 s — ein abgebauter Pod läuft noch bis zu seiner Grace-Frist aus. HTTP-Dienste nach 300 s, 1 Pod je 60 s. Aufbau überall höchstens 4 Pods je 30 s. Einzelne Schlüssel wie `stabilizationWindowSeconds` überschreiben die Vorgabe; `policies` ist eine Liste und wird als Ganzes ersetzt, jeder Eintrag braucht dann `type`, `value` und `periodSeconds`. `null` entfernt den Block (dann gelten die Kubernetes-Vorgaben: Abbau bis 100 % je 15 s nach 300 s). Das KEDA-`ScaledObject` übernimmt denselben Block; der alte Schlüssel `autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds` (Vorgabe jetzt `null`) überschreibt nur noch das Abbaufenster, wenn er gesetzt ist. |
| Welcher Pool wie skaliert | HTTP-Dienste (`ingestBackend`, `ingestFrontend`, `knowledge`, `retrieval`, `runtime`, `api`, `toolsBackend`, `toolsMcp`, `chat`): HPA nach CPU. `ingestBackend`: ein Abbau beendet laufende Sicherungen und Wiederherstellungen im Pod, siehe §„Regelmäßige Sicherung“. OCR-Pool: `engine: keda` oder feste Repliken; `engine: hpa` nur mit `limits.cpu` und erst nach P3-23. `ingestWorkerIo` und `knowledgeWorker`: feste Repliken — ihre Aufträge warten überwiegend auf Netz und Datenbank, die CPU zeigt die Warteschlange kaum; eine HPA ist möglich, skaliert aber spät. |
| `autoscaling.ingestWorker.engine: keda` | KEDA statt HPA für den OCR-Pool: skaliert nach der Summe aus wartenden (Redis, Queues `weave.ingest.ocr` und `weave.ingest.ocr.interactive`) und laufenden (PostgreSQL, alle `RUNNING`-Jobs) Aufträgen, je `keda.jobsPerReplica` eine Replik (`scalingModifiers`, Formel `waiting + interactive + running`). Beispiel: 2 laufende und 3 wartende Aufträge ergeben 5 Repliken, begrenzt durch `maxReplicas`. Ist Redis oder die Datenbank nicht erreichbar, hält KEDA die aktuelle Replikenzahl. Das hält nur die Replikenzahl; welcher Pod beim Abbau endet, wählt Kubernetes. Setzt den KEDA-Operator ab 2.14 voraus; ohne die API bricht das Rendern ab. 2.12 und 2.13 zählen eine ausgefallene Quelle als 0 und bauen dann unter laufenden Aufträgen ab. Vor 2.12 bricht Helm 4 mit `unknown field "spec.advanced.scalingModifiers"` ab, Helm 3 verwirft das Feld mit einer Warnung, und KEDA nimmt den größten der drei Werte. |
| `autoscaling.toolsMcp` | HPA für den MCP-Server; er läuft zustandslos, jede Replik beantwortet jeden Aufruf. |
| `replicas` bei Autoscaling | Solange eine HPA (oder KEDA) einen Workload skaliert, steht `replicas` nicht im Deployment; `<workload>.replicas` gilt nur ohne Autoscaling. Sonst setzte jedes `helm upgrade` bzw. jeder GitOps-Sync die Zahl der HPA zurück. Beim ersten Anlegen startet Kubernetes mit 1 Replik, die HPA hebt auf `minReplicas`. **Einmal auf 1 Replik:** Entfernt Helm das Feld aus einem laufenden Deployment, fällt es auf 1 Replik, bis die HPA nachzieht (nächster Abgleich etwa 15 s auf `minReplicas`, darüber nach Messung) — mit Helm 3 bzw. einem mit Helm 3 installierten Release immer, mit Helm 4 (serverseitiges Apply) nur, solange die HPA das Feld noch nicht übernommen hat. Das passiert beim Einschalten von `autoscaling.<workload>.enabled` für einen laufenden Dienst mit mehreren Repliken und, seit P2-09, beim ersten Upgrade für api, chat, runtime, tools-backend und tools-mcp (die bis dahin `minReplicas` als Startwert schrieben; mit Helm 3 setzte das jedes Upgrade die Zahl der HPA zurück, mit Helm 4 brach das Upgrade mit einem Konflikt auf `.spec.replicas` ab). In einer lastarmen Zeit ausrollen; `minReplicas` in Höhe der aktuellen Zahl verkürzt den Einbruch nur. |
| `<workload>.dbPool` | Verbindungen je Prozess. |
| `ingestWorker`, `ingestWorkerIo` | Beide Pools sind Pflicht, solange `ingestBackend` läuft; das Rendern bricht sonst ab (die Queue des fehlenden Pools hätte keinen Konsumenten). |
| Geteilte Volumes | `embeddings.persistence`, `reranker.persistence`, `runtime.botsPersistence` und `ingestWorker.modelCache.persistence` hängen alle Repliken an dasselbe PVC. Ist mehr als eine Replik möglich (`replicas` > 1, mit Autoscaling `maxReplicas` > 1), müssen ihre `accessModes` `ReadWriteMany` nennen, sonst bricht das Rendern ab. `ReadOnlyMany` zählt nur mit `existingClaim` (ein vorbefüllter Claim: die Dienste schreiben sonst in ihr Volume). Bei `existingClaim` beschreiben die `accessModes` den fremden Claim; das Chart prüft, was dort steht. Ausweg für einen Knoten (Einzelknoten, Affinity): `<pfad>.sameNodeReplicas: true`. Ein vom Chart angelegtes PVC lässt seine `accessModes` nicht ändern (Kubernetes lehnt das ab): für `ReadWriteMany` ein neues PVC anlegen und als `existingClaim` eintragen (Bots vorher umkopieren) oder das alte löschen, damit das Chart es neu anlegt (Modelle werden neu geladen). Ohne `ReadWriteMany` laufen diese Deployments mit `strategy: Recreate`; bei `runtime` heißt das einen Chat-Ausfall je Upgrade, bis laufende Turns geendet haben (höchstens `runtime.terminationGracePeriodSeconds`, 210 s) und der neue Pod bereit ist (die runtime lässt dann die `preStop`-Pause weg). |
| `postgresql.maxConnections` | Standard 270 (vorher 200); im Modus `bundled`/`cnpg` am Server gesetzt, bei `external` nur geprüft — dort muss `max_connections` am Server mindestens so hoch sein. Eine Änderung startet Postgres neu: `bundled` mit kurzem Ausfall, `cnpg` Instanz für Instanz, den Primary nach `primaryUpdateMethod` (Vorgabe `restart`, also ebenfalls kurz weg; `switchover` braucht `instances` > 1). |

**Ressourcen ab Werk.** Die Werte sind Startwerte, keine Messung; sie
werden nach einer Woche Betrieb anhand von p95-CPU und Speicher-Maximum je
Container nachgezogen.

| Workload | Requests CPU / Speicher | Speicherlimit |
|---|---|---|
| `ingestBackend` | 250m / 512Mi | 2Gi |
| `ingestWorker` (OCR) | 1 / 2Gi | offen bis zur Messung |
| `ingestWorkerIo` | 100m / 512Mi | — |
| `ingestFrontend` | 50m / 128Mi | 256Mi |
| `knowledge` | 200m / 384Mi | 1Gi |
| `knowledgeWorker` | 250m / 768Mi | 1536Mi |
| `knowledgeWorkerBackground` | 250m / 768Mi | 1536Mi |
| `retrieval` | 250m / 256Mi | — |
| `runtime` | 250m / 384Mi | 1Gi |
| `api` | 200m / 384Mi | 1Gi |
| `toolsBackend`, `toolsBackend.mcp`, `chat` | je 100m / 256Mi | 512Mi |
| `embeddings` | 1 / 1Gi | 2560Mi |
| `reranker` | 2 / 1536Mi | 2560Mi |
| `redis.bundled` | 100m / 256Mi | 1Gi |
| `postgresql.bundled`, `postgresql.cnpg` | 500m / 1Gi (konservativ; produktiv ≥ 4 vCPU / 8 GiB einplanen) | — |
| `dbBootstrap` (Job) | 50m / 64Mi | 256Mi |

**Speicher und Modellladen je OCR-Auftrag.** Jeder Auftrag, der fertig
wird oder im Worker-Kindprozess mit einem Fehler endet, trägt
`execution.worker_memory`: `rss_mb` (Speicher
des Worker-Kindprozesses am Ende, aus `/proc`), `rss_peak_mb` (Spitze des
Kindprozesses seit seinem Start, `ru_maxrss`, derselbe Wert, den Celerys
`--max-memory-per-child` vergleicht), `tasks_in_child` (alle Tasks des
Kindprozesses, gezählt wie bei `--max-tasks-per-child`) und
`ocr_jobs_in_child` (davon Konvertierungen). Die Spitze umfasst alle
bisherigen Aufträge des Kindprozesses; die eines einzelnen Auftrags zeigen
nur Zeilen mit `ocr_jobs_in_child = 1`. Ein Auftrag, dessen Kindprozess
getötet wurde (`worker_died`, OOM, hartes Zeitlimit), kann nichts mehr
melden: Gerade die schwersten Aufträge fehlen deshalb in der Stichprobe.
Ihre Zahl je Profil zeigt `attempts[].cause` (Abschnitt „Rollout ist kein
Absturz“) und gehört neben jede Speicherauswertung. Fertige Aufträge auf
PP-Structure oder PaddleOCR-VL tragen zusätzlich `execution.pipeline_load`
(`pipeline`, `cache_hit`, `load_seconds`); PP-Structure wird bisher für
jeden Auftrag neu gebaut. Spitze, Ladezeit und Dauer je Profil, Aufträge
der letzten 7 Tage:

```sql
-- Ingest-Datenbank
SELECT processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS auftraege,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p95_mb,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p99_mb,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric)
         FILTER (WHERE (processing_info->'execution'->'worker_memory'->>'ocr_jobs_in_child')::int = 1) AS rss_peak_p95_erster_auftrag_mb,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->'pipeline_load'->>'load_seconds')::numeric)
         FILTER (WHERE processing_info->'execution'->'pipeline_load'->>'cache_hit' = 'false') AS laden_p50_s,
       count(*) FILTER (WHERE processing_info->'execution'->'pipeline_load'->>'cache_hit' = 'false') AS ladevorgaenge,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p50_s
FROM jobs
WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
  AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days'
  AND processing_info->'execution' ? 'worker_memory'
GROUP BY 1 ORDER BY 1;
```

Die Ladezeit stammt nur aus fertigen Aufträgen; ihr Anteil an der Dauer ist
`laden_p50_s / dauer_p50_s`, `ladevorgaenge` zählt die Aufträge, die die
Pipeline neu gebaut haben (die Stichprobe für M1).

Ob der Speicher mit den Aufträgen eines Kindprozesses wächst, zeigt
`rss_mb` gemittelt je `ocr_jobs_in_child` (jedes Kind beginnt bei 1). Dafür
nur einen reinen OCR-Pool messen: Ein Worker, der auch
`weave.ingest.default` bedient (Compose von `services/ingest` und die
Entwicklungsumgebung), zählt in `tasks_in_child` die Ticks mit und
recycelt seine Kinder nach wenigen Minuten. Die Werte bestimmen später das
OCR-Speicherlimit und die Recycling-Grenzen; bis dahin gelten die
Startwerte oben.

**Migration `0079_worker_log_job_id`.** Die Spalte `job_id` der
Worker-Logs. Startet ein neuer Worker, bevor das Ingest-Backend migriert
hat, schreibt er seine Logzeilen weiter, nur ohne `job_id` (eine Zeile aus
einem Auftrag versucht es dazu einmal erneut). Zeilen von vor der Migration
haben keine `job_id`; der Filter `?job_id=` findet sie nicht.

Summe der Requests mit den Vorgaben (je eine Replik, gebündelter Postgres
und Redis, samt `knowledgeWorkerBackground`, ohne den kurzlebigen
`db-bootstrap`): **3,7 CPU und 8 GiB**; mit `embeddings` und `reranker`
6,7 CPU und 10,5 GiB. Jede weitere Replik
kommt mit ihren Requests hinzu. Ein Knoten, der das nicht frei hat, lässt
Pods auf `Pending` stehen. Ein Speicherlimit beendet den Container beim
Überschreiten (`OOMKilled`); `ingestBackend` braucht beim Restore aus einer
Sicherung mehr als im Normalbetrieb.

Die Threads der Modelldienste gehören im Cluster auf den CPU-Request; die
Vorgaben aus `weave.yaml` tun das nicht. `config.embeddings.EMBEDDINGS_THREADS: 1`
(Vorgabe 0 = `os.cpu_count()`, im Pod die CPUs des Knotens) und
`config.reranker.RERANKER_THREADS: 2` (Vorgabe 4; 0 hieße dort ein Thread)
setzen.

Eigene Werte überschreiben die Vorgaben nicht ganz: Helm **verschmilzt**
Maps. Wer z. B. nur `api.resources.requests.cpu: 500m` setzt, behält
`requests.memory` und `limits.memory` der Vorgabe. Einen Schlüssel entfernt
nur `null`, etwa `api.resources.limits.memory: null` oder
`ingestBackend.resources: null` für den ganzen Block.

**Beim Upgrade:** Wer bisher nur `limits` gesetzt hat (Kubernetes übernahm
sie dann als Requests), bekommt jetzt die Vorgabe-Requests dazu. Liegen sie
über dem eigenen Limit, lehnt der API-Server den Pod ab. Das Chart prüft das
schon beim Rendern und nennt den Pfad, etwa
`reranker.resources.requests.cpu ist groesser als reranker.resources.limits.cpu`.
Abhilfe: eigene `requests` setzen oder `<pfad>.requests.<cpu|memory>: null`.

**Concurrency oder Repliken.** Mehr Durchsatz gibt es auf zwei Wegen; welcher passt, hängt am Pool:

- **OCR-Pool (`ingestWorker`):** Concurrency 1 je Pod (`INGEST_WORKER_CONCURRENCY`). Jeder Kindprozess lädt seine eigenen Modelle und rechnet CPU-gebunden; ein zweites Kind verdoppelt den Speicher und teilt sich dieselben Kerne. Mehr Durchsatz kommt über Repliken (`replicas`, HPA oder KEDA). Kinder werden nach `CELERY_MAX_TASKS_PER_CHILD` (5) Aufträgen ersetzt, um Speicher aus den OCR-Bibliotheken freizugeben.
- **IO-Pool (`ingestWorkerIo`):** I/O-gebunden, deshalb zuerst `concurrency` erhöhen (Standard 4), Repliken vor allem für Ausfallsicherheit. Die Ticks (Publikation, Reaper, Abgleich) laufen über eine Redis-Sperre genau einmal; mehr Repliken beschleunigen sie nicht und verdoppeln sie nicht. Kinder werden erst nach `ingestWorkerIo.maxTasksPerChild` (100) Aufträgen ersetzt; der Pool lädt keine Modelle, und mit dem OCR-Wert 5 hätte allein der 30-s-Tick jedes Kind alle paar Minuten samt DB-Pool neu aufgebaut. Im IO-Pool gewinnt dieser Schlüssel über `config.ingest.CELERY_MAX_TASKS_PER_CHILD`; mit `null` gilt dort wieder der gemeinsame Wert. Ab Werk hat der IO-Pool kein Speicherlimit, ein Leck wächst also, bis der Kindprozess ersetzt wird. Nachkontrolle nach einem Tag: wächst der Speicher je Pod um mehr als 20 %, den Wert auf 50 senken oder `ingestWorkerIo.resources.limits.memory` setzen.
- **Beides kostet Verbindungen:** Je Pod öffnet ein Ingest-Worker Concurrency × (`dbPool.size` + `dbPool.maxOverflow` + 1) + 1 Verbindungen (siehe Verbindungsbudget unten). Concurrency 4 statt 2 Repliken mit 2 spart nur die eine Verbindung des Hauptprozesses.

Beim Rendern rechnet das Chart das **Verbindungsbudget** nach: Summe über
alle Datenbank-Workloads aus maximaler Replikenzahl × Verbindungen je Pod
plus `postgresql.reservedConnections`. Liegt die Summe über
`postgresql.maxConnections`, bricht `helm template`/`helm upgrade` ab und
nennt die gezählten Workloads, aber keine Werte.

Dazu kommt die **Überlappung drainender Worker-Pods**: Ein Pod im Zustand
`Terminating` hält seine Verbindungen bis zum Ende der Grace-Frist, zählt
aber nicht mehr zu den Repliken seines Deployments. Für jeden Worker-Pool
mit einer Frist über 120 s (OCR 1830 s, IO 360 s, knowledge-worker 300 s)
rechnet das Chart deshalb zusätzlich:

- bei RollingUpdate: alle Repliken noch einmal (alte und neue Pods laufen
  nebeneinander),
- bei Recreate mit Autoscaling: ebenfalls alle Repliken. Die HPA baut ab
  Werk zwar nur 1 Pod je 120 s ab, bei einer Frist über 120 s drainen aber
  trotzdem mehrere Pods gleichzeitig, und mit eigenem `behavior` (oder
  `behavior: null`: bis zu 100 % je 15 s) kann sie alle Pods über
  `minReplicas` auf einmal abbauen und innerhalb der Frist wieder aufbauen,
- bei Recreate ohne Autoscaling: nichts.

Nicht gezählt werden Knotenabbau und Eviction: Der Ersatz-Pod startet dort
sofort, während der alte noch draint. Das muss die Reserve auffangen.

Deshalb laufen `ingestWorkerIo` und `knowledgeWorker` ab Werk mit
`strategyType: Recreate`, und die Vorgaben sind
`autoscaling.ingestWorker.maxReplicas: 4` und
`autoscaling.knowledgeWorker.maxReplicas: 2`. Ein Upgrade pausiert ihre
Queues für das Drainen (bis zur Frist) plus den Start des neuen Pods samt
Image-Pull; Ticks, Reaper und Zustellungen ruhen so lange, und
`helm upgrade --wait` wartet entsprechend (`--timeout` mindestens 10 min).
Mit allen Autoscalern an zählt die Prüfung 199 von 270 Verbindungen (196
plus 3 für den Hintergrund-Pool von Weave-Knowledge). Mehr
Repliken erfordern ein höheres `maxConnections` (etwa 5–10 MB RAM je
Verbindung am Datenbankserver), beim OCR-Pool eine Frist bis 120 s oder
Recreate über einen Modell-Cache auf ReadWriteOnce, oder einen Pooler. Jede
weitere OCR-Replik kostet 8 (4 je Pod, doppelt wegen der Überlappung). Ist
nur das OCR-Autoscaling an, passen bis zu 26 OCR-Repliken in 270.

Nicht im Budget: Die Surge-Pods der HTTP-Dienste (Backend, Knowledge,
Retrieval, API; RollingUpdate mit 25 % `maxSurge`) bei einem Upgrade. Sind
alle Autoscaler gleichzeitig am Maximum, braucht ein Upgrade dafür etwa 25
Verbindungen mehr, als die 4 übrigen. Ebenfalls nicht gezählt: drainende
api-Pods. Seit P2-11 läuft ein alter api-Pod nach dem Austausch bis zu
240 s weiter, damit Chat-Turns enden; bei einem Rollout mit 3 Repliken
halten die alten Pods so bis zu 15 Verbindungen (3 × 5) zusätzlich, bis zu
vier Minuten lang. Retrieval (30 s) liegt unter der Schwelle von 120 s, die
die Reserve deckt. Mit beidem liegt die echte Spitze bei rund 229
Verbindungen (196 + 15 + rund 18 für Backend, Knowledge und Retrieval; der
Surge der api steckt in ihren drainenden Pods). Dafür steht die Vorgabe bei
270 statt 200; den Puffer verbraucht, wer `maxReplicas` erhöht, ohne dass
die Prüfung anschlägt.

Mehrere Repliken von Backend, Knowledge und API dürfen gleichzeitig starten:
Alembic nimmt vor dem Migrieren eine Advisory-Sperre, die übrigen warten.
Mehrere Ingest-Worker sind sicher, weil jeder Auftrag ein Übernahme-Token
mit Heartbeat trägt. Findet der Heartbeat das Token nicht mehr (Auftrag
gelöscht, eine Vergleichsvariante abgebrochen, von einem anderen Worker
übernommen), bricht die Verarbeitung vor der nächsten VL-Seite, dem
nächsten PDF-Abschnitt, dem nächsten Abschnitt einer Transkript-Aufbereitung
oder in einer VL-Wiederholungspause ab, ohne etwas zu schreiben. Der Worker
ist damit einen Heartbeat (bis 30 s) plus die laufende Seite bzw. den
laufenden Abschnitt später frei. Ein PaddleOCR-VL-Lauf und Formate ohne
Seiten- oder Abschnittsschleife laufen zu Ende; geprüft wird dort nur vor
dem Start. Ein Datenbankfehler im Heartbeat bricht nichts ab. Bei einem RollingUpdate darf ein laufender OCR-Auftrag
im Warm-Shutdown zu Ende laufen (Frist ab Werk 1830 s, über dem
Celery-Hard-Limit). Rollouts und Scale-in dauern dadurch bis zu 30,5 min
länger; so lange halten die drainenden Pods auch ihre DB-Verbindungen.
Gekappt wird die Frist bei Recreate (120 s), bei Eviction unter Knotendruck
und bei Spot-Preemption, und vom Cluster-Autoscaler beim Knotenabbau
(`--max-graceful-termination-sec`, Standard 600 s), wenn jemand die
Annotationen gegen den Knotenabbau entfernt hat (siehe „Node-Drains und
Spot“ unten). Ein OCR-Auftrag, der
dann nicht fertig ist, wird hart beendet. Der Reaper stellt ihn neu ein, sobald sein
letzter Heartbeat (alle 30 s, auch während der Frist) älter als
`JOB_STALE_SECONDS` (120 s) ist. Er läuft beim Worker-Start und mit dem
Publikations-Tick (alle `PUBLICATION_TICK_SECONDS`, 30 s, im I/O-Pool), also
erst etwa 1,5 bis 2,5 Minuten nach dem harten Beenden (bei Recreate etwa 3,5
bis 4,5 Minuten nach dem Stopp-Signal, nach einer Kappung durch den
Cluster-Autoscaler bei 600 s entsprechend später). Der Auftrag beginnt
dann von vorn (keine Zwischenstände), mit dem Profil aus seinen
Einstellungen; ein VL-Auftrag (`vl:<id>`) läuft also wieder über
`openai_vision` mit seiner VL-Verbindung. Der vierte Verlust in Folge
(`JOB_MAX_RECOVERIES` = 3) beendet ihn als `failed`. Auf den schweren Profilen
`ppocrv6_medium` und `ppocrv6_small` (auch `_structurev3`) endet er schon nach
zwei Verlusten als `failed`, mit dem Hinweis, es mit einem kleineren Profil
erneut zu versuchen. Beide Meldungen nennen die letzte Verlustursache, etwa
`worker_died (SIGKILL)`.

Erreicht ein Auftrag das harte Celery-Limit (`CELERY_TASK_TIME_LIMIT_SECONDS`,
1800 s), setzt der Celery-Hauptprozess ihn sofort auf `failed`
(`failure_kind: hard_time_limit`) und beendet danach den Kindprozess, statt
den Auftrag dem Reaper zu überlassen; er würde nur wieder am Limit enden.
Der Kindprozess läuft in diesem Moment noch; dass er nichts mehr schreibt,
sichert allein das entzogene Claim-Token. Stirbt ein Kindprozess anders
(OOM-Killer, `kill -9`, Absturz), vermerkt der Worker den Versuch als
verloren mit `worker_died` und dem Signal; neu eingestellt wird der Auftrag
wie bisher über den Reaper (oder eine erneut zugestellte Nachricht), und der
Verlust zählt gegen `JOB_MAX_RECOVERIES`. Beides schreibt der Hauptprozess
über eine eigene, kurzlebige Verbindung in einem Thread, auf den er höchstens
5 s wartet; Verbindungsaufbau, Statements und TCP sind dabei ebenso begrenzt
wie die Logzeilen, die der Log-Spiegel aus dem Hauptprozess in die Datenbank
schreibt. Geschrieben wird nur, solange der Auftrag noch zu genau diesem
Versuch gehört.

**Warteschlangen im Systemstatus.** Unter **Administration → Systemstatus**
steht im Abschnitt „Warteschlangen“ für jede Broker-Queue, wie viele
Nachrichten warten und wie lange die älteste schon wartet (P4-05); die
Ingest-Queues liest das Ingest-Backend selbst aus Redis-DB 0, die
Knowledge-Queues meldet Weave-Knowledge über `GET /workers` (DB 1). Darunter
stehen die laufenden Aufträge (`RUNNING`) und wie viele davon seit
`JOB_STALE_SECONDS` kein Lebenszeichen mehr senden; beide Zahlen fehlen,
wenn die Datenbank nicht erreichbar ist oder die Zählung scheitert (Warnung
`running job count failed` im Backend-Log). Dieselben Werte liefert `GET
/api/v1/auth/admin/system-status` unter `queues` und `jobs`, mit
`?refresh=true` ohne den 15-s-Cache. Gegenprobe auf der Kommandozeile:

```bash
QLEN='for q in weave.ingest.ocr.interactive weave.ingest.ocr weave.ingest.default; do
  printf "%s " "$q"; REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -n 0 LLEN "$q"; done
for q in weave.knowledge.index weave.knowledge.background; do
  printf "%s " "$q"; REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -n 1 LLEN "$q"; done'
# Helm (gebündeltes Redis):
kubectl -n <namespace> exec "$(kubectl -n <namespace> get pods -o name \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=redis | head -n1)" -- sh -c "$QLEN"
# Compose:
docker compose -f deploy/docker-compose.weave.yml exec redis sh -c "$QLEN"
```

Gezählt wird nur, was noch in der Queue liegt. Was ein Worker abgeholt hat,
auch eine mit `countdown` vorgemerkte Nachricht, die er bis zur Fälligkeit
hält, fehlt. Das Alter ist das des älteren Stempels an den beiden Enden der
Queue: vorn die nächste Nachricht, hinten die zuletzt eingereihte. Dorthin
legt Kombu auch eine Nachricht zurück, deren Worker-Kind verloren ging; nach
abgelaufenem Visibility-Timeout kommt sie dagegen nach vorn. Beide behalten
ihren Stempel und bringen die Zeit ihres früheren Versuchs mit. Eine ältere
Nachricht in der Mitte zählt erst, wenn sie ein Ende erreicht. Ein
`task.retry()` wird neu veröffentlicht und zählt ab dem Retry, eine
`countdown`-Nachricht, die noch in der Queue liegt, ab dem Absenden. Ein
hohes Alter bei kleiner Tiefe ist deshalb meist eine erneut zugestellte
Nachricht. Ohne Stempel (von einem Release vor P3-01 eingereiht) bleibt das
Alter leer. Ist Redis nicht lesbar, stehen die Ingest-Queues auf
„unbekannt“; fehlen die Knowledge-Zeilen ganz, hat Weave-Knowledge auf `GET
/workers` keine Queues gemeldet (Zeile „Indexierungs-Worker“ oben, oder ein
Knowledge-Release vor P4-05). Wachsen Tiefe und Alter der OCR-Queues, fehlen
OCR-Repliken; wächst `weave.ingest.default`, ist der IO-Pool ausgelastet
(Ticks und Zustellungen verspäten sich dann ebenso).

**Verlorene Nachrichten.** Geht die Celery-Nachricht eines eingereihten
Auftrags verloren (Redis ohne Persistenz neu gestartet, ein Versand nach
dem Commit gescheitert), bleibt der Auftrag `PENDING`, ohne dass ihn ein
Worker sieht. Der PENDING-Sweep im Publikations-Tick schickt ihn neu ab,
wenn die Queue `weave.ingest.ocr` leer ist und der Auftrag seit 10 Minuten
wartet, in jedem Fall nach 2 Stunden (auch wenn Redis die Länge nicht
liefert). Jeder neue Versand startet die Wartezeit neu. Erfasst werden nur
Aufträge, deren Nachricht verschickt wurde (`execution.status` `queued` oder
`requeued`) oder die auf eine Migration warten (`waiting_for_schema`);
Collection-Uploads ohne Start, die auf einen Start von Hand warten, bleiben
liegen. Ein Collection-Upload mit Startprofil, dessen Versand scheiterte
(`start_error`), startet so später von selbst. Aufträge aus der Zeit vor
diesem Release tragen die Markierung nur, wenn sie schon einmal neu
eingereiht wurden (Reaper, Neustart, Re-Ingest); frisch hochgeladene brauchen
weiter `restart-pending`. Achtung: `restart-pending` schickt jeden
`PENDING`-Auftrag ab, auch Collection-Uploads, die auf einen Start von Hand
warten; sie laufen dann mit dem Standardprofil. Ein doppelter Versand ist
harmlos: der Claim macht ihn zum No-op. Der Sweep läuft in der Tick-Kette;
hat ein Redis-Neustart sie mitgenommen, startet der Watchdog sie neu
(„Selbstheilung der Tick-Ketten“).

**Selbstheilung der Tick-Ketten.** Fünf Ketten reihen sich selbst neu ein:
`publication_tick` (mit Reaper, PENDING-Sweep, Webhook-Abgleich und
Auto-Release-Sweep), `confluence_refresh_tick`, `session_cleanup_tick`,
`document_review_tick` und `change_notification_tick`. Keine Kette wartet
länger als den halben `visibility_timeout` (ab Werk 15 Minuten) auf ihren
nächsten Tick: Redis gibt eine Nachricht, die länger wartet, ein weiteres Mal
aus, obwohl ein Worker sie noch hält. Ketten mit längerem Intervall
(Prüf-Erinnerungen 1 h, Session-Bereinigung 24 h) ticken deshalb alle
15 Minuten und tragen in der Nachricht, wann ihre Arbeit fällig ist; die
Ticks dazwischen reichen nur das Lock weiter. Jede Kette hält in Redis ein
Lock (`worker:…:tick-lock`, TTL drei Takte, mindestens 60 s: Publikation
90 s, alle anderen ab Werk 15 bzw. 45 Minuten), das jeder Tick verlängert.
Beim Neueinreihen übergibt der Tick das Lock atomar an ein neues Token, das
nur sein Nachfolger trägt; dieser trägt auch das alte (als Nachrichten-Header,
die Nachricht selbst hat wie bisher ein Argument) und vollendet die
Übergabe, falls der Tick vorher abbricht. Eine Kopie eines Ticks, die
trotzdem noch auftaucht (ein Worker ging mit reservierten Ticks verloren,
ein Tick wartete auf einen freien Platz länger als der Timeout), tritt
zurück, wenn sie nach der Übergabe startet; läuft sie gleichzeitig mit dem
Original, erledigt sie die (idempotente) Arbeit ein zweites Mal, aber nur
eine Kette läuft weiter. Vorher vervielfachten sich die beiden langen Ketten
mit jeder Runde. Eine vom Watchdog oder beim Worker-Start neu gestartete
Kette erledigt ihre Arbeit sofort und zählt das Intervall ab dann. Während
eines Rollouts mit alten und neuen I/O-Workern zugleich (nur bei
`ingestWorkerIo.strategyType: RollingUpdate`; Vorgabe ist Recreate)
verstehen beide Versionen die Nachrichten, die alten Worker bringen aber
ihren alten Fehler mit, bis sie weg sind.

Der Hauptprozess jedes Ingest-Workers prüft alle 120 s alle fünf Locks in
einem Roundtrip (Timeouts 2 s, höchstens 5 s im Hauptprozess) und schickt
für jede Kette ohne Lock einen Tick ohne Token ab, wie beim Worker-Start,
über eine eigene Broker-Verbindung mit denselben Timeouts. Läuft die Kette
noch, tritt der zusätzliche Tick zurück; von mehreren gewinnt genau einer
das Lock. Nach einem Redis-Neustart ohne Persistenz oder einem gelöschten
Lock laufen alle Ketten so binnen etwa 2 bis 4 Minuten wieder, ohne
Worker-Neustart; das Log meldet `tick watchdog: no live lock, kickstarted`.
Dieselbe Meldung kommt, wenn ein Publikations-Tick später läuft als sein
Lock gilt (etwa bei gestauter Default-Queue); der zusätzliche Tick tritt
dann zurück. Ist eine Kette sonst verloren (ihr letzter Tick ließ sich nicht
einreihen, Log `SH-01: … chain ended`), startet der Watchdog sie spätestens
nach Ablauf ihres Locks plus 2 Minuten neu. Weave-Knowledge hat für seine
Tick-Kette (`collection_sync_tick`, Berechtigungs-Spiegel, Redrives,
Gedächtnis-Planung) denselben Watchdog: Jeder knowledge-worker prüft alle
120 s ihr Lock (TTL 180 s) und startet eine verlorene Kette neu, Log `tick
watchdog: no live collection-sync lock, kickstarted the chain`. Ohne ihn
käme die Kette erst nach dem Visibility-Timeout (mindestens 2 h) zurück, und
Weave-Retrieval antwortete nach 15 min veraltetem Spiegel mit 503. Findet ein
Kickstart das Lock noch belegt, tritt er zurück; der Watchdog übernimmt nach
Ablauf des Locks (früher schickte der Kickstart sich dafür einmal selbst
erneut).

**Verpasste automatische Freigaben.** Ein Import mit `auto_release` gibt
seine Dokumente direkt nach dem Ende des Laufs frei, einen nachlaufenden
Anhang direkt nach dessen Verarbeitung. Geht der Worker genau dazwischen
verloren, holt der Publikations-Tick das nach: höchstens alle 5 Minuten
(über alle Replikas, Redis-Schlüssel
`worker:portal-publication:auto-release-sweep`) gibt er bis zu 20 Dokumente
abgeschlossener `auto_release`-Läufe frei, deren Freigabe 5 Minuten bis
1 Stunde überfällig ist. Die Uhr ist das Ende des Laufs, bei einem
nachlaufenden Anhang das Ende seiner Verarbeitung
(`execution.finished_at`); spätere Änderungen am Dokument (Prüfer-Aktionen,
KI-Analyse) zählen nicht. Ältere bleiben in der Prüfung. Gar nicht erst
erfasst wird, was eine Freigabe ohnehin ablehnt: erzwungene Re-Importe,
von einem Prüfer übersprungene oder geparkte Dokumente, Qualitätsstufe C,
eine sperrende Qualitätsprüfung, zurückgezogene Dokumente und Dokumente
mit neuerer Version. Ebenso nie erfasst werden Versionen, deren Vorgänger
zum selben Lauf gehört (Portal-Bearbeitungen, Re-Ingest-Versionen). Für den
Rest gelten alle Prüfungen der manuellen Freigabe; was trotzdem abgelehnt
wird, versucht der Sweep in diesem Fenster nur einmal (Redis-Schlüssel
`worker:portal-publication:auto-release-refused`). Scheitert eine Freigabe
dagegen an einem unerwarteten Fehler (Datenbank, Objektspeicher), versucht
er sie in den nächsten Sweeps erneut, höchstens dreimal (Zähler in
`worker:portal-publication:auto-release-errors`). Ein aus einem
Profilvergleich übernommenes Ergebnis hatte nie eine automatische Freigabe
und bleibt in der Prüfung. Das Log meldet jede
nachgeholte Freigabe mit Auftrag und Lauf (`auto-release sweep released
job`) und warnt, wenn mehr als 20 auf einmal überfällig sind; der Rest
folgt mit den nächsten Durchläufen.

**Rollout ist kein Absturz.** Bekommt ein OCR-Worker SIGTERM (Rollout,
Scale-in, Drain, Eviction), markiert sein Hauptprozess die Aufträge, die er
noch bearbeitet, mit `jobs.drained_at`. Wird ein solcher Auftrag vor dem
Ende der Frist nicht fertig, stellt der Reaper ihn neu ein, ohne
`recovery_count` zu erhöhen; der Versuch steht als `lost`/`drained` in
`attempts`, und der nächste Claim löscht die Markierung. Ein schweres
Profil, das zweimal per Upgrade abgebrochen wurde, endet also nicht mit dem
Hinweis auf ein kleineres Profil. Erst mehr als 2 × `JOB_MAX_RECOVERIES` (mindestens 2)
(ab Werk 6) solcher Abbrüche in Folge beenden einen Auftrag als `failed`;
Abbrüche aus früheren Läufen (vor einem Neustart oder einem Ergebnis) zählen
nicht. Markiert wird nur, was noch zum Versuch dieses Workers gehört. Stirbt
der Kindprozess während der Frist allein (`worker_died`), zählt das als
Absturz. Grenzen: Beendet ein OOM den ganzen Container während der Frist
(cgroup v2 mit Speicherlimit), zählt das als drainend; eine
Spot-Preemption ohne SIGTERM oder ein Cold Shutdown bleibt ein Verlust. Die
Spalte kommt mit der Migration `0078_job_drained_at`. Die Reihenfolge ist
streng: erst das Ingest-Backend migrieren, dann neue Worker starten. Ein
neuer Worker vor der Migration scheitert an jeder Abfrage auf `jobs`;
Importläufe, die er in dieser Zeit anfasst, enden dauerhaft als
fehlgeschlagen, Webhook- und Aktualitätsaufgaben scheitern bis zur
Migration.

Grenzen: Nur der Prefork-Pool kennt Zeitlimits und Kindprozesse. Mit
`CELERY_WORKER_POOL=solo` (GPU-Overlay in Compose, GPU-Beispiel im Chart)
greift weder das weiche noch das harte Limit, und ein hängender Auftrag
bleibt `running`, bis jemand den Worker neu startet. Auf Kubernetes mit
cgroup v2 beendet ein OOM bei gesetztem Speicherlimit den ganzen Container,
Hauptprozess eingeschlossen; dann steht kein `worker_died` in den Versuchen,
sondern später `heartbeat_stale`, und der Grund steht nur am Pod
(`lastState.terminated.reason: OOMKilled`). `worker_died (SIGKILL)` für ein
OOM gibt es in Compose/Docker, unter cgroup v1 oder mit dem Kubelet-Schalter
`singleProcessOOMKill: true`.

Jeder Versuch steht in `processing_info.attempts` des Jobs (höchstens
`max(10, 2 × JOB_MAX_RECOVERIES + 2)`, ab Werk zehn; ältere fallen heraus): Pod- bzw. Container-Name (`host`), die ersten
acht Zeichen des Claim-Tokens, Queue, Veröffentlichung der Nachricht
(`queued_at`), Start, Ende und `outcome` (`running`, `finished`,
`fallback`, `failed`, `stopped`, `lost`). Ein verlorener Versuch nennt die
Ursache: `heartbeat_stale` (Reaper), `reclaimed` (eine erneut zugestellte
Nachricht hat den Job übernommen), `worker_died` (Kindprozess gestorben,
mit `signal`), `hard_time_limit` (beendet den Job) oder `admin_requeue`
(Neustart von Hand, `restart-pending`, Re-Ingest). Eine erneut zugestellte Nachricht
(`redelivered: true`) hat kein `queued_at`, weil ihre Wartezeit den
vorigen Versuch enthielte. `execution.recoveries` am Ende eines Jobs zählt
die Worker-Verluste in Folge, die gegen `JOB_MAX_RECOVERIES` laufen
(`heartbeat_stale`, `reclaimed`, `worker_died`); ein Neueinreihen von Hand
zählt nicht,
das zeigt nur `attempts`. Alle, die den Job sehen dürfen, sehen auch die
Pod-Namen. Während eines Rollouts kann `reclaimed` auch heißen, dass ein
Reaper oder eine API des alten Release den Job neu eingereiht hat; das
Ende des Versuchs ist dann der Zeitpunkt der Übernahme. API und I/O-Worker
deshalb vor dem OCR-Pool aktualisieren.

**Node-Drains und Spot.** Freiwillige Evictions (`kubectl drain`,
Knotenupdates, Cluster-Autoscaler, Karpenter) und unfreiwillige (Knotendruck,
Spot) behandelt das Chart unterschiedlich:

- **PodDisruptionBudgets** (`podDisruptionBudgets.enabled`, ab Werk an): Jeder
  Workload, der mehr als eine Replik haben kann (mit Autoscaling
  `autoscaling.<workload>.maxReplicas`, sonst `<workload>.replicas`),
  bekommt ein PDB mit `maxUnavailable: 1`. Ein Drain räumt dann einen
  bereiten Pod nach dem anderen; der nächste geht erst, wenn der Ersatz
  bereit ist. Bei gerade einer Replik blockiert das PDB nichts.
  `unhealthyPodEvictionPolicy: AlwaysAllow` (Kubernetes ab 1.27): nicht
  bereite Pods — etwa weil die Datenbank gerade umzieht — halten keinen
  Drain auf. Kein PDB bekommen Repliken auf einem gemeinsamen
  ReadWriteOnce-Volume (`sameNodeReplicas` bei embeddings, reranker,
  runtime-Bots, OCR-Modell-Cache): Der Ersatz eines geräumten Pods könnte
  das Volume nicht anhängen, der Drain hinge. Gilt auch für
  `toolsBackend.mcp`, `embeddings` und `reranker`; Postgres mit CNPG bringt
  eigene PDBs mit. Wer die Release-Rolle selbst verwaltet, braucht dafür
  Rechte auf `poddisruptionbudgets` (API `policy/v1`).
- **OCR-Pods gegen Konsolidierung:** `ingestWorker.podAnnotations` trägt ab
  Werk `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` und
  `karpenter.sh/do-not-disrupt: "true"`. Cluster-Autoscaler und Karpenter
  räumen einen Knoten mit OCR-Pod dann nicht, um Knoten einzusparen; ein
  Auftrag mitten in der OCR läuft weiter. Kosten: Solche Knoten bleiben
  stehen, auch mit einem untätigen `minReplicas`-Pod. Karpenter lässt sie
  auch bei Drift stehen. Bei Expiration (ebenso Interruption und Node Auto
  Repair) sperrt und räumt Karpenter den Knoten trotzdem, beendet ihn aber
  erst, wenn der OCR-Pod weg ist — bei einem untätigen Pod nie, solange
  der NodePool keine `terminationGracePeriod` hat; dort eine setzen (etwa
  1 h, länger als die OCR-Frist von 1830 s). Die Vorgaben gewinnen gegen
  `global.podAnnotations`; einzelne Annotationen entfernt ein `null` unter
  `ingestWorker.podAnnotations`, etwa
  `ingestWorker.podAnnotations."karpenter.sh/do-not-disrupt": null`.
  Der IO-Pool trägt sie nicht; seine Aufträge sind kurz oder setzen fort.
- **Nicht geschützt:** Eviction unter Knotendruck und Spot-Preemption. Dort
  gilt die Frist des Knotens bzw. Anbieters (Spot oft 30 s bis 2 min), und
  der Reaper stellt abgebrochene Aufträge neu ein (siehe oben). Ein PDB
  wirkt auch nicht auf Rollouts; die steuert `strategyType`.

Ein Auftrag, der das Celery-Soft-Limit (Vorgabe 1500 s) überschreitet, endet
als `failed` mit `execution.failure_kind` = `soft_time_limit` und einer
Meldung, die das Limit in Sekunden nennt. Das gilt auch für PDF und XLS(X)
und für Anhänge einer `.eml`. Der pypdf- bzw. Tabellen-Fallback (`engine`
`pypdf-fallback`/`spreadsheet-fallback`, `used_fallback: true`) greift nur
noch, wenn PaddleOCR fehlt oder die OCR-Erkennung scheitert, etwa bei PDFs
über 1000 Seiten, sowie für Tabellen unter einem VL-Profil. Jeder Fallback
schreibt eine WARNING mit Datei, Profil und Grund ins Worker-Log
(`/admin/verarbeitung` → Worker-Logs).

Scheitert bei einem PDF unter einem VL-Profil (VL-Verbindung oder
`openai_vision`) der Endpunkt oder fehlt die VL-Konfiguration, fällt es nicht
mehr auf pypdf zurück; PDFs über 1000 Seiten und nicht lesbare PDFs weiterhin
schon. Jede Seite ist eine Anfrage mit höchstens 120 s Laufzeit.
HTTP 429, 502, 503, 504 und Netzwerkfehler wiederholt der Worker je Seite
zweimal, einen Timeout einmal, weil der Endpunkt die Seite schon abgerechnet
haben kann. Die Wartezeit folgt `Retry-After` (höchstens 30 s), sonst 5 s,
dann 10 s. Scheitert eine Seite danach weiter, endet der Auftrag als `failed`
mit `failure_kind` = `vl_extraction`. In `execution` stehen dann
`vl_pages_done`, `vl_pages_total` und `vl_failed_page`. Bezahlte Seiten vor
dem Fehler sind verloren, der Auftrag beginnt bei einem Neustart von vorn.
Eine Seite kann so bis zu etwa 7 Minuten brauchen (3 × 120 s plus
Wartezeiten). Das Soft-Limit gilt für den ganzen Auftrag; stoppt es ein
VL-PDF, stehen dieselben Seitenzähler neben `failure_kind` =
`soft_time_limit`.

Damit es dazu selten kommt, misst der Worker jede VL-Seite (Rendern, Anfrage,
Wartezeiten) und rechnet ab der dritten Seite nach jeder Seite hoch: bisherige
Zeit plus die restlichen Seiten mit dem Median der letzten drei Seitenzeiten.
Eine einzelne langsame Seite (kaltes Modell, eine `Retry-After`-Pause) stoppt
so kein gesundes Dokument. Liegt die Hochrechnung über 80 % des Soft-Limits
(Vorgabe 1500 s, also 1200 s), stoppt der Auftrag sofort als `failed` mit
`failure_kind` = `vl_time_budget`; die Meldung nennt die Hochrechnung. Eine
Wiederholung, die vor 95 % des Soft-Limits nicht mehr fertig würde, unterbleibt
und stoppt den Auftrag ebenso. Es gibt keine feste Seitengrenze: Das
Budget wächst mit dem Soft-Limit (`CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` am
Worker; in `weave.yaml` und im Weave-Chart ist das kein deklarierter
Schalter, nur im Altchart `worker.celery.taskSoftTimeLimitSeconds`). Jeder fertige
VL-Auftrag trägt `vl_timing` (`pages`, `seconds_total`, `seconds_max`) in
`execution`; daraus lässt sich die Seitenzeit je Verbindung messen. Das
Budget gilt je Dokument: Mehrere große VL-PDFs als Anhänge einer `.eml` teilen
sich das Soft-Limit des Auftrags ohne gemeinsame Hochrechnung.

Confluence-Import-Runs starten ebenfalls von selbst neu: Ein Run, dessen
Worker starb oder dessen Fortsetzungs-Nachricht verloren ging, gilt nach
`IMPORT_STALE_RUN_SECONDS` (Standard 600 s) ohne Heartbeat als verloren; der
Reaper — beim Worker-Start und alle `PUBLICATION_TICK_SECONDS` (30 s) —
sendet seine Nachricht erneut, und der Worker setzt ihn an der gespeicherten
Frontier fort, statt ihn auf `failed` zu setzen. Vorübergehende
Confluence-Fehler (HTTP 429/5xx, Netzwerk) werden mit exponentiellem Backoff
(60 s bis 10 min) wiederholt, sowohl beim Chunk-Start als auch pro Seite
(eine Seite wandert dabei bis zu dreimal ans Ende der Frontier).
`IMPORT_MAX_RECOVERIES` (Standard 5) begrenzt je Run die aufeinanderfolgenden
Worker-Verluste (gezählt, wenn ein Chunk tatsächlich per Lease-Reclaim
wiederaufgenommen wird, nicht pro Nachstellung — ein Run, der nur hinter
einem Queue-Stau wartet, bleibt unberührt) und die Backoff-Versuche;
darüber hinaus endet der Run mit einer entsprechenden Meldung samt letztem
Fehler, bei einzelnen Seiten zählt nur die Seite als fehlgeschlagen. Ein hängender Run zählt weiterhin gegen das Limit aktiver Runs eines
Nutzers, bis der Reaper ihn fortsetzt oder er abgebrochen wird.

Nutzer-Webhooks (`webhook_deliveries`) holen sich verlorene Nachrichten
ebenfalls zurück. Ein Worker beansprucht eine Zustellung mit einer Lease von
120 s; eine zweite Nachricht für dieselbe Zeile tut in dieser Zeit nichts,
und ein beim Senden hart beendeter Worker gibt die Zeile mit dem Ablauf der
Lease frei. Der Publikations-Tick sendet eine `pending`-Zeile ohne Lease neu,
wenn ihr fälliger Zeitpunkt (der geplante Retry, bei einer nie versuchten
Zeile die Anlage) mehr als 180 s zurückliegt, je Zeile höchstens einmal pro
180 s. Eine verlorene Zustellung geht also etwa 3,5 Minuten nach ihrem
fälligen Zeitpunkt erneut hinaus, solange die Tick-Kette läuft. Die Kette ist
selbst eine Nachricht im Broker: Verliert Redis seine Daten (Neustart ohne
Persistenz), startet der Watchdog sie binnen etwa 2 bis 4 Minuten neu
(„Selbstheilung der Tick-Ketten“); ein Worker-Neustart ist nicht nötig. Ein Fehler beim Einreihen gibt bei
`POST /webhooks/send` trotzdem `201`; die Zeile wartet auf den Abgleich.
Zeilen, die länger als 24 h `pending` sind, enden als `failed` mit
`expired: queue message lost` und zählen nicht mehr gegen
`WEBHOOK_MAX_PENDING_DELIVERIES_PER_USER`. Lease, Wartezeit und Höchstalter
sind Code-Vorgaben (`WEBHOOK_DELIVERY_LEASE_SECONDS`,
`WEBHOOK_RECONCILE_GRACE_SECONDS`, `WEBHOOK_PENDING_MAX_AGE_SECONDS` am
Worker), in `weave.yaml` nicht deklariert. Mit `WEBHOOKS_ENABLED=false` ruht
der Abgleich. Die Zustellung bleibt at-least-once: Ein Empfänger kann ein
Event doppelt sehen. Zur Überwachung:
`SELECT count(*) FROM webhook_deliveries WHERE status = 'pending' AND
updated_at < now() - interval '15 minutes'` bleibt 0, solange Worker die
Zustellungen abarbeiten; der Abgleich selbst ändert `updated_at` nicht.
Die Zustellungszeile entsteht im selben Commit wie der Abschluss (Job
`finished`/`failed`, Import-Lauf `finished`, Prüferinnerung als gesendet
markiert) und wird erst danach eingereiht. Stirbt der Worker dazwischen oder
lehnt der Broker ab, bleibt eine `pending`-Zeile für den Abgleich; ein
abgeschlossener Job ohne Zustellungszeile kommt nicht mehr vor. Ist
`WEBHOOK_MAX_PENDING_DELIVERIES_PER_USER` erreicht, entsteht eine Zeile mit
Status `failed` und `pending-delivery cap reached`, die nicht gesendet wird.
Migration `0077_webhook_delivery_lease` muss laufen, bevor die neuen Worker
Zustellungen anlegen. Solange die Datenbank hinter der Migration des Workers
liegt, lässt der Worker das Event aus (Warnung `skipping the delivery until
the backend has migrated` im Worker-Log); Job und Import-Lauf enden normal.
Prüferinnerungen (`document.review_due`) bleiben in dieser Zeit offen und
gehen mit dem ersten Tick nach der Migration hinaus. Wird eine Verbindung
gelöscht, während ein Worker gerade einen Job abschließt, wartet das Löschen
auf diesen Commit, statt den Abschluss scheitern zu lassen.

### 13.1 Messen ohne Monitoring-Stack

Weave bringt keinen Monitoring-Stack mit. Was die Entscheidungen über
Ressourcen, Repliken und Topologie braucht, steht trotzdem in den
Datenbanken und Logs: Ingest schreibt jeden Versuch eines Auftrags nach
`processing_info.attempts` und das Ergebnis nach `processing_info.execution`,
Weave-API speichert zu jeder Antwort den Trace der Runtime, Embeddings und
Reranker loggen Warte- und Rechenzeit je Anfrage. Dieser Abschnitt sammelt
je Messung eine lauffähige Abfrage oder einen Befehl und die Schwelle, ab
der etwas zu tun ist. Steht eine Änderung aus dem Umsetzungsplan dahinter
(`docs/plan-aufgaben-pods.md`, Phase 5), nennt die Schwelle sie: Eine solche
Änderung wird erst gebaut, wenn ihre Schwelle gemessen überschritten ist.
Die übrigen Schwellen sind Richtwerte für den Betrieb.

Alle Abfragen zählen nur echte Arbeit: Profilvergleiche und Testläufe
(`jobs.benchmark_run_id`) bleiben draußen. Was Weave-Ingest auf seiner
eigenen Datenbank rechnen kann, misst es auch selbst: unter
**Administration → Benchmark → Gates** steht jedes Gate mit Urteil, Werten
und Zeitpunkt der letzten Messung, mit „Messen“ je Gate und „Alle messen“;
Gates, die Ingest nicht erreicht, nennen den Absatz hier mit ihrem Befehl.
Die Wartezeit der IO- und knowledge-Queue (P5-08) sammelt die Seite selbst
als Stichproben aus dem Systemstatus, eine Stunde lang alle 30 s, solange
der Tab offen und sichtbar ist; ein verdeckter Tab wird vom Browser
gebremst, der Lauf meldet die Lücken. Dieselben Daten
liefert `GET /api/v1/admin/gates`, `POST /api/v1/admin/gates/<id>/measure`
misst eines jetzt (nur Administratoren).
Die Messung läuft nur lesend, jede ihrer
Abfragen endet nach `GATE_MEASURE_STATEMENT_TIMEOUT_MS` (10 s), und es läuft
immer nur eine zugleich; auf großen Installationen kann sie deshalb mit
`timeout` enden, dann die Abfrage hier auf der Replik ausführen. Die
Schwellen gelten für die Werte, wie die Abfragen sie gerundet liefern. Ein
Test hält den Text der Abfragen mit diesem Kapitel (§13) gleich.

**Wo die Abfragen laufen.** Jede Abfrage nennt ihre Datenbank:
`weave_ingest`, `weave_api` oder `weave_knowledge`.

```bash
# Compose
docker compose -f deploy/docker-compose.weave.yml exec postgres psql -U weave -d weave_ingest
# Helm mit CloudNativePG: Abfragen auf Tabellen lieber auf einer Replik ...
kubectl -n <namespace> get pods -l cnpg.io/cluster=<cluster>,cnpg.io/instanceRole=replica
kubectl -n <namespace> exec -it <replik-pod> -- psql -d weave_ingest
# ... alles mit pg_stat_activity auf dem Primary: eine Replik sieht nur ihre eigenen Sitzungen
kubectl -n <namespace> get pods -l cnpg.io/cluster=<cluster>,cnpg.io/instanceRole=primary
```

Die JSON-Felder sind nicht indiziert. Der Zeitfilter jeder Abfrage begrenzt
das Ergebnis, nicht den Scan: Auf großen Tabellen läuft sie deshalb auf der
Replik (CNPG-Service `<cluster>-ro`) und außerhalb der Hauptlast. Abfragen
über `attempts` filtern auf die Zeit des Versuchs; `updated_at` (jeder
geschriebene Versuch setzt es neu) grenzt die Aufträge vorher ein. Das
Fenster steht als `interval` in der Abfrage. Perzentile rechnet
`percentile_cont`, die Log-Befehle den nächsten Rang wie in §7.7; bei
wenigen Werten weichen beide leicht ab. `worker_log_entries` behält nur
`WORKER_LOG_RETENTION_MAX_ROWS` Zeilen (20 000); für längere Fenster die
Zeilen vorher exportieren (`\copy (SELECT …) TO 'datei.csv' CSV HEADER`).
Pod-Logs reichen nur so weit zurück, wie der Pod lebt.

**Übersicht.** Gate = Messung, an die eine Änderung aus Phase 5 gebunden ist.

| Messung | Datenbank bzw. Quelle | Schwelle (Folge) |
|---|---|---|
| Auftragsdauer je Profil und Seitenzahl | `weave_ingest` | Richtwert: p95 einer Klasse über 50 % von `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` |
| Wartezeit je Queue und Profil | `weave_ingest` | Skalierungstest p95 ≤ 120 s ab maxReplicas; Gates P5-13, P5-14 |
| Massen- gegen Massenstart (Gate) | `weave_ingest` | p95 > 30 min → P5-13 |
| VL-Anteil im OCR-Pool (Gate) | `weave_ingest` | Anteil > 25 % und p95-Wartezeit > 15 min → P5-14 |
| VL-Seitenlatenz je Verbindung (Gate) | `weave_ingest` | ab 50 Aufträgen bzw. 500 Seiten → P5-01 |
| Verlorene bezahlte VL-Seiten (Gate) | `weave_ingest` | > 2 % der Seiten oder > 5 % Abbrüche nach ≥ 20 Seiten → P5-02 |
| Speicher und Laden je Profil (Gates M1, Speicher) | `weave_ingest`, `kubectl top` | P5-03, P5-04 |
| Speicherverlauf im Kindprozess (Gate M2) | `weave_ingest` | Steigung ≤ 5 MB je Auftrag → P5-05 |
| Fallback-Anteil | `weave_ingest` | Richtwert: > 1 % der PDF-Aufträge |
| Verluste nach Ursache | `weave_ingest`, `kubectl` | `worker_died` oder `heartbeat_stale` > 0: OOM prüfen; Skalierungstest 0 |
| Kaltstart des OCR-Pods (Gate M3) | `weave_ingest`, `kubectl` | P5-06, P5-10 |
| Tick-Verspätung und Pool-Trennung (Gate) | `weave_ingest` (`worker_log_entries`) | p95 > 2 × `PUBLICATION_TICK_SECONDS`, d. h. über 5 % der erwarteten Ticks so spät |
| Wartezeit IO- und knowledge-Queue (Gate) | Admin-Systemstatus; Administration → Benchmark → Gates (Stichproben) | p95 > 60 s → P5-08 |
| `index_document`-Dauer und Sperren (Gate) | Worker-Logs, `pg_stat_activity`, `weave_ingest` | P3-10-Formel; P5-15 |
| `embedding_error` und `rerank_error` (Gates) | `weave_api`, §7.7 | ≥ 1 % (Skalierungstest); P5-09, P5-18 |
| Reranker im Agentenmodus (Gate) | `weave_api` | > 2 % oder p95 > 3000 ms |
| Turn-Dauer für die Chat-Grace (Gate) | `weave_api` | p99 + 15 s + preStop > api-Grace |
| `prepare_context_ms` und interne Aufrufe (Gate) | `weave_api`, Backend-Log | p95 > 250 ms oder > 30 % → P5-17 |
| Verwaiste Doppel-Konversationen (Gate) | `weave_api` | > 0,5 % je Woche → P5-16 |
| DB-Zeit von Retrieval und Primärlast (Gate) | `weave_api`, `kubectl top` | p95 > 300 ms oder CPU > 70 % → P5-12 |
| Verbindungen und Bedarf (Gate) | `pg_stat_activity` (Primary), `helm template` | Spitze ≤ maxConnections − 3; Bedarf > 300 → P5-11 |
| Requests und Limits (Gate) | `kubectl top` | Abweichung > 30 % vom Startwert |
| OCR-Threads (Gate) | `cpu.stat`, `weave_ingest` | P5-07 |

**Auftragsdauer je Profil und Seitenzahl** (`weave_ingest`). Klasse 1 sind
0–24 Seiten, Klasse 8 175–199, Klasse 9 ab 200. Aufträge, die am Soft- oder
Hard-Limit endeten, haben keine Seitenzahl (sie wird nur bei Erfolg
geschrieben); sie stehen in der Zeile ohne Klasse unter `am_limit`.

```sql
SELECT processing_info->'settings'->>'profile_id' AS profil,
       width_bucket((processing_info->'execution'->>'page_count')::int, 0, 200, 8) AS seitenklasse,
       count(*) FILTER (WHERE status = 'FINISHED') AS fertig,
       count(*) FILTER (WHERE processing_info->'execution'->>'failure_kind' IN ('soft_time_limit', 'hard_time_limit')) AS am_limit,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p50_s,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p95_s
FROM jobs
WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
  AND coalesce((processing_info->'execution'->>'finished_at')::timestamptz, updated_at) > now() - interval '7 days'
GROUP BY 1, 2 ORDER BY 1, 2;
```

Richtwert: Liegt p95 einer Klasse über der Hälfte von
`CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` (Vorgabe 1500 s), enden die größten
Dokumente dieser Klasse bald am Soft-Limit; kleineres Profil oder Limit
prüfen. Jeder Auftrag in `am_limit` hat die Grenze schon erreicht.

**Wartezeit je Queue und Profil** (`weave_ingest`). Ein Versuch wartet vom
ersten Einreihen (`queued_at`, Header `weave_enqueued_at`) bis zum Claim
(`started_at`). Erneut zugestellte Versuche tragen kein `queued_at` und
fallen heraus; sie würden die Laufzeit des verlorenen Versuchs mitzählen.

```sql
SELECT a->>'queue' AS queue,
       processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS versuche,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) AS warten_p50_s,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) AS warten_p95_s
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
  AND a->>'started_at' IS NOT NULL
  AND coalesce((a->>'redelivered')::boolean, false) = false
GROUP BY 1, 2 ORDER BY 1, 2;
```

Schwelle: Im Skalierungstest (§13.2) bleibt p95 auf `weave.ingest.ocr` ab
dem Moment, in dem der Pool `maxReplicas` erreicht, bei höchstens 120 s.
Die interaktive Spur (`weave.ingest.ocr.interactive`) soll auch unter
einem Massenstart nicht länger warten als ein Auftrag dauert. Die Gates
P5-13 und P5-14 folgen.

**Massen- gegen Massenstart** (Gate P5-13, `weave_ingest`). Wie lange warten
kleine Starts (bis 10 Dokumente) auf `weave.ingest.ocr`, während ein Start
mit mehr als 100 Dokumenten in der Queue liegt? Ein Start ist hier alles,
was eine Sammlung in derselben Minute eingereiht hat; ein Start über eine
Minutengrenze zählt als zwei, und Uploads ohne Sammlung (Einzel-Uploads,
Mail-Anhänge) einer Minute zählen zusammen als ein Start.

```sql
WITH v AS (
  SELECT processing_info->'settings'->>'collection_id' AS sammlung,
         (a->>'queued_at')::timestamptz AS eingereiht,
         (a->>'started_at')::timestamptz AS begonnen
  FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
  WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
    AND a->>'queue' = 'weave.ingest.ocr'
    AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
    AND a->>'started_at' IS NOT NULL
    AND coalesce((a->>'redelivered')::boolean, false) = false),
starts AS (
  SELECT sammlung, date_trunc('minute', eingereiht) AS minute, count(*) AS groesse,
         min(eingereiht) AS von, max(begonnen) AS bis
  FROM v GROUP BY 1, 2)
SELECT count(*) AS kleine_auftraege,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM v.begonnen - v.eingereiht)) / 60 AS warten_p95_min
FROM v JOIN starts s ON s.sammlung IS NOT DISTINCT FROM v.sammlung AND s.minute = date_trunc('minute', v.eingereiht)
WHERE s.groesse <= 10
  AND EXISTS (SELECT 1 FROM starts g WHERE g.groesse > 100 AND g.von < v.eingereiht AND g.bis > v.eingereiht);
```

Schwelle: p95 über 30 min in 7 Tagen → P5-13 (Obergrenze laufender
Nachrichten je Start). Darunter bleibt es bei der Massenspur.

**VL-Anteil im OCR-Pool** (Gate P5-14, `weave_ingest`). Anteil der
VL-Aufträge (`openai_vision` und `vl:<Verbindung>`) an der Rechenzeit des
OCR-Pools; dazu p95 der Wartezeit auf `weave.ingest.ocr` über alle Profile
(zweite Abfrage).

```sql
SELECT round(100 * sum(dauer) FILTER (WHERE vl) / nullif(sum(dauer), 0), 1) AS vl_anteil_prozent,
       count(*) FILTER (WHERE vl) AS vl_auftraege, count(*) AS auftraege
FROM (SELECT (processing_info->'execution'->>'duration_seconds')::numeric AS dauer,
             (processing_info->'settings'->>'profile_id' = 'openai_vision'
              OR processing_info->'settings'->>'profile_id' LIKE 'vl:%') AS vl
      FROM jobs
      WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
        AND processing_info->'execution' ? 'duration_seconds'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days') AS t;
```

Die p95-Wartezeit über alle Profile der Massenspur:

```sql
SELECT count(*) AS versuche,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) / 60 AS warten_p95_min
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND a->>'queue' = 'weave.ingest.ocr'
  AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
  AND a->>'started_at' IS NOT NULL
  AND coalesce((a->>'redelivered')::boolean, false) = false;
```

Schwelle: Anteil über 25 % **und** p95-Wartezeit auf `weave.ingest.ocr`
über 15 min → P5-14 (eigene VL-Spur).

**VL-Seitenlatenz je Verbindung** (Gate P5-01, `weave_ingest`).

```sql
SELECT coalesce(processing_info->'settings'->>'vl_connection_id', processing_info->'settings'->>'profile_id') AS verbindung,
       count(*) AS auftraege,
       sum((processing_info->'execution'->'vl_timing'->>'pages')::int) AS seiten,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'vl_timing'->>'seconds_total')::numeric
         / nullif((processing_info->'execution'->'vl_timing'->>'pages')::numeric, 0)) AS s_je_seite_p95
FROM jobs
WHERE processing_info->'execution' ? 'vl_timing' AND benchmark_run_id IS NULL
  AND created_at > now() - interval '30 days'
GROUP BY 1 ORDER BY 1;
```

Schwelle: Ab 50 VL-Aufträgen oder 500 Seiten gilt der Wert. P5-01 setzt
die statische Seitenobergrenze mit dem Schätzwert `s_je_seite_p95 × 1,25`.
Liegen die p95-Werte der Verbindungen um mehr als Faktor 2 auseinander,
bekommt jede Verbindung einen eigenen Wert (Feld mit Migration).

**Verlorene bezahlte VL-Seiten** (Gate P5-02, `weave_ingest`). Seiten, die
ein gescheiterter VL-Auftrag schon bezahlt hatte, im Verhältnis zu allen
VL-Seiten.

```sql
SELECT round(100.0 * sum((e->>'vl_pages_done')::int) FILTER (WHERE status = 'FAILED')
             / nullif(sum(coalesce((e->>'vl_pages_done')::int, (e->'vl_timing'->>'pages')::int)), 0), 1) AS verlorene_seiten_prozent,
       round(100.0 * count(*) FILTER (WHERE status = 'FAILED' AND (e->>'vl_pages_done')::int >= 20)
             / nullif(count(*), 0), 1) AS abbrueche_nach_20_seiten_prozent
FROM (SELECT status, processing_info->'execution' AS e FROM jobs
      WHERE (processing_info->'execution' ? 'vl_timing' OR processing_info->'execution' ? 'vl_pages_done')
        AND benchmark_run_id IS NULL AND created_at > now() - interval '30 days') AS t;
```

Schwelle: über 2 % der Seiten oder über 5 % der VL-Aufträge nach mindestens
20 Seiten gescheitert → P5-02 (Seiten-Checkpoints). Sonst nicht umsetzen.

**Speicher und Laden je Profil** (Gates P5-03 und P5-04). Die Abfrage steht
oben unter „Speicher und Modellladen je OCR-Auftrag“; sie braucht mindestens
20 repräsentative Dokumente je Profil: tiny, small, medium und eine
structurev3-Variante (fehlt eines, ist der schwerste Wert noch offen). Dazu
die CPU des OCR-Pools unter Last:

```bash
kubectl -n <namespace> top pod --containers \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=ingest-worker
```

Schwellen: `ingestWorker.resources.limits.memory` mindestens 1,3 × p99
`rss_peak_mb` des schwersten Vorgabeprofils (P5-03); liegt das über 8 GiB,
gibt es kein Vorgabelimit, sondern eine Pflichtangabe. M1 (nur die
structurev3-Profile, mindestens 20 `ladevorgaenge`): `laden_p50_s`
mindestens 2 s oder mindestens 10 % von `dauer_p50_s` → P5-04
(PP-StructureV3-Cache), nur wenn ein Golden-Vergleich an 5
Referenzdokumenten dieselbe Ausgabe zeigt.

**Speicherverlauf im Kindprozess** (Gate M2, P5-05, `weave_ingest`). Auf
einer Staging-Installation mit `CELERY_MAX_TASKS_PER_CHILD=1000` je Profil
30 gleiche Aufträge verarbeiten; dann je Profil Steigung und Ruhewert von
`rss_mb` über die Zahl der Aufträge im Kindprozess. Nur ein reiner OCR-Pool
zählt sauber (siehe oben).

```sql
SELECT processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS auftraege,
       round(regr_slope((e->'worker_memory'->>'rss_mb')::float8, (e->'worker_memory'->>'ocr_jobs_in_child')::float8)::numeric, 2) AS mb_je_auftrag,
       round(regr_intercept((e->'worker_memory'->>'rss_mb')::float8, (e->'worker_memory'->>'ocr_jobs_in_child')::float8)::numeric) AS ruhe_mb,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (e->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p95_mb
FROM (SELECT processing_info, processing_info->'execution' AS e FROM jobs
      WHERE status = 'FINISHED' AND benchmark_run_id IS NULL AND processing_info->'execution' ? 'worker_memory'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '2 days') AS t
GROUP BY 1 ORDER BY 1;
```

Schwelle: Bis 5 MB je Auftrag gilt ein Backstop von 100 Aufträgen plus eine
Speichergrenze von 1,25 × `rss_peak_p95_mb`, höchstens 0,85 × Limit (P5-05).
Darüber ist die Auftragszahl (Grenze − `ruhe_mb`) / `mb_je_auftrag`,
mindestens 5. Für den IO-Pool gilt die Prüfung unter „Concurrency oder
Repliken“: wächst der Speicher je Pod in 24 h um mehr als 20 %,
`maxTasksPerChild` auf 50.

**Fallback-Anteil** (`weave_ingest`). PDF-Aufträge, die ohne OCR fertig
wurden (P1-02: Modelle fehlen, Paddle nicht ladbar); andere Formate haben
eigene Wege und zählen nicht mit.

```sql
SELECT e->>'engine' AS engine, coalesce(e->>'fallback_reason', '-') AS grund, count(*) AS auftraege,
       round(100.0 * count(*) / sum(count(*)) OVER (), 2) AS prozent_der_pdf
FROM (SELECT processing_info->'execution' AS e FROM jobs
      WHERE status = 'FINISHED' AND benchmark_run_id IS NULL AND lower(original_filename) LIKE '%.pdf'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days') AS t
GROUP BY 1, 2 ORDER BY 3 DESC;
```

Richtwert: `pypdf-fallback` über 1 % der PDF-Aufträge heißt, dass OCR für
diese Dokumente nicht lief; `grund` nennt die Ursache, die Warnung
`Conversion of … fell back to …` im Worker-Log den Auftrag.

**Verluste nach Ursache** (`weave_ingest`). Verlorene Versuche je Tag,
Ursache und Profil; `attempts` entsteht nur auf den OCR-Spuren, jeder `host`
ist also ein OCR-Pod.

```sql
SELECT date_trunc('day', (a->>'started_at')::timestamptz) AS tag, a->>'cause' AS ursache,
       processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS verluste, count(DISTINCT a->>'host') AS pods
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND (a->>'started_at')::timestamptz > now() - interval '7 days' AND a->>'outcome' = 'lost'
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
```

Schwelle: `worker_died` oder `heartbeat_stale` über 0 → OOM prüfen. Unter
Kubernetes mit cgroup v2 beendet ein OOM den ganzen Container: Dann
schreibt kein Hauptprozess mehr `worker_died`, der Versuch erscheint später
als `heartbeat_stale` (während einer Grace-Frist als `drained`). Der Befehl
zeigt je OCR-Pod den Grund des letzten Container-Endes (`OOMKilled`):

```bash
kubectl -n <namespace> get pods -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=ingest-worker \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].lastState.terminated.reason}{"\n"}{end}'
```

Im Skalierungstest ist das Ziel 0 Verluste: Ein Abbau lässt laufende
Aufträge fertig werden (`drained` ohne Neustart). `heartbeat_stale` ohne
OOM, `reclaimed` und `admin_requeue` folgen aus Hängern bzw. Eingriffen,
`hard_time_limit` aus zu großen Dokumenten.

**Kaltstart des OCR-Pods** (Gate M3: P5-06, P5-10). In der Datenbank: Der
erste Versuch jedes Pods gegen die späteren desselben Profils. Den
Unterschied macht das Laden der Modelle aus, solange der Pod sie nicht
schon im initContainer `model-warmup` lädt (P3-23).

Gezählt werden nur Pods, deren erster Versuch überhaupt im Fenster liegt;
ein älterer Pod hätte dort nur warme Versuche. Die Abfrage liest dafür alle
Versuche ohne Zeitfilter (auf der Replik ausführen). Profilvergleiche und
Testläufe zählen bei der Reihenfolge mit (sie laufen auf denselben Pods),
berichtet werden nur echte Aufträge.

```sql
WITH v AS (
  SELECT a->>'host' AS pod, processing_info->'settings'->>'profile_id' AS profil, a->>'outcome' AS ergebnis,
         benchmark_run_id IS NULL AS echt, (a->>'started_at')::timestamptz AS begonnen,
         extract(epoch FROM (a->>'ended_at')::timestamptz - (a->>'started_at')::timestamptz) AS dauer_s,
         row_number() OVER (PARTITION BY a->>'host' ORDER BY (a->>'started_at')::timestamptz) AS nr,
         min((a->>'started_at')::timestamptz) OVER (PARTITION BY a->>'host') AS erster_claim
  FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
  WHERE a->>'started_at' IS NOT NULL)
SELECT profil,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY dauer_s) FILTER (WHERE nr = 1) AS erster_p50_s,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY dauer_s) FILTER (WHERE nr > 1) AS folgende_p50_s,
       count(*) FILTER (WHERE nr = 1) AS pods
FROM v
WHERE ergebnis = 'finished' AND echt AND erster_claim > now() - interval '7 days'
GROUP BY 1 ORDER BY 1;
```

Im Cluster: Zeitpunkte eines neuen OCR-Pods von der Anlage bis zum ersten
Claim. Der erste Claim ist `min(started_at)` der Versuche mit
`host = '<pod>'`.

```bash
POD=<pod>
kubectl -n <namespace> get pod "$POD" -o jsonpath='{.metadata.creationTimestamp} angelegt{"\n"}{.status.conditions[?(@.type=="PodScheduled")].lastTransitionTime} eingeplant{"\n"}{.status.initContainerStatuses[0].state.terminated.startedAt} warmup-start{"\n"}{.status.initContainerStatuses[0].state.terminated.finishedAt} warmup-ende{"\n"}{.status.containerStatuses[0].state.running.startedAt} worker-start{"\n"}'
kubectl -n <namespace> get events --field-selector involvedObject.name="$POD" | grep -E 'Scheduled|Pulled'
kubectl -n <namespace> logs "$POD" -c model-warmup | grep 'model warm-up'
```

Schwellen: Download- bzw. Warmup-Anteil p50 ≥ 60 s oder ≥ 30 % des
Kaltstarts, oder der Zielcluster hat keinen Egress → P5-06 (Modelle ins
Image). Dauert die Bereitstellung eines Knotens (angelegt bis eingeplant)
im p50 über 60 s → P5-10 (Pausen-Pods). Braucht schon der Image-Pull
(`Successfully pulled image … in …`) über 60 s, zuerst das Image und P5-06.

**Tick-Verspätung und Pool-Trennung** (`weave_ingest`). Ein Tick, der mehr
als `PUBLICATION_TICK_SECONDS` (30 s) zu spät startet, schreibt eine Warnung
in `worker_log_entries`; pünktliche Ticks schreiben nichts. Das p95 über
alle Ticks liegt über 2 × `PUBLICATION_TICK_SECONDS`, wenn mehr als 5 % der
im Fenster gelaufenen Ticks so spät kamen. Weil jeder Tick den nächsten
erst nach seinem Ende einreiht, laufen weniger Ticks als Fensterdauer /
`PUBLICATION_TICK_SECONDS`; die Abfrage zieht die Verspätungen davon ab,
der Wert bleibt eine Schätzung (`verspaetet` und `max_s` mitlesen). Das
Fenster ist der Testlauf mit den Großimporten (`von`, `bis` und der
Tick-Abstand stehen oben in der Abfrage).

```sql
WITH fenster AS (SELECT now() - interval '2 hours' AS von, now() AS bis, 30 AS tick_s),
spaet AS (
  SELECT substring(message FROM 'started ([0-9]+) s late')::numeric AS s
  FROM worker_log_entries, fenster
  WHERE message LIKE 'publication tick started % s late%' AND created_at BETWEEN von AND bis)
SELECT round(gelaufen) AS gelaufene_ticks,
       (SELECT count(*) FROM spaet) AS verspaetet,
       (SELECT count(*) FROM spaet WHERE s > 2 * tick_s) AS ueber_2x,
       round(100.0 * (SELECT count(*) FROM spaet WHERE s > 2 * tick_s) / nullif(gelaufen, 0), 2) AS ueber_2x_prozent,
       (SELECT max(s) FROM spaet) AS max_s
FROM fenster,
     LATERAL (SELECT (extract(epoch FROM bis - von) - (SELECT coalesce(sum(s), 0) FROM spaet)) / tick_s AS gelaufen) AS g;
```

Schwelle: Mit 4 gleichzeitigen Großimporten `ueber_2x_prozent` über 5 %
(also p95 über 2 × `PUBLICATION_TICK_SECONDS`) → zuerst
`IMPORT_CHUNK_BUDGET_SECONDS` auf 120 senken; bleibt es darüber, braucht es
einen eigenen Tick-Pool (neuer Entwurf). Die Pools trennt im Helm-Chart der
Pod-Name in `worker_name` (`<fullname>-ingest-worker-io-…` vor
`<fullname>-ingest-worker-…` prüfen, sonst zählt der IO-Pool als OCR-Pool).
In Compose ist der Hostname die Container-ID, dort trennt nur `task_name`.

```sql
SELECT CASE WHEN worker_name LIKE '%-ingest-worker-io-%' THEN 'io'
            WHEN worker_name LIKE '%-ingest-worker-%' THEN 'ocr'
            ELSE worker_name END AS pool,
       level, count(*) AS zeilen
FROM worker_log_entries
WHERE created_at > now() - interval '1 day'
GROUP BY 1, 2 ORDER BY 1, 2;
```

**Wartezeit IO- und knowledge-Queue** (Gate P5-08). Für diese Queues gibt
es keine `attempts`; gemessen wird das Alter der ältesten Nachricht, das
der Admin-Systemstatus zeigt (P4-05; ältere Releases liefern kein
`queues`). Das Alter zählt ab der ersten Veröffentlichung: Eine nach
Worker-Verlust erneut zugestellte Nachricht bringt ihren früheren Versuch
mit, eine `countdown`-Nachricht zählt ab dem Absenden. Eine Stunde lang
alle 30 s eine Probe, dann p95 je Queue. Das Token (ein Ingest-API-Token eines Administrators)
geht über eine Header-Datei, nicht über die Kommandozeile.

```bash
for i in $(seq 120); do
  curl -fsS -H @<(printf 'Authorization: Bearer %s\n' "$WEAVE_INGEST_TOKEN") \
    "$INGEST_URL/api/v1/auth/admin/system-status?refresh=true" \
    | jq -r '.queues[] | select(.depth == 0 or (.depth != null and .oldest_age_seconds != null))
             | "\(.name) \(.oldest_age_seconds // 0)"'
  sleep 30
done > queue-alter.txt
sort -k1,1 -k2,2n queue-alter.txt | awk '
  function out() { p = int(n * 0.95); if (p < n * 0.95) p++; print q, "n=" n, "p95=" v[p] }
  $1 != q { if (n) out(); q = $1; n = 0 } { v[++n] = $2 } END { if (n) out() }'
```

Schwelle: p95 über 60 s auf `weave.ingest.default` oder
`weave.knowledge.index` bei ausgelasteten festen Repliken → P5-08 (KEDA für
IO und knowledge). Vorbedingung KEDA ab 2.14 (2.12 und 2.13 zählen eine
ausgefallene Quelle als 0, siehe die Stellschrauben oben):
`kubectl -n keda get deploy keda-operator -o jsonpath='{.spec.template.spec.containers[0].image}'`.

**`index_document`-Dauer und Sperren** (Gate P5-15, Soft-Limit P3-10). Die
Dauer steht nur in der Erfolgszeile von Celery im Log des Index-Pools:

```bash
kubectl -n <namespace> logs -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=knowledge-worker \
    --since=168h --tail=-1 --max-log-requests=20 \
  | grep -o 'Task weave.knowledge.index_document\[[^]]*\] succeeded in [0-9.]*s' \
  | grep -o '[0-9.]*s$' | tr -d s | sort -n \
  | awk '{v[NR]=$1} END {if (!NR) exit; p=int(NR*0.95); if (p<NR*0.95) p++; q=int(NR*0.99); if (q<NR*0.99) q++;
         print "n=" NR, "p95=" v[p], "p99=" v[q], "max=" v[NR]}'
# Compose: docker compose -f deploy/docker-compose.weave.yml logs --since 168h weave-knowledge-worker | grep -o …
```

Offene Transaktionen in `weave_knowledge`, eine Stunde lang alle 5 s, auf
dem Primary:

```bash
for i in $(seq 720); do
  psql -d weave_knowledge -Atc "SELECT count(*) FILTER (WHERE state = 'idle in transaction' AND now() - state_change > interval '120 seconds')
                                FROM pg_stat_activity WHERE datname = 'weave_knowledge'"
  sleep 5
done | awk '$1 > 0 {n++} END {printf "Proben mit Sperre > 120 s: %.2f %%\n", 100 * n / NR}'
```

Wiederholte Rückzüge stehen in Ingest (`weave_ingest`):

```sql
SELECT count(*) FILTER (WHERE attempts > 1 OR (status = 'pending' AND error_message IS NOT NULL)) AS mit_wiederholung,
       count(*) AS rueckzuege
FROM knowledge_withdrawals
WHERE created_at > now() - interval '7 days';
```

Schwellen: Das Soft-Limit von `index_document`
(`INDEX_TASK_SOFT_TIME_LIMIT_SECONDS`) ist max(1800, 3 × p99, 2 × max), P3-10.
P5-15 (Embedding außerhalb der Sperren) bei p95 über 60 s **oder** p99 über
600 s **oder** Sperren über 120 s in mehr als 1 % der Proben **oder** mehr
als 0 wiederholten Rückzügen je Woche.

**`embedding_error` und `rerank_error`** (Gates P5-09, P5-18, `weave_api`).
Gespeichert ist nur die Antwort eines abgeschlossenen Turns; ein Turn, der
mit einem Fehler endet, hinterlässt nur die Frage. Rollen stehen als
Enum-Name (`'ASSISTANT'`), `trace` ist `json`.

```sql
SELECT date_trunc('hour', created_at) AS stunde,
       count(*) AS turns_mit_suche,
       round(100.0 * count(*) FILTER (WHERE trace->'retrieval'->'search'->>'embedding_error' = 'true') / count(*), 2) AS embedding_error_prozent,
       round(100.0 * count(*) FILTER (WHERE trace->'retrieval'->'search'->>'rerank_error' = 'true') / count(*), 2) AS rerank_error_prozent,
       round(avg((trace->'retrieval'->'search'->'timings_ms'->>'embed')::numeric), 1) AS embed_ms_mittel
FROM messages
WHERE role = 'ASSISTANT' AND created_at > now() - interval '7 days'
  AND json_typeof(trace->'retrieval'->'search') = 'object'
GROUP BY 1 ORDER BY 1;
```

Daneben die Wartezeit der Query-Spur aus den Logs (§7.7, „Wartezeit und
Rechendauer messen“), der Anteil der Abweisungen (503) und der Kaltstart
eines Embeddings-Pods von der Anlage bis `Ready`:

```bash
kubectl -n <namespace> logs -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=embeddings \
    --since=1h --tail=-1 --max-log-requests=20 \
  | awk '/embeddings encoded lane=query/ {ok++} /embeddings busy, rejected lane=query/ {no++}
         END {if (ok + no) printf "Abweisungen %.2f %% (%d von %d)\n", 100 * no / (ok + no), no, ok + no}'
# Reranker: component=reranker, Muster /rerank scored/ und /busy, rejected|not scored/
kubectl -n <namespace> get pod <embeddings-pod> \
  -o jsonpath='{.metadata.creationTimestamp} angelegt{"\n"}{.status.conditions[?(@.type=="Ready")].lastTransitionTime} bereit{"\n"}'
```

Den Anteil Modellladen am Kaltstart zeigt die Logzeile
`embeddings model … ready in …s`.

Schwellen: `embedding_error` ab 1 % der Turns mit Suche verfehlt den
Skalierungstest. Unter Indexlast: Abweisungen unter 1 % → die
Hintergrund-Concurrency von knowledge von 1 auf 2 (P3-11). P5-09
(Embeddings und Reranker horizontal), wenn der Kaltstart höchstens 60 s
dauert **und** die Wartezeit der Query-Spur im p95 über 500 ms oder die
Abweisungen über 1 % liegen. P5-18 (Request-ID durch die Chat-Kette), wenn
`embedding_error` und `rerank_error` zusammen über 1 % liegen und sich die
Stunden nicht über die Log-Zeitfenster einer Ursache zuordnen lassen.

**Reranker im Agentenmodus** (`weave_api`). Im Agentenmodus summiert
`timings_ms.rerank` alle Suchen eines Turns.

```sql
SELECT count(*) AS agenten_turns,
       round(100.0 * count(*) FILTER (WHERE trace->'retrieval'->'search'->>'rerank_error' = 'true') / nullif(count(*), 0), 2) AS rerank_error_prozent,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (trace->'retrieval'->'search'->'timings_ms'->>'rerank')::numeric) AS rerank_ms_p95
FROM messages
WHERE role = 'ASSISTANT' AND created_at > now() - interval '7 days'
  AND json_typeof(trace->'agent') = 'object'
  AND json_typeof(trace->'retrieval'->'search') = 'object';
```

Schwelle: über 2 % oder p95 über 3000 ms → `RERANKER_MAX_CONCURRENT` und
CPU erhöhen oder den Reranker horizontal betreiben (P5-09).

**Turn-Dauer für die Chat-Grace** (`weave_api`).

```sql
SELECT count(*) AS turns,
       round((percentile_cont(0.99) WITHIN GROUP (ORDER BY (trace->'timings_ms'->>'total_ms')::numeric) / 1000)::numeric, 1) AS total_p99_s
FROM messages
WHERE role = 'ASSISTANT' AND created_at > now() - interval '14 days'
  AND trace->'timings_ms'->>'total_ms' IS NOT NULL;
```

Schwelle: `total_p99_s` + 15 s (Titel) + Pause (`api.preStopSleepSeconds`,
10 s) über `api.terminationGracePeriodSeconds` (240 s) → die Fristen nach
der Tabelle am Anfang von §13 anheben (P2-11); die 15 s sind die Titelzeit
aus dieser Tabelle. Für die runtime gilt `total_p99_s` + Pause unter ihrer
Frist.

**`prepare_context_ms` und interne Aufrufe** (Gate P5-17). In `weave_api`:

```sql
SELECT count(*) AS turns,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (trace->'timings_ms'->>'prepare_context_ms')::numeric) AS prepare_context_p95_ms
FROM messages
WHERE role = 'ASSISTANT' AND created_at > now() - interval '7 days'
  AND trace->'timings_ms'->>'prepare_context_ms' IS NOT NULL;
```

Anteil der internen Konfigurationsaufrufe der Runtime an allen Anfragen
des Ingest-Backends ohne die Health- und Readiness-Proben des Kubelets, aus
dessen Zugriffslog (es enthält keine Dauer):

```bash
kubectl -n <namespace> logs -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=ingest-backend \
    --since=24h --tail=-1 --max-log-requests=20 \
  | awk '/ HTTP\/1\.[01]" [0-9][0-9][0-9]/ && !/"GET \/api\/v1\/(health|ready)[ ?]/ {
           n++; if ($0 ~ /"GET \/api\/v1\/internal\/(bots|chat-provider|glossary|llm-access)/) i++ }
         END {if (n) printf "intern: %d von %d (%.1f %%)\n", i, n, 100 * i / n}'
```

Schwelle: p95 über 250 ms oder über 30 % der Anfragen → P5-17 (Cache für
die Chat-Konfiguration).

**Verwaiste Doppel-Konversationen** (`weave_api`). Konversationen mit einer
Frage und keiner Antwort, deren Frage derselbe Nutzer binnen 60 s in einer
zweiten Konversation wieder gestellt hat. P5-16 ist umgesetzt; die Abfrage
prüft, dass es so bleibt.

```sql
WITH k AS (
  SELECT c.id, c.user_id, c.created_at,
         count(*) FILTER (WHERE m.role = 'USER') AS fragen,
         count(*) FILTER (WHERE m.role = 'ASSISTANT') AS antworten,
         min(m.content) FILTER (WHERE m.role = 'USER') AS frage
  FROM conversations c JOIN messages m ON m.conversation_id = c.id
  WHERE c.created_at > now() - interval '7 days'
  GROUP BY c.id, c.user_id, c.created_at)
SELECT count(*) FILTER (WHERE k.fragen = 1 AND k.antworten = 0 AND EXISTS (
         SELECT 1 FROM k AS w JOIN messages AS m2 ON m2.conversation_id = w.id AND m2.role = 'USER'
         WHERE w.user_id = k.user_id AND w.id <> k.id AND m2.content = k.frage
           AND w.created_at BETWEEN k.created_at AND k.created_at + interval '60 seconds')) AS verwaist,
       count(*) AS neue_konversationen
FROM k;
```

Schwelle: über 0,5 % der neuen Konversationen je Woche → P5-16 erneut
prüfen.

**DB-Zeit von Retrieval und Primärlast** (Gate P5-12). DB-Zeit einer Suche
ist `vector_search` + `fulltext_search` aus dem Trace (`weave_api`);
Agenten-Turns fallen heraus, weil sie mehrere Suchen summieren.

```sql
SELECT count(*) AS suchen,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY coalesce((trace->'retrieval'->'search'->'timings_ms'->>'vector_search')::numeric, 0)
         + coalesce((trace->'retrieval'->'search'->'timings_ms'->>'fulltext_search')::numeric, 0)) AS db_ms_p95
FROM messages
WHERE role = 'ASSISTANT' AND created_at > now() - interval '1 day'
  AND json_typeof(trace->'retrieval'->'search') = 'object'
  AND coalesce(json_typeof(trace->'agent'), 'null') <> 'object';
```

Die CPU des Primary unter Such- und Indexlast (Skalierungstest):
`kubectl -n <namespace> top pod -l cnpg.io/cluster=<cluster>,cnpg.io/instanceRole=primary`.
Schwelle: Primär-CPU über 70 % der Requests oder `db_ms_p95` über 300 ms
→ P5-12 (Retrieval von der Replik lesen).

**Verbindungen und Bedarf** (Gate P5-11). Unter Last alle 5 s eine Probe
auf dem Primary; die Spitze zählt gegen den Server.

```bash
for i in $(seq 720); do
  psql -d postgres -Atc "SELECT count(*), count(*) FILTER (WHERE state = 'idle') FROM pg_stat_activity WHERE backend_type = 'client backend'"
  sleep 5
done | awk -F'|' '{if ($1 > max) max = $1; idle += $2; all += $1} END {printf "Spitze %d, idle %.0f %%\n", max, 100 * idle / all}'
```

Ohne `pg_read_all_stats` (so läuft die Rolle `weave_ingest`, auch die
Messung im Admin-Bereich) zeigt `pg_stat_activity` fremde Sitzungen nur mit
Datenbank und Rolle; `state` und `backend_type` bleiben leer. Gezählt wird
dann jede Sitzung mit Datenbank, der Leerlauf-Anteil fehlt. Autovacuum- und
Parallel-Worker zählen mit, obwohl sie keinen Verbindungsplatz belegen; der
Wert ist eine Obergrenze und eine einzelne Probe, keine Spitze:

```sql
SELECT current_setting('max_connections')::int AS max_connections,
       count(*) FILTER (WHERE datname IS NOT NULL) AS sitzungen
FROM pg_stat_activity;
```

Je Dienst (Datenbank und Rolle):
`SELECT datname, usename, state, count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' GROUP BY 1, 2, 3 ORDER BY 4 DESC;`.
Ingest-Backend und Ingest-Worker teilen die Rolle `weave_ingest` und sind
hier nicht zu trennen. Den Bedarf nach dem Verbindungsbudget (oben) nennt
das Chart nicht als Zahl; er ist das kleinste `postgresql.maxConnections`,
mit dem die eigenen Werte noch rendern (die Schleife rundet auf 5 auf):

```bash
for n in $(seq 20 5 600); do
  helm template weave deploy/charts/weave -f <eigene-values.yaml> --set postgresql.maxConnections="$n" >/dev/null 2>&1 \
    && { echo "Bedarf: $n Verbindungen"; break; }
done
```

Mit den Vorgabewerten des Charts sind es 70. Kommt keine Zahl, scheitert
das Rendern aus einem anderen Grund (`helm template` einmal ohne die
Schleife aufrufen).

Schwellen: Spitze höchstens `postgresql.maxConnections` − 3, kein `too many
clients` in den Logs (P2-06). P5-11 (Pooler), wenn der Bedarf über 300
liegt oder der idle-Anteil über 60 % bei Speicherdruck auf dem
Datenbankserver. Sonst genügt `maxConnections` 250 bzw. 300.

**Requests und Limits** (Gate P5-03). Sieben Tage lang oder über den
Skalierungstest samt Wiederherstellung je Minute eine Probe, dann je
Workload und Container p95 der CPU und Maximum des Speichers
(`kubectl top` zeigt das Working Set):

```bash
while sleep 60; do
  kubectl -n <namespace> top pod -l app.kubernetes.io/instance=<release> --containers --no-headers \
    | sed "s/^/$(date -u +%FT%TZ) /"
done >> top.txt
awk '{w = $2; sub(/-[a-z0-9]+-[a-z0-9]+$/, "", w); c = $4; sub(/m$/, "", c); m = $5; sub(/Mi$/, "", m); print w "/" $3, c, m}' top.txt > top-werte.txt
for spalte in 2 3; do   # 2 = CPU in m, 3 = Speicher in Mi
  sort -k1,1 -k${spalte},${spalte}n top-werte.txt | awk -v s="$spalte" '
    function out() { p = int(n * 0.95); if (p < n * 0.95) p++; print k, (s == 2 ? "cpu" : "speicher"), "p95=" v[p], "max=" v[n] }
    $1 != k { if (n) out(); k = $1; n = 0 } { v[++n] = $s } END { if (n) out() }'
done
```

Schwelle: `requests.cpu` = CPU-p95 × 1,2, `requests.memory` = Speicher-p95 ×
1,2, `limits.memory` = Speicher-Maximum × 1,5; anpassen, wenn ein Startwert
aus der Tabelle oben um mehr als 30 % abweicht.
Das Ingest-Backend misst sich erst mit einer Wiederherstellung (§13.2).

**OCR-Threads** (Gate P5-07). Zwei OCR-Pods mit je 2 Kernen auf einem
Knoten, eine Messreihe mit der Vorgabe und eine mit `OCR_CPU_THREADS=2`;
je Reihe Seiten pro Sekunde je Pod und die Drosselung.

```sql
SELECT a->>'host' AS pod,
       round(sum((processing_info->'execution'->>'page_count')::numeric)
             / nullif(sum(extract(epoch FROM (a->>'ended_at')::timestamptz - (a->>'started_at')::timestamptz)), 0), 3) AS seiten_je_s
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE a->>'outcome' = 'finished' AND updated_at > now() - interval '1 day' AND benchmark_run_id IS NULL
  AND (a->>'started_at')::timestamptz > now() - interval '1 day'
GROUP BY 1 ORDER BY 1;
```

```bash
# vor und nach der Messreihe; Drosselung = Δnr_throttled / Δnr_periods (cgroup v2)
kubectl -n <namespace> exec <ocr-pod> -- cat /sys/fs/cgroup/cpu.stat
```

Schwelle: P5-07 (Threads an den CPU-Request binden), wenn der Durchsatz je
Kern mit `OCR_CPU_THREADS=2` mindestens so hoch ist wie mit der Vorgabe und
die Drosselung unter 10 % liegt.

### 13.2 Skalierungstest

Der Test prüft auf einer Staging-Installation, ob die Skalierung trägt:
OCR-Pool unter einem Burst, Chat daneben, Abbau und Rollouts mitten in der
Last. Er läuft nie gegen Produktion. `scripts/scale_test.py` (nur die
Python-Standardbibliothek) erzeugt die Last und prüft die Schwellen; die
Werte aus dem Cluster kommen aus den Befehlen in §13.1. Tokens kommen nur
aus der Umgebung und werden nie ausgegeben: `WEAVE_INGEST_TOKEN` ist ein
Ingest-API-Token (`pd_…`) eines Nutzers, der Sammlungen anlegen darf,
`WEAVE_API_TOKEN` ein Weave-API-Token (`python -m app.cli create-token
--username <name>` im API-Container). Klartext-http nimmt das Skript nur für
diesen Rechner an (Loopback, `localhost`, Namen auf `.localhost` und
`.test`; Compose veröffentlicht seine Ports dort), sonst `--allow-http`.
Weiterleitungen folgt es nie: Sie trügen das Token zur neuen Adresse.

**Vorbereitung.**

- 100 repräsentative PDFs in einem Verzeichnis (das Skript wiederholt
  Dateien, wenn `--count` größer ist; jede bekommt einen eigenen Namen).
- Ein Bot mit Suche und Wissensbereich; die Fragen in einer Datei, eine je
  Zeile.
- `RATE_LIMIT_PER_MINUTE` von Weave-API (Vorgabe 30 je Nutzer und Minute)
  auf Staging über die Turns je Minute heben, oder mehrere Nutzer.
- OCR-Pool mit `maxReplicas` 6 (HPA bzw. KEDA), alle Pods bereit;
  `postgresql.maxConnections` notieren.
- Die Verbindungsprobe aus §13.1 („Verbindungen“) und `kubectl get
  hpa,scaledobject,deploy -w` laufen über den ganzen Test mit.

**Ablauf.**

1. **Baseline** ohne Indexlast:

   ```bash
   python3 scripts/scale_test.py chat-load --api-url "$API_URL" --bot-id <bot> \
     --turns 20 --concurrency 4 --message-file fragen.txt --out baseline.json
   ```

2. **Burst mit Chat-Last.** Den Burst starten und, sobald die Queue gefüllt
   ist, dieselbe Chat-Last daneben. Den Zeitpunkt notieren, zu dem der
   OCR-Pool `maxReplicas` erreicht (`--wait-from`, mit Zeitzone, z. B. aus
   `date -u +%FT%TZ`).

   ```bash
   python3 scripts/scale_test.py ingest-burst --ingest-url "$INGEST_URL" \
     --files pdfs/ --count 100 --profile ppocrv6_tiny --out burst.json 2> burst.log & BURST=$!
   # erst hochladen und starten, dann die Chat-Last (endet auch, wenn der Burst vorher scheitert)
   until grep -q 'Sammlung gestartet' burst.log || ! kill -0 "$BURST" 2>/dev/null; do sleep 5; done
   python3 scripts/scale_test.py chat-load --api-url "$API_URL" --bot-id <bot> \
     --turns 20 --concurrency 4 --message-file fragen.txt --out chat.json
   wait; cat burst.log
   ```

   `ingest-burst` legt eine Sammlung `scale-test-<Zeit>` an, lädt hoch,
   startet sie auf der Massenspur, wartet auf alle Aufträge (höchstens
   `--timeout`, 3600 s) und löscht die Sammlung samt Inhalt wieder
   (`--keep` lässt sie stehen; ein gescheitertes Löschen nennt den Namen).
   Während der Burst läuft, auf dem Primary die CPU messen und danach die
   Abfrage „DB-Zeit von Retrieval und Primärlast“ (§13.1) für das Fenster
   ausführen (Gate P5-12).

3. **Abbau.** Vom Ende des Bursts bis `minReplicas` die Zeit messen und die
   abgebauten Repliken n zählen. In `kubectl get hpa -w` liegen zwischen zwei
   Abbauschritten mindestens 120 s, und es geht je Schritt höchstens ein Pod
   (P2-08). Die Abfrage „Verluste nach Ursache“ zeigt danach keine Verluste:
   Abgebaute Pods lassen ihre Aufträge fertig werden. Ein Einzelauftrag
   (`ingest-burst --count 1`) auf dem ruhenden Pool hält höchstens 2 Repliken.

4. **OCR-Rollout im Burst.** Einen zweiten Burst starten und mittendrin
   `kubectl -n <namespace> rollout restart deploy/<fullname>-ingest-worker`.
   Alle Aufträge enden `FINISHED`; verlorene Versuche tragen nur die Ursache
   `drained` und laufen weiter (Bericht mit `--allowed-lost-causes drained`;
   jede andere Ursache bleibt ein Fehler).

5. **IO- und knowledge-Rollouts unter Last.** Während eines Bursts
   `deploy/<fullname>-ingest-worker-io` und `deploy/<fullname>-knowledge-worker`
   neu ausrollen. Die Verbindungsspitze bleibt bei höchstens
   `maxConnections` − 3, die Logs zeigen kein `too many clients`.

6. **Wiederherstellung zur Kalibrierung.** Eine Sicherung auf Staging
   wiederherstellen (§12) und dabei `kubectl top` mitschreiben (§13.1,
   „Requests und Limits“); daraus kommen Request und Limit des
   Ingest-Backends (P2-02).

7. **60 Turns gegen einen runtime-Pod.** runtime und api auf je eine
   Replik festhalten (HPA: `minReplicas` = `maxReplicas` = 1) und 60 Turns
   gleichzeitig schicken. Geprüft wird die Annahme, dass 60 Turns je Prozess
   unter `RUNTIME_CHAT_MAX_CONCURRENT` (256) und `CHAT_MAX_CONCURRENT` (64)
   bleiben und retrieval höchstens `SEARCH_MAX_CONCURRENT` (40) Suchen zugleich
   ausführt: Weitere Suchen sollen warten, nicht scheitern. Hier entscheidet nur „Chat-Fehler“; ohne
   `--baseline` ist die TTFT nur Anzeige, denn längeres Warten ist hier
   erwartet, und `--skip embedding` lässt die Prüfung der Suche aus.

   ```bash
   python3 scripts/scale_test.py chat-load --api-url "$API_URL" --bot-id <bot> \
     --turns 60 --concurrency 60 --message-file fragen.txt --out runtime60.json
   python3 scripts/scale_test.py report --chat runtime60.json --max-chat-error-rate 0 --skip embedding
   ```

8. **Chat-Oberfläche beim Rollout.** Zwei, drei Turns mit langer Antwort in
   der Chat-Oberfläche starten und währenddessen
   `kubectl -n <namespace> rollout restart deploy/<fullname>-chat` (danach
   ebenso api und runtime). Jeder offene Stream endet mit der vollständigen
   Antwort, keiner bricht ab. Diesen Weg (Next.js) nimmt `chat-load` nicht,
   er spricht Weave-API direkt an; die Prüfung ist Handarbeit.

9. **Optional: KEDA in kind** nach `docs/plan-skalierung-datenbank.md`
   Abschnitt 5.5, lokal und nicht in der CI.

**Auswertung.** Der Bericht prüft alle Schwellen zusammen und endet mit
Exit-Code 1, wenn eine verfehlt ist (2 bei unbrauchbarer Eingabe):

```bash
python3 scripts/scale_test.py report --ingest burst.json --chat chat.json --baseline baseline.json \
  --wait-from <Zeitpunkt maxReplicas, ISO 8601> \
  --pg-peak <Spitze> --max-connections <maxConnections> \
  --scale-back-seconds <s bis minReplicas> --scale-in-pods <n>
```

| Prüfung | Schwelle |
|---|---|
| Wartezeit p95 ab `maxReplicas` (Aufträge, die danach geclaimt wurden; gezählt ab dem späteren von erstem Einreihen und `--wait-from`) | ≤ 120 s |
| Abgebrochene Aufträge (nicht `FINISHED`, auch nach `--timeout` offen) | 0 |
| Verlorene Versuche (Abbau ohne Neustart) | 0 |
| Chat-TTFT p95 (erstes Token, beim Client gemessen) | ≤ 1,5 × Baseline |
| `embedding_error` unter den Turns mit Suche | < 1 % |
| Fehlgeschlagene Turns (`--max-chat-error-rate`) | ≤ 1 % |
| Verbindungsspitze | ≤ `maxConnections` − 3 |
| Rückbau bis `minReplicas` | ≤ 600 s + n × 120 s |

Eine Prüfung ohne Daten (kein Turn mit Suche, kein geclaimter Auftrag) gilt
als verfehlt. Ergebnisdateien, Bericht und die Werte aus §13.1 gehören ins
Abnahmeprotokoll; erst damit sind die Gates aus Phase 5 messbar.

### 13.3 Testlauf (Administration → Benchmark)

**Stand:** Einstellungen und API-Vertrag sind da; die Ausführung der
Testläufe folgt mit dem nächsten Release. Bis dahin antworten Preflight,
Start, Liste und Abbruch mit 501, und das Einschalten bewirkt noch nichts.

Der Testlauf soll die Stichproben je OCR-Profil liefern, die P5-03 und
M1/P5-04 verlangen, ohne auf echte Last zu warten: Er verarbeitet den
mitgelieferten synthetischen Testsatz gescannter PDFs und/oder bis zu fünf
eigene Dateien (PDF, PNG, JPEG) mit den gewählten CPU-Profilen
(`ppocrv6_tiny`, `_small`, `_medium` und je `_structurev3`; nie VL, kein
LLM-Aufruf, keine Freigabe, kein Webhook). Die Aufträge laufen einzeln und
nur auf freien OCR-Slots; sie zählen in keiner Liste, Statistik und keinem
Gate aus §13.1 (`jobs.benchmark_run_id`). Die Gates bleiben also bei echten
Aufträgen; für P5-03 und M1 ist der Bericht des Testlaufs der Beleg fürs
Abnahmeprotokoll (§13.2). Ob der synthetische Testsatz die eigenen Dokumente
repräsentiert, entscheidet der Betrieb; im Zweifel eigene Dateien mitgeben.

**Einstellungen** (nur Administratoren, gespeichert in `runtime_settings`
unter `benchmark_test_runs`, von jedem Pod bei jedem Zugriff frisch gelesen):

| Einstellung | Standard | Bereich |
|---|---|---|
| Testläufe eingeschaltet | aus | an/aus |
| Höchstzahl Aufträge je Testlauf | 120 (6 Profile × 20) | 1–500 |
| Tageskontingent (Aufträge, 24 h rollend, ohne vor dem Start abgebrochene) | 240 | 1–2880, mindestens ein voller Lauf |

Ein unlesbarer gespeicherter Wert gilt feldweise als Standard; ein
Kontingent unter einem vollen Lauf gilt als die Höchstzahl je Lauf. Jede
Änderung steht im Audit-Log (`app.audit`, `benchmark_test_run_audit`).
API: `GET`/`PUT /api/v1/admin/benchmark/test-runs/settings`.

**Ablauf (folgt):** `GET …/preflight` prüft vor dem Start, ob Testläufe
eingeschaltet sind, die erlaubten Profile angeboten werden, weder ein
anderer Testlauf noch ein Re-Ingest noch eine Wiederherstellung läuft, das
Kontingent reicht und ein OCR-Worker antwortet. `POST …/runs` (multipart:
`profile_ids`, `repetitions` 1–50, `use_test_set`, `files`) startet einen
Lauf; höchstens einer läuft gleichzeitig, längstens 6 Stunden.
`GET …/runs` zeigt Fortschritt und Verlauf, `POST …/runs/<id>/cancel` bricht
ohne Ratenbegrenzung ab. Jeder Abbruch – durch einen Administrator, nach
6 Stunden oder durch Ausschalten (beim nächsten Publikations-Tick) – lässt
einen gerade laufenden Auftrag zu Ende laufen; er zählt im Bericht. Der
Bericht nennt je Profil Wartezeit, Dauer p50/p95, Seiten/s, Peak-RSS
p95/p99, Pipeline-Ladezeit, Verluste und Fallbacks und daraus den Vorschlag
`limits.memory` = 1,3 × p99 und das M1-Urteil. Start, Abweisung, Abbruch und
Abschluss kommen ins Audit-Log.

Abweisungen: 409 (ausgeschaltet, anderer Testlauf, Re-Ingest,
Wiederherstellung, Kontingent reicht nicht), 503 (kein OCR-Worker antwortet),
422 (ungültige Eingabe, mehr Aufträge als erlaubt), 413 (zu groß), 404
(unbekannter Lauf), 429 nur bei der Ratenbegrenzung. Ein Abbruch eines schon
abgebrochenen oder abgeschlossenen Laufs antwortet 200 mit dem Lauf.

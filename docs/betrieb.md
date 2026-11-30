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
| Weave-Tools | 8005 (REST) / 8008 (MCP) / 3001 (Chat) | keine | MCP-Dienst mit rechte-gebundener Suche; Chat-Oberfläche |

Dieselben sechs Dienste noch einmal, aus Betreibersicht: wo etwas eingestellt
wird, worauf es gebaut ist, und womit man sich bei ihm ausweist.

| Dienst | Verwaltung | Technik | Ausweis am Dienst |
|---|---|---|---|
| Weave-Ingest | **Eigene Oberfläche** — `/admin` für Nutzer, Teams, OIDC-Verbindungen, Worker-Logs, OCR-Profil und -Timeout, VL-Verbindungen, Chat & LLM (ADR-0007) und die **n8n-Bot-Verwaltung**; `/connections` für Webhooks, Wissensbereichsverwaltung unter `/admin`, technische Werkzeuge ebenfalls dort. Alles Übrige `deploy/.env` | FastAPI · SQLAlchemy + Alembic · Celery (Redis-DB 0) · PaddleOCR/PP-StructureV3 im eigenen Worker-Image · Next.js 16 + React 19 | Sitzungs-Cookie (undurchsichtig, in der DB nur als sha256) **oder** Personal-Token `pd_…`. Passwörter bcrypt mit Konto-Sperre; beliebig viele OIDC-Verbindungen (Auth-Code + PKCE); Herkunftsprüfung gegen CSRF auf jeder schreibenden Route |
| Weave-Knowledge | Keine Oberfläche, nur `deploy/.env`. Collections kommen per Registry-Sync aus Ingest, werden hier nie gepflegt | FastAPI · SQLAlchemy + Alembic · Celery (Redis-DB 1) · pgvector | Zwei Eingänge, zwei Verfahren: der Webhook prüft HMAC-SHA256 über den **rohen** Rumpf (er nimmt Schreibzugriffe an — ein Bearer würde nichts darüber sagen, ob der Rumpf unterwegs verändert wurde), die Lese-Endpunkte verlangen `KNOWLEDGE_API_TOKEN` als Bearer. Ohne gesetzten Wert `503`. `/health` bleibt frei |
| Weave-Retrieval | Keine Oberfläche, nur `deploy/.env` | FastAPI · SQLAlchemy auf einer reinen `SELECT`-Rolle · pgvector + tsvector · RRF · Cross-Encoder über HTTP | Dienst-Token `RETRIEVAL_API_TOKEN` als Bearer, konstante-Zeit-Vergleich, `503` wenn nicht gesetzt |
| Weave-Runtime | **Zwei Quellen, eine Liste:** YAML-Dateien im Volume `runtime_bots`, bei jedem Aufruf frisch von der Platte gelesen, plus die in Ingest gepflegten n8n-Bots, bei jedem Aufruf frisch über `/api/v1/internal/bots` geholt. Gleiche `id` heißt: der zentrale Eintrag gewinnt. Eine Änderung wirkt auf beiden Wegen ohne Neustart. Eigene Oberfläche hat der Dienst keine; alles Übrige `deploy/.env` | FastAPI · httpx · SSE · PyYAML. Ohne Datenbank | `RUNTIME_API_TOKEN` als Bearer. Stellt seinerseits Delegations-Token aus: HMAC-SHA256, fünf Minuten, mit dem erlaubten Collection-Umfang darin |
| Weave-API | `python -m app.cli create-user` / `create-token` im Container; keine Oberfläche. Identitäten kommen seit ADR-0006 ohnehin aus Ingest | FastAPI · SQLAlchemy + Alembic · authlib + joserfc | Personal-Token (in der DB nur als sha256) oder Sitzungs-Cookie. Angemeldet wird föderiert über Ingest — ersatzweise ein eigener OIDC-Anbieter. `INTROSPECTION_SERVICE_TOKEN` ist der Hauptschlüssel zur Token-Auflösung |
| Weave-Tools | Keine Oberfläche für Einstellungen, beide Teile nur `deploy/.env` | MCP-Dienst: FastAPI + `mcp`. Chat: Next.js 16 + React 19, spricht ausschließlich mit 8004 | **Zwei getrennte Ausweise pro Aufruf:** `X-Tools-Service-Token` beantwortet „darf dieses Deployment hier überhaupt anfragen", `Authorization` „wessen Rechte gelten für genau diesen Aufruf". Nie im selben Header, sonst ginge beides zusammen nicht |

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
cd deploy
cp .env.example .env    # Werte füllen, siehe Abschnitt 4

docker compose -f docker-compose.weave.yml -f docker-compose.local.yml up -d --build
```

Der OCR-Worker bringt PaddleOCR mit und ist mehrere GB groß; er hängt hinter
einem Profil, damit der Rest in Minuten hochkommt:

```bash
docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  --profile ocr up -d weave-ingest-worker
```

Beenden mit `down` (Daten bleiben in den Volumes), `down -v` löscht auch die
Datenbanken. Ist Port 3000 belegt, `FRONTEND_PORT` umsetzen — sonst bricht der
Start des ganzen Stacks ab.

---

## 3. Erstinbetriebnahme

Die Service-Credentials werden vor dem ersten Start durch CI/CD oder einen
Secret-Manager bereitgestellt. Ein persönlicher Admin-Token ist für Knowledge
nicht mehr erforderlich.

1. **Secrets einmalig erzeugen und speichern**, etwa mit `openssl rand -hex 32`.
  `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` ist ein dediziertes Service-Credential.
  `weave_config.py render` spiegelt es für Ingest nach
  `KNOWLEDGE_INGEST_API_TOKEN`; Knowledge erhält denselben Wert im Container
  als `WEAVE_INGEST_API_TOKEN`. Es erlaubt ausschließlich Registry-Lesen und
  freigegebene Snapshots, keine Benutzerverwaltung oder Entwürfe.
2. **Erstadmin optional automatisieren:** `BOOTSTRAP_ADMIN_USERNAME`,
  `BOOTSTRAP_ADMIN_EMAIL` und die Secret-Quelle `WEAVE_BOOTSTRAP_ADMIN_PASSWORD`
  vor dem Rendern setzen. Im Container heißt das Passwort
  `BOOTSTRAP_ADMIN_PASSWORD`. Nach den Migrationen legt Ingest den ersten
  Admin an, sofern noch kein Benutzer existiert. Wiederholungen ändern weder
  Benutzer noch Passwörter. Ohne diese Variablen bleibt die Setup-Seite verfügbar;
  teilweise gesetzte Bootstrap-Werte führen zu einem Startfehler.
3. **Deployment starten.** Bei Helm `secrets.existingSecret` verwenden. Das
  referenzierte Secret muss beide Schlüssel `KNOWLEDGE_INGEST_API_TOKEN` und
  `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` mit identischem Inhalt enthalten.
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

## 4. Pflichtwerte

Ohne diese startet der Dienst nicht oder verweigert fail-closed die Arbeit.

| Dienst | Variable | Wofür |
|---|---|---|
| Ingest | `SECRET_KEY` | Verschlüsselt gespeicherte Zugangsdaten. Pflicht, sobald die DB nicht SQLite ist |
| Ingest | `REDIS_URL` | Celery-Broker für die OCR-Verarbeitung — logische DB `0` |
| Ingest | `CORS_ORIGINS` | Erlaubte Frontend-Herkunft, zugleich CSRF-Schutz |
| Knowledge | `WEAVE_INGEST_BASE_URL` | Woher Markdown und Registry geholt werden |
| Ingest | `KNOWLEDGE_INGEST_API_TOKEN` | Service-Credential für Registry und freigegebene Snapshots |
| Knowledge | `WEAVE_INGEST_API_TOKEN` | Derselbe Wert wie Ingests `KNOWLEDGE_INGEST_API_TOKEN` |
| Knowledge | `WEAVE_INGEST_WEBHOOK_SECRET` | Prüft eingehende Events. Ohne Wert: `503` — dieser Endpunkt schreibt in den Index |
| Knowledge *(sobald die Lese-API genutzt wird)* | `KNOWLEDGE_API_TOKEN` | Service-Auth für `/documents` und `/collections`. Ohne Wert: `503`; Indizierung, Webhook und `/health` laufen weiter |
| Retrieval | `RETRIEVAL_API_TOKEN` | Service-Auth. Ohne Wert antwortet jeder Aufruf mit `503` |
| Runtime | `RUNTIME_API_TOKEN` | Nimmt nur Aufrufe des Gateways an |
| Runtime | `WEAVE_DELEGATION_SECRET` | Signiert Delegations-Token. Ohne Wert wird keines ausgestellt |
| Ingest + Runtime | `CHAT_CONFIG_SERVICE_TOKEN` | Schützt die interne Projektion der zentralen Chat-Konfiguration samt entschlüsseltem Provider-Key (ADR-0007). Ein geteilter Wert: Ingest prüft, Runtime ruft |
| API | `INTROSPECTION_SERVICE_TOKEN` | Erlaubt anderen Diensten, Tokens prüfen zu lassen |
| API | `SECRET_KEY` (`WEAVE_API_SECRET_KEY`) | Signiert den OIDC-Login-State. Zufällig, mindestens 32 Zeichen — sonst startet Weave-API nicht |
| Tools | `TOOLS_API_TOKEN` | Service-Auth der REST-Oberfläche |
| Tools | `WEAVE_DELEGATION_SECRET` | Prüft Delegations-Token. Ohne Wert: `503` |
| Tools | `INTROSPECTION_SERVICE_TOKEN` | Fragt Weave-API, wem ein Token gehört |
| Ingest + Tools | `TOOLS_INTROSPECTION_TOKEN` | Schützt Ingests Introspektion technischer Identitäten (`wti_…`-Token). Ein geteilter Wert: Ingest prüft, Tools weist vor |
| Tools | `RETRIEVAL_API_TOKEN` | Sucht im Auftrag des Aufrufers |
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
| `TOOLS_INTROSPECTION_TOKEN` | Ingest (prüft), Tools (weist vor) | Technische Identitäten werden nicht aufgelöst — jede Integration mit `wti_…`-Token bekommt 401 |
| `RETRIEVAL_API_TOKEN` | Retrieval (besitzt), Runtime, API, Tools | Retrieval antwortet 401, Aufrufer melden 502 — sieht aus wie ein Ausfall |
| `RUNTIME_API_TOKEN` | Runtime (besitzt), API | Jeder Chat endet in 502 |
| `WEAVE_INGEST_WEBHOOK_SECRET` | Ingest (Webhook-Verbindung), Knowledge | Events werden mit 401 abgewiesen — Dokumente erscheinen nie im Index |
| `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL` | Knowledge (indiziert), Retrieval (sucht) | **Kein Fehler.** Vektorsuche liefert kommentarlos nichts |
| `EMBEDDING_DIMENSION` | Knowledge (Spaltenbreite), Retrieval | Ändern heißt: Migration *und* vollständiger Reindex |
| `EMBEDDING_API_KEY` ↔ `EMBEDDINGS_API_TOKEN` | Knowledge/Retrieval (senden), Weave-Embeddings (prüft) | Nur relevant, wenn `EMBEDDING_BASE_URL` auf Weave-Embeddings zeigt — sonst `401` von jedem Embed-Aufruf |
| `RERANK_API_KEY` ↔ `RERANKER_API_TOKEN` | Retrieval (sendet), Weave-Reranker (prüft) | Nur relevant, wenn `RERANK_BASE_URL` auf Weave-Reranker zeigt — sonst **kein Fehler**, nur `rerank_error` im Trace (der Reranker degradiert leise, siehe Abschnitt 7) |

Ohne Klartext prüfen — Fingerabdrücke vergleichen:

```bash
for c in weave_runtime weave_tools_backend; do
  echo -n "$c: "
  docker exec $c printenv WEAVE_DELEGATION_SECRET | shasum | cut -c1-8
done
# Zwei gleiche Zeilen = gut.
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
Fehlt bei Ingest sowohl `DATABASE_URL` als auch die vollständige Kombination
aus Host, Datenbank und Benutzer, fällt der Dienst still auf SQLite zurück. Bei
Retrieval ist der SQLite-Pfad sogar die Voreinstellung. Nach dem Start einmal
`printenv DATABASE_URL` im Container lesen.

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

---

## 7. Echte Provider

Voreingestellt laufen Embeddings, LLM und Reranker als Attrappen: die Kette
funktioniert vollständig, ohne Schlüssel und ohne Kosten.

| Wofür | Variablen | Wo |
|---|---|---|
| Embeddings | `EMBEDDING_PROVIDER=openai`, `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSION` | Knowledge **und** Retrieval, zeichengleich (eine einzige `x-embedding-env`-Compose-Variable, siehe `deploy/docker-compose.weave.yml`) |
| Sprachmodell | Primär **Ingest → Administration → Chat & LLM**; `CHAT_CONFIG_SERVICE_TOKEN` zwischen Ingest/Runtime. `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_DEFAULT_MODEL` bleiben der Standalone-Fallback | Ingest verwaltet, Runtime führt aus |
| Reranker | `RERANK_PROVIDER=api`, `RERANK_BASE_URL`, `RERANK_API_KEY`, `RERANK_MODEL` | nur Retrieval |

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
setzen) ohne Herzschlag als verwaist: die erneut zugestellte Aufgabe übernimmt
ihn dann von vorn, und die Anzeige erlaubt einen neuen Start.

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

Beide Modelldienste (`weave-embeddings`, `weave-reranker`, im Weave-Tools-Repo)
laden ein fest vorgegebenes Modell. Bevor dort Code entstand, wurde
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
| weave-embeddings | `intfloat/multilingual-e5-small` | eigener ONNX-Export des Modells + `onnxruntime` | **384** | ~448 MiB (`onnx/model.onnx`) | ~1,3 ms/Satz (Batch 32) |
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
cd deploy
# Je einen Token erzeugen -- siehe Abschnitt 4/5, nicht wiederverwenden:
openssl rand -hex 32   # -> EMBEDDINGS_API_TOKEN in .env
openssl rand -hex 32   # -> RERANKER_API_TOKEN in .env

docker compose -f docker-compose.weave.yml -f docker-compose.local.yml \
  up -d weave-embeddings weave-reranker
```

Auf `warm: true` warten, statt den reinen HTTP-Status zu vertrauen — beide
`/health`-Antworten sind während des ersten Modell-Downloads trotzdem `200`:

```bash
watch -n5 curl -s http://localhost:8006/health   # weave-embeddings
watch -n5 curl -s http://localhost:8007/health   # weave-reranker
```

`weave-embeddings` lädt beim allerersten Start ~448 MiB, `weave-reranker`
~2,3 GB — je nach Netz Sekunden bis mehrere Minuten. **Die Dimension aus
`/health` lesen, nicht hart eintragen:**

```bash
curl -s http://localhost:8006/health
# {"status":"ok","model":"intfloat/multilingual-e5-small","dimension":384,"threads":10,"warm":true}
```

Dieser `dimension`-Wert (hier: `384`) ist der, den `EMBEDDING_DIMENSION` gleich
bekommt — nicht blind der Wert aus dieser Anleitung, falls `EMBEDDINGS_MODEL`
inzwischen auf ein anderes e5-Modell (`-base`, `-large`) geändert wurde.

In `deploy/.env` ergänzen:

```bash
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=http://weave-embeddings:8000
EMBEDDING_API_KEY=<== derselbe Wert wie EMBEDDINGS_API_TOKEN oben>
EMBEDDING_MODEL=intfloat/multilingual-e5-small
EMBEDDING_DIMENSION=384                          # aus GET /health gelesen, siehe oben

RERANK_PROVIDER=api
RERANK_BASE_URL=http://weave-reranker:8000
RERANK_API_KEY=<== derselbe Wert wie RERANKER_API_TOKEN oben>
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
  up -d weave-knowledge weave-knowledge-worker weave-retrieval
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
  up -d --build weave-knowledge weave-knowledge-worker weave-retrieval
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
curl -s -X POST http://localhost:8002/api/v1/search \
  -H "Authorization: Bearer $RETRIEVAL_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"query": "<ein Satz aus einem bereits indizierten Dokument>"}'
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
  `Retry-After`. Details: `services/embeddings/README.md`.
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
docker compose -f deploy/docker-compose.weave.yml up -d weave-knowledge weave-knowledge-worker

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
| `INGEST_LOGIN_URL` | API | `http://localhost:3002/login` |
| `INGEST_API_URL` | API | `http://weave-ingest-backend:8000` |
| `WEAVE_HANDOFF_SECRET` | beide | einmal erzeugen, geteilt |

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

Zwei Dinge, die still schiefgehen:

- **Das Team entscheidet über die Collections.** Weave-API liest bei jeder
  Anmeldung Team und Admin-Rechte neu aus Ingest. Der Teamname muss
  *zeichengleich* in `read_teams` der Collection stehen — sonst meldet sich
  jemand erfolgreich an und findet nichts.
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
| `OIDC_TEAM_CLAIM` | Aus welchem Claim das Team gelesen wird. Leer heißt: Nutzer ohne Team und damit ohne lesbare Collections |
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
(`/internal/mcp-oauth/introspect`): Der Access-Token muss dafür denselben
Gruppen-Claim tragen wie das ID-Token (Keycloak: Group-Membership-Mapper
auch für den Access-Token; Entra: Gruppen-Claim im Access-Token der
MCP-App-Registrierung), sonst gilt er als inaktiv — mit Warnung im Auth-Log,
die den Grund nennt (Claim fehlt oder kein Mitglied). **Technische
Identitäten** (`wti_…`) sind davon unberührt: Sie gehören zu keinem Konto
und keinem IdP, ihre Rechte sind allein die eingetragenen Wissensräume.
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
- **Fehlt der Claim, ändert sich nichts** — weder Teams noch Rolle. Bei Entra ID
  passiert das bei zu vielen Gruppen (Overage, `_claim_names`).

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
| `WEAVE_DELEGATION_SECRET` | Runtime, Tools | Signiert und prüft das Token. Zeichengleich, sonst geht nichts |
| `DELEGATION_TOKEN_TTL_SECONDS` | Runtime | Gültigkeit, Vorgabe 300 Sekunden |
| `TOOLS_BASE_URL` | Runtime | Wird dem Flow mitgegeben, damit er zurückfindet |
| `N8N_ALLOWED_BASE_URLS` | Runtime | Erlaubte Webhook-Adressen. Leer heißt: n8n-Bots abgeschaltet |
| `TOOLS_API_TOKEN` | Tools | Muss im Flow als eigene Zugangsdaten hinterlegt werden — ein Service-Geheimnis gehört nicht in einen Payload |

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

---

## 10. Selbsttest

```bash
# 1 — Alle Dienste erreichbar
for p in 8001 8002 8003 8004 8005; do curl -s localhost:$p/health; done
curl -s localhost:8000/api/v1/health   # Ingest hat einen eigenen Pfad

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
| MCP antwortet `503` | `WEAVE_DELEGATION_SECRET` oder `TOOLS_API_TOKEN` nicht gesetzt |
| Login schlägt mit `403` fehl | Frontend-Adresse fehlt in `CORS_ORIGINS` |
| SSO-Routen antworten `404` | Nur eines von Issuer und Client-ID gesetzt |

---

## 11. Deklarative Konfiguration (`weave.yaml`)

Die Abschnitte 4 und 5 oben sind von Hand erhoben — jemand hat die neun
`config.py`/`.env.example`-Dateien gelesen und in eine Tabelle übertragen.
`weave.yaml` im Repo-Wurzelverzeichnis macht diese Tabelle maschinenlesbar
und **erzeugt** daraus `deploy/.env`, statt dass sie nur Referenz für
Handarbeit bleibt: Handarbeit an der `.env`-Datei entfällt damit vollständig.

Die Datei kennt zwei Blöcke:

- **`shared`** — Werte, die mehrere Dienste **zeichengleich** brauchen: die
  sieben aus Abschnitt 5 (Delegations-Secret, Introspection-Token,
  Retrieval-Token, Runtime-Token, Webhook-Secret, sowie Embedding-Modell und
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
# — wie, ist egal). Ohne einen der elf nennt `render` alle fehlenden
# Variablen auf einmal und bricht ab, statt eine Teil-Datei zu schreiben:
export WEAVE_POSTGRES_PASSWORD=... WEAVE_REDIS_PASSWORD=... \
       WEAVE_RETRIEVAL_DB_PASSWORD=... WEAVE_DELEGATION_SECRET=... \
       INTROSPECTION_SERVICE_TOKEN=... RETRIEVAL_API_TOKEN=... \
       RUNTIME_API_TOKEN=... WEAVE_KNOWLEDGE_WEBHOOK_SECRET=... \
       WEAVE_INGEST_SECRET_KEY=... WEAVE_KNOWLEDGE_INGEST_API_TOKEN=... \
       TOOLS_API_TOKEN=...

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
#    Exit-Code ungleich 0 bei jedem Befund.
```

`check` lässt sich mit wiederholtem `--service-env DIENST=PFAD` auch gegen
einzelne, von Hand gepflegte `.env`-Dateien richten — für den Betrieb ohne
docker compose (jeder Dienst als eigener `uvicorn`-Prozess mit seiner
eigenen `.env`, siehe die `.env.example`-Kopfzeilen der einzelnen Dienste),
wo Werte am ehesten unbemerkt auseinanderlaufen, weil jeder Prozess seine
eigene Datei liest statt derselben `deploy/.env`.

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
  Reranking, Wissensgedächtnis, VL-Verbindungen, OIDC-Anbieter).
  Verschlüsselte Schlüssel erscheinen nur als `has_…`.
- **Export** als `.env` (nur Werte, die vom Standard abweichen; Secrets als
  auskommentierte Zeilen ohne Wert) oder als JSON (Umgebung und manuelle
  Einstellungen). Kein Export enthält ein Secret im Klartext.

Die Seite ändert nichts: Die Konfiguration bleibt bei `weave.yaml` bzw. den
Helm-Values. Gilt nur für Weave Ingest; die anderen Dienste zeigt sie nicht.
API: `GET /api/v1/admin/config`, `POST /api/v1/admin/config/checks/{database|redis|s3|backup_dir}`,
`GET /api/v1/admin/config/export?format=env|json` (nur Administratoren).

## 12. Desaster-Recovery

Weave Ingest exportiert und importiert alle bestehenden Daten (Nutzer,
Wissensbereiche, Aufträge, Verbindungen samt Zugangsdaten, Dateien) in ein
einzelnes, passphrase-verschlüsseltes Archiv — über Admin →
„Sicherung & Wiederherstellung" (als Download oder in einen S3-Bucket) oder
gleichwertig per CLI
(`python -m app.cli backup export|import`, siehe `app/cli.py`).

**Nicht enthalten:** Chat-Unterhaltungen (Weave-API), lokale, dateibasierte
Bot-YAMLs, Modell-Caches, Redis-Inhalte (Ratenbegrenzung, Sitzungscache) und
der Wissensindex selbst. Nach einer Wiederherstellung werden alle
Veröffentlichungen ohne bestätigte Auslieferung automatisch erneut über die
bestehende Publikations-Outbox eingereiht — die eigentliche Neuindizierung
läuft danach von selbst, sobald ein Ingest-Worker läuft (ohne laufenden
Worker bleibt sie ausstehend; der Wiederherstellungsbericht sagt das
ausdrücklich).

### Regelmäßige Sicherung

In Admin → „Sicherung & Wiederherstellung" → Export eine Passphrase (zweimal,
mindestens 12 Zeichen) vergeben und „Sicherung erstellen" klicken. Der Browser
lädt das Archiv direkt herunter: Der Server erzeugt es während des Downloads
aus einem einheitlichen Datenbankstand und bewahrt **keine** Kopie auf — die
Liste darunter ist nur noch der Verlauf. **Die Passphrase wird
nirgends auf dem Server gespeichert** — sie getrennt vom Archiv selbst
aufbewahren (Passwort-Manager, Tresor), sonst ist das Archiv im Notfall
wertlos. Die 12-Zeichen-Mindestlänge wird nur von der Web-Oberfläche
durchgesetzt; über `python -m app.cli backup export` lässt sich auch eine
kürzere Passphrase setzen — auch dort eine mindestens ebenso starke wählen.

Über die Oberfläche lassen sich Archive bis `BACKUP_MAX_UPLOAD_BYTES`
(Standard 2 GiB) wiederherstellen. Größere Archive — typisch beim Umzug
zwischen Installationen — direkt im Backend-Container importieren:

```bash
kubectl cp weave.weave-backup.tar.gz <namespace>/<ingest-backend-pod>:/scratch/
kubectl exec -it -n <namespace> <ingest-backend-pod> -- sh -c 'read -rs WEAVE_BACKUP_PASSPHRASE && export WEAVE_BACKUP_PASSPHRASE && python -m app.cli backup import --file /scratch/weave.weave-backup.tar.gz --admin-username <admin>'
```

Der zweite Befehl wartet auf die Passphrase (Eingabe unsichtbar); sie landet
so weder in der Shell-Historie noch in einer Prozessliste.

### Sicherung in S3

Ist `S3_BUCKET` gesetzt (Abschnitt 6.1), lässt sich beim Erstellen statt
„Als Datei herunterladen“ auch „In S3 speichern“ wählen — unabhängig davon,
ob `OBJECT_STORAGE_BACKEND` `db` oder `s3` ist. Der Server erzeugt das
Archiv im Hintergrund und lädt es direkt als mehrteiligen Upload nach
`<S3_KEY_PREFIX>backups/<Zeitstempel>-<ID>.weave-backup.tar.gz`; auf dem
Pod wird nichts zwischengespeichert. Fortschritt und Ablageort
(`s3://…`) stehen im Verlauf. Es gelten dieselben S3-Einstellungen
(Endpoint, Zugangsdaten, `S3_SSE`/`S3_KMS_KEY_ID`) und Rechte wie für den
Objektspeicher. Das Archiv ist mit der Passphrase verschlüsselt wie ein
heruntergeladenes; die Passphrase gehört auch hier nicht in denselben
Bucket.

Der Bereich „Sicherungen in S3“ listet die Archive direkt aus dem Bucket —
also auch solche einer anderen Installation mit demselben Bucket und Präfix.
Von dort lässt sich ein Archiv wiederherstellen (Passphrase, bei nicht
frischem Ziel „Vorhandene Daten überschreiben“) oder endgültig löschen.
Zum Wiederherstellen lädt der Pod das Archiv zuerst in sein
Sicherungsverzeichnis (`BACKUP_DIR`); dafür gilt dieselbe Grenze
`BACKUP_MAX_UPLOAD_BYTES` wie beim Hochladen. Größere Archive mit
`aws s3 cp` holen und per CLI importieren (oben). Aufbewahrung und Löschung
alter Archive regelt am besten eine Lifecycle-Regel auf
`<S3_KEY_PREFIX>backups/`. Einen Eintrag im Verlauf zu löschen, entfernt
das Archiv im Bucket nicht — das geht nur in der Liste „Sicherungen in S3“.

Ein Sicherungs- oder Wiederherstellungslauf, dessen Pod unterwegs beendet
wurde, gilt nach `BACKUP_RUN_STALE_SECONDS` (Standard 6 h) als abgebrochen und
blockiert danach keine neuen Läufe mehr.

### Notfall: Neuinstallation und Wiederherstellung

1. Weave Ingest frisch installieren (leere Datenbank, leerer Speicher-Ordner).
2. Den ersten Administrator anlegen — über `POST /auth/setup` oder die
   `BOOTSTRAP_ADMIN_*`-Variablen (Abschnitt 3). Das muss **nicht** dieselbe
   Person sein, die die ursprüngliche Sicherung erstellt hat.
3. Als dieser Administrator zu Admin → „Sicherung & Wiederherstellung" →
   Wiederherstellung gehen. Eine frische Installation wird ohne weiteres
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
   Ingest-Worker läuft (kein manueller Schritt nötig) — siehe oben. Bleiben
   danach einzelne Veröffentlichungen unerwartet unausgeliefert, lässt sich
   derselbe Neuaufbau manuell über Admin → „Betrieb" → „Werkzeuge" →
   „Index-Wartung" → „Index aus Freigaben neu aufbauen" erneut anstoßen. Steht
   stattdessen der bestehende Bestand in Zweifel (z. B. nach einem
   Embedding-Wechsel während der Wiederherstellung), berechnet „Alles neu
   berechnen" unter Admin → „KI" → „Suche und Modelle" → „Embedding-Wechsel"
   alle Chunks und Wissenskarten neu, statt nur ausstehende Freigaben erneut
   einzureihen.

### Was im Notfall sonst nötig ist

Ist die Passphrase bekannt, sind keine weiteren Geheimnisse neu zu
vergeben — alle `*_encrypted`-Spalten (OIDC-Client-Secrets,
Import-Zugangsdaten, API-Schlüssel der Modell-Provider, Webhook-Secrets,
Bot-Auth-Token) werden mit der Passphrase entschlüsselt und unter dem neuen
`SECRET_KEY` der frischen Installation wieder verschlüsselt. Ist die
Passphrase verloren, ist das Archiv nicht mehr entschlüsselbar — dann bleibt
nur, alle darin enthaltenen Zugangsdaten (siehe obige Liste) auf den
jeweiligen Gegenstellen neu auszustellen und in der frischen Installation
erneut einzutragen.

---

## 13. Skalierung im Cluster (Helm)

Diese Chart-Version ist für **neue Installationen**: Es gibt kein
gemeinsames Dateivolume mehr (die früheren Werte `persistence.*` und das
PVC `ingest-storage` entfallen). Originale, Ergebnisse und Bilder liegen in
PostgreSQL oder S3 (Abschnitt 6.1); jeder Pod hat nur ein flüchtiges
`/scratch` (`emptyDir`).

| Stellschraube | Wirkung |
|---|---|
| `ingestWorker` | OCR-Pool, bedient nur die Queue `weave.ingest.ocr`. `scratch.sizeLimit` ≈ Concurrency × 3 × Uploadgröße + 1 GiB. |
| `ingestWorkerIo` | Alles andere (Confluence-Import, Webhooks, Freigaben, Ticks) auf `weave.ingest.default`, `concurrency` 4. |
| `autoscaling.<workload>` | HPA nach CPU (braucht `resources.requests.cpu`). |
| `autoscaling.ingestWorker.engine: keda` | KEDA statt HPA für den OCR-Pool: skaliert nach wartenden (Redis) und laufenden (PostgreSQL) Aufträgen. Setzt den KEDA-Operator voraus; ohne ihn bricht das Rendern ab. |
| `autoscaling.toolsMcp` | HPA für den MCP-Server; er läuft zustandslos, jede Replik beantwortet jeden Aufruf. |
| `<workload>.dbPool` | Verbindungen je Prozess. |
| `postgresql.maxConnections` | Standard 200; im Modus `bundled`/`cnpg` am Server gesetzt, bei `external` nur geprüft. |

Beim Rendern rechnet das Chart das **Verbindungsbudget** nach: Summe über
alle Datenbank-Workloads aus maximaler Replikenzahl × Verbindungen je Pod
plus `postgresql.reservedConnections`. Liegt die Summe über
`postgresql.maxConnections`, bricht `helm template`/`helm upgrade` mit einer
Aufstellung je Workload ab. Die Vorgaben passen in 200 Verbindungen; mehr
Repliken erfordern ein höheres `maxConnections` (etwa 5–10 MB RAM je
Verbindung am Datenbankserver) oder einen Pooler.

Mehrere Repliken von Backend, Knowledge und API dürfen gleichzeitig starten:
Alembic nimmt vor dem Migrieren eine Advisory-Sperre, die übrigen warten.
Mehrere Ingest-Worker sind sicher, weil jeder Auftrag ein Übernahme-Token
mit Heartbeat trägt; ein beim Herunterskalieren abgebrochener Auftrag wird
nach etwa zwei Minuten neu eingestellt (`terminationGracePeriodSeconds`
des OCR-Pools: 120 s).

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
Fehler. Ein hängender Run zählt weiterhin gegen das Limit aktiver Runs eines
Nutzers, bis der Reaper ihn fortsetzt oder er abgebrochen wird.

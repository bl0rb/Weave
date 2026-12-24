# Weave-Knowledge

## Einordnung

Weave-Knowledge ist die **Index-Pipeline** des Weave-Systems. Sie konsumiert freigegebene, strukturierte Dokumente aus Weave-Ingest und transformiert sie in durchsuchbare Embeddings, die in einer vektorisierten Postgres-Datenbank persistiert werden. Damit besitzt die Plattform einen kontrollierten internen Indexierungsweg statt direkter Pushes an externe Wissenssysteme.

## Zweck

- Strukturbewusstes Chunking von Dokumenten (ATX-Headings, `<!-- page:N -->`-Marker, GFM-Tabellen, Confluence-Breadcrumbs)
- Idempotente Verarbeitung des `document.released`-Events von Weave-Ingest (Deduplication über `release_id`); `document.processed` wird authentifiziert mit `awaiting_release` bestätigt und indexiert nichts.
- Metadata-Enrichment aus YAML-Frontmatter: Maßgeblich ist das Frontmatter des heruntergeladenen, hash-geprüften Release-Snapshots, nicht das Event (`app/workers/tasks.py`). Daraus kommen `documents.team`, `department`, `tags` (Liste, leer wenn fehlend; nur solange `documents.live_tags` `NULL` ist, sonst gelten die Live-Tags von Weave-Ingest), `valid_from`/`valid_until` und das ganze Frontmatter als `documents.frontmatter`; je Chunk schreibt `app/services/enrichment.py` `source`, `original_filename`, `team`, `department`, `document_version`, `engine`, `collection`, Herkunft (`source_kind`, `source_url`, `uploaded_by`, `uploaded_at`, `fetched_at`, `legal_status`), nicht-leere `tags` (die Live-Tags, wenn gesetzt), Seiten, `heading_path` und die Confluence-Felder in `chunks.meta`. `language` und `document_type` landen nur in `documents.frontmatter` (Weave-Retrieval liest sie dort nach). Nennt der Snapshot einen anderen Wissensbereich als das Event, schlägt der Index-Lauf fehl.
- Abstraktion von Embedding-Providern
- Persistierung in PostgreSQL mit pgvector für Vektorsuche und tsvector-Indizes für Fulltext-Matching

## Verantwortlichkeiten

- Event-Listening und Fehlerbehandlung (mit Retry-Logik)
- Dokumenten-Parsing und intelligentes Chunking
- Embedding-Generation über Provider-Interface
- Datenbankschema-Verwaltung und Indexoptimierung
- Telemetrie und Monitoring der Pipeline
- Widerspruchs-Kandidaten (`app/services/contradictions.py`, `CONTRADICTION_CHECK_ENABLED`, Standard `true`): nach jedem Index-Lauf werden Chunks des neuen Dokuments mit Chunks anderer indexierter Dokumente desselben Wissensbereichs verglichen (eigene Versionskette ausgenommen). Kandidat ist ein Paar mit Kosinus-Ähnlichkeit ≥ `CONTRADICTION_MIN_SIMILARITY` (0.86), dessen Fakten-Tokens (Daten, Beträge, Prozente, Fristen wie „30 Tage“) sich unterscheiden, obwohl sie dasselbe Bezugswort tragen (Anker: das nächste Inhaltswort direkt davor bzw. danach, z. B. „Kündigungsfrist 30 Tage“ vs. „Kündigungsfrist 14 Tage“; bei Einheiten-Fakten genügen ersatzweise zwei gemeinsame Kontextwörter). Code, Link-Ziele, URLs, E-Mail-Adressen, UUIDs/IDs und Pfade werden vorher ausgeblendet, Verweiswörter wie „siehe“, „FAQ“, „Seite“ zählen nie als Anker. Jede Meldung trägt `conflicts` (`label`, `value`, `other_value`); höchstens `CONTRADICTION_MAX_REPORTS_PER_DOCUMENT` (10) pro Dokument. Reine Heuristik: sie meldet nur *mögliche* Widersprüche best effort an Weave-Ingest (`POST /api/v1/quality/contradictions`, Prüfaufgabe für die Wissensverantwortlichen) und lässt den Index-Lauf nie scheitern.
- Wissensgedächtnis ([ADR-0009](../../docs/adr/0009-wissensgedaechtnis.md), `KNOWLEDGE_MEMORY_MODE`, Standard `off`): nach jeder Änderung an einem Wissensbereich, entprellt über den Collection-Sync-Tick, eine Zusammenfassung pro Dokument und eine Übersicht pro Bereich in `knowledge_memory` (`app/services/memory.py`, Task `weave.knowledge.build_memory`). Im Modus `llm` mit dem LLM-Zugang des jeweiligen Wissensbereichs ([ADR-0011](../../docs/adr/0011-llm-zugang-je-wissensbereich.md): eigener Zugang, sonst der freigegebene zentrale Chat-Provider), ohne Zugang oder bei Ausfall extraktiv ohne LLM.

## Nicht-Ziele / Abgrenzung

- **Kein OCR**: Nur bereits extrahierte Textinhalte
- **Keine Suche**: Suche ist Aufgabe von Weave-Retrieval
- **Kein Chat**: Konversations-Management gehört zu Weave-Runtime und Weave-API
- Keine Authentifizierung: Nutzer-Auth erfolgt downstream

## Schnittstellen

**Input:**
- Signierter interner Event-Endpunkt für Weave-Ingest (`POST /api/v1/events/ingest`, Header `X-Weave-Ingest-Signature`/`-Timestamp`/`-Event-Id`, Secret `WEAVE_INGEST_WEBHOOK_SECRET`, ohne Secret `503`): `document.released` wird indexiert, `document.withdrawn` zieht ein Dokument zurück (Vektoren löscht danach der Task `weave.knowledge.delete_vectors`), `document.processed` nur mit `awaiting_release` quittiert; [`document.metadata`](../../contracts/events/document.metadata.md) ändert Einstufung und Prüftermine eines Dokuments ohne Index-Lauf, mit dem optionalen Feld `tags` auch `documents.tags`, `documents.live_tags` und `chunks.meta.tags` (fehlt es, bleiben die Tags) (`404`: Dokument noch nicht bekannt, `503`: gerade von einem Index-Lauf gesperrt; Ingest wiederholt beides); der dedizierte `collection.updated`-Hinweis löst einen vollständigen Registry-Abruf aus und enthält selbst keine ACL; jeder andere Event-Typ (z. B. `document.review_due`) wird mit `204` ignoriert (`app/api/events.py`).
- `GET /api/v1/documents` (Filter `status`, `team`, `limit` ≤ 200), `GET /api/v1/documents/{id}`, `GET /api/v1/collections`: Betriebs-/Debug-Sicht mit `KNOWLEDGE_API_TOKEN` (`app/api/routes.py`)
- `POST /api/v1/indexing/status` und `/api/v1/indexing/diagnostics`: von Weave-Ingest signierte Index-Status-Abfragen (`app/api/indexing.py`, `contracts/indexing-status.md`)
- Admin-Routen mit `KNOWLEDGE_ADMIN_TOKEN`: `GET /workers`, `GET /api/v1/internal/documents`, `POST /api/v1/internal/reindex`, `GET /api/v1/internal/reindex/status`, `GET /api/v1/internal/stats`, `GET /api/v1/internal/memory/status`, `POST /api/v1/internal/memory/rebuild` (siehe „Status“ unten)
- `GET /health` (ohne I/O, Liveness) und `GET /ready` (`SELECT 1`, Readiness)

**Output:**
- PostgreSQL + pgvector: Persistierte Embeddings mit Metadaten
- `knowledge_memory`: Dokument-Zusammenfassungen und Bereichs-Übersichten (Lesezugriff durch Weave-Retrieval, `contracts/chunk-store.md`)
- Interner Zustand: Content-SHA256 für Idempotenz-Tracking

**Abhängigkeiten:**
- Embedding-Provider über `EMBEDDING_PROVIDER`: `fake` (Default, Tests) oder `openai` (OpenAI-kompatibler Endpunkt, z. B. Weave-Embeddings)
- Weave-Ingest: Release-Snapshot, Collection-Registry, Qualitätsmeldungen (Widersprüche)
- Redis als Celery-Broker
- PostgreSQL 14+ mit pgvector Extension

## Entwicklung

Das Backend liegt unter `backend/` und folgt demselben Layout wie Weave-Ingest
(`app/{core,models,schemas,api,services,workers}`, `alembic/`, `tests/`).

### Setup

```bash
cd backend
python3.12 -m venv ../.venv
../.venv/bin/pip install -r requirements.txt
cp ../.env.example ../.env   # und Werte anpassen
```

Ohne weitere Konfiguration läuft der Service gegen eine lokale SQLite-Datei
(`DATABASE_URL`-Default) -- für pgvector-Vektorspalten und die
`tsvector`-Volltextspalte ist eine echte PostgreSQL-Instanz mit installierter
`vector`-Extension nötig (siehe `alembic/versions/0001_init.py`).

### Tests

```bash
cd /pfad/zu/Weave-Knowledge
.venv/bin/python -m pytest backend/tests -q
```

Die Testsuite läuft komplett gegen SQLite (kein Postgres/Redis nötig) --
inklusive eines eigenen `alembic upgrade head`/`downgrade base`-Durchlaufs
gegen eine frische SQLite-Datei (`backend/tests/test_migrations.py`), der die
Postgres-only-Teile der Migration (pgvector-Spalte, generierte
`tsvector`-Spalte + GIN-Index) automatisch überspringt.

### Alembic

```bash
cd backend
../.venv/bin/alembic upgrade head      # Migrationen anwenden
../.venv/bin/alembic downgrade base    # zurückrollen
../.venv/bin/alembic revision -m "..."  # neue Migration anlegen
```

`DATABASE_URL` (Env-Var oder `.env`) bestimmt das Ziel; ohne echte Postgres-
Verbindung läuft `alembic upgrade head` gegen die konfigurierte SQLite-Datei.

Zwei Migrationen brauchen im Betrieb Aufmerksamkeit (`docs/betrieb.md` §3.7):
`0015_document_metadata` (Einstufung, Prüftermine, Gültigkeit; sperrt `documents`
und wartet dafür auf laufende Index-Aufträge) und `0016_chunks_fts_languages`
(Volltext-Indexe für Wortformen; läuft außerhalb der Migrationstransaktion und
lässt Schreibzugriffe auf `chunks` warten). `0017_document_live_tags` legt nur
die Spalte `documents.live_tags` an; die Werte kommen danach mit
`document.metadata` von Weave-Ingest. Die Gültigkeit liest
`app/services/validity.py` aus den Frontmatter-Schlüsseln `valid_from` und
`valid_until` (oder `valid_to`).

### Start (lokal, ohne Docker)

```bash
cd backend
../.venv/bin/uvicorn app.main:app --reload --port 8001
../.venv/bin/celery -A app.workers.tasks worker --loglevel=info -Q weave.knowledge.index
```

`GET /health` antwortet ohne Datenbankzugriff (Liveness); `GET /ready` prüft per
`SELECT 1` aktiv die Datenbankverbindung (`app/main.py`).

Incident 2026-09-22: ohne explizites `--concurrency` startet Celery mit der
Prozessanzahl des Hosts (in Kubernetes also der Node-CPU-Zahl) -- bei vielen
gleichzeitig ausgelieferten Releases feuerte das dutzende parallele
Embedding-Requests gegen den ressourcenlimitierten Embeddings-Pod und hat ihn
OOMKilled. `CELERY_WORKER_CONCURRENCY` (Default 2, siehe
`docker-compose.weave.yml`/Helm-Chart) begrenzt das analog zu Weave-Ingests
`worker.Dockerfile`-Muster (`--concurrency=${CELERY_WORKER_CONCURRENCY:-1}`);
lokal ohne Docker also z. B.
`--concurrency=${CELERY_WORKER_CONCURRENCY:-2}` an den obigen Celery-Aufruf
anhängen. `EMBEDDING_REQUEST_TIMEOUT_SECONDS` (Default 180) und
`EMBEDDING_MAX_ATTEMPTS` (Default 6, Backoff 30s/2min/10min/30min/60min)
steuern, wie geduldig der Worker einen vorübergehend überlasteten/
neustartenden Embeddings-Pod übersteht, statt das Dokument sofort dauerhaft
auf `failed` zu setzen. Ein Dokument, dessen Index-Nachricht verloren ging
(`pending`, beide Versuchszähler 0, seit 1 h unverändert), schickt der
`collection_sync_tick` erneut ab, sobald die Index-Queue leer ist; Details
und eine SQL-Vorprüfung in `docs/betrieb.md` (7.7).

`index_document`, `post_index`, `delete_vectors` und die sich selbst neu
einreihende `collection_sync_tick`-Kette (kein Celery Beat, gestartet per
`worker_ready`; ein Watchdog im Hauptprozess jedes Workers prüft alle 120 s ihr
Lock und startet eine verlorene Kette neu, Log `tick watchdog: no live
collection-sync lock, kickstarted the chain`) laufen auf der Queue `weave.knowledge.index` und teilen sich
deren Slots. `reindex_all` (Stunden) und `build_memory` (bis etwa eine Stunde
Modellaufrufe) laufen auf `weave.knowledge.background` in einem eigenen Pool
(Compose `weave-knowledge-worker-background`, Helm
`knowledgeWorkerBackground`, Concurrency `KNOWLEDGE_BACKGROUND_WORKER_CONCURRENCY`,
Vorgabe 1), damit sie nie die Plätze neuer Freigaben belegen. Ist der Pool
abgeschaltet, arbeitet der Index-Worker im Chart beide Queues ab; in Compose
muss der Dienst laufen, sonst bleiben Neuberechnungen und Gedächtnis-Builds
liegen. Ein Build trägt den Claim des Ticks im Header
`weave_memory_claimed_at`: Wartet er hinter einem langen `reindex_all`, bis
der Tick die Sammlung neu beansprucht, tut er nichts; er hält vor jeder
weiteren Modellarbeit an einer Deadline an, setzt beim nächsten Tick fort und
hat ein hartes Limit knapp unter dem Claim-Fenster. Zwischen Deadline und
hartem Limit bleibt Platz für einen Modellaufruf und das Einbetten der Karten
(zwei Versuche à `EMBEDDING_REQUEST_TIMEOUT_SECONDS`), auch bei kleinem
Budget pro Lauf: Das Claim-Fenster rechnet diesen Embedding-Aufruf mit ein
(mit den Vorgaben rund 63 Minuten), die Modellarbeit endet nach rund 53
Minuten.
`app/workers/celery_app.py` setzt `acks_late`, Prefetch 1 und ein
`visibility_timeout` von 7200 s (`CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS`,
mindestens längster Embedding-Retry-Countdown von 3600 s plus Index-Limit
plus 300 s). Zeitlimits gelten je Task: `index_document` weich
`INDEX_TASK_SOFT_TIME_LIMIT_SECONDS` (1800 s, danach `failed` mit lesbarem
Grund, ein schon indiziertes Dokument behält seinen Index), hart 60 s
später; `post_index` und `delete_vectors` hart 600 s; der Tick weich
Lock-TTL minus ein Intervall; `reindex_all` ohne Limit.

Beim Stoppen fahren die Worker warm herunter (Celery ist PID 1): laufende
Aufgaben dürfen im Index-Pool 300 s lang zu Ende laufen (Helm
`knowledgeWorker.terminationGracePeriodSeconds`, Compose
`stop_grace_period`), im Hintergrund-Pool 120 s
(`knowledgeWorkerBackground.terminationGracePeriodSeconds`). Was danach noch
läuft, wird hart beendet; wegen `acks_late` wird es erneut zugestellt, wenn
der Redis-`visibility_timeout` (7200 s) abgelaufen ist. Ein unterbrochenes
`reindex_all` übernimmt dann seinen Lauf, ein unterbrochener Gedächtnis-Build
läuft schon vorher mit dem nächsten Claim des Ticks neu.

`GET /workers` meldet `status: ok` nur, solange mindestens ein Worker die
Index-Queue abarbeitet (`index_workers`); Worker des Hintergrund-Pools zählen
dort nicht (`background_workers`). Die Systemstatus-Seite von Ingest zeigt
die Zeile `knowledge-worker` damit als gestört, wenn nur noch der
Hintergrund-Pool läuft.

Dazu meldet `GET /workers` unter `queues` beide Queues mit `depth`
(wartende Nachrichten, `LLEN` in Redis-DB 1) und `oldest_age_seconds`
(Alter des älteren Stempels `weave_enqueued_at` an den beiden Enden der
Queue, denn eine nach Worker-Verlust zurückgelegte Nachricht landet hinten;
`null` bei leerer Queue oder ohne Stempel). Gelesen wird parallel zum
Broadcast über einen eigenen Redis-Client mit 0,3 s Timeout und in einem
einzigen Pipeline-Aufruf, damit der Aufruf unter dem 2-s-Probe von Ingest
bleibt. Scheitert der Broadcast oder antwortet der Broker nicht
rechtzeitig, fehlt `queues`. Ohne laufenden Worker (503) steht
`queues` trotzdem in der Antwort: gerade dann zeigt es, was sich staut.
Ingest zeigt die Werte im Admin-Systemstatus unter „Warteschlangen“.

### Optionaler Vektorindex: Amazon S3 Vectors

Standard ist `VECTOR_BACKEND=pgvector` -- dann bleibt alles wie oben, boto3
wird nicht einmal importiert. Mit `VECTOR_BACKEND=s3vectors` spiegelt der
Dienst zusätzlich jeden eingebetteten Chunk in einen S3-Vectors-Index
(`app/services/vector_index.py`), den Weave-Retrieval für die Vektorsuche
abfragt. Postgres bleibt die maßgebliche Quelle; Datensatzform und Regeln:
`contracts/chunk-store.md`, Abschnitt "Optionaler Vektorindex".

| Variable | Default | Bedeutung |
|---|---|---|
| `VECTOR_BACKEND` | `pgvector` | `pgvector` oder `s3vectors` (leer = `pgvector`); alles andere bricht den Start ab |
| `S3VECTORS_BUCKET` | leer | Vector Bucket; Pflicht bei `s3vectors` |
| `S3VECTORS_INDEX` | `weave-chunks` | Indexname; bei Modell-/Dimensionswechsel neuen Namen wählen |
| `S3VECTORS_REGION` | leer | leer = boto3-Standard (`AWS_DEFAULT_REGION` oder Profil-Region; nicht `AWS_REGION`, keine Instanz-Metadaten) |
| `S3VECTORS_ENDPOINT_URL` | leer | nur für Tests/Emulatoren |
| `S3VECTORS_ACCESS_KEY_ID` / `S3VECTORS_SECRET_ACCESS_KEY` | leer | beide leer = Standard-Credential-Chain (IAM-Rolle/IRSA/Env/Instance Profile); nur einer gesetzt bricht den Start ab |

Schreibzeitpunkte: nach jedem erfolgreichen Index-/Reindex-Commit (auch
`python -m app.cli reindex` und `reconcile-collections`) werden die Chunks
des Dokuments geschrieben; Vektoren gelöschter Chunks (Neu-Indizierung,
Supersede, `document.withdrawn`) werden erst nach dem Commit gelöscht -- beim
Rückzug nicht im Webhook-Request, sondern im Celery-Task
`weave.knowledge.delete_vectors`. Alles best effort: ein S3-Fehler erscheint
als Warnung im Log (mit Dokument-ID) und lässt nie einen Index-Lauf oder
Rückzug scheitern. `PutVectors`-Batches richten sich nach
`EMBEDDING_DIMENSION` (max. 500 Vektoren und unter dem 20-MiB-Limit pro
Request, z. B. 466 bei 1536, 180 bei 4096 Dimensionen); `--batch` ist nur
eine Obergrenze.

```bash
cd backend
../.venv/bin/python -m app.cli s3vectors init                 # Index anlegen bzw. Dimension/Metrik prüfen
../.venv/bin/python -m app.cli s3vectors sync [--prune] [--batch 500]  # alle indexierten Chunks schreiben, --prune entfernt Überzähliges
../.venv/bin/python -m app.cli s3vectors status [--count-vectors]      # Index und Zählerstände
```

**Reihenfolge beim Einschalten (verbindlich):** Ein leerer oder halb
gefüllter Index ist für Weave-Retrieval kein Fehler -- `QueryVectors`
liefert dann einfach weniger Treffer, der pgvector-Fallback greift nicht,
und der Vektoranteil der Suche fällt still weg. Deshalb:

1. `VECTOR_BACKEND=s3vectors` (plus `S3VECTORS_*`) zuerst **nur** für
   Weave-Knowledge (API und Worker) setzen; Weave-Retrieval bleibt auf
   `pgvector`.
2. `init`, dann `sync` ausführen, bis `sync` mit Exit-Code 0 endet;
   `status --count-vectors` zeigt Vektoren im Index neben den
   zulässigen Chunks in Postgres.
3. Erst danach Weave-Retrieval auf `s3vectors` umstellen.

Zurück auf pgvector in umgekehrter Reihenfolge: erst Retrieval, dann
Knowledge. `sync --prune` regelmäßig (z. B. als Cronjob) repariert verpasste Schreib-
oder Löschvorgänge. `init`/`sync` verweigern mit Exit-Code 2, solange
`VECTOR_BACKEND` nicht `s3vectors` ist; 1 = Lauf fehlgeschlagen.
Benötigte IAM-Aktionen: `s3vectors:PutVectors`, `DeleteVectors`,
`ListVectors`, `GetIndex`, `GetVectors` und für `init` `CreateIndex`.

### Docker

```bash
docker build -f backend/Dockerfile -t weave-knowledge backend
```

Der Compose-Service (`weave-knowledge` + `weave-knowledge-worker` + `weave-knowledge-worker-background`) ist Teil
von `deploy/docker-compose.weave.yml` im Repo-Root.

## Status

Der Index-Lauf verarbeitet signierte `document.released`-Events, lädt den
unveränderlichen Release-Snapshot und schreibt ihn idempotent in den
Chunk-Store. `document.processed` erzeugt keinen Index-Task.

**Wartung:** `GET /api/v1/internal/documents` (Inventar für den Abgleich mit Ingest) und der Admin-Job in Ingest (`POST /api/v1/admin/knowledge/orphans`, Dry-Run, dann Apply) ziehen Dokumente zurück, deren Auftrag oder Wissensbereich nicht mehr existiert ([docs/betrieb.md](../../docs/betrieb.md) §3.3). Altbestand ohne Wissensbereich wird mit `python -m app.cli reconcile-collections` einmalig zugeordnet (§3.2). Knowledge läuft mit mehreren Replikas ohne gemeinsamen Speicher.

**Neuberechnung der Vektoren:** `POST /api/v1/internal/reindex` (`Authorization: Bearer <KNOWLEDGE_ADMIN_TOKEN>`, wie alle `/api/v1/internal/`-Admin-Routen; ohne gesetztes Token `503`; Body optional `{"only_stale": true}`) reiht den Lauf `reindex_all` ein, der Chunks und Wissenskarten aller indizierten Dokumente mit dem konfigurierten Modell neu einbettet (`only_stale`: nur Dokumente, deren Chunks oder Karten noch nicht darauf stehen). Die Tabelle `reindex_state` (Migration `0009_reindex_state`) ist Sperre und Laufzustand zugleich: ein zweiter Start bekommt `409`, außer der laufende Lauf rechnet noch mit einem inzwischen ersetzten Modell (dann wird er abgelöst). Ein Thread des Workers schreibt alle 30 s einen Herzschlag; ein Lauf ohne Herzschlag seit `REINDEX_STALE_SECONDS` (Standard 300, für API und Worker gleich setzen) gilt als verwaist und darf neu starten. Der Lauf steht in den Nachrichten-Headern `weave_run_id`/`weave_only_stale` (nicht in Argumenten), damit API und Worker in beliebiger Reihenfolge ausgerollt werden können; ein älterer Worker rechnet dann alles neu wie früher. Eine Celery-Neuzustellung eines Laufs mit frischem Herzschlag (lebender oder gerade gestorbener Worker, nicht unterscheidbar) wird nach dieser Frist erneut versucht und übernimmt den Lauf dann, falls er verwaist ist. Der Lauf merkt sich fehlgeschlagene Dokumente (auch solche, bei denen nur die Karten scheiterten; die behalten ihre alten Vektoren) für `only_stale`, den Abbruchgrund und die Provider-Konfiguration des letzten vollständigen Laufs. `GET /api/v1/internal/reindex/status` (Weave-Ingest übergibt `provider`, `base_url`, `model`) zählt aus den Daten, wie viele Chunks und Karten indizierter Dokumente schon einen Vektor des Modells haben, wie viele Dokumente noch nicht umgestellt sind und je Wissensbereich wie viele Karten, sagt mit `full_run_current`, ob der letzte vollständige Lauf diese Konfiguration hatte, und liefert Phase, Fehlschläge und Abbruchgrund des Laufs. „Neu indizieren“ eines einzelnen Dokuments bettet dessen Karten mit ein.

**Statistik:** `GET /api/v1/internal/stats` (gleiches `KNOWLEDGE_ADMIN_TOKEN` wie Reindex) liefert reine Aggregatzahlen für die Admin-Übersicht in Ingest: Dokumente je Status, Chunks (gesamt, mit Embedding, Ø Zeichen), Embedding-Modelle, Wissensbereiche, Wissensgedächtnis-Einträge, Vektor-Backend und auf PostgreSQL die Tabellengrößen.

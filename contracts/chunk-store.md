# Vertrag: Chunk-Store (`documents` / `chunks`)

**Vertrag-Version:** 1
**Status:** angenommen
**Schreiber (Owner):** Weave-Knowledge — einzige Instanz, die `INSERT`/`UPDATE`/`DELETE` auf diesen Tabellen ausfuehrt (`app/workers/tasks.py`, `app/api/events.py`), und die einzige, die Alembic-Migrationen dagegen laufen laesst (`backend/alembic/`).
**Leser:** Weave-Retrieval — read-only, ueber eine eigene DB-Rolle mit reinen `SELECT`-Grants (siehe unten). Kein Alembic, kein Schreibzugriff, keine Schema-Aenderung.

## Architektur-Entscheidung

`documents`/`chunks` in der `weave_knowledge`-Datenbank sind ein **geteiltes Read-Model**: Weave-Knowledge bleibt der einzige Schreiber (ADR-0004s "Ein Postgres-Cluster, aber eigene Datenbank pro Service" wird hier bewusst durchbrochen — es gibt genau EINE Ausnahme von "keine geteilten Tabellen", dokumentiert genau hier), Weave-Retrieval liest direkt und synchron auf derselben Datenbank.

**Begruendung fuer die Ausnahme:** pgvector-KNN (`ORDER BY embedding <=> :query_vector`) und tsvector-Ranking (`ts_rank(tsv, query)`) muessen als SQL-Operationen in der Datenbank selbst laufen, nicht auf Anwendungsebene nachgebaut werden — ein HTTP-Proxy-Endpoint bei Weave-Knowledge, der pro Suchanfrage alle Kandidaten-Chunks seriell durchreicht, waere sowohl fuer Latenz als auch fuer die eigentliche Vektor-/Volltext-Suchlogik der falsche Schnitt. Der geteilte Lesezugriff ist die pragmatische Alternative zu "jeder Service dupliziert die Indexe in seiner eigenen Datenbank" (Sync-Aufwand, Konsistenzrisiko) oder "Suche laeuft synchron in Weave-Knowledge" (verletzt dessen eigene Nicht-Ziele, siehe dessen README).

**Konsequenz fuer Weave-Retrieval:**
- Besitzt **kein eigenes Alembic** und legt **niemals** Schema auf dieser Datenbank an (auch nicht additiv) — jede Schema-Aenderung ist ausschliesslich Weave-Knowledges Aufgabe.
- Verbindet sich in Produktion ueber eine **eigene, rein lesende DB-Rolle** (siehe "DB-Rolle" unten), nie ueber Weave-Knowledges Schreib-Credentials.
- Bildet dieselbe Tabellenform in `app/models/models.py` als **schlanke SQLAlchemy-Read-Models** nach (keine Alembic-Migration, keine Schreiblogik, kein `IngestEvent`) — dieses Dokument ist die verbindliche Quelle fuer deren Spalten; bei Abweichung gewinnt die tatsaechliche Definition in Weave-Knowledges `app/models/models.py` + `alembic/versions/0001_init.py`.
- In Tests/lokaler Entwicklung legt Weave-Retrieval seine eigenen Kopien dieser beiden Tabellen in einer **eigenen** SQLite-Datei an (`Base.metadata.create_all` ueber die kopierten Modelle) — das ist keine Ausnahme von "Retrieval legt nie Schema an", sondern eine isolierte Testdatenbank, die niemals gegen die echte `weave_knowledge`-Datenbank läuft.

## Tabelle `documents`

Extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`class Document`) + `backend/alembic/versions/0001_init.py`.

| Spalte | Typ | Nullable | Default | Bedeutung |
|---|---|---|---|---|
| `id` | `uuid` (PK) | nein | `uuid4()` | Primaerschluessel dieser Tabelle. |
| `source_job_id` | `varchar(36)`, unique | nein | — | Weave-Ingests `Job.id` (UUID-String) fuer den zugrundeliegenden `document.processed`-Event. |
| `content_sha256` | `varchar(64)`, indexiert | nein | — | SHA256 des Original-Dateiinhalts; Dedup-Schluessel zusammen mit `source_job_id`. |
| `document_version` | `integer` | nein | `1` | Inkrementiert bei Wiederverarbeitung desselben Inhalts. |
| `previous_job_id` | `varchar(36)`, indexiert | ja | `NULL` | Job-ID der Vorgaengerversion, falls Re-Processing. |
| `lineage_id` | `varchar(36)`, indexiert | nein | — | Linien-Identitaet aus `document.released` v2 (Job-ID der ersten Version). Je `(lineage_id, collection_slug)` ist hoechstens ein Dokument `INDEXED` (`uq_documents_live_lineage`). |
| `original_filename` | `varchar(255)` | ja | `NULL` | Vom Nutzer hochgeladener Dateiname. |
| `markdown_url` | `varchar(2048)` | ja | `NULL` | Weave-Ingest-Download-URL, aus der `markdown_body` befuellt wurde. Fuer Retrieval ohne Bedeutung (interne Ingest-Pipeline-Referenz). |
| `engine` | `varchar(64)` | nein | — | Verarbeitungs-Engine, z.B. `paddleocr`, `mail-eml`, `pypdf-fallback`, `spreadsheet-fallback`, `openai_vision`, `docx-native`, `pptx-native` (alle Werte: `contracts/frontmatter.schema.json`). |
| `quality_grade` | `varchar(8)` | ja | `NULL` | `A` \| `B` \| `C` \| `NULL` (wie `warn` behandeln). |
| `quality_recommendation` | `varchar(16)` | ja | `NULL` | `allow` \| `warn` \| `block` \| `NULL`. |
| `frontmatter` | `json` | nein | `{}` | Volles geparstes YAML-Frontmatter-Objekt, siehe Weave-Ingests `contracts/frontmatter.schema.json`. |
| `markdown_body` | `text` | ja | `NULL` | Vollstaendiger Markdown-Text nach Fetch; `NULL` solange `status='pending'`. |
| `team` | `varchar(255)`, indexiert | ja | `NULL` | Aus `frontmatter.team` denormalisiert — Zugriffskontroll-Filter. Seit der Umstellung auf Team-IDs die Weave-Ingest-Team-ID (`teams.id`) des Hochladenden, kein Name; Altbestand ohne Neufreigabe traegt noch den frueheren Teamnamen. |
| `department` | `varchar(255)`, indexiert | ja | `NULL` | Aus `frontmatter.department` denormalisiert — Zugriffskontroll-Filter. |
| `tags` | `json` (`list[str]`) | nein | `[]` | Die Tags des Dokuments: `live_tags`, wenn gesetzt, sonst aus `frontmatter.tags` des freigegebenen Snapshots denormalisiert (fehlt der Schluessel, `[]`). Weave-Retrieval gibt sie als `SearchResult.tags` aus (ersatzweise `chunks.meta.tags`); gefiltert wird ueber `chunks.meta.tags`. Regeln unter "Tags". |
| `live_tags` | `json` (`list[str]`) | ja | `NULL` | Live-Wert der Tags von Weave-Ingest (`document.released`/`document.metadata`, Feld `tags`); `NULL` = kein Live-Wert, es gelten die Snapshot-`tags`. Migration `0017_document_live_tags`. Fuer Retrieval ohne Bedeutung. |
| `collection_slug` | `varchar(255)`, indiziert | ja | `NULL` | Aus `frontmatter.collection` denormalisiert (siehe Abschnitt "Collections" unten). **Kein FK** auf `collections.slug` — die Registry ist ein synchronisierter Spiegel und darf einem Dokument hinterherhinken. `NULL` heisst "kein Collection-Scope" (Altbestand/unscoped), nicht "unbekannte Collection". |
| `classification` | `varchar(16)` | ja | `NULL` | Vertraulichkeit als Ausnahme dieses Dokuments: `public` \| `internal` \| `confidential`; `NULL` = es gilt der Wert des Wissensbereichs. Live-Wert von Weave-Ingest, Regel unter "Vertraulichkeit, Pruefstand und Gueltigkeit". |
| `last_reviewed_at`, `review_due_at` | `timestamptz` | ja | `NULL` | Letzte inhaltliche Pruefung und naechster Prueftermin. Live-Werte von Weave-Ingest wie `classification`; `NULL` = nie geprueft bzw. kein Termin. Wer geprueft hat, steht hier bewusst nicht. |
| `valid_from`, `valid_until` | `timestamptz` | ja | `NULL` | Gueltigkeitszeitraum, beide Grenzen eingeschlossen, aus `frontmatter` abgeleitet; `NULL` = auf dieser Seite unbegrenzt. |
| `processed_at` | `timestamptz` | nein | — | Verarbeitungsabschlusszeit laut Event. |
| `indexed_at` | `timestamptz` | ja | `NULL` | Zeitpunkt des letzten erfolgreichen Index-Laufs. |
| `chunk_count` | `integer` | nein | `0` | Anzahl zugehoeriger `chunks`-Zeilen nach letztem Index-Lauf. |
| `embedding_model` | `varchar(255)` | ja | `NULL` | Modell-ID, mit der die Chunks zuletzt embedded wurden — **muss mit Weave-Retrievals eigenem `EMBEDDING_MODEL` uebereinstimmen**, sonst ist ein Vektor-Vergleich bedeutungslos. |
| `index_attempts` | `integer` | nein | `0` | Interner Retry-Zaehler von Weave-Knowledges Index-Worker. Fuer Retrieval ohne Bedeutung. |
| `status` | `varchar` (CHECK `ck_documents_status`: `PENDING`\|`INDEXED`\|`BLOCKED`\|`SUPERSEDED`\|`FAILED` — gespeichert werden die Namen der Enum-Mitglieder) | nein | `PENDING` | Nur `INDEXED` ist durchsuchbar; Weave-Retrieval filtert ausschliesslich darauf. `SUPERSEDED` ist eine durch eine neuere Version derselben Linie ersetzte Version (ohne Chunks). |
| `error` | `text` | ja | `NULL` | Letzte Fehlermeldung des Index-Laufs. |
| `created_at` | `timestamptz` | nein | `now()` | |
| `updated_at` | `timestamptz` | nein | `now()`, `onupdate=now()` | |

### Vertraulichkeit, Pruefstand und Gueltigkeit

Migration `0015_document_metadata`. Keine dieser Spalten braucht einen Index-Lauf, und keine steht in `chunks.meta` oder im S3-Vectors-Index.

- **`classification`, `last_reviewed_at`, `review_due_at`** gehoeren Weave-Ingest. Sie kommen mit `document.released` beim Anlegen des Dokuments und danach mit `document.metadata` (`events/document.metadata.md`); ein Index-Lauf fasst sie nicht an. Ein gleichnamiger Frontmatter-Schluessel hat keine Wirkung. `updated_at` bleibt bei `document.metadata` unveraendert. Einen unbekannten Wert von `classification` speichert Weave-Knowledge als `internal`, nie als `NULL`.
- **Wirksame Vertraulichkeit eines Dokuments**, dieselbe Regel fuer Filter und Ausgabe: `documents.classification`, sonst `collections.classification` des Bereichs, sonst `internal`. Letzteres gilt auch ohne `collection_slug` und ohne Zeile in `collections`. Ist das `synced_at` der Zeile aelter als 15 Minuten, zaehlt ihr `public` als `internal`, weil es ueberholt sein kann; ihr `confidential` bleibt `confidential`. Konnte Weave-Retrieval die Werte eines Treffers nicht lesen (Fehler oder Zeitlimit), meldet es den strengsten Wert, den er haben kann: den von `max_classification`, ohne diesen Filter `confidential`, und setzt `trace.metadata_unavailable`. Die Ausnahme des Dokuments darf strenger oder lockerer sein als der Bereich.
- **`valid_from`, `valid_until`** leitet Weave-Knowledge aus den Frontmatter-Schluesseln `valid_from` und `valid_until` ab (ersatzweise `valid_to`, wenn `valid_until` fehlt oder unbrauchbar ist; `app/services/validity.py`): beim Event, bei jedem Index-Lauf und fuer bestehende Zeilen einmalig in der Migration. Erlaubt sind ISO-8601-Datum und -Zeitpunkt; ohne Zeitzone gilt UTC. Ein Datum ohne Uhrzeit umfasst den ganzen UTC-Tag: `valid_until: 2026-12-31` wird `2026-12-31T23:59:59.999999Z`. Nennt es eine Zeitzone (`2026-12-31Z`, `2026-12-31+01:00`), umfasst es den ganzen Tag dieser Zone. Alles andere gilt als nicht gesetzt und verhindert weder Freigabe noch Indexierung. Werte am Rand des Kalenders werden auf `0001-01-02` bzw. `9999-12-30` begrenzt.
- Ein Dokument ist zum Zeitpunkt `t` gueltig, wenn `(valid_from IS NULL OR valid_from <= t) AND (valid_until IS NULL OR valid_until >= t)`. Leser vergleichen nur diese Spalten, nie den Frontmatter-Text: ein einziger unbrauchbarer Wert liesse sonst die ganze Suche scheitern.
- **Weave-Retrieval** (`app/services/search.py`) wertet beides als `SearchFilters.max_classification` und `SearchFilters.valid_at` in `apply_filters` aus, also in SQL vor dem Abschneiden der Kandidaten; ohne diese Felder schraenkt es nichts ein. `valid_at` ist ein Kalendertag (UTC): ein Dokument passt, wenn es irgendwann an diesem Tag gueltig ist (`valid_from <= Tagesende`, `valid_until >= Tagesbeginn`). Der S3-Vectors-Index kennt die Werte nicht, dort entscheidet die Nachpruefung in Postgres.
- **Fehlen die Spalten noch** (Weave-Retrieval vor Weave-Knowledge ausgerollt), laeuft die Suche weiter: jedes Dokument gilt als `internal` und als unbegrenzt gueltig. `max_classification: 'public'` findet dann nichts, `valid_at` schliesst nichts aus. Weave-Retrieval bemerkt die Migration ohne Neustart. Wird Weave-Knowledge unter `0015` zurueckgerollt, schlaegt je Prozess von Weave-Retrieval noch die erste Suche mit einem dieser Filter fehl (HTTP 500); danach prueft es die Spalten neu.
- `document_status` und `answer_hint` sind freie Frontmatter-Schluessel ohne eigene Spalte; Weave-Retrieval gibt sie im Treffer aus, wenn sie Text sind.

### Tags

Migration `0017_document_live_tags`.

- Die Tags gehoeren Weave-Ingest (Tabelle `job_tags`, gueltig fuer die ganze Dokument-Linie). Sie kommen mit dem Top-Level-Feld `tags` von `document.released` beim Anlegen des Dokuments und danach mit `document.metadata` (`events/document.metadata.md`), ohne Index-Lauf. Weave-Knowledge bereinigt den Wert (Rand-Leerzeichen weg, je Tag hoechstens 64 Zeichen, leere und doppelte weg, hoechstens 200) und schreibt nichts klein.
- Traegt ein Event `tags` (auch `[]`), setzt Weave-Knowledge `live_tags` und `tags` auf diesen Wert und ersetzt in allen `chunks` des Dokuments `meta.tags` (bei `[]` faellt der Schluessel weg); `updated_at` bleibt unveraendert. Aendern sich die Tags dabei, merkt Weave-Knowledge das Wissensgedaechtnis des Bereichs zum Neuaufbau vor (`memory.touch`). Fehlt `tags` oder ist es `null` (aelteres Weave-Ingest), bleibt alles, wie es ist.
- Ein Index-Lauf mit gesetztem `live_tags` laesst `documents.tags` unveraendert und schreibt `live_tags` statt der Snapshot-`tags` in `chunks.meta.tags`. Ohne Live-Wert (`NULL`) gelten die Snapshot-`tags` wie bisher.
- Weave-Retrieval aendert sich nicht: Es filtert weiter ueber `chunks.meta.tags` und gibt `documents.tags` aus. Der S3-Vectors-Index kennt keine Tags, dort entscheidet die Nachpruefung in Postgres.

## Tabelle `chunks`

Extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`class Chunk`) + `backend/alembic/versions/0001_init.py`. Dies ist die eigentliche Sucheinheit — ein `SearchResult` (siehe Weave-Retrievals `backend/app/schemas/search.py`) entspricht im Kern einer Zeile hier plus ein paar aus `documents` mitgefuehrten Feldern.

| Spalte | Typ | Nullable | Default | Bedeutung |
|---|---|---|---|---|
| `id` | `integer` (PK, autoincrement) | nein | — | Kein UUID: Chunks werden nie service-uebergreifend per ID referenziert, nur ueber ihr Dokument. |
| `document_id` | `uuid` (FK `documents.id`, `ON DELETE CASCADE`), indexiert | nein | — | |
| `chunk_index` | `integer` | nein | — | Reihenfolge innerhalb des Dokuments; `(document_id, chunk_index)` ist unique (`uq_chunks_document_id_chunk_index`). |
| `text` | `text` | nein | — | Der eigentliche Chunk-Inhalt — Basis fuer `to_tsvector`/`tsv` (siehe unten) und fuer `SearchResult.text`. |
| `heading_path` | `json` (`list[str]`) | nein | `[]` | ATX-Ueberschriften-Breadcrumb, z.B. `["Setup", "Installation"]`. |
| `page_start` | `integer` | ja | `NULL` | |
| `page_end` | `integer` | ja | `NULL` | |
| `char_count` | `integer` | nein | — | |
| `meta` | `json` | nein | `{}` | Von `documents` denormalisierte Filter-Metadaten (u.a. `team`/`department`/`collection`). Weave-Retrievals Zugriffskontrolle (`allowed_teams`/`allowed_collections`) liest **nicht** dieses Feld, sondern filtert per Join gegen `documents` auf `documents.team`/`documents.collection_slug` (`app/services/search.py::apply_filters`); ebenso `SearchFilters.team`/`department`/`collection`. Aus `meta` liest Weave-Retrieval nur die reinen Such-Filter `source`/`language`/`document_type`/`tags`; `language` und `document_type` schreibt Weave-Knowledge nicht nach `meta`, dort gilt ersatzweise `documents.frontmatter`; `source` passt auch auf `documents.original_filename`; `tags` passt, wenn mindestens einer der verlangten Tags in `meta.tags` steht (ODER); `meta.tags` pflegt Weave-Knowledge auch ohne Index-Lauf (siehe "Tags"). Der optionale S3-Vectors-Index filtert zwar auf seiner Kopie von `team`/`collection` vor, jeder Treffer wird aber in Postgres gegen `documents` nachgeprueft. `meta.collection` ist derselbe Slug wie `documents.collection_slug`, fehlt (kein Key) wenn das Dokument keiner Collection zugeordnet ist. |
| `embedding` | `vector(N)` auf Postgres (pgvector-Extension), `json` auf SQLite | ja | `NULL` | `N` = `EMBEDDING_DIMENSION` (aktuell `1536`, siehe Konfiguration beider Services). `NULL` bis zum ersten erfolgreichen Index-Lauf fuer diesen Chunk. |
| `embedding_model` | `varchar(255)` | ja | `NULL` | Modell-ID fuer **diesen** Chunk (kann waehrend eines Modellwechsels kurzzeitig von `documents.embedding_model` abweichen). |
| `tsv` | `tsvector`, `GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED` — **nur auf Postgres** | — | — | Kein Wert, den eine Anwendung setzt; automatisch aus `text` abgeleitet. Existiert auf SQLite ueberhaupt nicht (kein Aequivalent) — Weave-Retrievals ORM-Modell bildet diese Spalte deshalb bewusst nicht ab, sondern spricht sie (auf Postgres) nur ueber einen rohen SQL-Ausdruck an. |

Kein `IngestEvent`-Aequivalent: das ist Weave-Knowledges eigene Webhook-Idempotenz-Ledger-Tabelle, fuer einen Leser ohne Bedeutung und deshalb kein Teil dieses Vertrags.

## Tabelle `collections`

Extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`class Collection`) + `backend/alembic/versions/0003_collections.py`. **Anders als `documents`/`chunks` ist dies kein Read-Model einer fremden Quelle im eigentlichen Sinn, sondern ein von Weave-Knowledge selbst synchronisiert gehaltener Spiegel der Registry, deren Herkunft (Owner der Werte, insbesondere `read_teams`) Weave-Ingest ist** — siehe "Sync-Richtung" unten.

| Spalte | Typ | Nullable | Default | Bedeutung |
|---|---|---|---|---|
| `slug` | `varchar(255)` (PK) | nein | — | Eindeutiger, lowercase-slug Identifikator der Collection — dasselbe Feld wie `documents.collection_slug` und `chunks.meta.collection`. Kein separater surrogate `id`. |
| `name` | `varchar(255)` | nein | — | Anzeigename. |
| `description` | `text` | ja | `NULL` | |
| `visibility` | `varchar(20)` | nein | `'restricted'` (fail closed, seit Migration `0006_visibility_fail_closed`) | **Das massgebliche Sichtbarkeits-Flag** — `'public'`: jeder darf lesen, unabhaengig von `read_teams`/`read_users`. `'restricted'`: nur `read_teams`/`read_users` (plus, ausschliesslich bei Weave-Ingest selbst, Owner/Manager/Admin) duerfen lesen; ein `'restricted'` Eintrag ohne jede `read_teams`/`read_users`-Eintragung ist fuer niemanden lesbar (fail closed). Ersetzt die fruehere implizite Regel "leeres `read_teams` = oeffentlich". Durchgesetzt wird das ausschliesslich von Weave-Retrieval — Weave-Knowledge spiegelt den Wert nur, wertet ihn nirgends selbst aus. |
| `read_teams` | `json` (`list[str]`) | nein | `[]` | Weave-Ingest-Team-IDs (`teams.id`, opake Strings; keine Namen, keine Slugs), die diese Collection lesen duerfen, wenn `visibility == 'restricted'` ist. Wird bei `visibility == 'public'` nicht ausgewertet. Durchgesetzt ausschliesslich von Weave-Retrieval. |
| `read_users` | `json` (`list[str]`) | nein | `[]` | Personenbezogenes Gegenstueck zu `read_teams`: Weave-Ingest-Nutzer-IDs (als Strings), die diese Collection einzeln lesen duerfen, wenn `visibility == 'restricted'` ist. Additiv zu `read_teams`, nicht exklusiv. Durchgesetzt ausschliesslich von Weave-Retrieval. |
| `memory_cards_enabled` | `boolean` | nein | `false` | Schalter pro Wissensbereich fuer Wissenskarten (ADR-0009 §13, Migration `0008_knowledge_cards`). Owner ist Weave-Ingest; ein Registry-Eintrag ohne das Feld gilt als `false` (fail closed). Ausschalten loescht alle Karten des Bereichs, Einschalten baut sie beim naechsten Lauf. Ausgewertet nur von Weave-Retrievals Kartensuche. |
| `chat_only` | `boolean` | nein | `false` | „Nur im Chat“ (Migration `0010_collection_chat_only`). Owner ist Weave-Ingest; ein Registry-Eintrag ohne das Feld gilt als `false`. Weave-Retrievals `GET /api/v1/collections` laesst solche Bereiche weg, ausser der Aufrufer fragt mit `include_chat_only=true` — das tun nur die Chat-Pfade (Weave-Runtime bei `ChatUser.chat_channel`, Weave-APIs Chat-Oberflaechen, die Nachpruefung von Delegations-Token in Weave-Tools). Weave-API zaehlt dabei nur die Browser-Sitzung (Cookie `weave_api_session`) als Chat; ein persoenliches API-Token erhaelt solche Bereiche auch ueber `POST /v1/chat` nicht. Such-API, OpenAI-kompatible API, MCP und Tool-REST sehen sie dadurch nie; technischen Identitaeten entfernt Weave-Ingest sie bereits bei der Introspektion. In Weave-Ingest selbst erhaelt ein Aufruf mit persoenlichem API-Token (`Bearer pd_...`, ausser von Admins) keine Rolle auf solchen Bereichen (`collection_role`/`member_collection_filter`), und Webhooks fuer ihre Dokumente entfallen. |
| `classification` | `varchar(16)` | nein | `'internal'` | Vertraulichkeit der Inhalte des Wissensbereichs: `public` \| `internal` \| `confidential` (Migration `0015_document_metadata`). Owner ist Weave-Ingest; fehlt das Feld im Registry-Eintrag oder ist der Wert unbekannt, wird `internal` gespeichert. `public` heisst "darf Kunden gesagt werden" und hat nichts mit `visibility = 'public'` zu tun. Kein Leserecht. Regel unter "Vertraulichkeit, Pruefstand und Gueltigkeit". |
| `synced_at` | `timestamptz` | nein | — | Beginn des Registry-Abrufs, dessen Stand diese Zeile zuletzt geschrieben hat (`app/services/collection_sync.py`). Weave-Retrieval wertet eine Zeile, deren `synced_at` aelter als 15 Minuten ist, fuer niemanden als lesbar (fail closed): sie kann entzogene Rechte tragen. |

Kein FK von `documents.collection_slug` auf `collections.slug` (siehe oben) — ein frisch erzeugtes Dokument mit brandneuer Collection kann kurzzeitig existieren, bevor der naechste Sync-Tick (oder ein einmaliger Lazy-Reload, siehe `app/api/events.py`) die Registry nachzieht. Ein fehlender Registry-Eintrag darf laut Vertrag niemals die Indizierung eines Dokuments verhindern — nur die Sichtbarkeit in der Suche ist betroffen, und die liegt bei Weave-Retrieval.

### Sync-Richtung

```
Weave-Ingest (Owner: slug, name, description, visibility, read_teams, read_users,
              memory_cards_enabled, chat_only, classification)
      |  GET /api/v1/collections/registry  (Bearer WEAVE_INGEST_API_TOKEN)
      v
Weave-Knowledge  --  app/services/collection_sync.py::sync_collections()
      |  ausgeloest durch vier Pfade:
      |  1. sofort bei Empfang eines signierten, internen
      |     `collection.updated`-Hinweises (derselbe interne Event-Endpunkt,
      |     aber keine benutzerverwaltete Webhook-Verbindung; siehe
      |     app/api/events.py::_handle_collection_updated) -- der primaere
      |     Freshness-Mechanismus, insbesondere fuer Rechteentzug
      |     (`read_teams` verkleinert);
      |  2. periodisch als Sicherheitsnetz (weave.knowledge.collection_sync_tick,
      |     Default alle COLLECTION_SYNC_TICK_SECONDS=60s, kein Celery Beat --
      |     siehe app/workers/collection_sync_tasks.py) -- faengt einen
      |     verpassten/fehlgeschlagenen Webhook-Versand ab;
      |  3. einmaliger Lazy-Reload bei unbekanntem Slug (app/api/events.py,
      |     `document.released`-Pfad);
      |  4. aus dem API-Prozess (app/workers/collection_sync_tasks.py::
      |     keep_mirror_fresh), sobald der Spiegel aelter als drei Ticks,
      |     hoechstens 10 Minuten, ist -- unabhaengig von den Slots des
      |     Workers.
      |
      |  **Rechteentzug wirkt sofort per Event, spaetestens nach einem Tick**:
      |  ein `collection.updated`-Hinweis startet sofort den Registry-Abruf,
      |  der eine verkleinerte `read_teams`-Liste ueblicherweise binnen
      |  Millisekunden in den lokalen Spiegel bringt; schlaegt
      |  der Sync bei Event-Empfang fehl (Weave-Ingest kurz nicht erreichbar),
      |  bleibt der Tick das Netz -- das verbleibende Zeitfenster ist dann
      |  ueblicherweise COLLECTION_SYNC_TICK_SECONDS, aber keine harte
      |  Grenze: der Tick teilt sich die Slots des Knowledge-Workers auf
      |  weave.knowledge.index mit Index-, Reindex- und Gedaechtnis-Laeufen
      |  und wartet hinter ihnen, bis Pfad 4 den Spiegel auffrischt; Ingest
      |  muss dabei erreichbar sein.
      |  Ein `collection.updated`-Event
      |  erzeugt bewusst KEINEN `ingest_events`-Eintrag (kein job_id/
      |  content_sha256 zum Schluesseln, ein doppelter Sync ist harmlos) --
      |  siehe _handle_collection_updated's Docstring.
      v
weave_knowledge.collections  (voller Spiegel: ein upstream geloeschter
      Slug wird beim naechsten Sync auch hier entfernt, nicht nur nicht
      mehr aktualisiert)
      |  read-only SELECT (dieselbe Rolle/DB-Verbindung wie fuer
      |  documents/chunks, siehe "DB-Rolle" unten)
      v
Weave-Retrieval  --  beantwortet "welche Collections darf Team-ID X lesen"
```

Weave-Knowledge ist der **einzige Schreiber** von `collections` in dieser Datenbank (genau wie bei `documents`/`chunks`) — es schreibt hier nie etwas zurueck nach Weave-Ingest. Weave-Retrieval liest `collections` genauso read-only mit wie `documents`/`chunks` (siehe "DB-Rolle" unten — derselbe `GRANT SELECT` deckt alle drei Tabellen ab) und ist damit die Lese-Autoritaet dafuer, welche Collections ein Team lesen darf; es legt dafuer **kein eigenes Schema** an, exakt wie im Architektur-Entscheidungsabschnitt oben fuer `documents`/`chunks` beschrieben.

## Tabelle `knowledge_memory`

Extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`class KnowledgeMemory`) + `backend/alembic/versions/0007_knowledge_memory.py`. Das Wissensgedächtnis nach [ADR-0009](../docs/adr/0009-wissensgedaechtnis.md): verdichtete Zusammenfassungen, geschrieben ausschliesslich von Weave-Knowledge (`app/services/memory.py`), gelesen von Weave-Retrieval (`POST /api/v1/memory`).

| Spalte | Typ | Nullable | Bedeutung |
|---|---|---|---|
| `id` | `integer` (PK) | nein | |
| `kind` | `varchar(16)` | nein | `document` (eine Zeile pro zusammengefasstem Dokument) \| `collection` (eine Zeile pro Wissensbereich, zugleich dessen Neuaufbau-Zustand). |
| `collection_slug` | `varchar(255)`, indexiert | nein | Wissensbereich; bei `collection` eindeutig (partieller Unique-Index `uq_knowledge_memory_collection`). |
| `document_id` | `uuid` (FK `documents.id`, `ON DELETE CASCADE`), unique | ja | Nur bei `document`. |
| `title`, `document_type` | `varchar` | ja | Titel bzw. Dokumentart; bei `collection` ist `title` der Bereichsname. |
| `summary` | `text` | ja | Kurzfassung bzw. Bereichsübersicht. |
| `key_points`, `topics` | `json` (`list[str]`) | nein | Kernpunkte (`document`) bzw. Hauptthemen (`collection`). |
| `source_document_ids` | `json` (`list[str]`) | nein | Nur `collection`: Dokument-IDs, aus denen die Übersicht gebaut wurde. |
| `source_sha256` | `varchar(64)` | ja | `document`: Snapshot-Hash (`_weave_markdown_sha256`); `collection`: Fingerabdruck der Eingaben. |
| `generator`, `model` | `varchar` | ja | `llm` oder `extractive`, verwendetes Modell. |
| `built_at`, `dirty_since`, `building_since` | `timestamptz` | ja | Aufbauzeitpunkt bzw. Entprell-/Sperrzustand (nur `collection`). |
| `last_run_at`, `last_duration_ms`, `last_error` | `timestamptz`, `integer`, `text` | ja | Nur `collection`: letzter Lauf, seine Dauer und sein letzter Fehler (Kennzahlen für die Administration). |
| `llm_calls`, `llm_failures` | `integer` | nein | Nur `collection`: kumulierte Modellaufrufe und davon auf extraktiv zurückgefallene. |
| `cards_sha256` | `varchar(64)` | ja | Nur `document`: Snapshot-Hash, für den die Wissenskarten des Dokuments zuletzt gebaut wurden; `NULL` = nicht gebaut oder ungültig (Neuaufbau, Bereich ausgeschaltet, Modellfehler). Wird von Weave-Retrieval nicht gelesen. |

**Rechte:** Die Tabelle trägt keine eigene Berechtigung. Weave-Retrieval liest `document`-Zeilen ausschliesslich per `JOIN documents` durch dieselbe `apply_filters()`-Bedingung wie die Chunk-Suche und `collection`-Zeilen ausschliesslich für Slugs aus `allowed_collections`; der Übersichtstext wird nur ausgegeben, solange alle `source_document_ids` noch `indexed` im selben Bereich sind. Dokumente ohne Collection erhalten kein Gedächtnis.

## Tabelle `knowledge_cards`

Extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`class KnowledgeCard`) + `backend/alembic/versions/0008_knowledge_cards.py`. Wissenskarten nach [ADR-0009 §13](../docs/adr/0009-wissensgedaechtnis.md): kurze Frage/Antwort-Paare, verdichtet aus freigegebenen Dokumenten eines Wissensbereichs. Geschrieben ausschliesslich von Weave-Knowledge, gelesen von Weave-Retrieval (`POST /api/v1/memory` mit `include_cards`).

| Spalte | Typ | Nullable | Bedeutung |
|---|---|---|---|
| `id` | `integer` (PK) | nein | |
| `collection_slug` | `varchar(255)`, indexiert | nein | Wissensbereich der Karte. |
| `document_id` | `uuid` (FK `documents.id`, `ON DELETE CASCADE`), indexiert | nein | Primärquelle; über sie läuft die Berechtigung. |
| `source_document_ids` | `json` (`list[str]`) | nein | Alle Dokumente, aus denen die Karte stammt (Duplikate werden zusammengeführt). |
| `source_sha256` | `varchar(64)` | ja | Snapshot-Hash der Primärquelle beim Aufbau. |
| `card_sha256` | `varchar(64)` | nein | Hash von normalisierter Frage und Antwort; `UNIQUE (collection_slug, card_sha256)` (`uq_knowledge_cards_collection_card`). |
| `question`, `answer` | `text` | nein | Die Frage, die die Karte beantwortet (≤ 200 Zeichen), und die Antwort (≤ 400 Zeichen). |
| `keywords` | `json` (`list[str]`) | nein | Bis zu 6 Stichworte. |
| `embedding` | `vector(EMBEDDING_DIMENSION)` (SQLite: `json`) | ja | Embedding von Frage und Antwort (durch Zeilenumbruch getrennt) mit Provider und Modell der Chunks; Postgres: HNSW-Index `ix_knowledge_cards_embedding_hnsw` (`vector_cosine_ops`). |
| `embedding_model` | `varchar(255)` | ja | Modell des Embeddings. |
| `generator`, `model`, `built_at` | `varchar`, `varchar`, `timestamptz` | ja | `llm`, verwendetes Modell, Aufbauzeitpunkt. |

**Aufbau:** nur im Modus `llm`, mit zentraler LLM-Konfiguration und eingeschaltetem `collections.memory_cards_enabled`; höchstens 5 Karten pro Dokument, im selben Budget pro Lauf wie die Zusammenfassungen. **Quellen und Löschen:** Ein Dokument, das sich ändert, zurückgezogen wird (gleiche Transaktion) oder nicht mehr `indexed` ist, verlässt `source_document_ids` jeder Karte seines Bereichs; war es die Primärquelle, übernimmt die nächste verbleibende Quelle (`document_id`), erst ohne verbleibende Quelle wird die Karte gelöscht. Ein neu aufgebautes Dokument trägt sich bei gleicher Aussage wieder ein. Beim Entfernen oder Ausschalten des Bereichs werden alle Karten gelöscht. Schlägt beim Reindex das Embedding der Karten fehl, werden sie neu aufgebaut, die Chunks sind davon nicht betroffen.

**Rechte:** keine eigene Berechtigung. Weave-Retrieval liest Karten ausschliesslich per `JOIN documents` auf `document_id` durch dieselbe `apply_filters()`-Bedingung wie die Chunk-Suche, nur bei `collections.memory_cards_enabled IS TRUE`, `documents.collection_slug = knowledge_cards.collection_slug` und dem konfigurierten `embedding_model`. Eine Karte entfällt, sobald eine ihrer `source_document_ids` unter derselben Bedingung nicht sichtbar oder nicht `indexed` ist. Karten sind Orientierung, nie eine zitierbare Quelle.

## Optionaler Vektorindex: Amazon S3 Vectors

Additiv und standardmaessig aus (`VECTOR_BACKEND=pgvector`). Mit `VECTOR_BACKEND=s3vectors` (in Weave-Knowledge UND Weave-Retrieval, identische Setting-Namen `S3VECTORS_BUCKET`, `S3VECTORS_INDEX` (Default `weave-chunks`), `S3VECTORS_REGION`, `S3VECTORS_ENDPOINT_URL`, `S3VECTORS_ACCESS_KEY_ID`, `S3VECTORS_SECRET_ACCESS_KEY`; leere Keys = Standard-AWS-Credential-Chain) haelt Weave-Knowledge zusaetzlich eine **Kopie** der Chunk-Embeddings in einem S3-Vectors-Index:

- **Postgres bleibt die massgebliche Quelle.** Chunks, Embeddings, Volltext, Metadaten und Berechtigungen liegen weiterhin unveraendert in den Tabellen oben; der Index ist eine abgeleitete Kopie ohne eigene Wahrheit.
- **Weave-Knowledge ist der einzige Schreiber** des Index (`backend/app/services/vector_index.py`): nach jedem erfolgreichen Index-/Reindex-Commit werden die Chunks des Dokuments geschrieben, die Vektoren geloeschter Chunks (Neu-Indizierung, Supersede, Rueckzug) erst NACH dem jeweiligen Commit geloescht (beim Rueckzug asynchron im Celery-Task `weave.knowledge.delete_vectors`, nie im Webhook-Request). Best effort: ein S3-Fehler wird geloggt und laesst nie einen Index-Lauf oder Rueckzug scheitern; `python -m app.cli s3vectors sync [--prune]` repariert jede Abweichung. Anlage/Pruefung des Index: `python -m app.cli s3vectors init`.
- **Weave-Retrieval liest nur** (`QueryVectors`) und prueft **jeden** Treffer erneut in Postgres (Join `documents`, dieselbe `apply_filters()`-Bedingung, `status = 'indexed'`, Modell-Match) — S3-Metadaten allein entscheiden nie ueber Berechtigungen. Veraltete Vektoren fallen dabei heraus, fehlende kosten nur Recall bis zum naechsten `sync`.

**Vektor-Datensatz:**

| Feld | Wert |
|---|---|
| `key` | `str(chunks.id)` |
| `data.float32` | `chunks.embedding` (nur Chunks mit Embedding) |
| `metadata.collection` | `documents.collection_slug`, oder der Platzhalter `"__none__"` fuer Dokumente ohne Wissensbereich (filterbar) |
| `metadata.team` | `documents.team` oder `""` (filterbar) |
| `metadata.document_id` | `str(documents.id)` (filterbar) |
| `metadata.embedding_model` | `chunks.embedding_model` (filterbar) |
| `metadata.chunk_index` | `chunks.chunk_index` (**nicht** filterbar) |

**Einschalt-Reihenfolge (verbindlich):** Ein leerer oder unvollstaendiger Index ist fuer `QueryVectors` kein Fehler — Weave-Retrieval bekaeme still weniger Vektortreffer, ohne dass der pgvector-Fallback greift. Deshalb zuerst nur Weave-Knowledge (API und Worker) auf `VECTOR_BACKEND=s3vectors` stellen, `python -m app.cli s3vectors init` und danach `sync` bis zu einem sauberen Lauf (Exit-Code 0) ausfuehren, und **erst dann** Weave-Retrieval auf `s3vectors` umstellen. Abschalten in umgekehrter Reihenfolge (erst Retrieval, dann Knowledge). Obwohl die Setting-Namen identisch sind, werden sie pro Service gesetzt; waehrend der Umstellung duerfen die Werte daher absichtlich voneinander abweichen.

**Index:** `dataType float32`, `dimension = EMBEDDING_DIMENSION`, `distanceMetric cosine`, `nonFilterableMetadataKeys = ["chunk_index"]`. Gespiegelt werden nur Chunks von Dokumenten mit `status = 'indexed'`, deren `embedding_model` dem aktuellen `EMBEDDING_MODEL` entspricht — genau die Menge, die Retrievals Postgres-Nachpruefung akzeptiert. Ein Modell- oder Dimensionswechsel bedeutet einen neuen Index (`S3VECTORS_INDEX`) plus `init` und `sync`; ein bestehender Index wird nie umdimensioniert.

## Indexe

| Index | Tabelle/Spalte(n) | Typ | Nur Postgres? |
|---|---|---|---|
| `ix_documents_content_sha256` | `documents.content_sha256` | btree | nein |
| `ix_documents_previous_job_id` | `documents.previous_job_id` | btree | nein |
| `ix_documents_lineage_id` | `documents.lineage_id` | btree | nein |
| `uq_documents_live_lineage` | `documents.lineage_id`, `coalesce(collection_slug, '')` WHERE `status = 'INDEXED'` | unique, partiell | nein |
| `ix_documents_team` | `documents.team` | btree | nein |
| `ix_documents_department` | `documents.department` | btree | nein |
| `ix_documents_status` | `documents.status` | btree | nein |
| `ix_documents_collection_slug` | `documents.collection_slug` | btree | nein |
| `ix_chunks_document_id` | `chunks.document_id` | btree | nein |
| `ix_chunks_embedding_hnsw` | `chunks.embedding` | HNSW, `vector_cosine_ops` | **ja** — SQLite hat keine pgvector-Extension; fuer Abfragen, die nur nach der Distanz sortieren. Weave-Retrieval sortiert zusaetzlich nach `chunks.id`, deshalb benutzt Postgres 16 ihn dort nicht: Die Vektor-Suche ist exakt und vergleicht jeden Chunk im erlaubten Bereich. `vector_cosine_ops` matcht Cosine-Distanz — die einzige Distanzfunktion, die Weave-Retrievals Vektor-Suche verwenden darf (ein mit L2/Inner-Product angelegter Index wuerde von einer Cosine-Query nie genutzt). |
| `ix_chunks_tsv` | `chunks.tsv` | GIN | **ja** — SQLite hat weder `tsvector` noch diese generierte Spalte ueberhaupt. |
| `ix_chunks_fts_german` | Ausdruck `to_tsvector('german', text)` auf `chunks` | GIN | **ja** — Wortstaemme und Stoppwoerter fuer `SearchRequest.language = 'de'`, siehe unten. |
| `ix_chunks_fts_english` | Ausdruck `to_tsvector('english', text)` auf `chunks` | GIN | **ja** — ebenso fuer `'en'`. |

**Volltext mit Sprache** (Migration `0016_chunks_fts_languages`): Postgres benutzt die beiden Ausdrucks-Indexe nur, wenn die Abfrage genau diesen Ausdruck mit der Konfiguration als SQL-Literal enthaelt, nie mit einem gebundenen Parameter. Weave-Retrieval (`app/services/search.py::fulltext_search`) bildet `language` deshalb ueber eine feste Liste (`de` → `german`, `en` → `english`) auf ein Literal ab. Wer Ausdruck oder Konfiguration aendert, aendert beide Seiten.

- Treffer ist, was `tsv` mit den Woertern der Anfrage findet (wie ohne `language`) **oder** der Ausdruck der Sprache. Der erste Zweig haelt Kennungen und Namen aus Stoppwoertern ("Alles drin") auffindbar. Der zweite gilt nur, wenn die Konfiguration von der Anfrage mindestens ein verlangtes Wort uebrig laesst (`querytree(...) <> 'T'`): Aus "was ist das -wlan" wuerde sonst "alles ohne wlan". Der Rang ist `ts_rank` des Ausdrucks plus, bei einem Treffer der unveraenderten Woerter, deren `ts_rank`.
- Der Rang des Ausdrucks ist teuer, weil er den Text jedes Treffers neu zerlegt. Berechnet wird er deshalb fuer hoechstens 1000 Chunks je Suche, ausgewaehlt nach allen Zugriffsfiltern und nach dem `ts_rank` von `tsv`. Dieser ist fuer alle Chunks gleich, die kein Wort genau so enthalten, wie es gefragt wurde. Finden sich mehr als 1000, entscheidet unter ihnen also das Alter (die kleinste `chunks.id`) und nicht, wie gut sie passen: Ein spaet indexierter bester Treffer kann dann fehlen, ohne dass die Antwort es anzeigt. Gemessen mit 60.000 kuenstlichen Chunks (Postgres 16): Von den ersten 10 Treffern ohne Grenze blieben bei "Adresse ändern Kunde" 5, bei "Kündigungsfrist Rechnung" 2 und bei "berechnete Grundgebühren" (7205 Fundstellen) keiner. Eine Grenze von 5000 haelt davon mehr (10, 8 und 6), braucht fuer gewoehnliche Woerter aber rund 0,65 s statt 0,15 s; mit einem `timeout_ms` um 600 blieb der Volltext dann ohne Ergebnis. Ein Wort, das in etwa der Haelfte der Chunks steht, braucht auch mit 1000 ueber 1 s.
- Fehlen die Indexe, liefert dieselbe Abfrage dieselben Treffer, durchsucht dafuer aber jeden Chunk im erlaubten Bereich. Ohne `language` werden sie nie gebraucht.
- Der Aufbau sperrt Schreibzugriffe auf `chunks`, Lesezugriffe nicht. Wer sie vorab selbst ohne Sperre aufbaut (`CREATE INDEX CONCURRENTLY` mit genau diesen Namen und Ausdruecken), nimmt der Migration die Arbeit ab; einen abgebrochenen, ungueltigen Index ersetzt sie.

## DB-Rolle (Produktion)

Weave-Retrieval verbindet sich **nie** mit Weave-Knowledges Schreib-Credentials. Stattdessen gibt es eine eigene, rein lesende Rolle mit festem Namen `weave_retrieval_ro`. Angelegt wird sie von `deploy/postgres-init/01-create-databases.sh` (Compose) bzw. vom Helm-Job `db-bootstrap` (`deploy/charts/weave/templates/db-bootstrap-job.yaml`); die SELECT-Grants auf die Vertragstabellen setzen dieselben Stellen und, bei einer Neuinstallation, Weave-Knowledges Migration `0014_retrieval_read_grants` (nur wenn die Rolle existiert). Sinngemaess:

```sql
CREATE ROLE weave_retrieval_ro WITH LOGIN PASSWORD '<siehe Secret-Manager, niemals im Repo>';
GRANT CONNECT ON DATABASE weave_knowledge TO weave_retrieval_ro;
GRANT USAGE ON SCHEMA public TO weave_retrieval_ro;
GRANT SELECT ON collections, documents, chunks, knowledge_memory, knowledge_cards TO weave_retrieval_ro;
```

Ein `ALTER DEFAULT PRIVILEGES ... GRANT SELECT ON TABLES` gibt es nicht mehr: Das Init-Skript nimmt ein frueher gesetztes Default-Privileg und alle Grants auf andere (interne) Tabellen zurueck. Eine kuenftige Tabelle, die Teil dieses Vertrags wird, braucht ihren eigenen `GRANT` in ihrer eigenen Weave-Knowledge-Migration und in beiden Bootstrap-Listen.

`weave_retrieval_ro` bekommt **niemals** `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE`/`CREATE`/`DROP` — das ist keine Haertungsmassnahme, sondern die Durchsetzung der Architektur-Entscheidung auf DB-Ebene: selbst ein Bug in Weave-Retrievals eigenem Code kann diese Tabellen so technisch nicht veraendern. `DATABASE_URL` in Weave-Retrievals Konfiguration (`backend/app/core/config.py`) traegt diese Rolle in Produktion, z.B. `postgresql+psycopg://weave_retrieval_ro:...@<host>/weave_knowledge`.

## SQLite-Dev-Fallback

Lokale Entwicklung und die Pytest-Suite beider Services laufen gegen eine lokale SQLite-Datei statt gegen Postgres (kein pgvector, kein `tsvector` verfuegbar):

- `chunks.embedding` faellt auf eine plain-`JSON`-Spalte zurueck (`VectorType.load_dialect_impl`, identisch in beiden Services kopiert) — ein `list[float]` rundet korrekt, aber ohne Vektor-Index oder Aehnlichkeitssuche.
- `chunks.tsv` existiert auf SQLite gar nicht — Weave-Retrievals Volltextsuche-Pfad muss auf SQLite entweder entfallen oder (Stage 2) auf eine einfachere `LIKE`/Python-seitige Alternative ausweichen; dieser Vertrag macht dazu keine Vorgabe, weil `tsv` nie Teil des ORM-Modells ist.
- Weave-Retrievals Testsuite legt beide Tabellen ueber ihre eigene Kopie der Modelle in einer eigenen `test.db` an (`Base.metadata.create_all`) — das ist eine isolierte Testdatenbank, keine Verbindung zu Weave-Knowledges echter Datenbank, und widerspricht deshalb nicht "Retrieval legt nie Schema in `weave_knowledge` an".

## Versionierungsregel

- **Additiv (kompatibel, kein Koordinations-Meeting noetig):** eine neue nullable Spalte, ein neuer Index, eine neue Tabelle. Weave-Knowledge ergaenzt sie per Migration; Weave-Retrieval zieht sie bei Bedarf in seine eigene Kopie der Modelle nach (siehe hier), muss es aber nicht sofort, solange es die Spalte nicht braucht.
- **Breaking (erfordert Koordination BEIDER Services vor dem Deploy):** Spalte umbenennen/entfernen, Spaltentyp aendern (inkl. `EMBEDDING_DIMENSION`-Aenderung — siehe unten), Tabelle entfernen, Unique-/FK-Constraint aendern. Ablauf: Vertrag-Version in diesem Dokument erhoehen -> Weave-Knowledges Migration UND Weave-Retrievals Modell-Kopie im selben Koordinationsfenster aendern -> erst dann deployen. Ein bereits laufendes Weave-Retrieval darf niemals gegen ein Schema laufen, das eine breaking Aenderung dieses Vertrags bereits enthaelt, die es selbst noch nicht kennt.
- **`EMBEDDING_DIMENSION`-Aenderung ist immer breaking**, obwohl technisch "nur" ein Konfigurationswert: sie erfordert bei Weave-Knowledge eine neue Migration (pgvector kann eine bestehende `vector(N)`-Spalte nicht in-place umdimensionieren) plus einen vollstaendigen Reindex aller Chunks, UND bei Weave-Retrieval eine synchron angepasste `EMBEDDING_DIMENSION`/`EMBEDDING_MODEL`-Konfiguration — sonst decodiert `VectorType` die gespeicherten Vektoren mit der falschen Breite.
- Bei einer breaking Aenderung wird die **Vertrag-Version** oben (aktuell `1`) erhoeht und der Grund im Aenderungsprotokoll unten festgehalten.

## Aenderungsprotokoll

- **v1 (2026-08-31):** Initialer Vertrag, extrahiert aus Weave-Knowledges `backend/app/models/models.py` (`Document`, `Chunk`, `VectorType`) und `backend/alembic/versions/0001_init.py`. Erstellt im Rahmen des Weave-Retrieval-Service-Skeletons (Phase 3).
- **Additiv, weiterhin v1 (2026-08-31):** `collections`-Tabelle (Registry-Spiegel), `documents.collection_slug` (nullable, kein FK) und `chunks.meta.collection` hinzugefuegt — siehe "Tabelle `collections`" und "Sync-Richtung" oben. Rein additiv im Sinn der Versionierungsregel oben (neue nullable Spalte + neue Tabelle), daher kein Versionssprung: ein bereits laufendes Weave-Retrieval, das diese Felder noch nicht kennt, funktioniert unveraendert weiter, es sieht nur noch keine Collection-Filterung.
- **Additiv, weiterhin v1 (2026-09-24):** `collections.visibility` (NOT NULL, Default `'public'`) und `collections.read_users` (NOT NULL, Default `[]`) hinzugefuegt — Wissensbereiche sind jetzt zusaetzlich zu oeffentlich/Team auch an einzelne Personen teilbar. `visibility` ersetzt die fruehere implizite "leeres `read_teams` = oeffentlich"-Regel als massgebliches Sichtbarkeits-Flag (siehe "Tabelle `collections`" oben); `read_users` ist das personenbezogene Gegenstueck zu `read_teams`. Ein Sync-Payload eines aelteren Weave-Ingest ohne diese beiden Felder wird von Weave-Knowledge so interpretiert, als kaeme er von einer Version mit der alten Regel (`visibility = 'public' if not read_teams else 'restricted'`, `read_users = []`) — additiv, kein Versionssprung: ein bereits laufendes Weave-Retrieval, das `visibility`/`read_users` noch nicht auswertet, funktioniert unveraendert weiter (es wertet dann weiterhin nur `read_teams` aus, mit dem alten leer-heisst-oeffentlich-Verhalten fuer JEDE Collection, nicht mehr nur fuer eine `'public'`-markierte).
- **Breaking-frei, weiterhin v1 (2026-09-25, nachgetragen 2026-12-07):** Migration `0006_visibility_fail_closed` setzt den Server-Default von `collections.visibility` von `'public'` auf `'restricted'` (fail closed), passend zum ORM-Default; ein Insert ohne `visibility` spiegelt eine Collection damit nie mehr als oeffentlich. Bestehende Zeilen bleiben unveraendert. Weave-Knowledges Antwortschema `CollectionSummary.visibility` hat denselben Default `'restricted'`.
- **Additiv, weiterhin v1 (2026-10-18):** Tabelle `knowledge_memory` (Wissensgedächtnis, ADR-0009) hinzugefügt — neue Tabelle im Sinn der Versionierungsregel, kein Versionssprung. Ein Weave-Retrieval, das sie nicht kennt, funktioniert unverändert; `POST /api/v1/memory` liefert dann nichts, und Runtime fällt auf die Chunk-Suche zurück.
- **Additiv, weiterhin v1 (2026-11-17):** Optionaler Vektorindex Amazon S3 Vectors (`VECTOR_BACKEND=s3vectors`, siehe "Optionaler Vektorindex: Amazon S3 Vectors" oben) — eine abgeleitete Kopie der Chunk-Embeddings ausserhalb von Postgres, kein Schema- und kein Versionssprung. Weave-Knowledge ist der einzige Schreiber, Weave-Retrieval fragt nur ab und prueft jeden Treffer in Postgres nach; Postgres bleibt massgeblich. Mit dem Default `pgvector` aendert sich nichts.
- **Additiv, weiterhin v1 (2026-11-19):** Tabelle `knowledge_cards`, Spalten `collections.memory_cards_enabled` (NOT NULL, Default `false`) und `knowledge_memory.cards_sha256` (nullable), Migration `0008_knowledge_cards` (ADR-0009 §13). Ein Weave-Retrieval, das sie nicht kennt, funktioniert unverändert. Eine Kartensuche gegen eine Datenbank ohne `0008` liefert keine Karten (Savepoint, Warnung im Log), der Rest der Anfrage bleibt unberührt; die Migration sollte trotzdem vor Weave-Runtime ausgerollt werden.
- **Additiv, weiterhin v1 (2026-12-01):** Spalte `collections.chat_only` (NOT NULL, Default `false`), Migration `0010_collection_chat_only` — Schalter „Nur im Chat“ pro Wissensbereich. Weave-Retrieval liest die Spalte nur in `GET /api/v1/collections`; ohne die Migration schlaegt dieser Aufruf fehl (fail closed), Weave-Knowledge muss also vor Weave-Retrieval migriert sein.
- **Breaking-frei, weiterhin v1 (2026-12-07):** Registry-Syncs schreiben nur noch, wenn ihr Abruf nach dem zuletzt geschriebenen begonnen hat (Tabelle `registry_sync_state`, Weave-Knowledge-Migration `0013_registry_sync_state`, Datenbankzeit); ein ueberholter Sync verwirft seinen Stand. `synced_at` ist der Beginn dieses Abrufs. Ein Registry-Eintrag ohne explizites `visibility: 'public'` wird als `'restricted'` gespiegelt (vorher: aus leerem `read_teams` abgeleitet `'public'`). Weave-Retrieval liest Zeilen mit `synced_at` aelter als 15 Minuten nicht mehr (`MIRROR_MAX_AGE`); `COLLECTION_SYNC_TICK_SECONDS` ist deshalb auf hoechstens 300 begrenzt. `read_teams` traegt Team-Namen, keine Slugs (Textkorrektur; seit dem folgenden Eintrag Team-IDs).
- **Werte-Umstellung, weiterhin v1 (2026-12-07, harter Schnitt):** `collections.read_teams`, `documents.team`, `chunks.meta.team` und der S3-Vectors-Filter `metadata.team` tragen die stabile Weave-Ingest-Team-ID (`teams.id`) statt des Teamnamens; Weave-Retrieval vergleicht sie mit den Team-IDs des Aufrufers. Kein Schemawechsel. Der Registry-Spiegel konvergiert beim naechsten Sync von selbst; bereits indizierte Dokumente ohne Wissensbereich behalten den alten Namen in `documents.team`, bis sie neu freigegeben oder einem Bereich zugeordnet werden (`docs/betrieb.md`, Upgrade-Hinweis „Team-IDs statt Teamnamen“).
- **Additiv, weiterhin v1 (2026-12-16):** Spalten `collections.classification` (NOT NULL, Default `'internal'`), `documents.classification`, `documents.last_reviewed_at`, `documents.review_due_at`, `documents.valid_from` und `documents.valid_until` (alle nullable), Migration `0015_document_metadata`. Die Migration fuellt die Gueltigkeit aus dem gespeicherten Frontmatter; die Werte von Weave-Ingest kommen mit dem naechsten Registry-Sync und mit `document.metadata`. Bis dahin gilt alles als `internal`. Ein Weave-Retrieval, das die Spalten nicht kennt, funktioniert unveraendert; eines, das sie liest, laeuft auch vor der Migration und behandelt bis dahin alles als `internal` und unbegrenzt gueltig. **Reihenfolge:** Weave-Knowledge und Weave-Ingest in beliebiger Reihenfolge, auch gleichzeitig. Ein aelteres Weave-Knowledge nimmt `document.released` an, ohne die neuen Felder zu speichern; Weave-Ingest reiht deshalb zu jeder Freigabe auch `document.metadata` ein und wiederholt es, bis Weave-Knowledge es annimmt (`events/document.metadata.md`).
- **Additiv, weiterhin v1 (2026-12-16):** GIN-Indexe `ix_chunks_fts_german` und `ix_chunks_fts_english`, Migration `0016_chunks_fts_languages` — siehe "Volltext mit Sprache". Keine neue Spalte, kein neuer GRANT, kein Reindex. Ein Weave-Retrieval, das `SearchRequest.language` nicht kennt, funktioniert unveraendert und ignoriert das Feld. **Reihenfolge:** Weave-Knowledge vor Weave-Retrieval; umgekehrt sind Suchen mit `language` bis zur Migration nur langsam.
- **Additiv, weiterhin v1 (2026-12-21):** Spalte `documents.live_tags` (nullable), Migration `0017_document_live_tags` -- siehe "Tags". Weave-Knowledge haelt `documents.tags` und `chunks.meta.tags` mit `document.metadata` auf dem Stand von Weave-Ingest, ohne Index-Lauf. Weave-Retrieval liest die Spalte nicht und bleibt unveraendert. **Reihenfolge:** erst Weave-Knowledge, dann Weave-Ingest. Weave-Ingest-Migration `0084_document_tags` reiht fuer jede aktuelle Freigabe ein `document.metadata` ein; ein aelteres Weave-Knowledge nimmt es mit `200` an und ignoriert `tags`, dann bekommen bestehende Dokumente ihre Tags erst mit der naechsten Tag-Aenderung oder Freigabe (`events/document.metadata.md`).

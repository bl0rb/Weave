# Weave-Retrieval

## Einordnung

Weave-Retrieval ist der **Hybrid Search Service** des Weave-Systems. Sie bietet eine Unified-API für Vektor- und Volltextsuche mit Metadaten-Filtering und Reranking. Sie wird von Weave-Runtime für Knowledge-Intents aufgerufen und steht nicht im kritischen Pfad jeder Konversation.

## Zweck

- POST `/search`-Endpunkt mit Query, Filtern und Top-K-Parameter
- Parallele Vector Search (pgvector) und BM25/Fulltext-Suche
- Reciprocal Rank Fusion zur Kombination von Ranking-Signalen
- Reranker-Integration (Top 20 → Final 5 Ergebnisse)
- Metadaten-basierte Zugriffskontrolle (Team, Department, Customer, Language) VOR der Suche

## Verantwortlichkeiten

- Ablauf der Hybrid-Search-Pipeline
- Optimierung von Latenz und Genauigkeit über RRF-Gewichtung
- Zugriffskontroll-Enforcing basierend auf Nutzer-Kontext
- Response-Formatting mit Konfidenz-Scores und Metadaten
- Monitoring von Query-Performance und Reranker-Accuracy

## Nicht-Ziele / Abgrenzung

- **Kein Indexieren**: Index-Management ist Aufgabe von Weave-Knowledge
- **Kein LLM-Aufruf**: Nur Retrieval, kein Ranking durch ein Modell
- Keine Authentifizierung: Auth erfolgt upstream in Weave-API
- Keine Konversations-History: Stateless Query-Verarbeitung

## Schnittstellen

**Input:**
- POST `/search`: Query, Filter-Objekt, Top-K, optionaler Reranker-Toggle
- POST `/passage`: ein zitierter Chunk plus Nachbar-Chunks („Textstelle öffnen“), mit denselben Sichtbarkeitsregeln wie `/search`

**Output:**
- JSON-Array mit Dokumenten-Chunks: ID, Text, Score, Metadaten, Quelle

**Abhängigkeiten:**
- PostgreSQL mit pgvector und pgfts (Fulltext-Indizes)
- Optionaler Reranker-Service (z.B. Cohere, jina.ai, oder lokal)

## Suche

`POST /api/v1/search` (siehe "API" unten) durchläuft für jede Anfrage dieselben Stufen, implementiert in `app/services/search.py:search()`:

1. **Embedding**: die Query wird mit `settings.embedding_provider` (`app/services/embeddings.py`) in denselben Vektorraum eingebettet, mit dem Weave-Knowledge `chunks.embedding` befüllt hat.
2. **Metadaten-Filterung VOR dem Ranking** (`apply_filters()`): `documents.status = 'indexed'` sowie die `allowed_teams`- UND `allowed_collections`-Zugriffsgrenzen (aus `SearchRequest`, propagiert von Weave-API und Weave-Runtime, siehe ADR-0002 bzw. den Collections-Vertrag) werden unconditional angewendet — niemals überspringbar, unabhängig davon, ob `filters.team`/`filters.collection` gesetzt sind. Ist `allowed_collections` eine konkrete Liste, entscheidet sie allein über Dokumente in einem Bereich; `allowed_teams` gilt dann nur noch für Altbestand ohne Collection (ADR 0008 — `documents.team` ist das Hauptteam des Hochladenden, keine Freigabe). Nur ohne `allowed_collections` gilt `allowed_teams` für alle Dokumente. `filters.team`/`filters.department`/`filters.collection` filtern echte `documents`-Spalten; `filters.source`/`language`/`document_type`/`tags` filtern gegen `chunks.meta` (dorthin von Weave-Knowledges `enrichment.py` denormalisiert — `documents` selbst hat kein `source`-Feld, nur `original_filename`). Siehe "Collections" unten für die genaue `allowed_collections`-Semantik, insbesondere die Sonderregel für Dokumente ohne Collection.
3. **Parallele Kandidaten-Suche**, je bis zu `top_k` Treffer:
   - **Vektor-Suche** (`vector_search()`): Cosine-Similarity über `chunks.embedding` — auf Postgres pgvectors `<=>`-Operator mit dem HNSW-Index, auf SQLite (lokale Entwicklung/Tests) ein reiner Python-Fallback. Nur Chunks, deren `embedding_model` exakt zu `settings.embedding_model` passt, werden verglichen. Optional liefert stattdessen ein Amazon-S3-Vectors-Index die Kandidaten (siehe "Vektor-Index: pgvector oder S3 Vectors" unten).
   - **Volltext-Suche** (`fulltext_search()`): auf Postgres `websearch_to_tsquery('simple', ...)` gegen die generierte `chunks.tsv`-Spalte, gerankt mit `ts_rank`; auf SQLite ein Fallback über Token-Overlap.
4. **Reciprocal Rank Fusion** (`rrf_fuse()`): kombiniert beide Ranglisten allein über die RANG-Position jedes Kandidaten in jeder Liste (`1 / (rrf_k + rang)`, `rrf_k` konfigurierbar über `RRF_K`, Default 60) — nicht über die Rohscores, die zwischen Cosine-Similarity und Volltext-Rang nicht vergleichbar wären. Ein Chunk, den BEIDE Signale finden, gewinnt fast immer gegen einen, den nur ein Signal findet. Die fusionierten Top `top_k` Kandidaten gehen in die nächste Stufe.
5. **Reranking** (optional, `settings.rerank_provider`, `app/services/reranker.py`): `none` (Default) reicht die RRF-Reihenfolge unverändert durch (`NoopReranker`); `fake` ist ein deterministischer, abhängigkeitsfreier Provider für Tests/Demos; `api` spricht einen Cohere/Jina-kompatiblen `POST {base_url}/rerank`-Endpunkt. **Ein Reranker-Ausfall lässt die Suche niemals scheitern**: Eine `RerankError` wird abgefangen, die Suche fällt auf die unveränderte RRF-Reihenfolge zurück (`scores.rerank = null` für jedes Ergebnis) und `trace.rerank_error = true` markiert das für Monitoring/Debugging. Der API-Reranker hat dabei ein festes Gesamtbudget von 3,5 s je Suche (höchstens 2 Versuche), damit der Rückfall innerhalb des 10-s-Budgets der Runtime greift. **Ebenso lässt ein Embedding-Ausfall die Suche nicht scheitern**: Die Anfrage-Einbettung hat ein festes Gesamtbudget von 2,5 s (höchstens 2 Versuche, danach 10 s Pause je Provider-Einstellung); scheitert sie, antwortet die Suche nur aus dem Volltext-Leg, `trace.embedding_error = true`, `trace.vector_backend = null`.
6. **`final_k`-Kürzung**: erst NACH dem Reranking wird auf die finalen `final_k` Ergebnisse gekürzt (Reranker-Integration "Top `top_k` → Final `final_k` Ergebnisse"). Ein explizites `final_k > top_k` wird von der API bereits vor dem eigentlichen Pipeline-Lauf mit `400` abgelehnt — ein Reranker kann eine Kandidatenmenge nur verkleinern, niemals vergrößern. Fehlt `final_k`, gilt `min(SEARCH_FINAL_K, top_k)` — ein Aufrufer, der nur ein kleines `top_k` schickt, bekommt also kein `400`. Fehlt `top_k`, gilt `max(SEARCH_TOP_K, final_k)` — ein Aufrufer, der nur `final_k` schickt (z.B. ein Bot ohne eigenes `top_k`), bekommt nie weniger Kandidaten als angefragte Ergebnisse und ebenfalls kein `400`. (`SEARCH_TOP_K`/`SEARCH_FINAL_K` meinen hier jeweils den zentralen Wert aus der Ingest-Admin-Trefferzahl, falls gesetzt.)

Jede Antwort enthält einen `trace` mit Kandidatenzahlen pro Stufe (`vector_candidates`, `fulltext_candidates`, `fused`, `reranked`, `returned`), dem `rerank_error`- und dem `embedding_error`-Flag, `timings_ms` pro Stufe (`embed`, `vector_search`, `fulltext_search`, `fuse`, `rerank`) sowie den effektiv verwendeten Parametern (`top_k`, `final_k`, `rrf_k`, `semantic_weight`, `lexical_weight`, `rerank_requested`, `rerank_provider`/`rerank_model` — `null`, wenn kein Reranker lief —, `embedding_model`, `vector_backend`) — für genau das Monitoring, das oben unter "Verantwortlichkeiten" gefordert ist.

## Vektor-Index: pgvector oder S3 Vectors (optional)

Default ist `VECTOR_BACKEND=pgvector`: die Vektor-Suche läuft wie oben beschrieben direkt in Postgres (bzw. im SQLite-Fallback). Mit `VECTOR_BACKEND=s3vectors` fragt `vector_search()` stattdessen einen **Amazon S3 Vectors**-Index nach Kandidaten (`app/services/vector_index.py`). Der Index ist ein optionaler, additiver Spiegel von `chunks.embedding` (siehe `contracts/chunk-store.md`): **Weave-Knowledge ist der einzige Schreiber**, Weave-Retrieval fragt ihn nur ab. Postgres bleibt die Quelle der Wahrheit für Chunks, Volltext, Metadaten und Berechtigungen.

Ablauf pro Anfrage:

1. `build_filter()` übersetzt `allowed_teams`/`allowed_collections` (inkl. `__none__`-Sonderregel), `filters.team`, `filters.collection`, `filters.document_ids` und das aktuelle `embedding_model` in einen S3-Metadatenfilter — dieselbe Semantik wie `apply_filters()`. Ist der effektive Scope leer, wird S3 gar nicht erst gefragt.
2. `QueryVectors` mit `topK = min(top_k * S3VECTORS_OVERFETCH, S3VECTORS_MAX_TOP_K)` (Over-Fetch, weil Filter und Recheck Treffer wegnehmen können). Achtung: Mit dem Default-Cap 100 gibt es ab `top_k` ≥ 25 keinen Over-Fetch mehr, und ein `top_k` über dem Cap (erlaubt sind bis 200) kann das Vektor-Bein nie füllen — jede vom Recheck verworfene ID kostet dann Recall gegenüber pgvector. `S3VECTORS_MAX_TOP_K` so hoch setzen, wie der Index erlaubt, mindestens auf `SEARCH_TOP_K × S3VECTORS_OVERFETCH`.
3. **Pflicht-Recheck in Postgres**: jede zurückgelieferte Chunk-ID wird mit exakt derselben Statement-Form wie im pgvector-Pfad geprüft (Join auf `documents`, `apply_filters()`, `status = 'indexed'`, `embedding_model`-Match). S3-Metadaten werden nie allein vertraut — veraltete Vektoren (ersetzte/zurückgezogene Dokumente, geänderte Collection) fallen hier heraus. Die S3-Reihenfolge bleibt erhalten, `scores.vector` ist wie bei pgvector Cosine-Similarity (`1 − Cosine-Distanz`), danach wird auf `top_k` gekürzt.
4. **Fehler** (boto3/botocore, Timeouts, jede andere Ausnahme): mit `S3VECTORS_FALLBACK_PGVECTOR=true` (Default) läuft der normale pgvector-Pfad, sonst bleibt das Vektor-Bein leer (Volltext antwortet weiter); beides mit Warning im Log. Eine Abfrage hat ein festes Zeitbudget von ca. 3 s (1 s Connect, 2 s Read, keine Retries), damit der Fallback noch innerhalb des Aufrufer-Timeouts (Weave-Runtime: 10 s) antwortet. Nach einem Fehler wird S3 Vectors 30 s lang gar nicht gefragt (direkt Fallback bzw. leeres Vektor-Bein), damit ein Ausfall nicht jede Suche verlangsamt.

`trace.vector_backend` zeigt, wer geantwortet hat: `pgvector`, `s3vectors`, `pgvector-fallback` oder `s3vectors-error` (S3-Fehler bei abgeschaltetem Fallback — unterscheidbar von einem regulär leeren Ergebnis). Passage-Endpunkt und Memory-Suche sind unberührt (nur Postgres).

| Variable | Default | Bedeutung |
|---|---|---|
| `VECTOR_BACKEND` | `pgvector` | `pgvector` oder `s3vectors` (leer = `pgvector`); alles andere bricht den Start ab |
| `S3VECTORS_BUCKET` | leer | Vector Bucket; Pflicht bei `s3vectors` (sonst Startfehler) |
| `S3VECTORS_INDEX` | `weave-chunks` | Index-Name |
| `S3VECTORS_REGION` | leer | leer = boto3-Default-Kette |
| `S3VECTORS_ENDPOINT_URL` | leer | leer = AWS; nur für Tests/Emulatoren |
| `S3VECTORS_ACCESS_KEY_ID` / `S3VECTORS_SECRET_ACCESS_KEY` | leer | beide leer = Standard-Credential-Kette (IAM-Rolle/IRSA/Env/Instance-Profile) |
| `S3VECTORS_OVERFETCH` | `4` | Over-Fetch-Faktor (1–20) |
| `S3VECTORS_MAX_TOP_K` | `100` | Obergrenze für `topK` einer Abfrage |
| `S3VECTORS_FALLBACK_PGVECTOR` | `true` | bei S3-Fehler auf pgvector zurückfallen |

Benötigte IAM-Rechte für Weave-Retrieval: `s3vectors:QueryVectors` und `s3vectors:GetVectors` (eine gefilterte Abfrage verlangt beide). Index anlegen und befüllen ist Sache von Weave-Knowledge (`python -m app.cli s3vectors init` / `sync`).

## API

`POST /api/v1/search` verlangt `Authorization: Bearer <token>` mit dem Token des Aufrufers: `RETRIEVAL_API_TOKEN` (Weave-API), `RUNTIME_RETRIEVAL_TOKEN` (Runtime) oder `TOOLS_RETRIEVAL_TOKEN` (Tools). `/collections` und `/collections/lookup` nehmen dieselben drei an, `/memory` nur Runtimes, `/passage` und `/releases/{id}/collection` nur Weave-APIs (`contracts/technical-identities.md`). `GET /health` ist unauthentifiziert und prüft per `SELECT 1`, ob die konfigurierte Datenbank erreichbar ist.

`POST /api/v1/collections/lookup` mit `{"slugs": [...]}` (höchstens 1000) liefert genau die genannten Bereiche in derselben Form wie `GET /api/v1/collections`, unabhängig von deren Freigaben — für technische Identitäten, deren Berechtigung selbst eine Slug-Liste ist. Nie enthalten: „Nur im Chat“-Bereiche, veraltete Spiegel-Einträge, unbekannte Slugs; eine leere Liste ergibt `[]`.

**Request** (`filters`, `allowed_teams`, `allowed_collections`, `top_k`, `final_k` sind alle optional — siehe `app/schemas/search.py:SearchRequest`). Alle Teamangaben (`allowed_teams`, `filters.team`, `teams`/`team`-Parameter, `read_teams`, `documents.team`) sind Weave-Ingest-Team-IDs (`teams.id`), nie Teamnamen:

```json
POST /api/v1/search
Authorization: Bearer <RETRIEVAL_API_TOKEN>
Content-Type: application/json

{
  "query": "Wie setze ich mein VPN-Passwort zurück?",
  "filters": {
    "department": "IT-Support",
    "tags": ["vpn"]
  },
  "allowed_teams": ["5d0b7f3a-2c41-4e8b-9a6f-1e2d3c4b5a69"],
  "allowed_collections": ["support-docs"],
  "top_k": 20,
  "final_k": 5
}
```

**Response** (`200`, `app/schemas/search.py:SearchResponse`) — ein Treffer mit `scores.rerank = null` bedeutet entweder `RERANK_PROVIDER=none` oder einen abgefangenen Reranker-Fehler; welcher der beiden Fälle vorliegt, verrät `trace.rerank_error`:

```json
{
  "query": "Wie setze ich mein VPN-Passwort zurück?",
  "results": [
    {
      "chunk_id": 42,
      "document_id": "b4b997e4-f2e6-4944-9943-78de9dce77ae",
      "source_job_id": "0b6f3f0e-6a1d-4c51-9d3e-2f1f5a7c9e11",
      "text": "Sie können Ihr VPN-Passwort im Self-Service-Portal unter Einstellungen zurücksetzen, sofern Sie Ihre Mitarbeiter-ID kennen.",
      "heading_path": ["IT-Support", "VPN"],
      "page_start": 3,
      "page_end": 3,
      "document_version": 1,
      "source": "it-support-faq.pdf",
      "original_filename": "IT-Support-FAQ.pdf",
      "team": "5d0b7f3a-2c41-4e8b-9a6f-1e2d3c4b5a69",
      "department": "IT-Support",
      "scores": { "vector": 0.91, "fulltext": 0.83, "rrf": 0.031, "rerank": 0.97 },
      "embedding_model": "fake-embed",
      "rank": 1,
      "chunk_index": 7,
      "char_count": 412,
      "title": "IT-Support FAQ",
      "language": "de",
      "document_type": "faq",
      "tags": ["vpn", "passwort"],
      "quality_grade": "A",
      "space": null,
      "confluence_path": []
    }
  ],
  "trace": {
    "vector_candidates": 12,
    "fulltext_candidates": 8,
    "fused": 15,
    "reranked": 15,
    "rerank_error": false,
    "embedding_error": false,
    "timings_ms": { "embed": 1.2, "vector_search": 3.4, "fulltext_search": 2.1, "fuse": 0.1, "rerank": 45.6 },
    "top_k": 20,
    "final_k": 5,
    "returned": 1,
    "rrf_k": 60,
    "semantic_weight": 0.5,
    "lexical_weight": 0.5,
    "rerank_requested": true,
    "rerank_provider": "api",
    "rerank_model": "rerank-multilingual-v3.0",
    "embedding_model": "fake-embed"
  }
}
```

Fehlerfälle: `401` (fehlendes/falsches Bearer-Token), `503` (für die Route ist kein Aufrufer-Token konfiguriert — niemals "Auth aus"; ein nicht gesetztes Token passt nie), `422` (z.B. leere `query`), `400` (explizites `final_k > top_k`).

`source_job_id` ist die `Document.source_job_id` (stabile Weave-Ingest-Job-ID genau dieser Dokumentversion) — der Schlüssel, unter dem Feedback, Prüfaufgaben und Golden-Set-Urteile ein Dokument referenzieren.

### Textstelle: `POST /api/v1/passage`

Liefert den Ziel-Chunk eines Dokuments plus bis zu `context` (0–3, Default 1) Nachbar-Chunks auf jeder Seite (nach `chunk_index`, nur aus demselben Dokument) — die Grundlage für „Textstelle öffnen“ an einem Zitat. Gleiche Service-Token-Auth wie `/search`. Die Sichtbarkeit wird **nicht** nachgebaut, sondern über exakt dasselbe `apply_filters()` geprüft (Status `indexed`, `allowed_teams`, `allowed_collections` inkl. `__none__` für Altbestand, siehe "Suche"/"Collections") — eine Textstelle ist genau dann sichtbar, wenn dieselbe Suche den Chunk hätte liefern können (`app/services/passage.py`).

```json
POST /api/v1/passage
{ "document_id": "b4b997e4-f2e6-4944-9943-78de9dce77ae", "chunk_id": 42, "context": 1,
  "allowed_teams": ["5d0b7f3a-2c41-4e8b-9a6f-1e2d3c4b5a69"], "allowed_collections": ["support-docs", "__none__"] }

200 OK
{ "document_id": "b4b997e4-…", "source_job_id": "0b6f3f0e-…", "title": "IT-Support FAQ",
  "original_filename": "IT-Support-FAQ.pdf", "document_version": 1, "source_kind": "upload",
  "source_url": null, "collection": "support-docs", "target_chunk_id": 42,
  "chunks": [
    { "chunk_id": 41, "chunk_index": 6, "heading_path": ["IT-Support", "VPN"], "page_start": 3, "page_end": 3, "text": "…", "is_target": false },
    { "chunk_id": 42, "chunk_index": 7, "heading_path": ["IT-Support", "VPN"], "page_start": 3, "page_end": 3, "text": "…", "is_target": true },
    { "chunk_id": 43, "chunk_index": 8, "heading_path": ["IT-Support", "VPN"], "page_start": 4, "page_end": 4, "text": "…", "is_target": false }
  ] }
```

Nicht sichtbar, unbekannte/ungültige `document_id`, Chunk nicht in diesem Dokument oder Dokument nicht (mehr) `indexed` (z.B. `superseded` nach einer neuen Version) → einheitlich `404 {"detail": "Passage not found"}` — kein Existenz-Leak. `422` nur bei strukturell ungültigem Body (z.B. `context` außerhalb 0–3).

## Collections

Weave-Retrieval ist die **Lese-Autorität** des "Collections"-Vertrags (siehe die Vertrag-Definition; Owner der Registry-Werte ist Weave-Ingest, gespiegelt über Weave-Knowledge in derselben `collections`-Tabelle wie `documents`/`chunks`, siehe oben): es beantwortet, welche Collections ein Team lesen darf, und setzt die Zugriffsgrenze bei der Suche durch — schreibt selbst aber keine Zeile dieser Tabelle.

- **`POST /api/v1/memory`** (ADR-0009, `Authorization` wie `/search`): Bereichs-Übersichten und Dokument-Zusammenfassungen aus `knowledge_memory` für Überblicksfragen. Body `{query, allowed_collections, allowed_teams?, collection?, limit?}`; `allowed_collections` ist Pflicht, `null` wird mit `422` abgelehnt. Dokument-Zusammenfassungen laufen durch dieselbe `apply_filters()`-Bedingung wie die Suche und kommen in der Reihenfolge der hybriden Chunk-Suche (im Text genannte Titel/Dateinamen zuerst). Übersichten gibt es nur für erlaubte Bereiche, ihr Text entfällt (`stale: true`), sobald ein Quelldokument nicht mehr indiziert ist.

- **`GET /api/v1/collections?team=<weave-ingest-team-id>&user=<weave-ingest-user-id>`** (`Authorization: Bearer` mit dem Aufrufer-Token, wie `/search`) liefert alle Collections, die dieser `team`/`user`-Kontext lesen darf: jede **öffentliche** Collection (`visibility == "public"`, das massgebliche Sichtbarkeits-Flag — siehe `contracts/chunk-store.md`) plus jede `"restricted"` Collection, deren `read_teams` das Team explizit nennt ODER deren `read_users` `user` explizit nennt. Ohne `team`/`teams`-Parameter kommen nur die öffentlichen (plus ggf. per-`user` freigegebenen) zurück; ohne `user`-Parameter gilt nur der öffentliche und der Team-Anteil dieser Regel (kein Platzhalter für "jede Person").

  ```json
  GET /api/v1/collections?team=5d0b7f3a-...&user=3f7c1e2a-...

  [
    { "slug": "support-docs", "name": "Support-Dokumentation", "description": null, "public": false },
    { "slug": "public-docs", "name": "Allgemeine Infos", "description": null, "public": true }
  ]
  ```

- **`SearchRequest.allowed_collections`** ist die zu `allowed_teams` analoge HARTE Zugriffsgrenze: `apply_filters()` (`app/services/search.py`) erzwingt sie unconditional, in SQL, vor jedem Ranking, unabhängig von `filters.collection` — ein Aufrufer, der eine fremde Collection anfragt, bekommt kein Ergebnis, nie einen Fehler und nie einen Zugriff außerhalb der Grenze. `null` bedeutet "keine Einschränkung" (nur für service-interne Aufrufer gedacht); eine leere Liste bedeutet "keine Collection erlaubt", also null Treffer. Ein typischer Aufrufer ruft vorher `GET /api/v1/collections?team=<team>` auf und reicht genau diese Slug-Liste als `allowed_collections` an `/search` weiter.

- **Altbestand ohne Collection** (`Document.collection_slug IS NULL`, z.B. alle vor Einführung dieses Features indizierten Dokumente) ist NUR sichtbar, wenn `allowed_collections` entweder `null` ist oder den Sentinel-Wert `"__none__"` (`app/services/search.py:NO_COLLECTION_SENTINEL`) enthält — das Auflisten realer Collection-Slugs allein gibt keinen impliziten Zugriff auf unscoped Altbestand, sonst würde jeder Aufrufer mit Zugriff auf irgendeine Collection automatisch jedes Alt-Dokument sehen. Über den Sentinel zugelassener Altbestand bleibt zusätzlich an `allowed_teams` gebunden.

- **`GET /api/v1/releases/{release_id}/collection`** (gleicher Service-Token) liefert `{"collection": <slug | null>}` für das aus dieser Freigabe indizierte Dokument, 404 für eine unbekannte oder inzwischen ersetzte Freigabe. Weave-API prüft damit vor dem Ausliefern von Bildern einer Freigabe, ob der Aufrufer deren Bereich lesen darf.

- **`SearchFilters.collection`** ist eine reine Verfeinerung innerhalb dessen, was `allowed_collections` bereits erlaubt — sie kann die Grenze niemals erweitern.
- **`SearchFilters.document_ids`** (ADR-0009 §10) verfeinert genauso auf einzelne `documents.id`-Werte innerhalb dieser Grenze; eine fremde oder ungültige ID liefert null Treffer, nie einen Fehler.

## Evaluation

Retrieval-Qualität wird gegen ein handkuratiertes **Golden-Set** gemessen: Query → erwartete relevante Chunks (per `Document.source_job_id`, optional eingeengt auf einen Text-Marker-Substring), siehe `backend/eval/golden.example.yaml` und die Docstrings in `app/services/evalharness.py` für das genaue Format. `evaluate()` berechnet Recall@k, Precision@k und nDCG@k (für konfigurierbare `k`), MRR und Hit@1, pro Query und als Makro-Durchschnitt:

- **Precision@k** = Anteil der Top-k-Ränge, deren Treffer irgendein Urteil erfüllt (immer durch `k` geteilt).
- **nDCG@k** = binäre Relevanz, jedes Urteil zählt höchstens einmal (ein zweiter Chunk eines schon gezählten Dokument-Urteils bringt nichts); ideale DCG aus `min(Anzahl Urteile, k)` Treffern auf den Rängen 1..n.

Jeder Golden-Eintrag darf zusätzlich einen optionalen `answer:`-Block tragen — die Antwort-Erwartung, die Weave-Runtimes Antwort-Evaluation (`python -m app.eval_cli answers`) aus derselben Datei liest (`answerable`, `reference`, `must_include` mit Alternativen, `must_not_include`, `must_cite`; siehe Kommentar in `golden.example.yaml`). Die Retrieval-Harness prüft davon nur den Typ (Mapping, `answerable` bool). Einträge mit `answer.answerable: false` (Frage, die der Korpus nicht beantworten kann — erwartet wird eine Enthaltung) dürfen `relevant: []` haben bzw. `relevant` weglassen; sie werden von allen Retrieval-Metriken übersprungen und im Report als `skipped (unanswerable): n` gezählt. Alle anderen Regeln bleiben unverändert (insbesondere braucht jeder beantwortbare Eintrag eine nicht-leere `relevant`-Liste).

```bash
cd backend

# Einmalig: Demo-Korpus in eine FRISCHE, lokale SQLite-Datei seeden (siehe
# unten, warum das nur mit SQLite funktioniert). Der Korpus entspricht exakt
# den Judgments in eval/golden.example.yaml, sodass dessen Recall@5 = 1.0 ist.
DATABASE_URL=sqlite:///./eval_demo.db .venv/bin/python -m app.cli seed-demo

# Golden-Set gegen diese Datenbank auswerten
DATABASE_URL=sqlite:///./eval_demo.db .venv/bin/python -m app.cli eval \
  --golden eval/golden.example.yaml --min-recall 0.8

# ... oder mit eigenen Recall@k-Cutoffs; Recall@5 ist immer im Report und
# immer die von --min-recall gegatete Metrik, unabhängig von --k:
DATABASE_URL=sqlite:///./eval_demo.db .venv/bin/python -m app.cli eval \
  --golden eval/golden.example.yaml --k 5 --k 20

# Vollständiges Ergebnis (pro Query + Aggregat + ks) zusätzlich als JSON:
DATABASE_URL=sqlite:///./eval_demo.db .venv/bin/python -m app.cli eval \
  --golden eval/golden.example.yaml --json eval_report.json
```

Exit-Codes (safe für ein CI-Gate): `0` Erfolg, `1` aggregiertes Recall@5 unter `--min-recall`, `2` Golden-Set nicht ladbar (oder `--json`-Datei nicht schreibbar). Die JSON-Datei wird vor der Gate-Prüfung geschrieben, liegt also auch bei Exit-Code `1` vor.

**`seed-demo`** ist ein reines Dev-/CI-Fixture-Kommando, **kein** Ersatz für Weave-Knowledges Indexierung: es legt (`Base.metadata.drop_all` + `create_all`) das komplette Schema auf `DATABASE_URL` neu an und seedet einen festen Mini-Korpus — deshalb verweigert es sich strikt, sobald `DATABASE_URL` nicht mit `sqlite` beginnt, um niemals versehentlich Schema auf der echten, geteilten `weave_knowledge`-Postgres-Datenbank anzulegen (siehe "Architektur-Entscheidung" unten). Ein reales Golden-Set kuratiert man stattdessen manuell gegen tatsächlich von Weave-Knowledge indexierte Dokumente und lässt `eval` gegen die echte (read-only) `DATABASE_URL` laufen — `get_search_fn()` (`app/services/evalharness.py`) ruft dafür exakt dieselbe `app/services/search.py:search()`-Pipeline auf, die auch hinter `POST /api/v1/search` steht, mit `top_k = final_k = settings.search_top_k`, damit auch ein `k` oberhalb von `settings.search_final_k` noch aussagekräftig ist.

## Architektur-Entscheidung: geteiltes Read-Model

Der Chunk-Store (`documents`/`chunks`/`collections` in der `weave_knowledge`-Datenbank) ist ein geteiltes Read-Model: **Weave-Knowledge ist der einzige Schreiber**, Weave-Retrieval liest read-only direkt auf derselben Datenbank, ueber eine eigene DB-Rolle mit reinen `SELECT`-Grants. Begruendung: pgvector-KNN und tsvector-Ranking muessen als SQL-Operation in der Datenbank selbst laufen, nicht auf Anwendungsebene ueber einen HTTP-Proxy nachgebaut werden. Weave-Retrieval besitzt deshalb **kein eigenes Alembic** und legt **niemals** Schema auf dieser Datenbank an (ausser in seiner eigenen isolierten Test-SQLite, und im rein lokalen `seed-demo`-Fixture-Kommando oben, das sich strikt auf SQLite beschränkt). Der vollstaendige, versionierte Vertrag — Feldtabellen, Indexe, das genaue GRANT-Statement fuer die read-only Rolle, die SQLite-Dev-Fallback-Semantik und die Versionierungsregel fuer Schema-Aenderungen — steht in [`contracts/chunk-store.md`](../../contracts/chunk-store.md).

## Entwicklung

```bash
# Einmalig: virtuelle Umgebung + Abhaengigkeiten
python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.in

# .env anlegen (lokale SQLite-Defaults reichen fuer Dev/Tests)
cp .env.example .env

# Tests
.venv/bin/python -m pytest backend/tests -q

# Lokaler Server
.venv/bin/uvicorn app.main:app --reload --app-dir backend --port 8000
```

**Layout** (`backend/app/`): `core` (Config, DB-Engine, Service-Token-Auth), `models` (Read-Models fuer `documents`/`chunks`, siehe oben), `schemas` (Pydantic-Request-/Response-Modelle), `api` (FastAPI-Router), `services` (Hybrid-Search-Pipeline, Reranker, Eval-Harness — siehe "Suche" und "Evaluation" oben), `cli.py` (Eval- und Demo-Seed-Kommandos). Bewusst **kein** `alembic/` (kein eigenes Schema) und **kein** `workers/` (Suche ist synchron, kein Celery).

## Status

**Hybrid-Search-Pipeline vollständig implementiert.** Parallele Vektor-/Volltextsuche, Reciprocal-Rank-Fusion, Metadaten-Zugriffskontroll-Filterung, optionales Reranking (`none`/`fake`/`api`, mit garantiertem Fallback auf RRF-Reihenfolge bei Reranker-Ausfall) und die Eval-Harness (`app.cli eval`, gegen die echte Pipeline verdrahtet, inklusive `seed-demo`-Fixture-Kommando) stehen und sind getestet (`backend/tests`, ausschliesslich gegen SQLite — die Postgres-spezifischen Codepfade für pgvector-KNN und `tsvector`-Ranking sind entsprechend dieser Suite nicht direkt ausführbar, aber nach demselben Muster wie die getesteten SQLite-Fallbacks implementiert und reviewt). Offen: ein produktiv kuratiertes Golden-Set gegen echte Weave-Knowledge-Dokumente (siehe "Evaluation" oben), sowie Postgres-Integrationstests, sobald eine echte `weave_knowledge`-Datenbank für CI verfügbar ist.

**Berechtigungen seit v0.7.1:** Der Zugriff auf Wissensbereiche folgt ausschließlich ausdrücklichen Grants (Team oder einzelne Person); Dokumente ohne Wissensbereich erscheinen nur, wenn der Bot `include_uncollected` setzt. Quellenangaben tragen die Herkunft des Dokuments und eine Relevanz, die die Oberfläche in Prozent zeigt.

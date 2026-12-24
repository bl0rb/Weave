# `document.released` v2

Weave-Ingest sendet dieses signierte Event, wenn für einen Job ein
unveränderlicher, freigegebener Markdown-Snapshot bereitsteht. Knowledge darf
ausschließlich dieses Event regulär indexieren.

## Payload

Das JSON entspricht `document.processed` einschließlich `event`, `job_id`,
`document_version`, `previous_job_id`, `content_sha256`, `original_filename`,
`frontmatter`, `quality`, `engine` und `processed_at` und enthält zusätzlich:

- `lineage_id` (Pflicht seit v2): UUID der Dokument-Linie, die Job-ID
  ihrer ersten Version. Ingest vergibt sie beim Anlegen einer Version einmalig
  und ändert sie nie; `(lineage_id, document_version)` ist in Ingest eindeutig.
  `job_id`, `previous_job_id` und `lineage_id` sind UUIDs; Knowledge speichert
  sie kanonisch klein geschrieben.
- `release_id`: UUID der Freigabe.
- `markdown_sha256`: kleingeschriebener hexadezimaler SHA-256 des UTF-8-Inhalts
  des freigegebenen Snapshots.
- `markdown_url`: `{PUBLIC_API_URL}/api/v1/portal/releases/{release_id}/download`
  (absolute URL; Knowledge ruft sie nicht direkt ab, siehe unten).
- `quality_override`: optionales Boolean, standardmäßig `false`. Nur bei
  Qualitätsstufe C und ausdrücklich bestätigter Portal-Freigabe `true`.
  Knowledge darf dann trotz Empfehlung `block` indizieren. Die gespeicherte
  Qualitätsbewertung bleibt C/block; der Override gilt nicht für andere Sperren.
- `reindex`: optionales Boolean, standardmäßig `false` (additiv seit v1,
  Vorfall 2026-09-22 "Neu indizieren"). `true`, wenn das Portal die manuelle
  Aktion "Neu indizieren" (pro Dokument oder Wissensbereich) ausgelöst hat.
  Knowledge muss das Dokument dann vollständig neu indizieren -- bestehende
  Chunks atomar ersetzen --, auch wenn `release_id`/`markdown_sha256`
  bereits indiziert sind; siehe die Idempotenz-Ausnahme unten.
- `classification`, `last_reviewed_at`, `review_due_at` (additiv seit
  2026-12-16): dieselben drei Felder und Regeln wie in `document.metadata`
  (`document.metadata.md`). Ingest liest sie wie `lineage_id` erst beim Senden;
  sie gehören nicht zum eingefrorenen Stand der Freigabe und können sich
  zwischen zwei Zustellungen derselben `release_id` unterscheiden. Knowledge
  übernimmt sie beim Anlegen des Dokuments, nicht bei einem Duplikat: spätere
  Änderungen kommen mit `document.metadata`. Fehlen sie (älteres Ingest), gilt
  `null`.
- `tags` (additiv, optional): die Tags der Dokument-Linie (`job_tags`) zum
  Sendezeitpunkt, sortiert; Regeln wie in `document.metadata`. Knowledge
  übernimmt sie beim Anlegen des Dokuments nach `documents.live_tags` und
  `documents.tags`; der Index-Lauf schreibt sie statt der Snapshot-`tags` in
  `chunks.meta.tags`. Ein Duplikat ändert nichts. Fehlt das Feld (älteres
  Ingest), gelten die `tags` des Snapshots wie bisher.

Der Snapshot enthält das serverseitig canonicalisierte Frontmatter und bleibt
nach der Freigabe byteweise unverändert. `frontmatter.collection` ist daher
die von Ingest canonicalisierte Collection.

## Abruf und Authentifizierung

Knowledge baut das Ziel lokal aus der vertrauenswürdigen Einstellung
`WEAVE_INGEST_BASE_URL` und der validierten `release_id`:

`GET /api/v1/portal/releases/{release_id}/download`

Der Abruf verwendet das bestehende `Authorization: Bearer <Token>`-Token,
folgt keinen Redirects und verwendet dieselbe Timeout-, Retry- und
Fehlerklassifizierung wie der bisherige Markdown-Abruf. Vor dem Chunking muss
der UTF-8-SHA-256 dem top-level `markdown_sha256` entsprechen.

## Gültige Version

Je Linie und Wissensbereich ist höchstens eine Version durchsuchbar
(`status = INDEXED`, erzwungen durch `uq_documents_live_lineage`). Es gilt die
höchste indizierte `document_version`:

- Ingest gibt nur die neueste Version einer Linie frei (`409` sonst) und stellt
  eine Freigabe nie mehr zu, sobald eine neuere Version der Linie freigegeben
  ist (Retry, Neu indizieren, Index-Neuaufbau und Zustellung selbst).
- Knowledge indiziert je Linie seriell. Wird eine Version indiziert, werden alle
  älteren Versionen derselben Linie im selben Wissensbereich in derselben
  Transaktion `SUPERSEDED` (Chunks gelöscht) -- auch über nie zugestellte
  Zwischenversionen hinweg. Trifft eine ältere Version ein, während eine neuere
  bereits indiziert ist, wird sie ohne Abruf `SUPERSEDED`. Eine `SUPERSEDED`
  Version wird nie wieder indiziert; eine fehlgeschlagene oder gesperrte neuere
  Version lässt die ältere durchsuchbar.
- Widerspricht ein Event dem gespeicherten Stand -- ein bekannter Job mit
  anderer `lineage_id`, ein Vorgänger im selben Wissensbereich mit anderer
  `lineage_id`, oder dieselbe Version derselben Linie unter anderer `job_id` --,
  antwortet Knowledge `409` und ändert nichts. Eine Freigabe für eine
  `SUPERSEDED` Version ebenfalls `409`.
- `team`, `department` und den Gültigkeitszeitraum (`valid_from`,
  `valid_until`, ersatzweise `valid_to`) setzt Knowledge beim Empfang
  vorläufig aus dem Event-Feld `frontmatter` und beim Indizieren verbindlich
  aus dem hash-geprüften Snapshot. Für `tags` gilt dasselbe nur, solange
  Knowledge keinen Live-Wert hat (`documents.live_tags` ist `NULL`, siehe
  Top-Level-Feld `tags`); mit Live-Wert ändert ein Index-Lauf die Tags nicht.
  Die Snapshot-`tags` stempelt Ingest bei der Freigabe aus `job_tags`
  (sortiert, ohne Tags fehlt der Schlüssel), wie `team` und `uploaded_by`, nie
  aus dem editierbaren YAML. Das gilt für alle Dokumente, auch für importierte
  Seiten (Confluence, Website, API). `team` ist die Weave-Ingest-Team-ID (`teams.id`)
  des primären Teams des Besitzers, kein Teamname. Nennt der Snapshot einen anderen Wissensbereich als
  das Event, wird das Dokument `FAILED` statt verschoben.

## Signatur und Idempotenz

Gilt für jedes Event an `POST /api/v1/events/ingest` (`document.released`,
`document.metadata`, `document.withdrawn`, `collection.updated`, `document.processed`). Ingest sendet:

```
X-Weave-Ingest-Event: <event>
X-Weave-Ingest-Timestamp: <Unix-Sekunden>
X-Weave-Ingest-Event-Id: <32 Hex-Zeichen, je Zustellversuch neu>
X-Weave-Ingest-Signature: v2=<HMAC-SHA256-Hex>
```

Signiert wird `weave.ingest-event.v2\n<Timestamp>\n<Event-Id>\n<roher Body>`
mit `PORTAL_KNOWLEDGE_WEBHOOK_SECRET` (Ingest) = `WEAVE_INGEST_WEBHOOK_SECRET`
(Knowledge). Knowledge prüft in konstanter Zeit, verwirft Zeitstempel außerhalb
von ±60 Sekunden (`401`) und reserviert die Event-Id atomar für 300 Sekunden in
Redis (`SET NX EX`, alle API-Replikate teilen sie): eine zweite Zustellung
derselben signierten Anfrage ist ein Replay (`409`). Fehlt das Secret oder ist
Redis nicht erreichbar, bleibt die Prüfung fail closed (`503`). Die
v1-Signatur `sha256=<HMAC über den Body>` wird nicht mehr angenommen (harter
Schnitt, kein Parallelbetrieb).

Der Deduplication-Key ist `release:<release_id>`. Eine erneute Zustellung darf
weder neu indexieren noch bestehende Daten überschreiben und wird mit
`200 {"status":"duplicate"}` beantwortet -- sofern `reindex` nicht `true` ist:
in dem Fall überschreibt die Zustellung den bereits indizierten Stand
(gleicher `release_id`/`markdown_sha256`) atomar, statt sie als Duplikat zu
verwerfen. Ein `job_id` darf nur eine Freigabe haben; eine andere
Freigabe für denselben Job wird konservativ mit HTTP 409 abgewiesen, auch bei
gleichzeitiger Zustellung.

## `document.processed`

Ein vorheriges `document.withdrawn` für dieselbe Job-ID hat Vorrang vor jeder
Freigabe. Knowledge antwortet dann `200 {"status":"withdrawn","job_id":"..."}`
ohne Dokumentanlage oder Indexauftrag. Der Widerrufsbeleg darf nicht zusammen
mit den Inhaltsdaten entfernt werden.

Ein signiertes `document.processed` wird mit
`200 {"status":"awaiting_release"}` quittiert. Dabei werden kein
`IngestEvent`, kein `Document` und kein Index-Task erzeugt. Unfreigegebenes
Material wird dadurch nicht veröffentlicht.

## Änderungsprotokoll

- 2026-12-21 (additiv, weiterhin v2): Top-Level-Feld `tags`; die
  Snapshot-`tags` kommen aus `job_tags`, auch bei importierten Seiten.
- 2026-12-16 (additiv, weiterhin v2): `classification`, `last_reviewed_at`,
  `review_due_at`.
- v2 (2026-12-07): Pflichtfeld `lineage_id`, gültige Version je
  Linie, Signatur v2 mit Kontext, Zeitstempel und Event-Id samt
  Replay-Schutz. Breaking: Knowledge vor Ingest ausrollen; v1-Events werden
  abgewiesen (`docs/betrieb.md` Abschnitt 6.3).

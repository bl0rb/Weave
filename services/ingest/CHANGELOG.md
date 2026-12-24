# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Note:** History up to 08/2026 originates from the source project PaddleDoc. Since the
> Weave transformation, the product is called Weave Ingest. Entries below predating that
> change are left as written and refer to the project under its former name.

## [Unreleased]

Upgrade order: Weave-Knowledge first, then Weave-Ingest. An older Weave-Ingest does not send `tags`, and
Weave-Knowledge then leaves the tags alone. An older Weave-Knowledge (0.7.42) accepts `document.metadata` with
`200` but ignores `tags`: the deliveries migration `0084_document_tags` queues for every current release are then
used up, and existing documents (imported pages in particular) get their tags in the search only with their next
tag change or release. Migrations `0084_document_tags` (Weave-Ingest) and `0017_document_live_tags`
(Weave-Knowledge).

### Added
- **Tags on the document, for all its versions.** The portal upload form has a "Tags (optional)" field with
  suggestions from the space, and the document review has a "Tags" section to add and remove them. New:
  `PUT /api/v1/portal/documents/{job_id}/tags` (admins, the uploader, members and owners of the space; `409` once
  a newer version is released), `GET /api/v1/portal/collections/{id}/tags` (tags in use, most used first, at most
  500) and the field `tags` (`{tags, can_edit}`) in `GET /api/v1/portal/documents/{job_id}`. A `tags` key in the
  portal editor's frontmatter (a list or one comma-separated string) adds and removes them too; without the key
  they stay. Tags set in the portal are lowercased and cut to 64 characters.
- **Tag changes reach the search without indexing again:** `document.metadata` and `document.released` carry
  the optional field `tags`, and Weave-Knowledge keeps `documents.tags` and the chunks' filter metadata in step
  (new column `documents.live_tags`).

### Changed
- **Imported pages are now found by their tags:** Confluence (run and path tags), website and API source
  tags reach the search's `tags` filter. At release, Weave-Ingest stamps the snapshot's `tags` from the job's
  tags, never from the editable YAML.
- **A new version keeps the tags of its predecessor** (re-upload, sync, edit, admin re-ingest) and adds its
  own; tags are removed only by hand. A sync does not add a case variant of a tag the version already has.
- **Migration `0084_document_tags`** copies the `tags` of existing results' frontmatter into the job's tags (in
  their spelling; a document edited by hand gets exactly those) and queues one `document.metadata` per
  current release, so Weave-Knowledge gets the tags without indexing again.
- **Changing the tags of an unreleased document changes its `markdown_sha256`:** a preview opened before
  (for example in another tab) answers `409` on release or edit and has to be reloaded; the review page
  takes over the new hash itself after saving tags.

## [0.7.42] - 2026-12-17

Upgrade order, locks and rollback: `docs/betrieb.md` §3.7. Weave-Knowledge and Weave-Ingest first, then
Weave-Retrieval and Weave-Runtime, Weave-API last.

### Added
- **Weave-API `POST /v1/search`: more control per request.** New optional fields: `rerank: false` skips the
  reranker; `min_score` with `score_basis` (`rerank`/`rrf`) leaves out weak hits; `mode`
  (`hybrid`/`semantic`/`lexical`) and `semantic_weight` choose between meaning and words; `timeout_ms` answers
  in time with what was found until then; `dedupe` returns one hit per document; `max_chars_per_hit` and
  `snippet` shorten the text; `language` (`de`/`en`) also finds other forms of the words asked for;
  `query_rewrite` has a colloquial question reworded by the central LLM, only if every searched space may use
  it. `filters` (`tags`, `document_type`, `language`, `source`, `document_ids`, `max_classification`,
  `valid_at`) and `collections` narrow the search, never beyond the caller's rights.
- **Hits say how they may be used:** `classification`, `review_state`, review and validity dates,
  `document_status` and `answer_hint` from the frontmatter, `quality_grade`, `space`, `confluence_path`, a
  `citation_id` that survives re-indexing and a `section_url` that jumps to the passage. The `trace` names what
  a search had to do without (`degraded`), the `request_id`, how current the index is and the total time.
  Every answer carries `api_version: 2`, and the OpenAPI schema uses enums.
- **Classification of knowledge spaces and documents ("Weitergabe an Kunden"):** may be told to customers
  (`public`), internal only (`internal`) or confidential. Owners set it on the space, with exceptions per
  document for all its versions. It reaches the search without a new index run (new signed event
  `document.metadata`) and changes nobody's read access; `public` here has nothing to do with a space's
  visibility. **Every existing space starts as `internal`**, so `max_classification: "public"` finds nothing
  until owners change it. Migrations `0082_classification` and, in Weave-Knowledge, `0015_document_metadata`.
- **Search settings per technical identity:** defaults for the search fields and for the filters `tags`,
  `document_type`, `language` and `source`, the limit `max_classification` (a request can only tighten it), an
  own rate limit of 1 to 6000 per minute, and whether questions without hits may be stored. They apply to
  Weave-API only, not to Weave-Tools. Administration → Betrieb → Technische Identitäten → Such-API;
  `GET /v1/me` shows what applies. Migration `0083_identity_search_settings`, contract version 3
  (`contracts/technical-identities.md`).
- **Search statistics (ADR 0013):** `GET /v1/search/statistics` shows admins all spaces and owners their own:
  searches, times, errors, searches without hits, documents found and never found, distribution of scores.
  `PUT /v1/search/{request_id}/feedback` rates the hits of one's own search. Rows live for 30 days; people
  count only as a sum and only from five different people per space; questions are stored only for identities
  that allow it, only without hits and only masked. An API, no portal page. Weave-API migration
  `0012_search_statistics`.
- **`GET /health?deep=1` on Weave-API** tells whether a search is possible and whether the embeddings and the
  reranker answer. Not for probes.
- **Weave-API answers with `X-Request-Id`,** and with `X-RateLimit-Limit`, `-Remaining` and `-Reset` once a call
  was charged; a `429` also has `Retry-After`. The id is in the new log lines `search:` (counts and duration,
  never the question) and `request failed:`, and at the end of the `gateway call:` line of technical identities.

### Changed
- **`POST /v1/search` leaves out documents that are not valid today** (frontmatter `valid_from`, `valid_until`
  or `valid_to`). This is the only change for calls without the new fields; `"filters": {"valid_at": null}`
  switches it off. Chat, agents and Weave-Tools search as before.
- **Faster search:** Weave-API and Weave-Retrieval reuse their connections, parallel calls with one technical
  token share one check, idle client connections stay open for 75 s, and the same search within 5 seconds may be
  answered from memory.
- **The reranker no longer scores a request whose caller has gone.**
- **Weave-Knowledge migration `0016_chunks_fts_languages`** builds two full-text indexes at startup. Index tasks
  wait meanwhile, searches go on; `docs/betrieb.md` §3.7 shows how to build them beforehand.

### Fixed
- **Search filters `document_type` and `language` never matched anything:** Weave-Retrieval looked for them in
  the chunk metadata, where Weave-Knowledge does not write them. They now match the value a hit reports. No
  re-index needed. Bots that set one of these filters now find documents again.
- **Search filter `source` never matched an uploaded file by its name:** it was compared with the internal
  storage name only. It now matches the file name or the address, also for bots that set it.
- **An uploaded `.md` file keeps `valid_from`, `valid_until`, `valid_to`, `document_status`, `answer_hint`,
  `document_type` and `language` from its own frontmatter.** They were dropped with the rest of it, so an
  expired document was found like any other. Applies to files converted from now on.
- **Weave-Retrieval no longer logs the answer of an embedding or rerank provider that refuses a request:** it
  can repeat the question. Address and status code remain.
- **`NaN` or `Infinity` in a JSON body** gets a 422 instead of a 500, in Weave-Ingest and Weave-API.

## [0.7.41] - 2026-12-16

### Added
- **Technical identities can chat and work with documents (ADR 0012):** a `wti_…` token is no longer
  limited to Weave-Tools. Administration → Betrieb → Technische Identitäten grants each identity
  scopes (`search`, `chat`, `documents:read`, `documents:write`) and bots next to its knowledge spaces.
  With `search` and `chat` it uses `/v1` on Weave-API (search, spaces, bots, chat, the
  OpenAI-compatible endpoints, its own conversations and feedback), with `documents:*` a fixed list of
  Weave-Ingest routes (read documents, releases and job status; upload and re-index). It reaches only
  its granted spaces and bots, not even public ones beyond them, and never admin, user or token
  routes, releasing, editing or deleting. Its uploads name it as the uploader, need `profile_id` and go
  through the same review. Every change of scopes and bots is audited, every call logged. A bot that a
  live identity names cannot be deleted. Connections that require a client certificate stay limited to
  the MCP server. **Existing identities keep exactly `search`.** Migration
  `0081_technical_identity_scopes`; the introspection (contract version 2,
  `contracts/technical-identities.md`) adds `scopes` and `allowed_bots` and also accepts Weave-API's
  existing `API_INGEST_TOKEN`, so there is no new secret. Upgrade order: `docs/betrieb.md` §3.6.

### Fixed
- **`list_collections` was empty for technical identities** whose spaces are all restricted, although
  `search` found documents there: Weave-Tools asked for the spaces by team and person, and an identity
  has neither. It now looks up exactly the granted spaces (Weave-Retrieval
  `POST /api/v1/collections/lookup`).

## [0.7.40] - 2026-12-15

### Fixed
- **German and English no longer mix in the portal and the chat:** stored titles (review tasks),
  version summaries, import and job messages, error details and request validation are shown in the
  language chosen in the UI, also for entries stored earlier. The API's own texts are unchanged; the
  pairs are in `src/i18n/messages/backend.ts` and, for the chat, `src/lib/server-texts.ts`.
- **Form fields line up:** selects have their own arrow with room to the border, hints and choices
  in a form no longer get double spacing, checkboxes sit centred on their text, and field hints and
  errors use one size and distance everywhere. The small line above a title is no longer bold and
  widely spaced.
- **An LLM endpoint address with an invalid port or host** is refused with 422 instead of 500, for the
  global endpoints too.

### Changed
- **The benchmark page names no internal planning any more:** `GET /api/v1/admin/gates` no longer
  returns `plan` and `section`, and the column names of the query rows are translated.

### Added
- **LLM access per knowledge space (ADR 0011, breaking on upgrade):** the bot alone no longer decides
  which LLM sees a space. Owners enter an own endpoint (address, model, key) on the space's page or
  request the global one; admins approve, deny and revoke under Administration → Bots & KI →
  LLM-Zugänge, for one or many spaces. Without either, no LLM sees the space: the chat does not
  search it and says so, knowledge memory builds extractively, AI analysis, AI check and transcript
  clean-up report that access is missing. **After the upgrade no existing space is approved**
  (`docs/betrieb.md` §3.5). A question touching spaces with different LLMs is answered in one section
  per LLM, each from its own spaces and its own part of the history. Own addresses need https and a
  public target, checked on every connection, and are never left by a redirect; internal ones need
  `CHAT_LLM_PRIVATE_HOST_ALLOWLIST`. An own access that cannot be used (key unreadable, address no
  longer allowed) counts as no access and names the reason in `own.problem`. A profile comparison uses
  the access of the document's space. Knowledge memory catches up by itself once a space has access.
  Migration `0080_collection_llm_access`; new routes `/api/v1/collections/{id}/llm-access`,
  `/api/v1/auth/admin/llm-access`, `/api/v1/internal/llm-access`.
- **Knowledge spaces of a technical identity can be changed:** Administration → Betrieb →
  Technische Identitäten has a "Wissensbereiche" action on every identity that is not revoked. Until
  now the selection existed only in the create dialog, although the API already accepted changes.
- **Knowledge card metrics:** Administration → KI → Wissensgedächtnis shows the knowledge cards next
  to the memory metrics, in total and per knowledge space: switched on or off, number of cards,
  processed and failed documents, last build. Weave-Knowledge reports them in
  `GET /api/v1/internal/memory/status`; with an older Weave-Knowledge the section stays hidden.
- **Benchmark test run, contract and settings:** `GET`/`PUT /api/v1/admin/benchmark/test-runs/settings`
  switch test runs on or off (off by default) and bound them: at most 120 jobs per run (1–500) and
  a daily quota of 240 jobs over a rolling 24 h (1–2880, at least one full run). Stored in
  `runtime_settings` (`benchmark_test_runs`), read fresh by every pod; a malformed stored value
  reads field by field as its default, a quota below one full run as the run maximum; every change
  is audited (`benchmark_test_run_audit`). The
  run routes (`GET …/preflight`, `POST …/runs` as multipart with up to 5 own PDF/PNG/JPEG files,
  `GET …/runs`, `POST …/runs/{id}/cancel`) carry their final contract in `contracts/openapi.json`
  including their refusal statuses (409 conflict, 503 no OCR worker, 422 invalid, 404 unknown run,
  429 only for the rate limit; cancelling a stopped run answers 200) and answer 501 until the test
  run itself ships; switching test runs on has no effect yet. The start route gets a body limit of
  five uploads. The frontend types and calls are in `src/lib/benchmark-test-runs.ts`.
- **Admin area "Benchmark", tab "Messungen":** Administration → Benchmark lists every measurement gate
  by group with its verdict (no action, adjustment recommended, guideline exceeded, not enough data, values
  only, staging only), its values, and when it was last measured;
  "Messen" measures one gate, "Alle messen" all measurable ones one after the other (stopping at the
  rate limit). The
  IO and knowledge queue wait is sampled by the page from the system status every 30 s for
  one hour while the tab is visible, with p95 per queue against 60 s; failed requests and gaps
  (a throttled background tab) are reported. A measurement that finds another one running keeps the
  last result on screen and ends "Alle messen".
- **Measurement gates from the admin API:** `GET /api/v1/admin/gates` lists every measurement gate
  with its kind (measured
  here, partly measured, staging-only, sampled, or command only) and returns the last result; `POST /api/v1/admin/gates/{id}/measure`
  runs one gate now (admins only, 20 per minute). The measurement runs the documented SQL word for
  word on a read-only session, ends at `GATE_MEASURE_STATEMENT_TIMEOUT_MS` (10 s) and runs one at a
  time across all backend pods (each query ends at the timeout); the verdict is `ok`, `triggered`,
  `attention`, `insufficient`, `info` or `staging_only`, or `timeout`/`error`/`busy`/`unsupported`
  (not PostgreSQL) when there is none. Results are kept in
  Redis. The §13.1 queries now leave profile comparisons and test runs out of every gate.
- **Scale test and measurement collection:** `scripts/scale_test.py` (Python standard library
  only) loads a staging installation and checks the result: `ingest-burst` uploads N documents into
  a throwaway collection, queues them and records per job the wait to the first claim, the duration
  and lost attempts, then deletes the collection; `chat-load` sends chat turns to `/v1/chat/stream`
  and records TTFT, total time and `embedding_error`/`rerank_error`; `report` checks the runs against
  the thresholds (wait p95, aborted jobs, TTFT against a baseline, embedding errors, connection
  peak, time to scale back) and exits 1 on a miss. Tokens come only from the environment and are
  redacted from every message and result file. `docs/betrieb.md` §13.1 collects a query or command
  with its threshold for every measurement the later capacity and topology changes depend on, §13.2
  the test procedure.
- **Admin system status: queues:** a new section lists every broker queue (`weave.ingest.ocr.interactive`,
  `weave.ingest.ocr`, `weave.ingest.default`, and from Weave-Knowledge `weave.knowledge.index` and
  `weave.knowledge.background`) with the number of waiting messages and how long the oldest one has
  waited, plus the RUNNING jobs and how many of them lost their worker. `GET
  /api/v1/auth/admin/system-status` returns them as `queues` and `jobs` (admins only; the status for
  everyone else is unchanged). Weave-Knowledge's `GET /workers` reports its queues as `queues`, read
  alongside its worker broadcast with a 0.3 s broker timeout and left out when the broker does not
  answer. The age is that of the older publish stamp at the queue's two ends: a message redelivered
  after a lost worker keeps its stamp and includes its earlier attempt, a `task.retry()` counts from
  the retry, a countdown message from when it was sent.
- **Memory and model load per OCR job:** a job that finishes, or fails with an error inside the
  worker child, records `execution.worker_memory` (`rss_mb`, `rss_peak_mb` from `ru_maxrss`,
  `tasks_in_child`, `ocr_jobs_in_child`); a job lost with its child (OOM kill, hard time limit)
  cannot report it. A job that finished on the PP-Structure or PaddleOCR-VL pipeline also records
  `execution.pipeline_load` (`pipeline`, `cache_hit`, `load_seconds`). `rss_peak_mb` is the worker
  child's peak since it started, across all its jobs. `docs/betrieb.md` §13 has the query per
  profile. These are the measurements behind a later OCR memory limit and recycling values.
- **Worker logs per job:** every worker log record a job's task writes now carries its `job_id`
  (`process_job`, `deliver_knowledge_withdrawal`, or any task with a `job_id` keyword);
  `GET /api/v1/auth/admin/worker-logs?job_id=…` returns one job's lines from every pod it ran on,
  and each entry has the field `job_id`. Records outside a task (the Celery master, helper
  threads) have none. **Migration:** `0079_worker_log_job_id` adds the nullable column and an index
  (worker_log_entries is capped at `WORKER_LOG_RETENTION_MAX_ROWS`, the index builds in moments);
  rows written before it have no `job_id`. A worker that starts before the backend has migrated
  keeps writing its log lines, without `job_id`.
- **Chat trace: `embedding_error`:** a turn whose search answered from the fulltext leg alone
  because the query embedding failed now says so in `trace.retrieval.search.embedding_error`
  (runtime, both the direct and the agent path; in agent mode it is set as soon as one search
  reports it). The Weave API search endpoint `POST /v1/search` passes the same flag in its `trace`.
  An older Weave-Retrieval sends no flag, it then reads `false`. A stopped embeddings service is
  thus visible in `messages.trace` without a monitoring stack.
- **Embeddings and reranker: queue wait and compute time per request:** every served request logs
  one INFO line with `queue_ms` (waiting for a slot) and `encode_ms` (embeddings, with the `lane`)
  or `score_ms` (reranker), and returns the same values in a `Server-Timing` header. A request
  rejected as busy (503), and a reranker request that is no longer scored, logs a WARNING with its
  `queue_ms`. `docs/betrieb.md` §7.7 shows how to get p50/p95 from the logs.
- **Interactive OCR lane:** a restart (also the portal's reprocess), a retry with a lower profile,
  the variants of a profile comparison and an upload of up to three files in the portal now go to
  the queue `weave.ingest.ocr.interactive`; a collection start, a folder restart, portal bulk
  actions, larger uploads and imports stay on `weave.ingest.ocr`. Uploads opt in with the form field
  `interactive=true` (`POST /api/v1/upload`, `POST /api/v1/collections/{id}/upload`); without it an
  integration that loops over many files stays on the bulk lane. Every OCR worker consumes both lanes in turn, so a document someone waits
  for gets at the latest the second slot that frees up per worker instead of waiting behind
  hundreds of documents. A worker whose queue list predates the lane (an older `CELERY_QUEUES`)
  adds it by itself; the reaper, the PENDING sweep and restart-pending send a job back to the lane
  of its last send (`execution.lane`, else its last attempt). Helm: the OCR pool's `CELERY_QUEUES` and a third KEDA trigger `interactive`
  (formula `waiting + interactive + running`). **Rollback:** an older worker does not consume the
  new lane; re-send its jobs with `POST /api/v1/jobs/restart-pending`.
- **Compose: separate IO worker:** new service `weave-ingest-worker-io` (queue
  `weave.ingest.default`: ticks, release deliveries, webhooks, imports; concurrency
  `INGEST_IO_WORKER_CONCURRENCY`, 2; `WORKER_IO_MEMORY_LIMIT`, 1g; stop grace 360 s; no model
  volume). `weave-ingest-worker` now serves only the OCR lanes, with a stop grace of 120 s. Both use
  small DB pools (2 connections per child, like the chart), so the split needs fewer connections
  than the single worker before. **Upgrade:** run `up -d` so the new service starts (about 1 GB more
  memory); commands that name services explicitly must add `weave-ingest-worker-io`. In
  `docker-compose.local.yml` both workers sit behind the `ocr` profile.
- **OCR model download before the first job:** the OCR pod's init container `model-warmup`
  (`ingestWorker.modelWarmup`, on by default, needs `modelCache.enabled`) downloads the models of the
  admin default profile (or `modelWarmup.profiles`, the local `paddlevl` model included) and of its
  lower-profile retry targets into the model cache before the worker takes a job; each job still
  loads its pipeline. A failure, an unknown profile name included, is logged as ERROR per profile;
  the pod still starts unless `modelWarmup.required: true` (then PDF/XLS(X) jobs fall back to text
  without OCR, image jobs fail). Without it the first job of every new pod paid for the download
  within its time limit. Compose: run
  `docker compose ... run --rm weave-ingest-worker python -m app.workers.model_warmup` once. The
  PP-StructureV3 pipeline is now built in one module (`app/services/ppstructure_pipeline.py`) for
  both.
- **Embeddings: reserved lane for search queries:** a search's query embedding (`input_type:
  "query"`, at most 8 texts) no longer queues behind a reindex's passage batches. Up to
  `EMBEDDINGS_QUERY_MAX_CONCURRENT` (1) such requests encode beside the shared slot and wait at most
  `EMBEDDINGS_QUERY_QUEUE_TIMEOUT_SECONDS` (1.0) for their own slot, then `503` with `Retry-After:
  1`, so Weave-Retrieval's retry still fits into its 2.5 s budget. New `weave.yaml` keys
  `EMBEDDINGS_QUERY_MAX_CONCURRENT`, `EMBEDDINGS_QUERY_LANE_MAX_INPUTS` (8) and
  `EMBEDDINGS_QUERY_QUEUE_TIMEOUT_SECONDS`; `0` restores the old single queue. One extra small
  encode can run in parallel.
- **Profile comparison: cancel a variant, adopt the first finished result:** a variant that is still
  queued or running can be cancelled from its column (`POST
  /api/v1/portal/documents/{id}/benchmark/variants/{variant_id}/cancel`; it ends FAILED with
  `cancelled: true` and shows as "Abgebrochen"). The comparison shows its sections as soon as the
  first variant has finished (columns of variants still processing read "Wird noch verarbeitet"),
  and a finished result can be adopted while others still run -- the confirmation says they are
  cancelled. A comparison whose variants all failed or were cancelled ends without a "still
  processing" notice. Roll out backend and frontend together. `contracts/openapi.json` is regenerated (it also
  picks up the system-status version schemas that were missing from the last export).
- **A conversion stops once its job is gone:** when the job's heartbeat finds the claim withdrawn
  (job deleted, a comparison variant cancelled or replaced, taken over by another worker), the
  conversion stops before its next VL page, PDF chunk or transcript-refinement chunk, or during a VL
  retry pause, and writes nothing, instead of running to the end for a result nobody keeps. It never
  stops inside a running VL request or PP-Structure chunk; a PaddleOCR-VL run and formats without a
  page or chunk loop are checked only before they start. A database error in the heartbeat does not
  stop it. The worker's writes before the conversion are fenced by the claim, so a cancel right at
  the claim is never overwritten.
- **Weave Knowledge: own worker pool for long background tasks:** `reindex_all` (re-embedding
  everything, hours) and the knowledge memory build (up to an hour of model calls) now run on the
  queue `weave.knowledge.background` in their own pool, so they never hold the slots that index new
  releases. Helm: `knowledgeWorkerBackground` (1 replica, concurrency 1, grace 120 s, no autoscaling,
  not evicted by the cluster autoscaler or Karpenter, so its node is never consolidated; set both
  `podAnnotations` keys to null to allow it); disabled, the index worker takes both queues. Compose: new
  service `weave-knowledge-worker-background` -- **start it too** (commands that name services
  explicitly must add it), or re-embedding runs and memory builds wait in their queue. New
  `weave.yaml` key `KNOWLEDGE_BACKGROUND_WORKER_CONCURRENCY` (1). The database budget grows by 3
  connections (199 of 270 with every autoscaler at its maximum). A memory build carries the tick's
  claim in the header `weave_memory_claimed_at` and does nothing once the collection was claimed
  again (it waited behind a long reindex); it stops before further model work at a deadline and
  continues on the next tick, with a hard time limit just below the claim window. A stale claim is
  due again by itself, so a build killed mid-run is not lost. Knowledge `GET /workers` reports
  `index_workers` and `background_workers` and answers 503 while no worker consumes the index queue.
- **Weave Knowledge: lost index messages are re-sent:** a PENDING document that never made progress
  (both attempt counters 0) and has not changed for an hour is re-sent by the collection-sync tick
  once the index queue is empty (at most 50 per tick; skipped while Redis cannot report the queue
  length). The tick's redrive claims wait at most 2 s for a row lock on PostgreSQL
  (`lock_timeout`), so a long index run no longer holds the tick. `docs/betrieb.md` 7.7 has SQL to
  find legacy PENDING documents without release metadata before the rollout.
- **Helm warns about Redis without persistence:** with the default `redis.mode=bundled` and
  `redis.bundled.persistence.enabled=false`, the install/upgrade notes now say that a Redis restart
  loses queued tasks and what heals itself when (tick chains after 2 to 4 minutes, waiting documents
  after about 10 minutes, webhook deliveries after about 3.5 minutes, running jobs via the reaper),
  and that collection uploads waiting for a manual start stay put. The default stays off.
- **Stable delivery id on webhooks:** every attempt of one webhook delivery (retries after an error
  or timeout, a re-send after a lost message) carries the same `X-Weave-Ingest-Delivery-Id` header,
  the id of its `webhook_deliveries` row. Receivers can use it to process a delivery exactly once. Not
  signed; the signature and the connection test are unchanged; a manual resend gets a new id.
- **Tick chains restart themselves:** the five self-re-enqueuing tick chains (publication with its
  reapers and sweeps, Confluence refresh, session cleanup, document review, change notification)
  ended for good when Redis lost its data or a worker dropped their countdown message; only a worker
  restart started them again. Every ingest worker's main process now checks all five locks every
  120 s in one Redis roundtrip (2 s timeouts, at most 5 s in the main process) and restarts the
  chains without a live lock, publishing over its own broker connection with the same timeouts.
  Redundant restarts stand down. Log: `tick watchdog: no live lock, kickstarted`. Weave Knowledge's
  `collection_sync_tick` has the same watchdog in every knowledge worker (log: `tick watchdog: no
  live collection-sync lock, kickstarted the chain`); without it the chain came back only after the
  visibility timeout, now at least 2 h, and Retrieval answered 503 once the permission mirror was
  15 min old. Its kickstart no longer re-sends itself with a second argument, which older workers
  could not read.
- **Missed auto-releases are caught up:** an `auto_release` import releases its documents right
  after the run (or a late attachment) finishes; a worker lost in between left them waiting for a
  review nobody planned. The publication tick now releases, at most every 5 minutes across replicas,
  up to 20 documents of finished `auto_release` runs whose release is 5 to 60 minutes overdue,
  counted from the run's end (for a late attachment from the end of its processing), not from later
  edits. What a release would refuse anyway (forced re-imports, skipped or parked documents, grade C,
  a blocking quality gate, withdrawn or superseded versions) and versions whose predecessor belongs
  to the same run (portal edits, admin re-ingest versions) are never picked; every check of a manual
  release still applies; a document the release still refuses is tried once per window, one whose
  release failed with an unexpected error (database, object store) up to three times. Documents
  adopted from a profile comparison stay in review. Each catch-up is logged with job and run
  (`auto-release sweep released job`).
- **Lost PENDING jobs are re-sent automatically:** a job whose `process_job` message was lost
  (Redis restarted without persistence, a send that failed after the commit) stayed PENDING until an
  admin called `restart-pending`. The publication tick now re-sends dispatched PENDING jobs
  (`execution.status` `queued` or `requeued`) once the OCR queue is empty and the job has waited
  10 minutes, or after 2 hours in any case; each send restarts the wait. Uploads, collection starts
  (and collection uploads with a start profile), benchmark variants and import attachments are
  marked `queued` when they are sent; jobs waiting for a migration (`waiting_for_schema`) are
  covered too. Collection uploads waiting for a manual start carry no mark and are never started;
  `/collections/{id}/start` marks only the PENDING jobs it starts. Jobs from before this release
  are covered only if they were requeued once. A failed send does not stop the sweep. The sweep
  runs in the tick chain, which the tick watchdog restarts after a broker loss. Reaper, startup
  recovery, the sweep and `restart-pending` dispatch through one `redispatch_job`.
- **Publish time on every task message and a warning for late ticks:** every Celery message from
  Weave Ingest and Weave Knowledge carries the header `weave_enqueued_at` (publish time, ISO 8601
  UTC), so a worker can tell queue wait from run time. A redelivered message keeps it; a countdown
  message is stamped when sent; a `task.retry()` is published anew and gets a fresh stamp. A
  publication tick that starts more than `PUBLICATION_TICK_SECONDS` after it was due logs a
  warning from the chain's leader (usually a backed-up default queue, sometimes a redelivered
  tick), since reapers, reconcilers and deliveries then run late by as much.
- **Attempt history per OCR job:** `processing_info.attempts` records every claim of `process_job`
  (host, claim prefix, task id, queue, publish time, start, end) and how it ended: `finished`,
  `fallback`, `failed`, `stopped` (manual-downgrade stop) or `lost` with a cause
  (`heartbeat_stale`, `reclaimed`, `admin_requeue`). A redelivered message is marked and has no
  wait time. At most `max(10, 2 × JOB_MAX_RECOVERIES + 2)` entries are kept. Job readers see the
  worker host names. The terminal `execution` keeps fields the running attempt recorded and adds
  `recoveries`, the worker losses in a row that count toward `JOB_MAX_RECOVERIES` (not manual
  requeues). Workers of an older release drop the history while a rollout is in progress, and an
  older reaper or API requeueing a job shows up as `reclaimed`: update the API and I/O workers
  before the OCR pool. `POST /jobs/restart-pending` now locks the jobs it resets and judges them
  under the lock, so it no longer overwrites a job a worker claimed a moment before.

### Fixed
- **A webhook problem no longer undoes a job's result:** the webhook deliveries of a job, an import
  run and a review reminder are staged in the transaction that writes its terminal status. On
  PostgreSQL a failing statement there (a lock or statement timeout on the owner or connection row)
  aborted the whole transaction: a converted job ended FAILED, a hard-limit loss stayed RUNNING for
  the reaper, a reaper pass lost its batch. The staging now runs in a savepoint; the job keeps its
  status and only that delivery is missing.
- **Mail attachments under a VL connection:** the attachments of an `.eml` converted with a
  `vl:<connection>` profile now go to that connection, not to the endpoint from the environment
  (`OPENAI_API_BASE_URL`), which could be a different, external service. A VL failure on a PDF
  attachment (also in a nested mail) now fails the mail like a PDF uploaded on its own ("Attachment
  <name>: …"), instead of dropping the attachment with a `(skipped …)` line; other attachments the
  endpoint rejects (an image) are still skipped.
- **Chat: a failed first turn no longer leaves stray conversations:** when Weave-Runtime is
  unreachable, Weave-API now returns `X-Conversation-Id` on the `502` (and on a passed-through
  `4xx`), and the chat client continues that conversation in its fallback and on a retry. Before,
  each attempt started a new conversation holding the same unanswered question.
- **Profile comparison: a poll no longer undoes a cancel:** a poll response for a request sent
  before a cancel (or a new start) is dropped, so a cancelled variant does not show as running
  again with its cancel button back.
- **Weave Knowledge: the memory build stops in time for its card embeddings:** the deadline now
  leaves room for one model call plus the card embeddings (two attempts of
  `EMBEDDING_REQUEST_TIMEOUT_SECONDS`) before the hard time limit, also at a small per-run budget:
  the claim window now includes one card embedding call (about 63 instead of 57 minutes with the
  defaults), and model work ends after about 53 minutes. Before, a busy embeddings service could push the last card batch past the
  hard limit, and the killed build stayed claimed until its claim went stale.
- **Bot editor: unset follow-up suggestions are labelled as the platform default:** a bot without
  an explicit `suggestions` value follows `CHAT_SUGGESTIONS_DEFAULT`, which the editor cannot see;
  it now says so below the switch instead of only showing it as off.
- **Chat: a closed tab ends the LLM stream:** when the client leaves a streaming turn, Weave-Runtime
  stops reading the model's answer and closes the provider stream (checked on every streamed line,
  also while a reasoning model sends no text yet, and before a retry), for knowledge,
  conversation and single-agent turns and for the agent graph's answer. Before, the completion ran
  to its end for nobody. A cancelled turn sends no closing `trace`/`sources`/`done` and asks for no
  follow-up questions.
- **Reranker: shorter wait for the scoring slot:** a rerank request waits at most
  `RERANKER_QUEUE_WAIT_SECONDS` (1.5, was a fixed 5 s) for the scoring slot, so Weave-Retrieval's
  retry still fits into its 3.5 s budget; a request that got the slot only after that wait plus
  0.5 s since it arrived (e.g. after a slow model start) is not scored (`503`). A retry that gets the
  slot late within its own wait can still finish after Retrieval gave up. New `weave.yaml` keys `RERANKER_QUEUE_WAIT_SECONDS` and
  `RERANKER_MAX_CONCURRENT` (1). Under load the `503` comes earlier, and search falls back to the
  RRF order as before (`rerank_error`).
- **Weave Knowledge: embedding retries no longer run twice; time limits per task:** the broker
  `visibility_timeout` was Kombu's default of 1 hour, as long as the longest embedding retry
  countdown, so Redis handed such a retry out a second time. It is now 7200 s
  (`CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS`, at least the longest countdown plus an index run).
  `index_document` stops after `INDEX_TASK_SOFT_TIME_LIMIT_SECONDS` (1800 s, hard limit 60 s later,
  also while waiting for a lock) and ends FAILED with `indexing exceeded the time limit`; an already
  indexed document keeps its index and its retry counters are reset. Both are new `weave.yaml` keys
  (service knowledge). A retry runs once as long as it gets a worker slot within about half an hour
  of its due time. `post_index` and `delete_vectors` get a hard limit of 600 s, the collection-sync
  tick a soft limit of its lock TTL minus one interval (the next tick is always sent). A task of a
  killed worker is now redelivered after up to 2 hours instead of 1.
- **Tick chains no longer multiply:** Redis hands a message out again once it waited longer than
  the broker's `visibility_timeout` (30 minutes by default), although a worker still holds it. The
  hourly `document_review_tick` and the daily `session_cleanup_tick` waited that long on every
  round; all copies held the chain's token and re-enqueued, so these chains multiplied (in a test
  with a 3 s timeout, thousands of cleanup runs instead of one every 12 s). No chain now waits longer
  than half the timeout: longer intervals tick every 15 minutes and carry the time their work is due
  in the message; the work still runs once per interval. Lock TTLs follow these ticks (45 minutes
  instead of up to 3 days), so the watchdog also revives these chains within the hour. On top, every
  tick hands its lock over to a fresh token when it re-enqueues; its successor carries the old one
  too and completes the hand-over if the tick died before it. A copy that starts after the hand-over
  stands down; one that overlaps the running tick does the (idempotent) work once more, but only one
  chain continues. The predecessor token and the due time travel as message headers (`weave_tick_prev`,
  `weave_tick_due`); the message keeps its single argument, so old and new workers read each other's
  ticks during a rollout or a rollback (until the old workers are gone they keep their old
  behaviour). A chain restarted by the watchdog or at worker start does its work at once and counts
  its interval from there.
- **Auto-release no longer publishes pages a reviewer skipped or parked:** a document a reviewer
  skipped or parked before the release reached it (for example while the run was still going) was
  released anyway. It now stays in review until someone releases it by hand. A later upstream version
  does not inherit the decision; only an admin re-ingest keeps it.
- **Hard time limit fails the job at once; a dead worker is named:** when Celery killed a
  `process_job` child at its hard time limit (default 1800 s), the job stayed RUNNING until the
  reaper requeued it, ran into the limit again and failed only after its last recovery, more than
  two hours later (about one hour on the heavy ppocrv6 profiles). The Celery master now fails it
  right away (`failure_kind: hard_time_limit`,
  `job.failed` webhook, admin re-ingest nudged). A child that died otherwise (OOM killer, SIGKILL)
  is recorded as a lost attempt with cause `worker_died` and its signal; requeueing stays with the
  reaper. Both writes run in the master in a thread it waits for at most 5 s, on a short-lived
  connection with bounded connect, statement and TCP timeouts, and only while the job still
  belongs to that attempt; the worker log mirror's connection is bounded the same way. Limits:
  prefork pool only (`CELERY_WORKER_POOL=solo` has no time limits), and on Kubernetes with cgroup
  v2 an OOM with a memory limit kills the whole container, so the loss shows as `heartbeat_stale`. The reaper's
  stop message and the heavy-profile stop name the last loss (e.g. `worker_died (SIGKILL)`), and
  both now nudge a running admin re-ingest, which waited for its safety tick before.
- **Chat: a retried question is no longer stored twice:** when a chat turn failed (e.g. `502`) and
  was sent again — the chat's non-streaming fallback after a failed stream request, or the user's
  retry — the conversation held the same question twice in a row and sent it as history on every
  later turn. `POST /v1/chat` and `POST /v1/chat/stream` now reuse the unanswered question when the
  retry has the same `conversation_id` and text. The same question after an answer, or a different
  one, is still a new message. Not covered yet: when the first turn of a new chat fails, the retry
  carries no `conversation_id` and still starts a second conversation.
- **VL jobs keep their VL connection after a requeue:** a job on a `vl:<id>` profile that was
  requeued after its worker died (reaper, worker start, stranded import children) ran on the default
  OCR profile `ppocrv6_tiny` instead, without any notice. It now runs on `openai_vision` with its VL
  connection again; a disabled connection fails the job visibly. Jobs that already finished this way
  are not repaired; restart them.
- **Soft time limit fails the job instead of a silent pypdf result:** a PDF or XLS(X) that ran
  past Celery's soft time limit (default 1500 s) ended FINISHED with the pypdf/spreadsheet fallback
  text; in an `.eml` the attachment was skipped, and other files failed with the bare message
  `SoftTimeLimitExceeded()`. Such jobs now end FAILED with `execution.failure_kind` `soft_time_limit`
  and a message naming the limit. The fallback remains for OCR conversion errors, spreadsheets under a VL
  profile, a missing PaddleOCR and PDFs over the 1000-page OCR budget, and now logs a WARNING with
  file, profile and reason each time.
- **VL page errors: retries, then FAILED instead of pypdf text:** a single 429 or 5xx from a VL
  endpoint turned a PDF into pypdf text without layout. Each page now retries HTTP 429/502/503/504
  and network errors twice and a timeout once, honouring `Retry-After` (at most 30 s), with each
  request bounded to 120 s in total. If a page still fails, the PDF ends FAILED with
  `execution.failure_kind` `vl_extraction` and `vl_pages_done`, `vl_pages_total` and
  `vl_failed_page` (also recorded when the soft time limit stops a VL PDF); unreachable and
  timed-out pages now name the page too. A missing `OPENAI_API_BASE_URL`/`OPENAI_API_BEARER_TOKEN`
  also fails a PDF.
  Spreadsheets under a VL profile keep their spreadsheet fallback; a failing PDF attached to an
  `.eml` is still skipped. `safe_fetch`'s `SafeFetchError` has a new `timed_out` flag.
- **VL time budget:** a VL PDF that would not finish within the soft time limit paid for every page
  until the limit stopped it. Each page is now timed, and from the third page on the time so far plus the
  remaining pages at the median of the last three page times is projected; above 80 % of the soft
  limit (1200 s by default) the PDF stops at once and ends FAILED with `execution.failure_kind`
  `vl_time_budget`. One slow page (cold model, a `Retry-After` wait) does not stop it, and a retry
  that could not finish before 95 % of the soft limit is skipped with the same result. Finished VL jobs
  carry `vl_timing` (`pages`, `seconds_total`, `seconds_max`) in their processing details.
- **Worker shutdown:** the ingest worker image starts Celery with `exec`, so Celery is PID 1 and
  receives the stop signal itself. A pod deletion or `docker stop` now reliably triggers the warm
  shutdown within the grace period.
- **Webhook deliveries no longer stay pending for good:** a delivery whose queue message was lost
  (failed enqueue, a worker killed mid-send) is sent again by the publication tick about 3.5 minutes
  after it was due, at most once per 180 s. After Redis loses its data the tick watchdog restarts
  the tick chain itself within about 2 to 4 minutes (see "Tick chains restart themselves"); no worker
  restart is needed. Workers claim a
  delivery with a 120 s lease, so a duplicate message does nothing while another worker sends it.
  A failed enqueue no longer fails a delivery: after a 5xx it stays pending for the reconciler, and
  `POST /webhooks/send` answers `201` instead of `500`. Rows pending for more than 24 h end as
  `failed` with `expired: queue message lost`. **On upgrade** (Alembic `0077_webhook_delivery_lease`,
  three nullable columns and an index), migrate the backend before the new workers start: on the old
  schema a new worker cannot create deliveries and the event is lost (logged; the job or run still
  finishes). Existing pending rows older than 24 h are expired at the first tick, not sent; younger
  ones are sent, those already retrying only after the longest backoff (240 s) plus 180 s. While old
  and new workers overlap, the old ones ignore the lease. Delivery stays at least once: receivers may
  see an event twice.
- **A finished job always has its webhook delivery:** the delivery rows for `job.finished`,
  `document.processed`, `job.failed`, `import_run.finished` and `document.review_due` are now written in
  the same commit as the job's or run's final status (or the review task's "sent" mark) and enqueued
  only after it. A worker that died right after finishing a job, or a broker that refused the message,
  used to leave the job without any delivery; now the row stays pending and the reconciler sends it.
  A review reminder whose "sent" mark could not be saved is no longer sent again by the next tick.
  Over `WEBHOOK_MAX_PENDING_DELIVERIES_PER_USER` an event now leaves a visible `failed` row with
  `pending-delivery cap reached` instead of only a worker log line. While the database is behind the
  worker's newest migration, the worker skips the delivery with a warning, so a wrong rollout order
  never fails a job, an import run or the stale-job reaper; review reminders wait and go out with the
  first tick after the migration. Deleting a webhook connection while a job using it finishes now
  waits for that job's commit instead of failing it.

### Changed
- **OCR time limit is shown, not edited:** the admin "Paddle" settings no longer offer an editable
  timeout -- it was only recorded with each job and never enforced. `GET /api/v1/paddle/settings`
  reports the Celery soft limit that actually stops a conversion
  (`CELERY_TASK_SOFT_TIME_LIMIT_SECONDS`, 1500 s by default) as `timeout_seconds`; `PUT` saves only
  the default profile and ignores a `timeout_seconds` sent by older clients (deprecated). The
  setting `PADDLE_TIMEOUT_SECONDS` is gone; a stored value is ignored.
- **Chat: the follow-up rewrite has its own short budget:** rewriting a follow-up question into a
  search query now makes one attempt, and the search waits at most 5 s for it (a shorter timeout of
  the LLM endpoint still applies: central Chat & LLM configuration, or `LLM_TIMEOUT_SECONDS`
  standalone), instead of the answer's timeout and retries; on failure or at the deadline the raw
  message is searched as before.
  Its duration is reported as `timings_ms.rewrite_ms` (part of `retrieval_ms`).
- **A job lost to a rollout no longer counts as a crash:** on a warm shutdown (rollout, scale-in,
  drain, eviction) the OCR worker's master stamps `jobs.drained_at` on the jobs it still runs. If
  such a job does not finish within the grace, the reaper requeues it without raising
  `recovery_count` and records the attempt as `lost`/`drained`; the next claim clears the stamp.
  So upgrades no longer push heavy profiles into the "retry with a lower profile" stop or use up
  `JOB_MAX_RECOVERIES`. More than 2 × `JOB_MAX_RECOVERIES` (at least 2) drained losses in a row (this run
  only) fail the job. The master marks only jobs whose open attempt is its own; a child that dies
  alone during the drain (`worker_died`) still counts as a crash. Known limit: an OOM that kills
  the whole container during the drain (cgroup v2 with a memory limit) counts as drained.
  **Upgrade:** migration `0078_job_drained_at` adds the column. Migrate the ingest backend before
  any new worker starts: a new worker on the old schema fails every query on `jobs`, and import
  runs it touches in that window fail for good.
- **Helm: `postgresql.maxConnections` defaults to 270 (was 200).** With every autoscaler at its
  maximum the budget check counts 196, but an upgrade also holds connections it does not count: up to
  15 in draining api pods (grace 240 s) and about 18 in the surge pods of the other HTTP services,
  about 229 in all. **Upgrade:** in modes `bundled` and `cnpg` the chart sets `max_connections` on
  the server, and changing it restarts Postgres — `bundled` is briefly down, CNPG restarts the
  instances one by one and the primary per `primaryUpdateMethod` (default `restart`). Plan the
  upgrade for a quiet time, or pin `postgresql.maxConnections: 200` to keep the old value. In mode
  `external`, raise `max_connections` on the server first or set the chart value to the server's,
  otherwise the check passes settings the server rejects with "too many clients".
- **Chat turns survive rollouts: grace and preStop for runtime, api, retrieval and chat.** Kubernetes
  (30 s) and Docker (10 s) killed these containers soon after SIGTERM, so a chat turn running during
  an update or `docker compose up -d` ended mid-stream. New `terminationGracePeriodSeconds` and
  `preStopSleepSeconds` per service: runtime 210/10, api 240/10, retrieval 30/5, chat 240/10. The
  preStop `sleep` keeps the pod reachable until it is out of the endpoints; then uvicorn or Next.js
  let running responses and streams finish. 210 s cover an agent turn (research up to 120 s, final
  answer, suggestions); the api waits at least as long as the runtime it streams from. Rendering
  fails on non-integer values or a pause not shorter than the grace; 0 drops the pause. Compose:
  `stop_grace_period` 210 s (weave-runtime), 240 s (weave-api), 30 s (weave-retrieval). Rollouts
  and scale-in of these services take longer; n8n bots with a longer timeout are still cut off.
  Whether Next.js under `npm run start` waits for open streams on SIGTERM is not verified in a
  cluster yet. With `runtime.botsPersistence` on ReadWriteOnce (strategy Recreate) the runtime has
  no pause, and an upgrade holds the chat until running turns end (up to 210 s). Not in the
  connection budget: draining api pods hold their DB connections up to 240 s (up to 15 with 3
  replicas). **Upgrade:** `helm upgrade --reuse-values` keeps the old chart's defaults, so new
  required keys from this release (these graces, `knowledgeWorker.terminationGracePeriodSeconds`,
  the worker `strategyType`) are missing and rendering fails; use `--reset-then-reuse-values`
  (Helm 3.14 or newer). The runbooks in `docs/betrieb.md` now do.
- **Helm: PodDisruptionBudgets and autoscaler protection for OCR pods.** A `kubectl drain`, a node
  update or a cluster autoscaler could evict every pod of a workload at once, and node consolidation
  could stop an OCR job midway. New `templates/pdb.yaml` (switch `podDisruptionBudgets.enabled`,
  on by default) gives every workload that can run more than one replica
  (`autoscaling.<workload>.maxReplicas` with autoscaling, else `<workload>.replicas`) a PDB with
  `maxUnavailable: 1` and `unhealthyPodEvictionPolicy: AlwaysAllow` (Kubernetes 1.27 or newer), so
  unready pods never hold a drain. Covered are also `toolsBackend.mcp`, `embeddings` and
  `reranker`; replicas sharing one ReadWriteOnce volume (`sameNodeReplicas`) get none, since their
  drain would hang. With the defaults (single replicas, autoscaling off) no PDB is rendered. `ingestWorker.podAnnotations` now defaults to
  `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` and `karpenter.sh/do-not-disrupt: "true"`.
  **Upgrade:** nodes running an OCR pod are no longer consolidated, which costs node hours; Karpenter
  also leaves them on drift, and on expiration drains them but terminates them only once the OCR pod
  is gone (never for an idle one) unless the NodePool sets a `terminationGracePeriod`. These
  defaults win over `global.podAnnotations`; set a key under `ingestWorker.podAnnotations` to `null`
  to drop it. Node-pressure eviction and spot preemption stay unprotected. A
  release role managed by hand needs rights on `poddisruptionbudgets` (`policy/v1`).
- **Helm: autoscaled deployments no longer reset the HPA's replica count.** `api`, `chat`,
  `runtime`, `tools-backend` and `tools-mcp` wrote `minReplicas` as `replicas` while their HPA was
  on. With Helm 3 (and client-side GitOps syncs) every upgrade set them back to `minReplicas` and
  undid the HPA's scale-up; with Helm 4 server-side apply the upgrade failed with a conflict on
  `.spec.replicas` once the HPA had scaled. Like the other deployments, they now leave `replicas`
  out while autoscaling is on; `<workload>.replicas` applies only without autoscaling.
  **Upgrade:** when Helm removes the field from a running deployment (this first upgrade for these
  five, or turning on `autoscaling.<workload>.enabled` for any workload), it drops to 1 replica
  until the HPA scales it back (next sync, about 15 s, to `minReplicas`): always with Helm 3, with
  Helm 4 only while the HPA does not own the field yet. Roll it out at a quiet time.
- **Helm: every autoscaler scales down slowly; the OCR CPU HPA needs a CPU limit.** Without a
  `behavior` block an HPA could remove up to all pods in 15 s once 5 minutes of low load had passed,
  while each removed worker pod still drains for its grace period. `autoscaling.<workload>.behavior`
  now defaults to: workers (`ingestWorker`, `ingestWorkerIo`, `knowledgeWorker`) scale down after
  600 s, at most 1 pod per 120 s; HTTP services after 300 s, 1 pod per 60 s; every HPA scales up by
  at most 4 pods per 30 s. Single keys override the default; `null` drops the block. The KEDA
  `ScaledObject` takes the same block. `autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds`
  now defaults to `null` and, when set, only overrides the scale-down window. With
  `autoscaling.ingestWorker.engine: hpa`, rendering now fails without
  `ingestWorker.resources.limits.cpu`: without a limit one OCR job uses several cores and the HPA
  scaled up several replicas for a single job. `templates/hpa.yaml` and `docs/betrieb.md` §13 say
  which pool should scale how; with an `ingestBackend` HPA, pin it during a backup or restore (a
  scale-in ends the run). **Upgrade:** an OCR HPA without `limits.cpu` must set it (best equal to
  `requests.cpu`) or switch to `engine: keda`. Scaling down now takes longer and costs accordingly.
- **Helm: KEDA scales the OCR pool on waiting plus running jobs.** With
  `autoscaling.ingestWorker.engine: keda`, KEDA used the larger of its two triggers, so 2 running and
  3 waiting OCR jobs gave 3 replicas: one waiting job started, the other two queued behind the
  running ones. The
  triggers are now named `waiting` (Redis queue) and `running` (`RUNNING` jobs), and
  `advanced.scalingModifiers` adds them up (`waiting + running`, target `keda.jobsPerReplica`): the
  same case gives 5 replicas, still capped by `maxReplicas`. `keda.jobsPerReplica` must be a
  positive integer, otherwise rendering fails. If Redis or the database cannot be reached, KEDA
  keeps the current replica count instead of scaling on the other source. **Upgrade:** needs KEDA
  2.14 or newer. 2.12 and 2.13 count a failing source as 0 and scale down under running jobs.
  Before 2.12 the CRD lacks the field: Helm 4 fails with `unknown field
  "spec.advanced.scalingModifiers"`, Helm 3 drops it with a warning and KEDA keeps using the larger
  value.
- **Helm: the connection budget counts draining worker pods.** A pod in `Terminating` keeps its DB
  connections until its grace ends but no longer counts as a replica, so long graces (OCR 1830 s, IO
  360 s, knowledge worker 300 s) could push a rollout past `postgresql.maxConnections` while the
  render check passed. The check now adds, per worker pool with a grace above 120 s, all replicas
  again for RollingUpdate and for Recreate with autoscaling (node drains and evictions are not
  counted). `ingestWorkerIo.strategyType` and `knowledgeWorker.strategyType` default to `Recreate`:
  an upgrade pauses their queues for the drain (up to the grace) plus the new pod's start, so ticks,
  the reaper and deliveries rest that long and `helm upgrade --wait` needs `--timeout` of at least
  10 min. **Upgrade:** `autoscaling.ingestWorker.maxReplicas` goes from 10 to 4, so OCR autoscaling
  now stops at 4 pods instead of 10, and `autoscaling.knowledgeWorker.maxReplicas` from 4 to 2.
  With these all defaults fit 200 connections even with every autoscaler on (196). With only OCR
  autoscaling on, 10 OCR replicas still fit; with several autoscalers on, each extra OCR replica
  needs 8 more `postgresql.maxConnections` (or a grace up to 120 s, Recreate via an RWO model cache,
  or a pooler). The budget does not cover the HTTP services' surge pods during an upgrade.
- **Helm: OCR and knowledge workers finish running tasks on a rollout.** The OCR pool's
  `terminationGracePeriodSeconds` was 120 s, so a scale-in or update aborted any longer OCR job, which
  then restarted from scratch about 4 min later. It is now empty by default = automatic: 1830 s with
  RollingUpdate (the worker's effective Celery hard limit, max of the soft and hard limit in
  `config.ingest`, plus 30 s)
  and 120 s with Recreate (RWO model cache, where the whole pool stops at once). A number still wins.
  The knowledge worker gets `knowledgeWorker.terminationGracePeriodSeconds: 300` (required) instead of
  Kubernetes' 30 s, and Compose `stop_grace_period: 300s`. **Upgrade:** rollouts and scale-in can take
  up to 30.5 min longer per pod, and draining pods keep their DB connections and resources (GPUs too)
  that long; without spare capacity new pods stay `Pending` and a rollout runs pod by pod, so raise
  `helm upgrade --timeout` (default 5 min) or Argo/Flux limits, or set a shorter number. Cluster autoscaler,
  node-pressure eviction and spot preemption still cut the grace short. The documented stop procedure
  now waits up to 32 min.
- **Helm: the IO worker pool recycles its child processes less often.** Both pools used
  `CELERY_MAX_TASKS_PER_CHILD` 5 from `weave.yaml`, so on the IO pool a tick every 30 s replaced each
  child, and its DB connection pool, every few minutes. The IO pool loads no models; it now uses
  `ingestWorkerIo.maxTasksPerChild` (default 100) as a leak backstop. The OCR pool keeps 5.
  **Upgrade:** on the IO pool this key now wins over `config.ingest.CELERY_MAX_TASKS_PER_CHILD`; if
  you had lowered that value to contain a leak, set `ingestWorkerIo.maxTasksPerChild` too (or `null`
  to use the shared value). The IO pool has no memory limit by default.
  `docs/betrieb.md` §13 gains "Concurrency oder Repliken" (when to raise concurrency, when to add
  replicas).
- **Import chunks have a time budget; IO grace 360 s.** A chunk of a Confluence or API import used
  to hold its IO-pool slot for up to 25 pages or the Celery soft time limit (25 min), and ticks,
  webhook deliveries and releases queued behind it waited that long. The page loop now ends at the
  next page boundary once `IMPORT_CHUNK_BUDGET_SECONDS` (default 300 s, capped at 40 % of the soft
  time limit, at least one page per chunk) is used up, and the continuation goes to the back of the
  queue (log `chunk time budget reached`). An API source's record listing counts toward the same
  budget (before, it had its own 600 s on top). A tick can still wait up to the budget plus one page
  when all four IO slots are busy; lower the budget if you need less. In Helm,
  `ingestWorkerIo.terminationGracePeriodSeconds` goes from 60 to 360 s so a running chunk usually
  finishes on a warm shutdown (a page with many slow attachments can exceed the 60 s reserve; the
  run then resumes through the lease reclaim). Imports now run in more, shorter chunks.
- **Helm chart: render checks for autoscaling, the ingest pools and shared volumes.** Three
  configurations used to render and then fail quietly in the cluster; they now fail `helm template` /
  `helm upgrade` with the field name (never a value). (1) An enabled HPA (engine `hpa`) without
  `<workload>.resources.requests.cpu` (`toolsBackend.mcp.resources.requests.cpu` for `toolsMcp`): the
  HPA showed `<unknown>` and never scaled. (2) `ingestBackend` without `ingestWorker` or
  `ingestWorkerIo`: that pool's queue had no consumer. (3) `embeddings.persistence`,
  `reranker.persistence`, `runtime.botsPersistence` or `ingestWorker.modelCache.persistence` with more
  than one possible replica (`replicas` > 1, or `maxReplicas` > 1 with autoscaling) and `accessModes`
  without `ReadWriteMany` (`ReadOnlyMany` counts only with a pre-filled `existingClaim`): replicas on
  other nodes stayed `Pending`. **Upgrade:** if all replicas run on one node, set
  `<path>.sameNodeReplicas: true`; with an `existingClaim`, set `accessModes` to the claim's real
  mode. A PVC the chart created cannot change its `accessModes`: for `ReadWriteMany`, create a new
  claim and set it as `existingClaim` (copy the bots first), or delete the old one so the chart
  recreates it (models are downloaded again). `runtime` with RWO bot storage now uses
  `strategy: Recreate`, so each upgrade briefly takes the chat down; prefer `ReadWriteMany`.
- **Helm chart: every pod requests CPU and memory by default.** All `resources` blocks were empty, so
  every pod ran as BestEffort (evicted first) and an enabled HPA showed `<unknown>` and never scaled.
  Each workload, including the MCP server, bundled Redis/Postgres, the CNPG cluster and `db-bootstrap`,
  now has start values for requests; non-OCR services except `ingestWorkerIo`, `retrieval` and Postgres
  also get a memory limit. There is no CPU limit, and the OCR memory limit stays open until measured.
  The defaults request 3.45 CPU and 7.25 GiB in total (6.45 CPU and 9.75 GiB with embeddings and
  reranker): a tight cluster can leave pods `Pending`. Your own `resources` values are merged with the
  defaults; set a key to `null` to remove it. **Upgrade:** if you set only `limits` before (Kubernetes
  then used them as requests), the default requests now come on top; where they exceed your limit,
  the render fails naming the field (e.g. `reranker.resources.requests.cpu`) instead of the API
  server rejecting the pod. Set your own `requests` or null them. New `global.requireResources=true`
  fails the render when an active pod (including the CNPG Barman Cloud sidecar) lacks
  `requests.cpu`, `requests.memory` or `limits.memory`, naming the field. Set
  `config.embeddings.EMBEDDINGS_THREADS: 1` and `config.reranker.RERANKER_THREADS: 2` to match the
  CPU requests. See `docs/betrieb.md` §13.
- **Follow-up questions are off by default and come from the sources:** suggested follow-up
  questions under chat answers often asked for things the knowledge base does not hold. They are now
  off unless a bot opts in (bot editor, "Wissen" step; the switch now shows off for bots that never
  set it), and runtime-wide `CHAT_SUGGESTIONS_DEFAULT` defaults to `false`. When on, only questions
  whose answer is in the passages found for that answer are offered; without such passages there is
  no extra LLM call. The "Offen: …" rows with "Weitersuchen" are gone, also for answers stored
  earlier (`open_questions` stays in the API, always empty). `CHAT_SUGGESTIONS_TIMEOUT_SECONDS`
  now defaults to 12 seconds.
- **Deployment:** `CHAT_SUGGESTIONS_DEFAULT` and `CHAT_ANSWER_FORMAT_DEFAULT` (Runtime) and
  `IMPORT_PRIVATE_HOST_ALLOWLIST` (Ingest backend and worker) are now declared in `weave.yaml`, so
  operators can set them in the compose stack and the Helm chart.

## [0.7.39] - 2026-12-09

### Added
- **Invitation links for knowledge spaces:** owners (and admins) create a link that grants either
  `reader` or `member` (never `owner`, refused by the server and a database check), with an optional
  expiry of 1–365 days, and can revoke it at any time. The token is random, stored only as a hash
  and carried in the URL fragment (`/join#…`). Opening the link lets a new user register (no email
  is taken over, the account gets a placeholder address) or a signed-in user ask to join. Either way
  this only creates a pending join request: no access until an owner approves it with the role they
  saw (an approval for a role that changed in the meantime is refused). Owners see pending requests on
  the space page and across all their spaces under Wissensbereiche. New endpoints under
  `/api/v1/collections/{id}/invites`, `/api/v1/collections/{id}/join-requests`, `/api/v1/join-requests`
  and `/api/v1/auth/invites/inspect|register`, `/api/v1/auth/invites/join`; migration
  `0076_collection_invites`.
- **Version overview:** every service reports its release (`WEAVE_VERSION`, set at image build) in
  its health response; the admin status page lists them per service and the portal shows a warning
  when a deployment runs mixed versions.
- **Retry failed documents:** the portal document list offers "Erneut verarbeiten" for failed
  documents (bulk action `retry`), next to delete.
- **Native Word and PowerPoint conversion:** `.docx` and `.pptx` are read from their Office Open XML
  (headings, lists, tables, slides with notes) instead of going through OCR, which accepts only PDF
  and images and failed every such upload ("PP-StructureV3 produced no results").

### Fixed
- **Workers running ahead of the schema:** in a rolling update the workers of a new release could
  start before the backend had migrated, and every job failed on a missing column (0.7.38,
  `users.advanced_options_enabled`). A worker now leaves the job pending and retries while the
  database is behind the newest migration it ships.
- **Chat sources and follow-ups:** questions about which knowledge spaces exist or what a named space
  contains are answered from the space's indexed documents instead of a text search that ended in
  "Keine passende Quelle". Sources an answer does not cite are shown as "durchsucht, nicht zitiert",
  once per document, without images, space names or follow-up suggestions; images that fail to load
  are hidden; an English helper line no longer leaks into German answers.

## [0.7.38] - 2026-12-08

### Added
- **Enable advanced options:** every user can switch it on in their own settings (profile menu →
  Settings, formerly "API tokens"). It is stored on the account (`users.advanced_options_enabled`,
  migration `0072_user_advanced_options`) and kept across sessions. When on, the upload/source form
  and the reprocess form list every processing profile the server offers the user, the extra ones
  under "Advanced" with their technical names; when off, the curated choices stay. It changes only
  what is listed: the server accepts the same profiles and checks the same access rights either way.
- `GET /api/v1/auth/me` returns `advanced_options_enabled`; `PATCH /api/v1/auth/me` accepts it next
  to `locale`. Fields left out stay unchanged, an empty body is a 422, and the flag can be changed
  from a browser session only (403 with a personal API token). The handoff locale sync still
  changes `locale` only.
- **Size of knowledge spaces in the overview:** every space card under Wissensbereiche shows the
  sum of the uploaded file sizes and the number of documents, e.g. "240 MB · 38 Dokumente" (an
  empty space shows "0 MB · 0 Dokumente"). Only the current version of a document counts. Readers
  see the totals too, but still no documents. `GET /api/v1/collections` carries the new optional
  fields `document_count` and `total_upload_bytes`.
- **Glossary in the source catalog:** internal abbreviations of the installation (Wissensbereiche ›
  Quellenkatalog › Glossar). Every portal user proposes entries and sees the status of their own
  proposals; admins approve, reject, edit and delete them, and approved entries are searchable by
  everyone. A knowledge space's owner selects individual approved entries under Wissensbereich ›
  Glossar and may set a meaning of its own, which takes precedence in that space; everyone who sees
  the space reads its glossary. Weave Runtime reads the effective entries of a chat turn's spaces
  per turn from the new runtime-only `GET /api/v1/internal/glossary` and adds them to the bot's
  prompt, grouped by space. A rejected or deleted entry leaves every space. Migration
  `0073_source_catalog_glossary` adds `glossary_entries` and `collection_glossary_selections`.
- **Follow-up questions and "Weitersuchen" in the chat:** below the latest sourced answer the chat
  offers clickable follow-up questions tied to statements of that answer, and names each part of
  the question the answer could not answer with a "Weitersuchen" button. A click searches exactly
  that question again across all sources released for the bot (no space filter, no narrowing to a
  few documents, no clarifying question in between). The suggestions are stored with the answer and
  appear again after a reload. They cost one extra LLM call per sourced answer; administrators and
  bot owners can switch them off per bot in the bot editor (`suggestions` in the bot document),
  operators runtime-wide with `CHAT_SUGGESTIONS_DEFAULT=false`. n8n bots never get them.

- **Compare three extraction profiles on one document ("Profile vergleichen"):** wherever a
  document can be reprocessed (same people, unreleased drafts only), the document review offers a
  comparison of three profiles. Standard, Gründlich and the next visible profile are preselected and
  can be swapped within the user's visible profile list (all permitted profiles with "Enable
  advanced options"). All three process the same stored upload as hidden jobs that never appear in
  lists, counts or webhooks. The results are shown section by section in three columns: differing
  sections are highlighted, a section missing from one result is marked as such, and a filter shows
  only the differences. Picking one finished result replaces the document's complete extraction
  (Markdown, quality rating, profile, artifacts) in place; the editor history and a skip/park
  decision are reset, the other two results are deleted. The adopted Markdown carries the
  document's own identity in its frontmatter, and the document's webhook receives `job.finished` and
  `document.processed` as after a reprocess. A change of the document after the start
  blocks the adoption (409). Starting a new comparison replaces an unadopted one, and deleting the
  document deletes its comparisons. New endpoints `POST`/`GET /api/v1/portal/documents/{id}/benchmark`
  and `POST /api/v1/portal/documents/{id}/benchmark/adopt`; `GET /api/v1/portal/documents/{id}`
  carries `can_benchmark`. Migration `0074_benchmark_document_source` adds the source document and
  the adoption to `benchmark_runs`.
- **mTLS for external MCP connections:** each technical identity (Administration › Betrieb ›
  Technische Identitäten) now chooses its authentication on Weave's MCP server: Bearer (the
  default; every existing connection keeps working unchanged), mTLS (the selected client
  certificate only) or Bearer + mTLS (certificate and token together). Client certificates are
  managed centrally under the new tab Betrieb › Client-Zertifikate: public PEM only (private keys,
  chains and already expired certificates are rejected), with fingerprint, expiry badge and the
  connections using it; a certificate in use cannot be deleted. Migration
  `0075_mcp_client_certificates` adds `client_certificates` and `technical_identities.auth_mode` /
  `client_certificate_id`. New admin routes `/api/v1/auth/admin/client-certificates`; the
  technical-identity routes accept the optional `auth_mode` and `client_certificate_id`, and the
  internal introspection accepts an optional `client_cert_fingerprint` and returns `auth_mode`
  (contracts/technical-identities.md). TLS ends at the edge proxy, which forwards the verified
  certificate; Weave-Tools honours it only from `MCP_CLIENT_CERT_TRUSTED_PROXIES` (empty by
  default) and optionally `MCP_CLIENT_CERT_PROXY_SECRET`, and the Helm chart renders the
  ingress-nginx annotations and a tools-mcp NetworkPolicy via `ingress.toolsMcp.clientCertificates`
  (docs/betrieb.md 9.2). The REST mirror stays bearer-only. Update Ingest before Tools.
- **Prüfaufgaben: AI check of possible contradictions.** A reviewer can ask the central chat
  provider whether the excerpt pairs of a `contradiction` task really state incompatible things
  about the same subject (references, IDs, URLs or different subjects do not count). New
  `POST /api/v1/portal/review-tasks/{id}/ai-check` (optional body `{"locale": "de"|"en"}`, 10 calls
  per minute and user) stores the verdict in `details.ai_check` (`verdict`, `summary`, per-pair
  `pairs`, `checked_at`, `pairs_digest`); it stays while the set of excerpt pairs is unchanged and
  is dropped when new pairs arrive. 422 for other task kinds, 503 "AI check not configured" without
  an enabled `default` chat provider, 502 when the provider fails, 409 when the pairs changed during
  the call.
- **Prüfaufgaben: the values that differ.** `POST /api/v1/quality/contradictions` accepts an
  optional `conflicts` list per report (`label`, `value`, `other_value`; at most 10 kept, texts
  trimmed to 100 characters). Each excerpt pair of a task carries them as `details.pairs[].conflicts`,
  oriented like the excerpts (`value` belongs to the task's document); older pairs have no key.
- **Prüfaufgaben: user reports first.** `GET /api/v1/portal/review-tasks` accepts
  `origin=user|automatic` (user = `answer_feedback` + `knowledge_gap`, automatic = `contradiction`
  + `review_due`), returns `kind_counts` for the current status and space filter, and sorts
  user-raised tasks before automatic ones within a status.
- **Feedback list behind the quality tiles:** new `GET /api/v1/portal/quality/feedback`
  (`rating`, `collection_id`, `page`, `page_size`) lists the chat feedback of the last 90 days,
  newest first, with question, answer excerpt, comment, space, cited documents and the Prüfaufgabe
  it feeds. Same window, visibility and per-signal counting as `GET /api/v1/portal/quality/summary`,
  so the totals match the tiles; no chat-user identity is returned.
### Changed
- **Free follow-up questions search with the conversation's context by default:** when a chat has
  earlier turns, Runtime rewrites the new message into a standalone search query before searching
  (`RETRIEVAL_QUERY_REWRITE_DEFAULT` is now `true`). A bot opts out by switching off "Folgefragen vor
  der Suche aus dem Verlauf präzisieren" (`retrieval.query_rewrite: false`).
- **Login page: organisation sign-in first.** When an OIDC connection (e.g. Entra ID) is enabled,
  its sign-in button is the primary action at the top of `/login`; below it a single secondary
  button "Lokal anmelden" / "Sign in locally" opens the username/password form on the same page.
  With no enabled connection, or if the connection list cannot be loaded, the local form shows
  straight away as before. The page now waits for the connection list before rendering, so the
  layout no longer shifts after load. This also applies when the chat hands sign-in over to Ingest.
- **Uploads: drop zone with folder support.** Every file upload (Quelle hinzufügen and, as a compact
  single-file field, bot import, branding, backup and client certificates) is a drop zone with
  picker buttons. Quelle hinzufügen also takes whole folders with all subfolders, chosen or dropped,
  lists the selected files with their folder path and lets single files be removed. Files in a
  format the field does not take are skipped with a notice; hidden files (`.DS_Store`, `._*`,
  `.git`) are ignored.
- **Processing profiles as selection cards** instead of dropdowns: Quelle hinzufügen (no longer
  folded away), reprocess, both rerun dialogs, the import wizard and the admin default profile.
  "Profile vergleichen" uses checkbox cards: three profiles are ticked, the rest locked until one is
  unticked, so the same profile can no longer be chosen twice.
- **Chat: hovering answer text lights up its knowledge space(s)** in the legend below the answer,
  several when a passage draws on several spaces; hovering a space marks its passages. An answer
  from a single space now names it ("Wissensbereich: …").
- **Portal form type matches the chat:** fields 15px, labels 14px, help text 13px. Fields inherited
  their label's 13px before.

### Fixed
- **Helm chart: shared settings can no longer drift apart per service.** Settings that `weave.yaml`
  declares once for several services (e.g. `WEAVE_API_PUBLIC_BASE_URL` for api and chat,
  `EMBEDDING_*` for ingest, knowledge and retrieval) reach the chart as separate
  `config.<service>.<VAR>` keys. `values.generated.yaml` now lists them under `sharedConfig`, and
  rendering fails when enabled services get different values, naming the keys but not the values.
  With 0.7.37 a wrapper that set `WEAVE_API_PUBLIC_BASE_URL` for chat only made the chat send
  `__Host-weave_api_session` while Weave-API looked for `weave_api_session`: every chat request
  after login ended in 401. Such a configuration now stops at `helm template`; set the value for
  both services.

## [0.7.37] - 2026-12-08

### Security
- **GPU worker build on PaddlePaddle 3.4.0 (CUDA 12.9):** `--build-arg PADDLE_GPU=true` installs
  `paddlepaddle-gpu==3.4.0` from Paddle's `cu129` index instead of 3.2.1 from `cu126`. 3.4.0 fixes
  a pickle deserialization RCE (CWE-502) and a Zip Slip path traversal; the `cu126` index stops at
  3.3.1. **GPU hosts need an NVIDIA driver for CUDA 12.9 (R575 or newer).** The published CPU image
  stays on `paddlepaddle==3.2.1` from PyPI until 3.4.x is published there.
- **Separate signing keys for delegation and n8n:** `WEAVE_DELEGATION_SECRET` signs delegation
  tokens only (Runtime, Tools REST, Tools MCP); the requests to n8n are signed with the new
  `WEAVE_N8N_WEBHOOK_SECRET`, which n8n and its task runners receive instead. Webhook calls carry
  replay protection, and delegation tokens are checked strictly (type, issuer, audience).
- Configuration, outbound connections and authentication hardened, including SSRF protection for
  outbound requests and a strict check of the required keys before start.
- Resource budgets and agent boundaries enforced; outbound calls have deadlines and concurrency is
  bounded.
- Access boundaries and the identity lifecycle enforced across the services: identities are
  revalidated, an admin signs in again at the identity provider before a backup export or restore,
  and every service uses its own database role.
- Document lineage: each document line has exactly one searchable version per knowledge space.
- Deployments isolated: each public service needs its own hostname behind TLS; the Helm chart
  refuses to render two enabled ingresses with the same host and no longer offers plaintext
  connections to external databases.
- Backups use archive format 2 (encrypted and authenticated, AES-256-GCM); a restore verifies the
  whole archive before it touches the database.
- The chat loads only its own images: any other image in answers, passages and sources is shown as
  a link without referrer, and chat pages send `img-src 'self' data:`.

### Changed
- Teams are referenced by their stable Weave-Ingest team ID everywhere between the services instead
  of by name; renaming a team no longer changes any permission.

### Upgrade notes
This release contains several **hard cuts without a transition mode**. Read the operations guide
(`docs/betrieb.md`) and `deploy/README.md` before upgrading, and take a backup first.
- **Signing keys:** generate `WEAVE_N8N_WEBHOOK_SECRET`, distribute both keys as listed in
  `docs/betrieb.md` 9.0, and switch n8n and the Runtime over in one step.
- **Team IDs instead of team names:** `docs/betrieb.md` 3.4 lists what updates itself and what has
  to be changed by hand (e.g. bot permissions, document frontmatter).
- **Per-service database roles:** existing installations are not converted automatically; follow
  `deploy/README.md` "Upgrading an installation from before the per-service database roles".
- **New database migrations:** Weave-Ingest `0067_integrity_constraints` to
  `0071_session_reauthentication`, Weave-Knowledge `0011_document_status_check` to
  `0014_retrieval_read_grants`, Weave-API `0010_chat_channel_identity`. `0067` and `0011` check the
  existing data first and stop with a precise message (the database stays unchanged) if rows
  violate the new constraints; `0012_document_lineage` needs one maintenance window
  (`docs/betrieb.md` 6.2 and 6.3).
- **Hostnames:** each public service (Ingest UI, Ingest API, Weave API, Chat, MCP) needs its own
  hostname behind TLS (`docs/betrieb.md` 6.4).

## [0.7.36] - 2026-12-02

### Added
- **Edit API connections:** the pencil on an API connection (*Verbindungen › APIs*) opens the setup
  dialog with the stored settings: preset, name, base URL, authentication, username and the
  connection configuration can be changed, and the connection is tested again right after saving.
  An empty credential field keeps the stored credential; a changed authentication type needs a new
  one. Before, a misconfigured connection could only be renamed, or deleted and set up again.
- **"Nur im Chat" knowledge spaces:** a space owner can mark a knowledge space as chat-only. Its
  content is answered in the Weave chat after signing in with the browser, and by the agents a chat
  turn delegates to, but never returned by the search API, the OpenAI-compatible API, MCP, the tool
  REST API, the Ingest API with a personal token or webhooks. For internal content that external
  service providers must not receive, without a separate space per audience.

### Changed
- Dependency updates across the services, among them **pypdf 7** in Weave-Ingest, and the Python
  and npm minor/patch groups.

### Security
- Chat-only spaces are left out wherever a caller is not the browser chat: retrieval's
  `GET /collections` returns them only with `include_chat_only=true` (sent by the chat paths only),
  technical identities lose them at introspection even when assigned, personal API tokens of
  non-admins get no role on them in the Ingest API, and jobs in them create no webhook deliveries.
- Development dependencies: `cross-spawn` 7.1.2 (GHSA-ghv9-86vm-4v8m), `minimatch` 11.0.10
  (GHSA-g3hv-75wg-m249, via typescript-eslint 8.74) and `zod` 4.6.7 in the ingest frontend and the
  chat. They do not ship in the images.

### Upgrade notes
- New database migrations: Weave-Ingest `0066_collection_chat_only`, Weave-Knowledge
  `0010_collection_chat_only` (a `chat_only` column, default `false`; nothing changes until a space
  is marked).
- Chat users who sign in to Weave-Chat with a personal API token instead of the browser session do
  not see chat-only spaces.
- A space marked chat-only disappears for technical identities after at most
  `TECHNICAL_IDENTITY_CACHE_SECONDS`.

## [0.7.35] - 2026-12-01

### Added
- **Document passwords as a header:** every password-capable job endpoint accepts the password in
  `X-Document-Password` (percent-encoded), and the portal no longer puts it into a URL, where it
  ended up in access logs and the browser history. The `password` query parameter still works for
  existing API clients. Downloads of a protected document in *Technische Details* are buttons now
  (fetch and save) instead of links.
- **Deep links survive sign-in:** `GET /api/v1/auth/oidc/{slug}/authorize` takes `return_to`, a
  path on the portal that is validated, kept in the signed state cookie and opened after the SSO
  round trip. Weave-Chat carries a linked conversation (`/?conversation=<id>`) through password
  and SSO sign-in. An expired session during an upload returns to the page it happened on.
- **`GET /api/v1/portal/sidebar-summary`:** the sidebar's three badge counts and its activity
  count in one response, each computed by the code behind its own endpoint. The portal uses it
  instead of six requests on every page change; the badges now also refresh every 20 seconds.
- **`GET /api/v1/import/runs?active=true`** lists only pending and running runs. The sidebar used
  to load the whole run history every 20 seconds.
- **Verarbeitung** is a third tab next to *Übersicht* and *Erweitert*; the page had lost its link.
- Hints in the administration: a bot admin also needs access to a knowledge space (user form),
  and a backup download is held in the browser's memory, so large instances should use S3.

### Changed
- **Setting a password for someone signs them out everywhere** and revokes their personal API
  tokens (*Administration › Konten*). An admin changing the own password keeps the current session.
- **"Import bearbeiten"** is offered to the run's owner only. Admins got it too, but sources and
  import configurations are owner-private, so the wizard silently started a new import.
  *Jetzt synchronisieren* stays available to admins.
- **Weave-Chat cancels the running answer** when the bot or the conversation is switched.
- *Verbindungen*: the selected tab is kept in the URL (`?tab=`).
- Folder restart, download and delete load only the documents of that folder instead of every
  visible document.

### Fixed
- **Deleting, downloading or restarting a folder whose name contains `#` or `?`** addressed the
  folder named by the part before that character, so deleting `Q1#draft` deleted `Q1`. A failed
  folder delete is reported now.
- **Folder ZIP download** failed with a 500 for folder names outside Latin-1.
- **Document list (*Erweitert*):** a failed load looked like an empty list and could stay in the
  loading state.
- **Import run page:** polling backs off after errors (up to 30 s) and pauses in a hidden tab;
  the system status page pauses there too.
- **Import wizard:** a prefilled knowledge space that is no longer selectable was sent anyway;
  browser Back after starting an import returned to an empty wizard.
- **Deleting a user:** a failed ownership lookup looked like "owns nothing".
- **Backup restore:** the sidebar's background poll redirected to the sign-in page while the
  restore report was still on screen.
- **Weave-Chat:** a slow conversation load could replace the conversation selected after it; an
  error in the conversation list stayed until reload.
- Portal chrome: breadcrumb on `/bots`, sidebar highlight on import and source pages, the closed
  mobile menu no longer takes keyboard focus, Back after deleting a document in review, the
  address of *Administration › KI* for bot admins, fallback error texts in the active language.

### Security
- **Open redirect after sign-in:** the portal's sign-in page accepted `returnTo` values such as
  `/\evil.com` or `/.//evil.com` and sent the browser to another site after a successful login.
  The target must now resolve to a path on the portal itself.

### Upgrade notes
- After an admin sets a new password for someone, that person's personal API tokens are gone;
  scripts using them need new tokens.

## [0.7.34] - 2026-11-30

### Added
- **Rebuild the knowledge memory of one space** (*Administration › KI › Wissensgedächtnis*, Kennzahlen):
  each knowledge space has its own *Neu aufbauen* with two scopes. *Fehlgeschlagenes nachholen*
  (LLM mode only) redoes only what is not LLM-built yet (summaries whose model call failed or that
  are still extractive, the overview, missing knowledge cards) and keeps the summaries that
  succeeded; *Komplett neu aufbauen* recreates every summary of that space, e.g. after switching to
  extractive or to another model. `POST /api/v1/admin/knowledge-memory/rebuild` takes
  `full: false` for the first (default `true`, as before); Weave-Knowledge's internal route too.
  A complete rebuild skips a space whose build is running and reports it as `busy` (the running
  build used to overwrite the reset, so the rebuild was lost).
- **Guided embedding change** (*Administration › KI › Suche und Modelle*, new section
  *Embedding-Wechsel*): the steps after a provider/model change in order — save, re-embedding
  with progress counted by Weave-Knowledge (chunks and knowledge cards on the configured model,
  run phase, failures), knowledge memory (summaries need no rebuild; cards are re-embedded with
  the chunks), done. *Fehlende nachholen* / *Fehlgeschlagene erneut versuchen* re-embed only what
  is not on the model yet (`POST /api/v1/admin/retrieval-provider/reindex` with
  `only_stale: true`), *Alles neu berechnen* everything. The confirmation is a dialog instead of
  the browser prompt, and the dimension field is read-only (it needs a migration). *Betrieb ›
  Werkzeuge › Index-Wartung* links there instead of its own *Vektoren neu berechnen*.

### Fixed
- **Re-embedding runs no longer overlap:** Weave-Knowledge locks the run (new table
  `reindex_state`, migration `0009_reindex_state`, `REINDEX_STALE_SECONDS`), so a config save plus
  a click or a double click no longer re-embed in parallel; a second start gets `409`, unless the
  running one still embeds with a model that has since been replaced (it is superseded). A worker
  heartbeat thread keeps a slow run alive; a run whose worker died is taken over by its Celery
  redelivery once orphaned. Failed documents (including card-only failures) are retried by
  *Fehlgeschlagene erneut versuchen* even when they carry the model name, an aborted run shows its
  reason, and a provider/endpoint change under the same model name is detected. Progress used to
  stop after 120 s without knowing whether the run had finished. The run travels in Celery
  message headers, so the knowledge API and worker can be rolled out in any order (an older worker
  re-embeds everything as before, just without the lock).
- **Saving the search settings of an install never saved through the UI** compared against column
  defaults instead of the environment in effect, so e.g. `EMBEDDING_DIMENSION=1024` rejected every
  save with 409 and an unchanged model counted as an embedding change.
- **A link to another section of the same admin page** (`?bereich=...`) now switches the section.
- **Saving a new embedding model while Weave-Knowledge is unreachable** used to answer 503 although
  the model was already saved; a second save then saw no change and started nothing. The save now
  succeeds with `reindex_error`, and the guided flow offers to start the re-embedding.
- **"Neu indizieren" re-embeds the document's knowledge cards** too; after a model change they
  kept the old model and Retrieval stopped serving them. A card embedding failure no longer
  triggers an LLM rebuild of the document's cards (which extractive mode could not do and which
  left shared cards on the old vectors); the cards keep their vectors and are retried with the
  re-embedding.
- **Knowledge memory budget:** a document summary whose model call keeps failing no longer takes
  every run's budget, which kept the space rebuilding on every tick (one paid failing call each)
  and never built its knowledge cards. Cards now come before such retries, retries go
  least-recently-attempted first and continue only while they make progress.
- **Citation highlighting on hover** (Weave-Runtime, Weave-Chat): answers citing as `[Quelle N]` or
  `【N】` now keep only their cited sources with their number, as `[N]` and `[source N]` already did;
  before, every source lost its number and hovering a source marked nothing. The chat also marks
  citations the model wrote as Markdown links (`[1](url)`, or `[1]` with a `[1]: url` definition),
  ends a passage at a marker inside bold text instead of crediting that text to the next source,
  marks only the badges in a source list the model wrote (no file names as passages), and numbers
  only cited sources in the sources panel. Answers stored earlier keep their sources as they were;
  no re-indexing is needed.

### Changed
- Documentation: Weave-API's rate limit is a fixed 60-second window counted in its own database and
  shared by all replicas and `/v1/*` routes (not per process); new integration guide
  [docs/integrations/live-gespraech.md](../../docs/integrations/live-gespraech.md) for answering
  questions from a live transcribed call.

## [0.7.33] - 2026-11-30

### Added
- **REST APIs as sources** ([docs/wissensportal.md](../../docs/wissensportal.md#api-quellen-rest-schnittstellen)):
  an API connection (`kind: api`, Verbindungen › APIs) holds a base URL, the auth (none, HTTP
  Basic, bearer, plus the new `api_key` in a header or query parameter, `token_login` for a
  username/password → session token flow and `oauth2_client` for the client-credentials grant)
  and a test request; the secret stays in the encrypted credential and never in any config.
  A source (Quelle hinzufügen › API / Schnittstelle, scope `api`) is one list request with
  pagination (offset, page, cursor, next link from the body or the `Link` header), a required
  per-record detail request, a JSON-path mapping of title, content (HTML, Markdown or text),
  tags and metadata, an optional link template, skip statuses and attachments (ids from an HTML
  attribute, the record or a per-record lookup; metadata call; one- or two-step download,
  `download_url_base` for root-relative download URLs).
  Distinct list requests (filters) are distinct sources; changing the list request of a source
  is rejected. `POST /api/v1/import/sources/{id}/api-preview` shows up to 3 converted records
  without writing anything (capped at 6 requests and 45 s, sharing the test cooldown);
  `GET /api/v1/import/api-presets` lists the presets. Records become documents with
  `api_source`, `external_id`, `external_version`, `fetched_at` and `content_hash` frontmatter;
  refreshes detect changes by list version, record version or a hash over the raw content,
  title, tags and mapped metadata; a complete enumeration reports missing records for manual
  withdrawal, a previously imported record whose detail call returns 404/410 is reported missing
  on every refresh (other skip statuses such as 403 keep the last import; a run whose every detail
  call hit a skip status reports nothing missing and notes why), and ids an incomplete or
  non-refresh run could not confirm carry over to the next run. API sources of one connection in
  one knowledge space must share detail request, mapping, list version field and attachment settings (409 otherwise). Releases carry `source_kind: api`
  and the chat shows "API-Quelle · abgerufen am …" for a record without a link
  ([contracts/internal-chat.md](../../contracts/internal-chat.md), frontmatter schema).
  Migration `0065_api_sources` (adds `import_sources.api_config`, widens `auth_type` to 32; its
  downgrade refuses while any API connection exists).
- **Serviceware Knowledge (sabio) preset** ([docs/integrations/serviceware-knowledge.md](../../docs/integrations/serviceware-knowledge.md)):
  API key in the `sabio-auth-token` header (token login, Keycloak client credentials and bearer
  as alternatives), enumeration via `POST /text/search`, approved texts via
  `GET /text/{id}?mode=view`, content views, language, tree path, validity and author as
  metadata, and attachments from `data-sabio-file-id` plus the fragments' attached-file
  relations with the two-step `/fm/resource` download. Change detection hashes the raw content,
  title, tags and mapped metadata, because approvals and tag or tree changes do not move
  `lastModified`; every refresh therefore makes one detail call per text, plus, with attachments,
  one relation lookup per fragment and one `/fm/{id}` metadata call per file. The connection test
  checks HTTP 2xx and a JSON answer only.
- **New settings:** `IMPORT_API_MAX_ITEMS` (default 5000 records per API run; `IMPORT_MAX_PAGES`
  does not cap API runs) and `IMPORT_API_MIN_INTERVAL_SECONDS` (default 3600, the minimum
  refresh interval of an API source).

### Fixed
- **Attachment child jobs carry the source's provenance:** OCR'd attachments of a website or API
  import copy `source_kind`, `source_url` (http(s) only) and `fetched_at` from their parent, so a
  released attachment is no longer labelled as a Confluence page.
- **Portal origin labels:** documents from website and API imports show their real origin in the
  portal instead of "Confluence".

### Security
- **`safe_fetch` hardening:** custom auth headers (an API key or session token header) are
  stripped on cross-origin redirects like `Authorization` and cookies; a cross-origin 307/308
  redirect that would replay the request body is refused; error messages carry the URL without
  its query string. This benefits Confluence and website imports too.

## [0.7.32] - 2026-11-25

### Fixed
- **Chat CI**: the passage dialog test waits for the scroll to the cited chunk instead of checking
  right away, which made it fail at random. Test-only change; the services are unchanged from 0.7.31.

## [0.7.31] - 2026-11-25

### Added
- **Knowledge access required**: a non-admin needs at least one explicit grant (person or team, any
  role) on a knowledge space to use the chat and the portal; a public space alone is not enough.
  Weave-API answers `403 "No knowledge space access"` for such a browser session and personal API
  token, and token introspection reports the token inactive, so Weave-Tools/MCP rejects it too.
  The portal answers 403 on its routers for such a browser session (`/auth/*` stays reachable;
  `GET /auth/me` carries `knowledge_access`). Portal `pd_` tokens and technical identities are not
  affected. Chat and portal show a "no access" screen with sign-out. Retrieval's
  `GET /api/v1/collections` takes `explicit=true` for this check (additive).
- **`API_DOCS_ENABLED`** (weave.yaml, default `true`) for Weave-Ingest and Weave-API: serves
  Swagger UI (`/docs`), ReDoc (`/redoc`) and `/openapi.json`; `false` answers 404 on all three.
  The API reference gained a "Swagger UI / OpenAPI" section.

### Changed
- **Chat start screen**: an empty conversation shows a centered greeting with the composer in the
  middle; the composer is a larger rounded card with quiet assistant/model selects and a round send
  button. It stays one mounted component, so focus survives the first send.

### Fixed
- **Appearance tab**: the colour fields no longer stretch to full width and overlap; swatch, hex
  code and reset sit in one field.
- **Access dialog and bot sharing**: the role select no longer turns into a full-width block,
  checkboxes and radios are centred, the group filter lines up with its count; grants are shown as
  one framed list.

### Upgrade notes
- Every non-admin without an explicit grant loses chat, chat-API and portal access with this
  release. Grant access (or make the account an admin) before rolling out. Weave-API now asks
  Retrieval on every authenticated request; roll out Retrieval before Weave-API.

## [0.7.30] - 2026-11-24

### Added
- **Failure reason in the portal**: the documents list carries `error_message` for a failed
  document (one line, at most 300 characters) and shows it under the "Processing failed" badge.
  Only members of the space see it, the same people who could already read it on `/jobs/{id}`.

### Changed
- **Chat sources collapsed**: a source list the model writes at the end of its answer ("Quellen",
  "Sources", …) is shown collapsed under a toggle; the source cards below the answer are unchanged.
  The message list fades out at its bottom edge instead of being cut off at the disclaimer.
- **"Request review" instead of "Outdated"**: the chat feedback action and the review-task texts in
  the portal now say "Prüfung anfordern" / "Prüfung angefordert". The stored rating stays
  `outdated`, so the API, database and existing ratings are unchanged.
- **Uploader instead of "inbox"**: an uploaded document shows "Uploaded by <name>" in the documents
  lists. `inbox`, the storage fallback for an upload without a folder, is no longer sent as its
  path; a real folder from the document browser is still shown.
- **Home tiles** show an arrow, marking them as links to the filtered documents list.

## [0.7.29] - 2026-11-19

### Added
- **Knowledge cards per knowledge space** (ADR-0009 §13, "Wissenskarten"): a new owner-only switch
  in the space's edit dialog (`memory_cards_enabled`, default off, carried to Knowledge by the
  registry sync). In memory mode `llm`, Knowledge condenses each released document into up to five
  question/answer cards (table `knowledge_cards`, embedded like the chunks). Retrieval returns them
  only through the same permission filter as the search and drops a card unless all its source
  documents are visible. The chat uses them for orientation and focus only; sources stay chunks.
- **Timings in the chat trace**: `prepare_context_ms` on every turn and `ttft_ms` (time to the first
  answer token) on streamed answers (contract `internal-chat.md`, additive).

### Changed
- **One call for memory and search** (ADR-0009 §10d): with the knowledge memory on, Runtime gets the
  orientation and the chunk search from a single `POST /api/v1/memory` (`include_chunks`) with one
  embedding instead of two to three calls. The memory's ranking search runs without reranking, with
  a pool of 20. Runtime gives that call its own timeout (`RETRIEVAL_MEMORY_TIMEOUT_SECONDS`, default
  twice the search timeout) and keeps the old two-call path for an older Retrieval.
- **Faster search in Retrieval**: an in-process cache for query embeddings
  (`EMBEDDING_QUERY_CACHE_SIZE` 512, `EMBEDDING_QUERY_CACHE_TTL_SECONDS` 600), and the fulltext leg
  runs in parallel with embedding and vector search when the connection pool has a free connection
  (`SEARCH_PARALLEL_LEGS`, `SEARCH_PARALLEL_WAIT_SECONDS`).

### Fixed
- **Knowledge spaces**: documents replaced by a newer version no longer count as "indexing" on the
  space card; the documents status filter has its own "Replaced by a newer version" option.
- **"In chat"** (documents filter, its count and the per-space number on the overview) no longer
  counts versions replaced by a newer release or withdrawn from the chat.

### Upgrade notes
- New migrations: Ingest `0064_memory_cards`, Knowledge `0008_knowledge_cards`. Roll out Knowledge
  before Runtime; without `0008` Retrieval serves no cards and everything else keeps working.
- Without `ALTER DEFAULT PRIVILEGES` for the read-only role: `GRANT SELECT ON knowledge_cards TO
  weave_retrieval_ro;` (contract `chunk-store.md`).
- Cards are only built with the knowledge memory in mode `llm` and the switch on for the space.

## [0.7.28] - 2026-11-18

### Fixed
- **Sources of agent answers**: a research agent that answers with only the facts array, a fenced
  JSON object or a sentence before it no longer puts raw JSON (`{"text": …, "source_refs": …}`)
  into the answer's source list; its facts keep their citations. An agent that searched but answered
  in prose is asked once more for the structured answer. Agent answers list only the documents their
  facts cite as sources (all retrieved ones if none is cited). The answering model now sees the
  cited documents next to each fact (`(evidence: vpn.pdf p. 3)`) instead of only the agent's name.
- **Trace in the chat**: a streamed answer now ends with a complete trace (contract
  `internal-chat.md`, additive): agent answers show their retrieval (hits, used, reranker, search
  counts) instead of "No retrieval call for this turn", plus the answering model and
  `llm_ms`/`total_ms`. Per research agent the trace shows its name, queries, facts, cited hits,
  and open points. Weave-API stores the complete trace with the message.

## [0.7.27] - 2026-11-18

### Added
- **Helm chart `weave`, CNPG high availability and plugin backup** (`postgresql.mode: cnpg`):
  `postgresql.cnpg.affinity` and `topologySpreadConstraints` (instances in different zones only
  with `topologyKey: topology.kubernetes.io/zone` and `podAntiAffinityType: required`),
  `primaryUpdateMethod`, `synchronous` (new CNPG API, e.g. `dataDurability: preferred`) and
  `barmanCloudPlugin`, which renders an `ObjectStore`, the `spec.plugins` entry and a
  `ScheduledBackup` (`method: plugin`), including SSE-KMS via `kmsKeyId`. The chart refuses to
  render `synchronous` together with `minSyncReplicas`/`maxSyncReplicas`, a `number` that is not
  below the instance count plus `standbyNamesPre`/`standbyNamesPost` (same rule as the CNPG
  webhook), the plugin together with the built-in `backup`, an empty
  `destinationPath` and `kmsKeyId` without `encryption: aws:kms`. Defaults render exactly as
  before. Example: `deploy/charts/weave/examples/cnpg-ha-barman-cloud.yaml`.
- PR CI lints and renders `deploy/charts/weave` (`scripts/check_chart_cnpg.sh`).

### Deprecated
- `postgresql.cnpg.backup` (built-in `barmanObjectStore`): CloudNativePG 1.30 warns, 1.31 removes
  it. Use `postgresql.cnpg.barmanCloudPlugin`.

### Upgrade notes
- Switching `barmanCloudPlugin.archiving` from `false` to `true` or changing `affinity` /
  `topologySpreadConstraints` performs a rolling restart of the Postgres instances.
- While `archiving` is `false`, no `ScheduledBackup` is rendered.

## [0.7.26] - 2026-11-17

### Added
- **Answer feedback and knowledge gaps**: chat answers can be rated *Hilfreich*, *Falsch* or
  *Veraltet* (optional comment). Weave-API stores the rating (migration api `0009`) and forwards
  it, together with every question the bot could not answer from sources, anonymously to Ingest
  (`POST /api/v1/quality/signals`, service token `KNOWLEDGE_INGEST_API_TOKEN`). Ingest bundles
  similar unanswered questions per knowledge space and turns them, wrong/outdated ratings, due
  reviews and possible contradictions into **Prüfaufgaben** for the owners and members of the
  space (portal page `/pruefaufgaben`, quality summary; migration `0062`).
  `QUALITY_SIGNALS_ENABLED=false` on Weave-API stops forwarding.
- **Open sources at the cited passage**: citation markers and source cards in the chat open the
  cited chunk between its neighbours, within the reader's own rights (Retrieval
  `POST /api/v1/passage`, Weave-API `GET /v1/sources/passage`).
- **Answer evaluation**: the retrieval eval harness adds Precision@k, nDCG@k, `--json` and
  `answer:` blocks in golden files; `python -m app.eval_cli answers` in Runtime compares models
  and scores retrieval, correctness and grounding separately.
- **Review dates and reminders**: documents get a review date from frontmatter `review_due` or a
  space's review interval; a tick opens a Prüfaufgabe and sends the new webhook event
  `document.review_due` (migration `0063`).
- **Version comparison** section by section with a plain-language summary
  (`/reviews/[id]/changes`), **topic subscriptions and a change feed** (`/aenderungen`), and
  **possible contradictions** between similar passages, reported by Knowledge after indexing.
- **Amazon S3 Vectors as optional vector index** (ADR 0010): `KNOWLEDGE_VECTOR_BACKEND` /
  `RETRIEVAL_VECTOR_BACKEND` = `pgvector` (default) or `s3vectors`; Knowledge mirrors embeddings
  (`python -m app.cli s3vectors init|sync|status`), Retrieval rechecks every candidate in Postgres
  and falls back to pgvector on errors. Rollout order and IAM in `docs/betrieb.md` §7.8.
- **Admin statistics** on the admin overview: documents, versions, releases, storage per
  backend, chunks, embedding models, knowledge spaces, memory summaries, users, teams and review
  tasks (`GET /api/v1/admin/statistics`, Knowledge `GET /api/v1/internal/stats`).

## [0.7.25] - 2026-11-16

### Added
- **Configurable branding** (Administration › Betrieb › Erscheinungsbild): admins set a primary and an
  accent colour as hex codes and upload a logo and a busy animation (SVG, GIF or PNG, at most 1 MiB;
  animations as animated SVG or GIF). Portal and chat use them everywhere the Weave mark appeared,
  including the login pages, and the logo becomes the browser-tab icon. Text and contrast colours for
  light and dark mode are derived from the two colours. Without a setting everything looks as before.
  Uploads are typed by content, SVGs with scripts, event handlers, external references or DTDs are
  refused, and assets are only ever shown as `<img>` and served with `Content-Security-Policy: sandbox`.
  The settings live in `branding_config`/`branding_assets` (migration `0061`) and are part of backups.
  Ingest serves them publicly at `GET /api/v1/branding` (+ `/assets/{kind}`), weave-api passes them
  through to the chat at `GET /v1/branding` (+ `/assets/{kind}`). No new env settings.
- **Admin re-ingest of all documents and connections** (Administration › Betrieb › Neu einlesen):
  converts every document again and re-imports every connection with the current converters
  and quality rating. As an explicit admin decision, everything that was released and is live
  in Knowledge is released again: a released document becomes its next version (a release is
  immutable) and is released as the person who released it before, so Knowledge replaces the
  old version once the new one is indexed; when body and rating did not change, the new version
  is discarded and Knowledge stays untouched. Unreleased documents are re-converted in place,
  keeping review decisions, upload time and the current markdown on failure. Manually edited
  documents are skipped unless included. Connections run one at a time as forced refresh runs:
  unchanged pages and their attachments are converted again and chained as new versions (pages
  changed upstream take the normal refresh path and go to review), the sync's own auto-release
  skips the converted-again versions, and a forced run that does not finish is rolled back. A preview shows what will happen, start
  requires its confirmed counts, progress and problem items are listed per run, and a run can
  be cancelled. Runs live in `reingest_runs`/`reingest_items` (migration `0060`), are advanced
  in lease-guarded steps by the worker (`reingest_advance`, nudged by finished jobs and the
  publication tick) and exclude backup restores and exports while active. New settings
  `REINGEST_MAX_IN_FLIGHT` (default 2) and `REINGEST_LEASE_SECONDS` (default 300).
- A crawl whose child discovery hit `max_pages` is no longer treated as complete, so pages
  beyond the cap are not reported as missing.

### Changed
- **XML content exports become one article per HTML body**: an `.xml` upload whose elements
  carry HTML (CDATA from a CMS or knowledge-base export) no longer lands as raw HTML on one
  bullet line. `app/services/xml_document.py` renders `# Folder › Subfolder` / `## Article`
  (one chunk per article, folder as breadcrumb), renders an article exported under several
  entries once with the other titles as `**Stichworte:**`, unwraps layout tables and foldouts,
  turns data tables into one record per row with the column headers repeated (rowspan/colspan
  expanded), resolves links to other elements of the export to their title and drops styles,
  `&nbsp;` padding, comments and non-http(s) links/images. Data-like XML keeps the outline.

### Fixed
- **Chat answers finish without waiting for the title**: `/v1/chat/stream` sends `done` right away and
  the first answer's generated conversation title afterwards as a `title` event; the chat frees the
  input at `done`.
- The conversation list orders by the latest turn again (`updated_at` was only set by title changes).
- Weave-Runtime refusing weave-api's service token is a 502 now, not a 401 that sent every chat user
  back to the login page.
- The cap of 20 personal API tokens per user holds under parallel requests.

### Security
- soupsieve 4.0 (CVE-2026-126190 – CVE-2026-126193; transitive via beautifulsoup4).
- dnspython 2.9.2 (CVE-2026-128089; transitive via email-validator).
- opentelemetry-api 1.45.2 (CVE-2026-126360) in api, embeddings, ingest, knowledge,
  reranker, retrieval, runtime and tools.

## [0.7.24] - 2026-11-10

### Security
- **Stored XSS via artifacts**: weave-api's and the chat's artifact proxies kept Ingest's content type
  but dropped its `Content-Disposition`, so an SVG attachment from Confluence rendered inline and its
  script ran on the chat/API origin. Only png/jpeg/gif/webp are served inline now; everything else is
  `attachment`, every artifact response carries `Content-Security-Policy: default-src 'none'; sandbox`,
  filenames are validated and encoded, and the chat no longer caches artifacts for an hour.
- **Login CSRF in the chat**: the SSO login now binds its exchange code to the browser with PKCE
  (`/api/auth/sso/start`), and every state-changing chat route rejects cross-site requests (Origin /
  Sec-Fetch-Site check, JSON content type), so a foreign page can no longer sign a user into another
  account or log them out. weave-api redeems a `code_verifier` only for a code bound to its challenge.
- weave-api no longer creates a second 7-day session on the API origin when the login hands off to
  another origin (it survived the chat logout), and re-checks `return_to` in the callbacks.
- **weave-api refuses to start with the public default `SECRET_KEY`** or a key shorter than 32
  characters (`ALLOW_INSECURE_DEV_SECRET_KEY=true` for local development only).
  `WEAVE_API_SECRET_KEY` is now required in `weave.yaml`; a Helm install whose secret lacks it now
  crash-loops instead of running with the default.
- Request bodies above `MAX_REQUEST_BODY_BYTES` (default 1 MiB) get 413; raise it for
  OpenAI-compatible clients that replay long histories.
- The per-user rate limit is charged before the Weave-Ingest identity refresh, so throttled requests
  no longer reach Ingest.
- `/v1/chat` and `/v1/chat/stream` release their database connection while Weave-Runtime answers
  (about 20 slow chats could exhaust the pool for everyone); the stream uses the 900 s chat timeout
  instead of 10 s, and a malformed SSE line ends the stream with an error event.
- Upstream error texts (Runtime, Retrieval, Ingest, OIDC provider) are logged instead of returned to
  the client; a non-ASCII `X-Weave-Handoff-Secret` gets 401 instead of 500 in Weave-Ingest.

## [0.7.23] - 2026-11-10

### Added
- **Central hit counts for search**: `search_top_k`/`search_final_k` under *Suche und Modelle ›
  Trefferzahl* (migration `0059`, empty = Weave-Retrieval's `SEARCH_TOP_K`/`SEARCH_FINAL_K`). They
  apply to every search without its own values (search API, Weave-Tools); the admin UI checks
  `final_k <= top_k` and hints at the reranker's max-documents limit.
- **Richer search results and trace**: Weave-Retrieval returns rank, chunk index, title, language,
  document type, tags, quality grade, space and Confluence path per hit, and a trace with the
  effective top_k/final_k, weights and models. `/v1/search` and Weave-Tools `search` (REST + MCP)
  accept `final_k` and return per-hit rank and scores; the chat trace panel shows the search
  parameters and the scored hit list.
- `RERANKER_ONNX_FILE` picks the ONNX file inside `RERANKER_MODEL` (default `onnx/model_int8.onnx`).

### Changed
- **weave-reranker runs on onnxruntime with `Alibaba-NLP/gte-multilingual-reranker-base`** (int8
  export `onnx-community/gte-multilingual-reranker-base`, ~341 MB) instead of
  `BAAI/bge-reranker-v2-m3` on torch: no torch in the image (~250 MB of packages instead of
  ~1.5 GB), about twice as fast on CPU. Scores stay in 0..1, but irrelevant documents score
  noticeably higher than with bge -- **re-tune `min_score`, `clarify_below` and
  `weak_context_below` on bots that set them.** The old model stays available as
  `RERANKER_MODEL=onnx-community/bge-reranker-v2-m3-ONNX`.
- Bots: empty top_k/final_k now mean "central default" (new bots start empty); the bot editor shows
  "Zentraler Standard".
- **The published `weave-ingest-worker` image is CPU-only** (`paddlepaddle` from PyPI): the CUDA wheel
  from Paddle's own index broke the release build. Build with `--build-arg PADDLE_GPU=true` (amd64)
  for a GPU worker.
- Knowledge-space cards line up their rows, and the "in Arbeit" chip is split into
  Verarbeitung/Indexierung chips that link to the filtered document list.

### Fixed
- An omitted `final_k` is clamped to top_k instead of answering 400 (top_k < 5 alone used to
  fail); without an explicit top_k, Retrieval fetches at least the requested final_k.

## [0.7.22] - 2026-11-06

### Added
- **Knowledge spaces in answers**: an answer that mixes knowledge spaces colours each space in the
  chat -- its `[N]` citation badges, the passages they back, the source cards and the sources panel,
  with a legend naming the spaces. Hovering (or focusing) a source highlights the passages it backs,
  hovering a badge its source. The knowledge-space notice (e.g. "Nur intern") moves below the answer.
- **`knowledge_spaces` answer metadata** in weave-api: `{collection, refs, notice}` per space, in
  order of first appearance, on `POST /v1/chat` and every conversation message; on the stream's
  `sources` event and under `weave` of `/v1/chat/completions` together with `notices` when the
  answer is flagged or mixes spaces.
- **Per-bot settings**: `router_mode` (`rules`/`llm`, none = the runtime-wide `ROUTER_MODE`, shown in
  `trace.router_mode`) and `retrieval.memory` (switch the knowledge memory off for one bot while it is
  on centrally) -- in the bot editor, the bot document and export/import. Migration
  `0058_bot_memory_router_mode` adds the two columns; existing bots keep their behaviour.
- **"Meine Bots" with the full editor**: bot owners edit every setting an administrator can
  (`GET`/`PUT /api/v1/bots/{id}/config`, LLM endpoint names via `/api/v1/bots/llm-endpoints`), with the
  same checks. The n8n connection and its token, the uncollected-documents switch and the owners stay
  with the administrators; a restricted bot's spaces cannot be emptied.
- **Dokumente**: new view "Im Chat" (released and delivered, `review_state=in_chat`) and counts on
  every view, including "Alle" and "Von mir freigegeben"; a Confluence import scope filter
  (`?import=`), shown as a removable chip.
- Tooltips on "Jetzt synchronisieren", "Quelle hinzufügen", "Wissensbereich neu indizieren" and
  "Alle als ZIP".

### Changed
- Sidebar: "Verbindungen" sits right below "Wissensbereiche" instead of at the bottom.
- A knowledge space's import scope ("Führungskräfte Info Guide (101)") opens the documents of that
  import; when one import holds every document of the space it is plain text, since "N Dokumente
  ansehen" already leads there.
- The Weave mark only weaves -- it no longer turns, flips or sways, and a finite run ends without
  the scale pulse.

### Fixed
- **Confluence sync picks up new attachments**: adding an attachment does not bump the page version,
  so an unchanged page skipped its attachments. Unchanged pages now compare their attachment listing
  with a fingerprint stored at import and are re-imported on change (the first sync after the update
  re-imports older pages whose attachments differ from what was stored, once). Run "Jetzt
  synchronisieren" once to bring in attachments added before.
- **Per-bot reranking**: the bot's "Reranking" switch was stored but never reached Weave-Retrieval;
  Runtime now sends `rerank: false` and Retrieval skips the reranker for that search.
- **Chat formatting**: single line breaks the model wrote are kept, "•" bullets render as lists and a
  `<br>` in a table cell becomes a line break instead of being dropped.
- The import-scope link on a knowledge space searched the scope's name as text and found nothing.

## [0.7.21] - 2026-11-05

### Added
- **Answer flags as API metadata**: weave-api lifts the knowledge-space flags of an answer's sources
  onto the answer itself: `notices` on `POST /v1/chat` and on every conversation message, on the
  `sources` event of `/v1/chat/stream` (when flagged), and `weave.notices` on
  `/v1/chat/completions` (one-shot response and final stream chunk, when flagged; unflagged answers
  stay exactly OpenAI-shaped). Weave Desktop shows them above the answer.

### Note
- The `v0.7.20` tag points one commit past the code its images were built from (it already contains
  this change); the `0.7.20` images do not. `0.7.21` brings tag and images back in line.

## [0.7.20] - 2026-11-04

### Added
- **Automatic release for Confluence imports**: an import can opt into "Release automatically";
  its finished pages (and attachments finishing later) are released on behalf of the import's
  owner after every run. All portal checks still apply: grade C and blocked documents stay in review.
- **Storage usage for admins**: Configuration shows the database size, files stored in the database
  and on S3 (size and count) and, on PostgreSQL, the largest tables.
- **Flag answers by knowledge space**: an agent can attach a notice to a knowledge space (e.g.
  "Internal only – do not share with customers"). Every answer source from that space carries it
  (`Source.notice`, also via subagents), and the chat marks the answer with it, even when sources
  are hidden.

### Changed
- Chat: the "What the assistant can access" box at the bottom of the sources panel is gone.

### Fixed
- Portal upload of many files: past ~60 files the separate, rate-limited start request failed and
  the documents stayed queued forever. The upload now starts processing in the same request; a
  document that cannot be queued is reported in the form. Queued or running documents can no
  longer be selected in the review list.

## [0.7.19] - 2026-11-03

### Fixed
- Knowledge spaces: the cards no longer drift apart. The owner line is small again, the leftover
  height no longer spreads unevenly between the lines, the description under the name reads as
  secondary text, and "View documents" and "Add source" share the same width.

## [0.7.18] - 2026-11-02

### Changed
- **The desktop app has its own repository**: [bl0rb/WeaveDesktop](https://github.com/bl0rb/WeaveDesktop)
  (history included). `clients/desktop` and its workflow are gone from here; the download link of
  "Desktop-App einrichten" points to the newest WeaveDesktop release.
- Dependencies: fastapi 0.162.0 and pydantic 2.14.2 in every Python service, pydantic-settings
  2.16.2, pytest 9.2.0, sqlalchemy 2.1.6, boto3 1.43.121, onnxruntime 1.31.1, langchain-core 1.7.3,
  langgraph 1.2.18, huggingface-hub 2.4.0; next 16.4.3, lucide-react 1.65.0, framer-motion 14.8.0
  and vitest 5.0.5 in both frontends.
- redis (Python client) 6.2.0 → 8.1.0 in Ingest and Knowledge. It speaks RESP3 by default, which
  the bundled Redis 7 supports; the explicit 2–3 s client timeouts keep failing fast exactly as before.
- Dependabot groups minor and patch updates into one weekly PR per ecosystem (all Python services,
  both frontends, base images, GitHub Actions) and skips Python base images the services cannot run
  on yet: 3.15 everywhere (no cp315 wheels for onnxruntime, zstandard, PyYAML) and 3.14 for Ingest
  (no cp314 wheels for PaddlePaddle).

### Removed
- Unused API routes without any caller: `POST /api/v1/jobs/{id}/verify-password`,
  `GET /api/v1/markdown-files` and `/markdown-files/{path}`, `POST /api/v1/folders`,
  `GET /api/v1/portal/documents/{id}/markdown`, `POST /api/v1/portal/collections/{id}/release-all`
  and `GET /api/v1/admin/backup/runs/{id}`; `contracts/openapi.json` is regenerated.
- Unlinked UI pages: the redirect stubs `/search`, `/mail`, `/mail/{id}`, `/processing/new`,
  `/admin/menschen`, `/admin/wissen` and the `/chat` info page (the sidebar opens the chat directly).

### Fixed
- Source form: a connection of the other kind (Confluence vs. website) no longer enables the test
  button or "Import starten"; a plain website import no longer inherits the page limit of a catalog
  entry picked earlier; a catalog entry prefills scope and options once and always starts at its own
  address.
- Website crawler: no scheme downgrade (http pages and documents of an https site are not fetched);
  linked documents are opt-in for website runs and syncs when `include_attachments` is omitted.

### Security
- joserfc 1.7.7 (CVE-2026-119284).
- pypdf 6.21.4 (CVE-2026-119203 – CVE-2026-119209).

## [0.7.17] - 2026-10-27

### Added
- **Websites and intranet pages as sources** ([docs/wissensportal.md](../../docs/wissensportal.md)):
  a website connection (`kind: website`, auth none / HTTP Basic / bearer; form logins, SSO and
  Kerberos/NTLM are marked unsupported) plus an import with scope `url`, a crawl scope (this
  page / its section / the whole host), linked PDF/Office documents as attachments, an optional
  legal-source flag and the usual refresh schedule. Pages are fetched through `safe_fetch`,
  keyed by URL, converted with `fetched_at` / `legal_status` frontmatter and crawled by the
  unchanged chunked import task; a refresh skips unchanged pages (content hash) and chains
  changed ones. Private-network targets stay blocked until an admin releases them per
  connection (`allow_private_target`, bound to that host); `robots.txt` is honoured.
  Migration `0056_source_catalog_website`.
- **Source catalog** (Wissensbereiche › Quellenkatalog, `/api/v1/source-catalog`): curated,
  reusable website entries with categories, search and a recommended scope, seeded with four
  laws from gesetze-im-internet.de. Everyone may browse and import from an entry (into a space
  they control, with a confirmed scope); only admins manage entries. An entry is a template and
  never imports a whole domain.
- **Portal:** "Quelle hinzufügen" gains "Website / Intranet" and "Aus Quellenkatalog" (a missing
  connection for the entry's host is created and tested on the fly); Verbindungen gets a
  Websites tab; a knowledge space lists origin, scope, schedule, last successful fetch and a
  readable error per source.
- **Provenance in the chat:** `source_kind: website`, `fetched_at` and `legal_status` flow from
  Ingest releases through Knowledge, Retrieval and Runtime to the chat's source cards, which
  show the fetch date and a stated legal status next to the link
  ([contracts/internal-chat.md](../../contracts/internal-chat.md), frontmatter schema).

### Fixed
- Running configuration and S3 backups, review round (#372): the password of `REDIS_URL` is
  masked in the overview and left out of the `.env` export like `DATABASE_URL`; the S3 test
  drops `S3_KMS_KEY_ID` unless `S3_SSE` is `aws:kms`; an S3 restore refuses an active run or
  a populated target before fetching the archive; a malformed Redis URL is a failed check,
  not a 500.
- `POST /api/v1/auth/admin/bots/import` applies an import only on an explicit `dry_run=false`:
  since fastapi 0.147 a missing `bool` form field parses as `False`, which turned an omitted
  `dry_run` into a real import (#377).

### Security
- pypdf 6.21.2 (CVE-2026-115572, CVE-2026-115580, CVE-2026-115585).
- dnspython 2.9.0 (CVE-2026-114605; transitive via email-validator).

## [0.7.16] - 2026-10-23

### Added
- **Running configuration in the admin UI** (Betrieb & Sicherheit → Konfiguration): every
  environment setting with secrets masked and a customized/default flag, the settings saved
  in the UI, connection checks for database, Redis, S3 and the backup directory, and an
  export as `.env` (secrets left out) or JSON (`GET /api/v1/admin/config`,
  `POST /api/v1/admin/config/checks/{name}`, `GET /api/v1/admin/config/export`).
- **S3 connection test** with form values that are not saved: head bucket, write/read/delete
  a probe object with SSE/KMS if set; a passing test shows a copyable env block.
- **Backups to S3:** "In S3 speichern" writes the archive to `<S3_KEY_PREFIX>backups/`;
  archives in the bucket can be listed, restored and deleted from the admin UI
  (`/api/v1/admin/backup/s3*`).

## [0.7.15] - 2026-10-23

### Added
- **Intake question per bot:** an optional `intake` (question, options, free text, label) is
  asked once before the first knowledge answer of a conversation. The answer is added to the
  system prompt as "<label>: <answer>" on every later turn, and the question asked first is
  answered right after. The chat shows the options as chips (migration 0055).
- **Blocked topics per bot:** `guard.blocked_topics` ({name, description, keywords}) with
  `guard.blocked_topic_reply` are checked in the router before any retrieval, n8n or answering
  LLM call. `ROUTER_MODE=llm` classifies the topic in the same router call; keywords apply in
  both modes. Both features can be set in the portal's bot editor and in bot documents.
- **Review weaknesses:** the review view highlights findings in the text, lists them, and asks
  the chat provider for a recommendation on demand (new
  `POST /api/v1/portal/documents/{id}/analysis`, cached per markdown version).

### Changed
- **Unified review flow:** finished documents in a knowledge space open in the review view
  from the job details; technical information moved into a "Technische Details" dialog.
- Access and "Neuer Wissensbereich" are guided steps with the same layout as the bot editor.
- Bot tiles are always a grid, with export and delete in a "…" menu and readable metadata.
- Jobs, imports, connections and settings use the same page layout; back links behave like
  the browser's back button.
- **Desktop app (desktop-v0.1.7):** the quick bar can be dragged and reopens where it was left
  (double-click on the grip resets it); on macOS it appears over full-screen apps instead of
  switching Spaces; a labelled "Fragen | Suchen" switch explains both modes; a hidden tray
  window no longer costs CPU while idle.

### Security
- opentelemetry-api 1.45.1 (CVE-2026-114603) in api, embeddings, ingest, knowledge,
  reranker, retrieval and tools.

## [0.7.14] - 2026-10-21

### Added
- **Portal redesign:** "Dokumente" now merges the former Aufgaben and Dokumente views, with
  view presets (Zu prüfen — default, Alle, Geparkt, Fehler, Von mir freigegeben) and one
  filter bar for all of them (search, Wissensbereich, Stand, Bewertung, Quelle). The filters
  live in the URL, and the status and grade filters have tooltips explaining each value
  (incl. "Ohne Bewertung"). Rows link to the original Confluence page or folder path.
  "Verbindungen" is its own navigation entry.
- **Übersicht** with a central search (filenames, Confluence titles, paths) and metrics:
  per-space counts, Confluence sync status, review wait time and releases per week
  (new `GET /api/v1/portal/stats`; `GET /api/v1/portal/documents` gains `q`, `source`,
  `released_by_me` and `review_state=failed`).
- **Wissensbereich detail** is management only: sources with "Jetzt synchronisieren" (starts
  the space's own Confluence imports instead of only reloading), access, maintenance
  (reindex with explanation, ZIP export) and a link to its filtered documents.
- **Chat options per bot:** `show_sources` hides the sources panel, `disclaimer` shows a
  note next to the composer (e.g. "Testsystem – keine verbindlichen Aussagen"). Both can be
  set in the bot editor of the portal and in bot documents (migration 0054).
- **Chat sources:** a "Quellen anzeigen" button under each answer with sources; the panel
  starts collapsed and remembers its state per browser; only sources the answer cites as
  `[N]` are listed (all of them if it cites none).

### Changed
- **Self-service API tokens are off by default:** `SELF_SERVICE_API_TOKENS_ENABLED` (Weave
  API, default `false`) hides "API-Zugang" in the chat and makes `/v1/me/tokens` answer
  `403`. Tokens issued earlier stay valid. Set it to `true` to keep the previous behavior.
- Daily Confluence sync is pre-selected when adding a Confluence source.

### Removed
- The `/aufgaben` page (no redirect); its content lives in "Dokumente".

### Fixed
- Saving a bot in the portal's bot editor no longer wipes its `clarify_*` settings.

### Security
- pypdf 6.21.1 (CVE-2026-113786).

## [0.7.13] - 2026-10-21

### Security
- **certifi 2026.10.19** in every Python service (api, embeddings, ingest, knowledge,
  reranker, retrieval, runtime, tools), fixing GHSA-6q48-6c7w-9gw2 that `pip-audit`
  flagged on 2026.7.22.

### Changed
- Ingest worker: Pillow 12.3.0 → 13.0.0 (pulled in by paddlex; OCR smoke-tested on PNG and
  rendered PDF pages). Ingest backend: aiohttp 3.14.4, yarl 1.25.1. Ingest frontend: vite 8.3.4.
- Docs: Claude Code and Entra steps in the MCP SSO guide, plus a platform overview diagram.

## [0.7.12] - 2026-10-20

### Added
- **Portable bot documents** ([contracts/bot-document.md](../../contracts/bot-document.md)):
  Runtime's `BotConfig` is the canonical, versioned bot format (`schema_version: 1`, JSON
  Schema in `contracts/bot-document.schema.json`, checked by both services' tests). The bot
  editor exports any bot as YAML/JSON (`GET /api/v1/auth/admin/bots/{id}/export`) and imports
  one with a dry-run report, conflict strategy and warnings (`POST /api/v1/auth/admin/bots/import`);
  secrets are never exported (`${WEAVE_SECRET}` placeholder), grants stay with the instance.
  Guard fields without a column live in the new `config_extras` JSON column (migration 0053).
- **The Weave mark moves in four ways** (weave, turn, flip, shuttle), picked at random per
  start and never twice in a row; the sidebar's mark weaves while jobs or import runs are in
  progress, a click on the mark switches the motion. Canonical mark and keyframes in
  `packages/weave-mark`, kept in sync with Weave-Chat and the desktop app by
  `scripts/check_weave_mark.py`.
- **Meeting transcripts (`.vtt`) as knowledge**: WebVTT exports from Teams, Zoom, Webex and
  Google Meet can be uploaded like `.md`/`.xml` (no OCR, engine `text-vtt`). The converter
  (`app/services/vtt_transcript.py`) drops NOTE/STYLE/REGION blocks, platform boilerplate
  ("Recording has started", "X joined the meeting", caption notices) and non-speech
  annotations (`[Musik]`, `(unverständlich)`), merges consecutive cues of one speaker into a
  turn (de-duplicating roll-up captions) and renders participants, duration and one
  `**Speaker** [hh:mm:ss]: …` paragraph per turn. Speakers come from `<v Name>` voice tags or,
  for Zoom, a recurring `Name:` prefix.
  - Optional free-text **clean-up instructions** per upload (`transcript_instructions` form field
    on `POST /collections/{id}/upload`, textarea in the portal upload form when a `.vtt` is
    selected): "Entferne den Smalltalk am Anfang", "kürze Max Mustermann zu Max", … are applied
    by the central chat provider (`default` endpoint under Administration › AI endpoints) to the
    rendered transcript in turn-aligned chunks (`app/services/transcript_refine.py`). The job
    fails with a clear message when no provider is enabled or the provider returns an empty
    transcript; the instructions are kept in `processing_info.settings` and survive restarts.
- **S3 server-side encryption headers** ([betrieb.md §6.1](../../docs/betrieb.md)): optional
  `S3_SSE` (`AES256` or `aws:kms`) and `S3_KMS_KEY_ID` set `x-amz-server-side-encryption` and
  `x-amz-server-side-encryption-aws-kms-key-id` on every S3 write (originals, markdown, backup
  import, `storage migrate`; with multipart uploads on `CreateMultipartUpload`), for bucket
  policies and SCPs that check the header in the request. Unset, behaviour is unchanged.

### Changed
- **Confluence import runs restart automatically** ([betrieb.md](../../docs/betrieb.md)): a run
  whose worker died or whose continuation message was lost is re-sent by a stale-run reaper on
  every publication tick (not only at worker start) and resumed from its persisted frontier,
  the active-run cap no longer fails such a run, a failed continuation enqueue or a lost
  DB/broker connection leaves the run running for the reaper, and transient Confluence errors
  (HTTP 429/5xx, network) are retried with exponential backoff at chunk start and per page (up
  to three times per page). New `IMPORT_MAX_RECOVERIES` (default 5) bounds consecutive
  lost-worker resumptions and backoff retries per run.
- **Weave-Runtime runs every chat turn through one compiled LangGraph graph**
  (`app/services/bot_graph.py`): direct RAG, n8n and agent mode (single and multi-subagent)
  share one topology and one streaming bridge; the internal chat contract, trace contents and
  error texts are unchanged.

## [0.7.11] - 2026-10-19

### Added
- **S3 as alternative object storage** ([betrieb.md §6.1](../../docs/betrieb.md)): with
  `OBJECT_STORAGE_BACKEND=s3` (default `db`), new originals, imported images/attachments and
  generated markdown (job result, editor versions, release snapshots) go to an S3-compatible
  bucket (AWS S3, MinIO, Ceph RGW). The bucket is configured with `S3_BUCKET`, `S3_ENDPOINT_URL`,
  `S3_REGION`, `S3_ACCESS_KEY_ID`/`S3_SECRET_ACCESS_KEY` (empty = IAM role/IRSA), `S3_KEY_PREFIX`
  and `S3_ADDRESSING_STYLE`. Each object keeps its own backend, so mixed data stays readable.
  - Migration in both directions while the services run, interruptible and repeatable:
    `python -m app.cli storage migrate --to s3|db`, plus `storage status` and `storage sweep`
    (deletes S3 keys without a database row; the prefix must belong to this instance alone).
  - Backups include S3 objects and restore them into whichever backend the target is configured
    for, under fresh keys. While an export or import runs, nothing deletes S3 keys (a PostgreSQL
    advisory lock); garbage collection catches up afterwards.
  - Migration `0052_markdown_objects`: object references for the three markdown columns, CHECK
    constraints instead of NOT NULL, an index on `stored_objects.storage_key`. The downgrade refuses
    while any markdown is still in S3.
  - New dependency `boto3`.
- **Desktop app:** the agent list reloads every time the window or overlay opens; "Verlauf leeren"
  replaces "Neue Unterhaltung", and after 30 minutes away the app starts a fresh conversation; "Im
  Web öffnen" opens the conversation in the web chat (Weave-API returns `chat_url` on `GET /v1/me`
  from the new `CHAT_PUBLIC_URL`; the web chat opens `?conversation=<id>`). A new question scrolls to
  the top and the answer streams in below it without pulling the view down.
- **Bot administration:** an active managed bot that Weave-Runtime did not load (typically an n8n
  webhook outside `N8N_ALLOWED_BASE_URLS`) is marked "Nicht im Chat", with the likely cause.
- User-flow diagram `docs/diagrams/user-flow.{html,svg}` (VS Code/MCP, desktop app, browser chat).

## [0.7.10] - 2026-10-19

### Added
- **Knowledge memory as search support** ([ADR-0009 §10](../../docs/adr/0009-wissensgedaechtnis.md)),
  only with `KNOWLEDGE_MEMORY_MODE` ≠ `off` and for bots without `retrieval.filters`; with the memory
  off nothing changes.
  - Weave-Runtime: a knowledge turn first asks `POST /api/v1/memory` which documents matter and
    focuses the chunk search on them (new `SearchFilters.document_ids` in Weave-Retrieval, retry
    without focus when nothing is found, `RetrievalTrace.focus_documents`, `timings_ms.memory_ms`).
    Sources stay chunks only; the summaries reach the LLM as a non-citable orientation block.
  - Agent mode: subagents get the tool `memory_lookup(query, collection?)` (overviews and document
    summaries within their own scope, at most two per research run, never citable) and can search a
    single document via `search_knowledge(document_id=...)`; `SubagentTrace.memory_lookups`.
- **Desktop app setup from Weave-Chat:** the chat rail's new "Desktop-App einrichten" dialog opens
  `weave://setup?server=<API address>` (the browser-reachable `WEAVE_API_PUBLIC_BASE_URL`, via
  `GET /api/desktop`) plus a download link. The desktop app registers the `weave://`
  scheme (`tauri-plugin-deep-link`), shows the proposed address in its settings window and saves it
  only after the user accepts; only the address travels in the link, never a credential, and an
  IT-managed `ServerUrl` stays unchanged.

## [0.7.9] - 2026-10-18

### Added
- **Knowledge memory** ([ADR-0009](../../docs/adr/0009-wissensgedaechtnis.md)), opt-in via
  `KNOWLEDGE_MEMORY_MODE` in `weave.yaml` (`off` by default, `extractive` without LLM budget, `llm`
  with the central chat provider and extractive fallback). After every change to a knowledge space
  (release, new version, re-index, withdrawal, rename), debounced per space, Weave-Knowledge builds a
  summary per document (title, type, summary, key points) and an overview per space. Bots answer
  "Was weißt du?", "Was ist im Wissensbereich X?", "Welche Dokumente gibt es zu Y?" and "Worum geht
  es in Dokument Z?" from it with sources (new intent `overview`, `Source.memory_kind`), falling back
  to the regular search when the memory has nothing.
  - Weave-Knowledge: migration `0007_knowledge_memory` (table `knowledge_memory`), task
    `weave.knowledge.build_memory`, scheduled by the existing collection-sync tick.
  - Weave-Retrieval: `POST /api/v1/memory`, read with the same permission predicate as the search;
    it refuses calls without a concrete `allowed_collections`.
  - Production: `GRANT SELECT ON knowledge_memory TO weave_retrieval_ro` unless default privileges
    already cover new tables.
  - Administration › KI › **Wissensgedächtnis**: mode, LLM endpoint, wait after changes, documents
    per run and input length are editable (migration `0051_knowledge_memory_config`, projected to
    Knowledge and, via the chat-provider snapshot, to Runtime). Metrics per knowledge space
    (coverage, LLM vs. extractive, pending/building, last run, duration, errors, LLM calls and
    failures) and a confirmed "rebuild everything" action.
  - Weave-Chat and the desktop app mark memory sources as "Zusammenfassung" / "Bereichs-Übersicht".

### Changed
- **License:** from this release on, Weave is licensed under the MIT License with the Commons
  Clause license condition. Using, modifying and self-hosting stay free, including inside an
  organization; selling the software, or a product or service (hosting, consulting, support) whose
  value derives entirely or substantially from it, is not permitted. Releases up to 0.7.8 remain
  available under the plain MIT License.

## [0.7.8] - 2026-10-18

### Added
- **Weave for the desktop** (`clients/desktop`): a tray / menu-bar app for macOS and Windows. Click
  the icon or press `CmdOrCtrl+Shift+Space`, pick an agent and ask (streamed answer with sources),
  or search every knowledge space you may read. Sign-in through the organisation's SSO; the
  session token lives in the OS credential store. Server URL and hotkey can be enforced via
  MDM/Intune. Installers are published separately on `desktop-v*` tags.
- **Weave-API: native-app login (RFC 8252).** With `api.NATIVE_LOGIN_ENABLED: true` (default
  `false`), both login paths also accept `return_to=http://127.0.0.1:<port>/callback` (or
  `[::1]`), but only together with a PKCE `code_challenge`. The one-time code then redeems at
  `POST /v1/auth/session/exchange` only with the matching `code_verifier`. Migration
  `0008_exchange_code_challenge` adds the column. Required for the desktop app.
- **Weave-API: `POST /v1/search`.** Hybrid search over exactly the collections the caller may
  read; a `collection` outside that set returns an empty list.

## [0.7.7] - 2026-10-18

### Added
- **Several synced Confluence imports per connection.** An import is now a configuration
  (`ImportSync`: scope, target knowledge space, options, schedule) and runs are executions of it
  (`import_runs.sync_id`). Before, a connection had one auto-sync that re-ran its newest finished
  run, whatever its scope, so importing a second space silently changed what was synced.
  - Migration `0050_import_syncs` creates one configuration per distinct (connection, scope, space)
    of the existing runs; the one the old scheduler would have re-run inherits the connection's
    schedule, all others start disabled. Restoring an older backup runs the same backfill.
  - The scheduler starts every due configuration, longest-waiting first, still one crawl per
    connection at a time.
  - API: `GET/PATCH/DELETE /api/v1/import/syncs/{id}`, `GET /api/v1/import/syncs`,
    `POST /api/v1/import/syncs/{id}/run`. `POST /api/v1/import/runs` attaches the run to the
    configuration of its scope (creating it) and accepts `sync: {enabled, interval_seconds}`.
    Scope and space of a configuration are fixed; options and schedule can be edited.
  - Verbindungen › Confluence lists each connection's imports with target space, auto-sync switch
    and interval, last success, next sync, last run and errors, plus "Sync now", "Edit", "Remove"
    and "Add import".
  - Import wizard: required target knowledge space, auto-sync section, edit mode
    (`/imports/new?sync=<id>`, also reached from any run of the configuration) with
    "Save" / "Save & sync now"; folder/subfolder fields removed. "Quelle hinzufügen" can import a
    whole space and saves the daily auto-sync with the import instead of switching the connection.

### Changed
- Navigation reorganised. Aufgaben has tabs Übersicht · Prüfen & freigeben (`/reviews`) ·
  Verarbeitung (`/processing`), Dokumente has Übersicht · Erweitert (`/jobs`); the sidebar
  keeps the parent entry highlighted. URLs are unchanged.
- Uploading is one flow: the legacy four-step wizard `/processing/new` now redirects to
  `/sources/new` (Quelle hinzufügen, with profile choice) and has been removed.
- Admin paths match their labels: `/admin/menschen` → `/admin/konten`, `/admin/wissen` →
  `/admin/ki`; the old paths redirect and keep `?bereich=`.
- Admin › Verarbeitung and Admin › Betrieb no longer list links to user pages or to redirect
  stubs (Mail-Import, Suche); Betrieb › Werkzeuge keeps index maintenance.
- Profile menu: "Farbschema" is a full-width row aligned with the other entries.

### Removed
- `refresh_enabled` / `refresh_interval_seconds` on `PATCH /api/v1/import/sources/{id}` and the
  `refresh_*` fields of source responses (now per import configuration); sources report
  `sync_count`. The columns stay in the database for downgrade.
- VL benchmark (`/benchmark`, `/api/v1/benchmarks*`) and its links under Admin → Verarbeitung and
  Admin → Betrieb. VL connections stay available as processing profiles; the read-only
  `GET /api/v1/vl-connections` list is unchanged. Existing benchmark runs and their variant jobs
  stay in the database and remain hidden from job lists, search and stats.

### Fixed
- Stray Chinese/Japanese characters in extracted Markdown. PP-OCRv6 recognises Chinese and
  Latin script with one shared model, and on noisy regions it occasionally emits an ideograph
  or full-width punctuation. For predominantly Latin documents (CJK share ≤ 5 %) these
  characters are now removed and full-width punctuation is mapped to ASCII; real Chinese or
  Japanese documents and the frontmatter are left untouched. The count is recorded as
  `stray_cjk_removed` in the processing details.

## [0.7.3] - 2026-10-10

### Added
- Portal index status rides out short Knowledge outages: one retry with a 5 s timeout, then for
  up to 5 minutes the last status Knowledge confirmed for the same release, shown with its time
  (`stale`, `checked_at`; kept in Redis for all replicas), then a neutral "Updating status…"
  (`retrying`), and only after 10 minutes the warning. Revoked access, a new release or snapshot,
  or an invalid answer clears it at once.

### Changed
- Portal and administration call teams "Gruppen" / "groups"; API fields, database and contracts
  keep `team`.
- Portal and administration dialogs are one size wider (576 / 768 / 1152 px).

### Fixed
- Documents page, home and knowledge-space overview showed "Index status unavailable" on every
  row once more than 50 released documents were listed, because the status lookup exceeded its
  50-ID limit; the portal now queries in batches of 50.
- The member search in the knowledge-space access dialog no longer renders as a field inside a
  field.

## [0.7.9] - 2026-10-18

### Removed
- The direct OpenWebUI integration has been retired: connection CRUD, push API, worker task,
  frontend panels and client-specific configuration are gone. The generic OpenAI-compatible
  chat gateway remains available independently in Weave API.
- `collection.updated` can no longer be subscribed to by user-managed export webhooks. It is
  now a dedicated signed Ingest-to-Knowledge freshness notification containing only the
  collection slug and timestamps, never the system-wide team ACL matrix.
- The retired mail API schema has been removed. Individual `.eml` files remain supported by
  the normal source upload, review and release workflow.

### Added
- Review portal: reviewers can park a document (`POST /api/v1/portal/documents/{job_id}/park`,
  bulk action `park`) next to "don't release"; parked documents have their own filter. The review
  page pages through the queue, one task inbox collects open work and errors, and a bulk release
  skips documents a reviewer skipped or parked. Knowledge-space names are unique among the spaces
  a user can see.
- Named LLM endpoints (Administration › Chat & LLM) and per-bot endpoint selection (migration 0045).
- Admin dry-run/apply job that withdraws Knowledge documents whose job or space no longer exists
  (`POST /api/v1/admin/knowledge/orphans`).
- Horizontal scaling: originals, results and images live in PostgreSQL, OCR and default worker
  pools with claim tokens and heartbeats, database-backed rate limits and migration locks.
- SSO for MCP clients through OAuth access tokens (authorization code with PKCE).
- Owners, members and readers per knowledge space, sharing with individual people, and owners and
  users per bot, checked by Runtime; self-service personal API tokens.
- German/English portal and administration, language stored per user account; system status page,
  source provenance in citations and a portal Markdown editor.

### Fixed
- Space grants now scope documents, spaces, bots, Confluence imports, page states and run control;
  legacy Knowledge rows without a space no longer bypass grants.
- Migration 0041 keeps the case-insensitive email index.

- "Neu indizieren" as a regular action: per document on the review page (highlighted when
  the indexing failed) and per knowledge space ("Wissensbereich neu indizieren"); both
  re-deliver the release with `reindex: true`, which makes Knowledge re-index even an
  already indexed release (`contracts/events/document.released.md`).
- Suchkonfiguration admin tab, new "Index-Wartung" section: two explicit, confirmation-gated
  admin actions independent of a config save. "Vektoren neu berechnen" triggers Knowledge's
  existing full-reindex webhook on demand (same call `update_retrieval_provider` already makes
  on an embedding change) and polls Knowledge's new `GET /api/v1/internal/reindex/status` for
  document counts by status while it runs. "Index aus Freigaben neu aufbauen" re-queues every
  non-withdrawn `DocumentRelease` through the existing publication outbox — the same engine the
  disaster-recovery import uses automatically — and polls a small status projection
  (open/ausgeliefert/fehlgeschlagen/zurückgezogen) while active; it refuses with 409 while a
  backup import is running. Both require an admin session and are rate-limited like the rest of
  the admin API.
- Disaster-recovery mode: administrators export all existing Ingest data
  (users, knowledge spaces, jobs, connections including credentials, files)
  into a single passphrase-encrypted `.weave-backup.tar.gz` archive from the
  new admin tab "Sicherung & Wiederherstellung" (or the `app/cli.py backup
  export|import` fallback), and restore it onto a fresh installation as the
  first new administrator — who need not be the same person who created the
  export. Every `*_encrypted` column is decrypted with the source key and
  re-encrypted under the export passphrase, then re-encrypted again under
  the target's own key on import; password hashes are carried over as-is.
  The knowledge index itself is not exported: after a successful import,
  every affected document release is re-queued through the existing
  publication outbox so Knowledge re-indexes automatically once an Ingest
  worker is running. Chat conversations (Weave-API) and local runtime bot
  YAMLs are out of scope. See `docs/betrieb.md` §12 for the runbook.
- Agent mode, rollout steps 4-5. Administration: the bot editor configures agent mode,
  subagents (mission, collections, filters, optional model, limits) and budgets; the
  control plane validates the shape (422 with a readable message); the central chat
  provider declares `supports_tools`, which a managed bot needs before agent mode runs.
  Streaming: an additive `status` event reports progress ("<Bereich> wird durchsucht",
  "Ergebnisse werden zusammengeführt", "Antwort wird formuliert") without prompts or
  tokens; Weave-Chat shows it as a transient progress line with per-subagent chips and
  renders `trace.agent`; the graph's final answer streams token by token.
- Technical identities (`contracts/technical-identities.md`): administrators create
  standalone integrations with explicitly granted collections (none by default), a
  `wti_…` bearer token shown exactly once, expiry, rotation, revocation and an audit
  log. Weave-Tools verifies such tokens through Weave-Ingest's introspection endpoint
  (`TOOLS_INTROSPECTION_TOKEN`, short cache) and applies the same scope rules to REST
  and MCP: requested collections only narrow the grants, out-of-scope requests return
  empty results without touching Weave-Retrieval, every request is audit-logged without
  secrets. The MCP transport of Weave-Tools is enabled in Compose and Helm by default.
- Agent mode for LLM bots (Weave-Runtime's `BotConfig.agent`, rollout plan "Schritt 2 --
  Tool-Calls und ein Subagent"): a direct-LLM bot can now configure one or more subagents,
  each with its own mission, explicitly allowed collections/filters, allowed tools (only
  `search_knowledge` in this round), optional model override and search/runtime limits.
  Enabling agent mode requires the configured model to declare tool-call support
  (`ModelConfig.supports_tools`; the `fake` provider always qualifies) and is rejected for
  `n8n`-provider bots. Weave-Runtime's LLM provider abstraction (`app/services/llm.py`)
  gained a `chat_with_tools()` call (structured tool calls/results, argument validation)
  implemented for both `FakeLLM` (deterministic, test-scriptable via `tool_responses`) and
  the OpenAI-compatible provider. A new `app/services/agents.py` runs one subagent's bounded
  `search_knowledge` research loop per turn; the chat pipeline defers an agent-mode turn's
  research and final answer into the streaming phase (reusing the existing n8n
  thread/queue/keepalive pattern) or runs it synchronously for the blocking endpoint. The
  chat trace gained an optional `agent` field (`trace.agent`: subagent id/status/searches
  used/hit count, turn budget) — see `contracts/internal-chat.md`'s "Agentenmodus" section.
  Managed (admin-configured) LLM bots can now persist an opaque `agent` JSON block
  (`ManagedBot.agent_config`, migration `0028_managed_bot_agent_config`), projected
  unvalidated through the admin and internal (Runtime-facing) APIs — there is no dedicated
  editor UI for this block yet. A new example bot, `services/runtime/bots/research-agent.yaml.example`,
  documents the YAML shape. Bots without `agent.enabled: true` are unaffected — the existing
  direct RAG pipeline is unchanged.
- Multi-subagent orchestration for Weave-Runtime's agent mode (rollout plan "Schritt 3 --
  LangGraph mit mehreren Subagenten", new `app/services/agent_graph.py`): a bot configured
  with more than one subagent now runs a LangGraph orchestrator-worker pipeline instead of
  the single-subagent path above (which stays unchanged, byte-for-byte, for a bot with
  exactly one subagent). The main bot's own LLM plans subquestions via one `research_area`
  tool offered only for subagents with a non-empty effective scope; a `Send`-based fan-out
  runs up to `agent.limits.max_parallel` research workers concurrently (each still Schritt
  2's own `run_subagent`, budgeted by both its own `SubagentLimits` and a turn-wide shared
  `budget_searches`); results are deduplicated by `(document_id, chunk_id)`, contradicting
  facts are lexically flagged, and up to `agent.limits.max_followups` follow-up rounds run
  for any subquestion that came back incomplete while budget remains. A failed/incomplete
  subagent never reads as "no information": with other usable evidence, the final answer
  names the gap in a fixed German sentence; with no evidence at all, the existing
  `require_sources` guard applies exactly as before. `langgraph`/`langchain-core` are now
  direct dependencies of Weave-Runtime's backend (`requirements.in`/`requirements.txt`).
  `ChatTrace.agent` (`contracts/internal-chat.md`) gained a new `mode: "graph"` value plus
  optional `plan`/`followups`/`budget_used` fields, additive and `null`/`0` for the
  unchanged `"single"` mode. `services/runtime/bots/research-agent.yaml.example` now
  configures two subagents (`it-support`, `hr-support`) to exercise this path.
- Weave-Tools search hits (REST `POST /api/v1/tools/search` and the MCP `search` tool) now
  carry each hit's own actual `collection`, `document_id` and `chunk_id`, taken straight
  from Weave-Retrieval's per-chunk response instead of the request-level collection — a
  caller merging or deduplicating results from several searches (e.g. an orchestrating
  agent) can now do so by stable identity. Scope enforcement is unchanged: a requested
  collection outside the caller's scope still yields an empty result. Also: a new pure
  `effective_scope()` helper in Weave-Runtime (`app/services/scope.py`) computes the
  4-way Collections intersection (user rights ∩ main-bot collections ∩ subagent
  collections ∩ per-request filter) that a future agent-mode subagent's own knowledge
  search will use; the existing single-bot retrieval path is unchanged.
- n8n bots stream (contract v2, `contracts/n8n-flow.md`): with "n8n-Streaming" enabled,
  Weave-Runtime reads the flow's response incrementally — n8n's native "Streaming
  response" (JSON lines `begin`/`item`/`end`/`error`) as well as the documented SSE
  contract (`delta`/`sources`/`done`/`error`); a plain JSON reply still works. The
  webhook call now runs inside the open stream with `: keepalive` comment lines every
  5 s (`STREAM_KEEPALIVE_SECONDS`), relayed by Weave-API and tolerated by Weave-Chat,
  so a single agent turn may run for hours; the bot timeout is an idle timeout between
  chunks. Bots that require sources are buffered until their evidence is known — the
  response guard cannot be bypassed by streaming. The chat shows "Der Assistent arbeitet
  noch …" after 30 s without output. The admin toggle is no longer disabled.
- Weave-Runtime skips a centrally managed bot whose data is invalid (typically a webhook
  URL outside `N8N_ALLOWED_BASE_URLS`) with a warning instead of failing
  `GET /internal/bots` — and every chat — with HTTP 500.
- Portal review: documents can be ticked in the review inbox and in a knowledge space and
  released, skipped or deleted together (`POST /api/v1/portal/documents/bulk`). A document
  can be marked "Nicht freigeben / überspringen" and brought back for review; skipped
  documents leave the inbox and get their own filter.
- Quality grades are explained: the review page shows why a document is A, B or C (OCR
  confidence, structure and text quality with the thresholds behind them), what the grades
  mean, and why a grade can be missing. Every document list can be filtered by grade,
  including "Ohne Bewertung".
- Documents show where they come from (upload folder, Confluence page or mail) and, once
  released, who released them (`source`, `released_by` in the portal API).
- Images from Confluence pages reach the chat: release snapshots carry absolute artifact
  URLs (`GET /api/v1/portal/releases/{id}/artifacts/{filename}`), Weave-Runtime lists them
  per source, Weave-API proxies them for Weave-Chat (`INGEST_SERVICE_TOKEN`, the same value
  as `WEAVE_KNOWLEDGE_INGEST_API_TOKEN`), and the chat renders them under the answer.
- Form fields keep their labels. Where the pipeline does not recognise a form section as a
  table, its fields decay into one-word paragraphs and label and value come apart —
  `Nachname:` / `Vorname:` / `Peter` / `Anschrift:`, in which nothing can tell you whose
  name Peter is. Six of nine sample documents were affected. Blocks now carry their
  geometry through the renderer, and a label (a text block ending in `:`) is paired with
  the nearest value to its right whose vertical band overlaps it. The guards matter more
  than the rule: a candidate that ends in `:` is never consumed as a value, so two labels
  side by side cannot eat each other; a gap wider than a quarter of the page blocks the
  pairing, so a label cannot reach into the next column; and a value is never taken across
  another label that sits between them, so an empty field cannot steal the next field's
  value. Blocks without geometry keep the old path untouched, and
  `_PAIR_LABEL_VALUE_GEOMETRY` switches the whole thing off
- `checkbox_detect` — a checkbox reader that is deliberately **not** wired into the
  pipeline. Of eleven verifiable ticked boxes the pipeline currently recognises one, and
  the layout model has no checkbox class at all, so the boxes would have to come from the
  page image. Measured on three pages, the obvious approach does not hold: fill ratio does
  not separate ticked from empty (0.265–0.335 against 0.31–0.51, almost fully overlapping)
  because the ink of a cross merges with the box outline into a single contour, and letter
  shapes, letterhead logos and stamp areas produce more square candidates per page (15–135)
  than there are real boxes (7–14). The module keeps a pure, testable core and imports
  cv2/numpy/pypdfium2 lazily; a heuristic that ticks the wrong box in production would be
  worse than today's silence. A workable version needs template matching against the
  printed outline or a small trained model
- Filled-in forms survive the trip to Markdown. PaddleOCR-VL classifies a form field's
  preprinted rule lines as a formula and emits LaTeX where a value belongs, so
  `Buchungsdatum:` arrived as `$$ \begin{array}{c}\underline{02}\quad\underline{082}…`.
  A new `form_latex` service flattens that back to plain text behind three gates — a hard
  veto on real mathematics (`^`, `\sum`, `\partial`, any `\begin{}` but `array`), a macro
  whitelist, and a positive form-field signal — plus a safety net that keeps the original
  whenever the result would still carry a backslash. Measured on 52 real LaTeX lines from
  nine scanned insurance forms: 51 flattened, the one holdout deliberate (a `\frac` chain
  with no form vocabulary). Genuine formulas pass through untouched. Checkbox glyphs are
  unified in the same pass: five codepoints for two states (`□ ☐ ☒ ☑ ⊠`, and `$\checkmark$`)
  become `[x]` / `[ ]`, so retrieval on "ticked" is possible at all — `○` is deliberately
  excluded, it shows up as a digit artefact, not a box
- Field validation that reports rather than repairs: a new `field_validation` service checks
  IBANs (mod-97, country code, length), ICD-10 shape, and date plausibility, and counts
  orphan labels. It never rewrites a value — a type rule that "fixes" a field tears apart
  correctly paired ones. Findings reach the quality gate as `signals.field_validation`
  plus a top-level `issues` list, so a document that reads cleanly but carries an invalid
  IBAN says so instead of passing silently. In the nine-document sample this flags seven
  of eight IBANs, a month `14`, a month `082`, and a cancellation dated before its booking
- The job JSON export carries `processing.structure` and `processing.converter`. The block
  labels and counts were already collected and then dropped at the API boundary, which made
  every diagnosis on a finished job guesswork. `structure` now also reports `bbox_coverage`
  — how many blocks carry usable geometry and under which key names — which is what tells
  you whether a geometric label/value pairing is buildable at all. Measured against
  PaddleOCR-VL 1.6: all 115 blocks of a six-page form carry both `block_bbox` and
  `block_polygon_points`
- The RAG frontmatter carries `original_filename` alongside `source`. `source` is the UUID
  the file has on disk, which is useless as a citation target
- Outbound webhooks for automation (n8n and friends): every user can register webhook
  connections under Connections › Webhooks — URL, optional signing secret (stored encrypted,
  never displayed; deliveries then carry an `X-PaddleDoc-Signature` HMAC-SHA256 header), and
  the events the connection accepts (job finished, job failed, import run finished).
  Delivery is strictly per-task opt-in: the File Task wizard's profile step and the
  Confluence import wizard's options both grew an optional "Send result to webhook"
  selection, and only a task configured that way ever sends — a connection that merely
  subscribes to an event receives nothing. The worker delivers automatically with retries
  and a visible delivery history, finished jobs can also be sent manually from the jobs
  table or detail page, and payloads carry the job metadata plus the full markdown so a
  flow can process it without calling back. Deliveries run through the SSRF guard;
  private-network targets are allowed via `WEBHOOK_PRIVATE_HOST_ALLOWLIST` (wired through
  compose and the Helm chart, both backend and worker)
- Confluence imports are diagnosable: every failed API request is logged (path, HTTP status,
  server kind, and Confluence's own error message) with plain-language readings of the
  common cases — including Data Center's habit of answering 404 for pages you lack
  permission to see — and import runs log start/finish summaries, per-page and
  children-listing failures with context, and cap events, all visible in the admin Logs tab
  and the run's error list. Personal spaces (`~` keys) get an explicit hint

### Changed
- The managed n8n bot timeout can now be set up to 14400 seconds (4 hours) to
  accommodate long-running streaming agent flows; the field is documented as an idle
  timeout between response chunks, not a total run cap.
- Bundled Redis in Compose (and in Helm when `redis.bundled.persistence.enabled`) runs with
  AOF (`appendonly yes`, `appendfsync everysec`). **Existing instances must enable AOF online
  first** (`CONFIG SET appendonly yes` + `BGREWRITEAOF`) before restarting with the new
  command, otherwise Redis starts from an empty AOF and drops the RDB dataset — see
  deploy/README.md (AV-02).
- "Mit anderem Profil neu verarbeiten" is now "Erneut prüfen".
- Saving a manually edited markdown recomputes the quality gate against the edited text
  instead of keeping the grade of the original extraction.
- The OpenWebUI push honours the quality gate. A job graded `block` was previously uploaded
  into the knowledge collection anyway, so the grade had no consequence whatsoever — every
  document in the nine-document sample landed in the vector index despite grading C. A job
  without a gate result (older jobs, fallback paths) still passes: absence is not failure
- `PaddleOCRVL.predict` is called with `format_block_content=True`, so title blocks arrive
  with the heading level the pipeline itself assigns (`#` document title, `##`/`###`
  sections) instead of bare text that got flattened to a uniform `##` — untuned output had
  105 `##` and not a single `#`, leaving hierarchical chunking exactly one level to work
  with. `_render_heading` keeps an engine-supplied level and only stamps its own when the
  content has none, so the PP-StructureV3 profiles are unaffected. The call site documents
  the eight parameters that are deliberately *not* set and why, measured across nine
  parameter sets on one input: `temperature`/`top_p` change nothing (this pipeline already
  decodes greedily), `markdown_ignore_labels` only shapes PaddleOCR's own markdown rendering
  which this module never consumes, and none of them reduce the number of LaTeX-carrying
  blocks
- Repeated headers, footers and page numbers appear once instead of on every page. Measured
  across the nine documents, boilerplate made up 18.4 % of all non-empty lines. The
  digit-normalisation that makes "Seite 2 von 6" and "Seite 3 von 6" compare equal is
  applied to header/footer/number labels only — on ordinary text it would collapse real
  numeric values. `_DEDUPLICATE_REPEATED_BOILERPLATE` switches it off
- `figure`/`image` blocks keep their recognised content instead of collapsing to a bare
  `*[Figure on page N]*` placeholder. In a filled-in form those regions hold signatures and
  handwriting
- **Breaking (compose file names).** One standard deployment for every platform:
  `docker-compose.nas.yml` became `docker-compose.yml`, so Windows, macOS, Linux and NAS
  hosts all start with a plain `docker compose up -d`. The old name described the file's
  origin, not its audience — it was always the deployment everyone should use. The
  local-build file that held the `docker-compose.yml` name is now `docker-compose.dev.yml`
  and runs under its own compose project name, so a contributor's trust-auth Postgres can
  no longer end up sharing a volume with a real installation.
- **Breaking (data location).** The standard file keeps Postgres, Redis, document storage
  and the PaddleOCR model cache in Docker-managed volumes instead of bind-mounting
  `./nas-data/`. That directory only ever existed on Windows and macOS because a compose
  file demanded it, and it forced a `chown -R 1000:1000` on Linux hosts. Named volumes
  need neither. To keep data on a specific share or disk, the new
  `docker-compose.nas.example.yml` overlay redirects all four volumes to host paths and
  changes nothing else. Migration steps for existing installations are in the README under
  *Upgrading an existing installation*.

### Fixed
- Indexing under load (incident 2026-09-22): a burst of releases drove 14 parallel
  embedding requests into the embeddings pod, which was OOM-killed; Knowledge retried
  only three times within seconds and marked the documents "Indizierung fehlgeschlagen"
  for good. Now the embeddings service processes at most `EMBEDDINGS_MAX_CONCURRENT_REQUESTS`
  (default 1) encodes at a time and answers `503 Retry-After` instead of growing without
  bound; Knowledge treats timeouts, disconnects, 5xx and busy answers as transient and
  schedules retries at 30 s / 2 min / 10 min / 30 min / 60 min (up to
  `EMBEDDING_MAX_ATTEMPTS`, default 6) that survive pod restarts (re-driven by the periodic
  sync tick and once at worker start); the knowledge worker runs with concurrency 2 by
  default instead of one process per CPU.
- Self-healing (review 2026-09-18): a periodic tick (publications, Confluence refresh,
  session cleanup) whose Redis lock expired or vanished re-elects itself instead of ending
  its chain, and the next-tick enqueue is retried before giving up (SH-01). Worker startup
  no longer resets OCR jobs that are still genuinely running (staleness gated on the hard
  time limit, SH-02) and re-queues attachment jobs stranded as PENDING under an already
  finished import; the finalize backstop survives a broker error per child (SH-04).
- Indexing status compared the pre-rewrite digest with what Knowledge downloaded, so every
  released document with an image showed as "abweichend" although it was indexed (ST-01).
- Ingest exposes `GET /api/v1/ready` (database + broker) separately from the no-I/O
  `/api/v1/health`; Helm readiness and the Compose healthcheck use it (AV-03). The Compose
  Redis healthcheck now authenticates and requires `PONG` (AV-04).
- `PUT /jobs/{id}/save` mutated the job's `processing_info` in place before reassigning it,
  so SQLAlchemy saw no change and silently dropped the editor/version metadata.
- Tables no longer lose their first row to the header. `_html_table_to_markdown` promoted
  `rows[0]` unconditionally, so in a form the first label/value pair became the column
  heading and its value left the data — six of twenty-five tables in the sample corpus were
  affected, `Nachname: | Cicekli` among them. A first row is now treated as a header only
  when it uses `<th>` or the rows below it mark the same columns as options; otherwise an
  empty header line is emitted and every row stays data. Alongside it: the two literal
  characters `\n`, which PaddleOCR-VL sometimes puts inside a cell and which break a GFM
  row, become `<br>` (39 occurrences in the corpus); `|` inside cell text is escaped
  instead of splitting the column; `colspan` is expanded into blank cells so a spanning
  cell no longer shifts every column after it out of alignment
- A table the renderer could not parse leaked its raw `<table>` markup into the generated
  Markdown. `_html_table_to_markdown` returned `''` for zero parseable rows and the caller
  then fell through to a branch that emitted the untouched HTML
- The quality gate's `ocr_confidence` was a measurement artefact. `_collect_numeric_values`
  harvested every numeric leaf whose *ancestor* key contained a hint as a substring —
  `conf` matches `preprocessor_config` — and silently divided anything in (1,100] by 100,
  turning a count of `8` into a "confidence" of 0.08. The collector now matches exact key
  names without inheriting context, and the score is `None` rather than `0.0` when the
  engine supplies no confidences at all, so the weight is renormalised instead of dragging
  the grade down. This was deterministic, not occasional: the `openai_vision` path, the
  pypdf fallback and the `.eml` path could never score above 0.5 and therefore always
  graded C, whatever the actual output looked like
- `structure_quality` accounts for the share of formula blocks, which previously left it at
  0.888–0.939 on documents whose form fields had been destroyed
- The noise metric no longer mistakes German for gibberish: `[A-Za-z0-9']+` split "für"
  into `f` + `r`, and any digit run of six or more counted as noise — birth dates and policy
  numbers included
- The generated Markdown no longer opens with a doubled `---` after the frontmatter
- The frontend no longer blocks its own API calls. `PADDLEDOC_PUBLIC_API_URL` is unset by
  default in compose, and the CSP then left `connect-src` at `'self'` while the client still
  called `<page hostname>:8000` — the browser refused every request before sending it, so a
  fresh install could not even reach `/setup`. The CSP now derives the same fallback origin
  from the request host, making the variable optional; Helm is unaffected (its chart always
  sets `frontend.apiUrl`)
- `scripts/init-env.sh` no longer keeps the placeholder secrets from `.env.example`. It only
  checked whether a key was present, so a `.env` copied from the example kept the published
  `SECRET_KEY` and `REDIS_PASSWORD` and the script still reported success. A value identical
  to the one in `.env.example` now counts as missing and is regenerated
- `.env.*` is gitignored (`.env.example` excepted): `.env.bak` and friends carry real secrets
- Postgres and Redis no longer restart-loop on startup. Both official images enter their
  entrypoint as root, `chown`/`chmod` their data directory and only then drop to uid 999
  via `gosu`/`setpriv`; the blanket `cap_drop: ALL` added in the security audit removed
  `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID` and `SETUID`, so all of that failed with
  `EPERM` (`chown: changing ownership of '.': Operation not permitted`), the entrypoint
  aborted and `restart: always` looped it — taking the backend (unhealthy) and worker
  (never started) down with it. Both services now add back exactly those five capabilities,
  keeping the other nine of Docker's defaults dropped. The Helm chart is unaffected: it
  pairs `capabilities.drop: [ALL]` with `runAsUser: 999`, so its containers never enter
  the entrypoint's root branch at all
- Pasted Confluence Server/Data-Center page links now work as import scope:
  `/display/SPACE/Page+Title` URLs (umlauts, personal spaces included) are resolved to the
  page id at creation time via the source's API, with a clear message when resolution fails —
  previously only bare page ids and Cloud-style URLs were accepted. A page link pasted into
  the *space* scope field is rejected instead of silently importing the whole space

## [1.3.3] - 2026-08-22

### Added
- Job lists and job details name their owner: every job row carries `owner` ({id, username},
  batch-loaded in one query; legacy pre-auth jobs show none) — the foundation for the
  personal home dashboard and the "by <username>" attribution on the Processing work center
- VL connections power normal processing, not just benchmarks: every enabled connection
  now appears as a selectable profile (`VL: <name>`) in the File Task wizard, the
  re-run-with-profile dialog, mail-API ingestion, and Confluence attachment OCR. Selecting
  one stores the same settings shape benchmark variants use, so the worker path — including
  key decryption strictly inside the worker and the clean failure when a connection was
  removed — is shared and unchanged. Previously the "OpenAI-compatible Vision API" profile
  read credentials from environment variables only, so a VL connection that worked in a
  benchmark silently had no effect on normal uploads. The jobs table shows such jobs by
  their connection name; the deployment default profile deliberately stays restricted to
  the static OCR profiles
- Confluence imports carry their logical location: every imported page's frontmatter now
  records `space`, `confluence_path` (the ancestor titles down to its parent), `parent_title`,
  and `depth`, and a `> Confluence: A › B › C` breadcrumb line sits at the top of the body so
  RAG chunking keeps the context beyond the first chunk. The path comes from the crawl tree
  itself (plus one `ancestors` API call for the import root), not from parsing rendered
  table-of-contents macros — deterministic on every re-import, and auto-refresh resolves it
  per changed page the same way, best effort. Pages that are essentially link lists (children/
  TOC macros) are flagged `is_navigation: true`, parents get `children_titles` stamped in the
  end-of-run pass that already rewrites cross-page links, and an opt-in **Use hierarchy as
  tags** toggle on the import wizard turns breadcrumb parts into job tags so the jobs list
  can filter by section
- Sign-in events show up in the admin Logs tab: OIDC logins (with a claim diagnostic —
  which of email/preferred_username/upn/unique_name the ID token carried and whether the
  userinfo endpoint had to be queried), account provisioning, username/email syncs and
  skipped collisions, plus local sign-ins, failures, and lockouts, all as `backend` rows.
  Messages never contain tokens, passwords, or full subject identifiers
- Jobs can be re-run with a different OCR profile: `POST /api/v1/jobs/{id}/restart` now
  accepts an optional `{"profile_id": ...}` body (validated against the profile registry,
  persisted as previous/requested/effective profile like the existing lower-profile retry),
  and both the jobs table and the job detail page grew a "Re-run with profile…" dialog for
  finished and failed jobs. Confluence-imported pages stay excluded, as with Restart
- Confluence import runs are re-runnable with edits: the run detail API now exposes
  `source_id` and the stored options snapshot, and an "Edit & run again" action on the
  imports list and run detail opens the import wizard prefilled with that run's connection,
  scope, and options (`/imports/new?from=<run>`) — starting it creates a new run, so history
  and page-version chaining stay intact
- The markdown editor is reachable from the jobs table: an Edit action per finished job
  opens the job detail page straight in edit mode (`?edit=1`), and the detail page's
  toolbar gained an "Edit markdown" button that jumps to the editor
- Identity providers have a "Use email as username" switch (for IdPs like Microsoft Entra
  whose `preferred_username` is a UPN): when enabled, the claimed email becomes the
  account's username at provisioning, and existing accounts are renamed on their next
  login — skipped safely when another account already holds that name or the IdP sent no
  real email claim (migration 0012_provider_email_username; its revision id is deliberately
  ≤ 32 chars — see Fixed below)
- The Processing page is now an overview: per-user stat tiles (running/finished/failed,
  pages processed), a breakdown by job type (single, multiple files, Confluence import,
  mail), and the most recent jobs — the upload wizard moved to its own **File Task** entry
  under Processing in the sidebar (`/processing/new`)
- PaddleDoc has an app icon: two crossed paddles behind a document page on the emerald
  tile — served as SVG favicon and apple-touch-icon, used as the brand mark in the
  sidebar and on the login/setup pages (shared `PaddleDocLogo` component), and shown
  in the README header
- **Connections** is a new top-level page (`/connections`) where every user configures the
  external systems their account talks to, in three tabs: Confluence (create, test, rename,
  delete import sources and their auto-refresh interval — moved out of the collapsible
  section on the imports page), OpenWebUI (the full connection CRUD and recent-push history
  that used to live at `/openwebui`, which now redirects here), and VL connections. VL stays
  an admin-managed, deployment-wide resource: administrators get the same CRUD panel as in
  the admin area, everyone else a read-only list of the enabled models so they can see what a
  benchmark can run against

### Changed
- Creating work is one centered gesture everywhere: Home, Processing, and Imports show the
  pair **New File Task** + **New import** together, centered under the page header in a soft
  emerald style — no more lone primary button tucked into the top corner, and the empty
  states offer the same pair
- Home and Processing now have distinct jobs: Home is a personal overview — "Welcome back",
  quick actions, a **Needs attention** section (failed jobs, your own first, with a counter),
  **Your recent jobs**, and a slim one-line stats summary instead of the four big tiles —
  while Processing is the team's work center with the full stat tiles, a type distribution
  bar plus four clickable type cards that jump to the jobs list pre-filtered
  (`/jobs?type=…`, shown there as a clearable filter chip), and recent jobs attributed to
  their owner
- The File Task wizard's Continue is context-aware: disabled with a visible reason until the
  step is valid (step 3 needs a chosen file or at least one uploaded collection file), the
  active step carries a ring and emphasized label on top of the existing checkmarks, and
  step-bound errors appear right under the element they concern instead of only in a global
  banner
- Mail reads like an inbox now: one prominent search bar (Enter applies), sender, subject
  and parts summary on the left with date and status on the right, the whole row linking to
  the message, and the remaining filters tucked behind a Filters toggle
- A UI polish pass across the whole app: the home dashboard leads with "what do I do now"
  (New File Task, stats with errors surfaced, five most recent jobs) and demotes the system
  readout to a compact strip with expandable details; the File Task wizard became a real
  four-step flow (Metadata → Profile → Upload → Review & Start) with a persistent, keyboard-
  operable stepper — a single file now uploads when you hit Start, not when you pick it; the
  jobs list gained All/Running/Completed/Failed filter chips with counts; the sidebar groups
  entries under Workspace and Analyze & connect, moves Mail API out of Processing as its own
  input channel, renames Confluence Import to Imports, marks Admin as privileged, and
  strengthens the active state; Connections separates External services from AI models (the
  VL tab is now "VL Models"); benchmark results compare side by side with Best result and
  Fastest badges; and throughout: one primary action per screen, a consistent type scale,
  lighter cards, empty states that say what to do next, aria-current/aria-controls/aria-live
  wiring, and arrow-key tab navigation
- The File Task wizard sheds its email, tags, and password fields; folder creation
  (folder + subfolder) moved into an "Add folder" dialog. The department field remains for
  multi-file batches
- The jobs table breathes again: real column gaps and no-wrap cells (profile, pages, and
  quality no longer run together into one string) and a wider page container. The New Task
  button left the Jobs page — starting tasks lives in the sidebar now
- The sidebar is now two levels deep: Processing carries Jobs, API Mail Extraction (the
  former Mail entry) and Confluence Import (which previously had no navigation entry at all)
  as a collapsible submenu, and Benchmark is named **VL Benchmark** to say what it compares —
  the same document run through several vision-language models
- Paddle runtime settings (default OCR profile, timeout) moved from the top of the Processing
  page into a **Paddle** tab in the admin area, where they belong: `PUT /api/v1/paddle/settings`
  has always required an admin, so non-admin users were shown a form that failed with 403 on
  save. The Processing page still reads the deployment default to preselect a profile
- Confluence importing has exactly one entry point: the wizard's "Import from Confluence"
  tile is gone, and everything import-related lives under Processing > Confluence Import.
  The File Task wizard keeps two equally sized tiles, Single file and Multiple files
- The jobs table got denser and calmer: every row action is an icon button with a hover
  tooltip (download, restart, retry lower, re-run with profile, edit, push, delete), the
  Created column is gone (the timestamp lives in the filename's hover tooltip; sorting
  still defaults to newest first), and Used Profile shows compact codes like `ocr6m+v3`
  with the full profile name on hover. The freed width goes to the document column
- One naming scheme throughout: the processed items are **Jobs** everywhere (the jobs page
  was still headlined "Tasks"), and **File Task** is deliberately the only "task" — the flow
  that creates jobs from uploads. Alongside, the jobs table dropped its never-rendered
  title/description/compact/hideHeader props and dead password state, and the orphaned
  documents-center component was deleted — the frontend lints with zero warnings again
- The home dashboard dropped the "Document Magic" marketing hero and its Tasks shortcut —
  navigation runs through the sidebar. The live service readout it contained (pipeline state,
  Paddle service, queue depth, containers, worker nodes, GPU/CPU runtime) survives as a
  standalone **System status** card, including its honest degradation to last-known values
  when the backend health check fails

### Fixed
- Migration 0012 crash-looped every PostgreSQL deployment: its original revision id
  (`0012_provider_use_email_as_username`, 35 chars) exceeded Alembic's
  `alembic_version.version_num` VARCHAR(32), so the final version UPDATE aborted the whole
  transactional-DDL upgrade — the backend died before serving a request. SQLite, which the
  test suite runs on, silently ignores varchar limits, so 466 tests stayed green. The
  revision is renamed to `0012_provider_email_username` (28 chars) and a guard test now
  fails the suite if any revision id in the chain exceeds 32 chars
- Entra sign-ins no longer provision garbage accounts (username = raw `sub`, email =
  `sub@entra.oidc.invalid`): the email is now resolved from `email`, `upn`, `unique_name`,
  or `preferred_username` (values must look like an address; `DOMAIN\user` forms are
  rejected), and when the ID token carries none of them the userinfo endpoint is queried
  with the access token — best effort, a failure never blocks the login. Existing accounts
  self-heal on their next sign-in: a genuinely resolved email replaces a stored synthetic
  one (guarded against collisions; account matching stays strictly `(provider, sub)`), and
  the "Use email as username" sync then picks it up
- Uploading files that already exist as identical versions during a multi-file batch
  looked like nothing happened: the "N unchanged file(s) skipped" notice (and the upload
  progress panel) rendered only on the wizard's last step, while collection uploads happen
  on step 2. The feedback now shows on every step, in a visible notice box
- Every page of every Confluence import failed on PostgreSQL with
  `ForeignKeyViolation: import_page_states_job_id_fkey`. `ImportPageState` carries the raw
  `jobs.id` foreign key but no `relationship()` to `Job`, so SQLAlchemy's unit of work saw no
  ordering between the two mappers and wrote `import_page_states` *before* the `jobs` INSERT
  of the very job the row points at. The importer now flushes the job row before the
  page-state upsert. It stayed invisible because SQLite ignores foreign keys unless
  `PRAGMA foreign_keys=ON` is set per connection, so the test suite stored the dangling
  reference without complaint -- the suite now pins that pragma, matching PostgreSQL, and
  `import_page_states.job_id` was the only FK column in the schema lacking a relationship
- The API token form under Settings put its two inputs on different baselines: the
  "Expires in (days)" field carried a `hint`, which `Field` renders as an extra block below
  the input and which the row's `items-end` alignment then pushed the input up against. The
  optional-ness now lives in the placeholder
- `VL_PRIVATE_HOST_ALLOWLIST` was documented in `.env.example` but never passed to the
  containers: neither compose file forwarded it and the Helm chart had no value for it, so a
  self-hosted vLLM/Ollama/LiteLLM on a private address could not be reached at all. Both
  compose files now forward it to backend and worker, and the chart exposes
  `vl.privateHostAllowlist` on both deployments (the test probe runs in the backend, the OCR
  call in the worker)
- The SSRF fetcher's "resolves to a blocked address" rejection now says what to do about it.
  A private-address target that is perfectly reachable from inside the pod is still refused
  by design, and the old message gave no hint that a per-host allowlist exists — it read like
  a bug rather than a policy. Firewall docs gained a section on the same point

## [1.3.1] - 2026-08-15

### Changed
- Processing and Mail are now cleanly separated by intent: the Processing page handles
  every manual upload — including `.eml`, which joins the normal file picker and produces
  one regular job whose markdown contains the rendered mail body plus each attachment as
  its own section (converted with the selected OCR profile), with the standard frontmatter,
  folder/tags/password settings, and content-hash versioning like any other document. The
  Mail page now exclusively shows messages ingested programmatically via
  `POST /api/v1/mail/messages` (list locked to `source=api`); its manual upload zone moved
  to Processing. API ingestion keeps its own `profile_id` parameter (falls back to the
  configured default profile), and mail messages default to `source=api`

## [1.3.0] - 2026-08-15

### Added
- Universal mail ingestion: `POST /api/v1/mail/messages` accepts a raw RFC-822 email
  (`Content-Type: message/rfc822`, or `multipart/form-data` with a single `file` part for
  `curl -F` / n8n form mode) from any client — SMTP gateway, n8n workflow, a script — reading
  the body with a streaming, size-capped reader (413 once `MAX_MAIL_MESSAGE_BYTES`, default
  100 MiB, is exceeded) so nothing buffers unboundedly. The message is parsed server-side with
  Python's stdlib `email` package via a deterministic depth-first MIME-tree walk (not
  `iter_attachments()`, which loses content inside `multipart/signed`): S/MIME-signed mail,
  nested containers, inline `Content-ID` images, and forwarded `message/rfc822` attachments are
  all classified correctly, and an unsupported or oversized part is recorded as skipped without
  failing the whole request. The body renders straight to Markdown (no OCR) via the existing
  Confluence markdownify pipeline; every supported attachment becomes an ordinary job and runs
  through the standard OCR pipeline like any upload. Identity is `sha256(raw bytes)`: replaying
  already-seen bytes returns the existing message instead of reprocessing it (200,
  `replayed: true`) and re-dispatches any of its attachment jobs still stuck PENDING from a
  crashed request — the mechanism that makes sender-side retry loops (gateway outbox, n8n
  retry-on-fail) safe. Full retrieval API for downstream consumers (n8n, Bedrock AgentCore, RAG
  ingestors): list/detail with filters (`q`, `message_id`, `sha256`, `source`, date range), body
  as plain text, the original `.eml` and any individual part as a download, and
  `GET .../export.json` (schema `paddledoc.mail-export/1`) bundling the envelope, body markdown,
  and every attachment's OCR markdown in one call for poll-until-`complete` consumers. `DELETE`
  removes a message, optionally cascading to its attachment jobs. See
  [docs/integrations/mail-ingestion.md](../../docs/integrations/mail-ingestion.md)
- Mail UI: a first-class **Mail** section (`/mail`, sidebar entry) with a filterable, paginated
  message list showing an aggregate status derived from each message's attachment jobs, and a
  message detail page (`/mail/{id}`) with the envelope, rendered body, a parts table linking
  every processed attachment to its job, and downloads for the raw `.eml` and individual parts.
  The detail page polls every 2.5s while any attachment job is still PENDING/RUNNING. Attachment
  jobs carry a "from mail" badge linking back to their source message on the job list and job
  detail pages
- Manual `.eml` upload on `/mail`: a drag-and-drop zone plus file picker uploads one or more
  `.eml` files sequentially against the ingest endpoint, with per-file progress and a result
  list (ingested / already ingested / failed, per file — one bad file never aborts the rest of
  the batch); uploading a single file that ingests successfully navigates straight to its
  detail page. Also reachable from the Processing page's step-1 source picker

### Changed
- Uploaded-file version chaining (matching filename -> next `document_version`) now excludes
  mail-attachment jobs — an attachment named e.g. `invoice.pdf` arriving by mail from an
  unrelated sender no longer gets chained into an unrelated document's version history. Mail
  attachment jobs still appear normally everywhere else (stats, folders, `/markdown-files`)

### Fixed
- `_attach_tags` could create a duplicate `Tag` row (surfacing only as a misleading commit-time
  `IntegrityError`) when called more than once for the same brand-new tag name inside a single
  uncommitted transaction — exactly what mail ingestion now does once per attachment job. A
  missing `db.flush()` after inserting a new tag meant a second call's lookup couldn't see the
  first call's still-pending insert

## [1.2.1] - 2026-08-13

### Added
- VL benchmark: admins manage multiple vision-language connections (OpenAI-compatible
  endpoint, model, write-only encrypted API key, per-connection system prompt, test button)
  in a new admin tab; users benchmark a document against up to 6 VL connections plus
  optionally one OCR profile (2-7 variants) on the new Benchmark page and get a comparison
  report — duration, pages, output size, quality grade, fallback/error per variant — with
  per-variant markdown preview and JSON export. Benchmark variants are processed as regular
  jobs but stay out of the jobs list, stats, folders, and document versioning (#60)
- Document versioning via content hash: every upload stores a SHA-256 of the file; uploading
  a same-named file visible to the same team creates version N+1 linked to its predecessor,
  byte-identical re-uploads are rejected with a pointer to the existing version instead of
  being processed twice. Job detail shows the version history (who uploaded which version
  when), the job list marks re-versioned documents with a version badge (#60)
- JSON result export: `GET /api/v1/jobs/{id}/export.json` (same per-job password gate as the
  markdown download) bundles document metadata (filename, hash, version, tags), uploader and
  team, processing details (profile, engine, pages, quality gate) and the full markdown;
  "Download JSON" button on the job detail page (#60)
- Personal API tokens: users create bearer tokens (shown exactly once, stored hashed,
  optional expiry) on the new Settings page and use them via `Authorization: Bearer` for
  programmatic access to the full API — no session cookie required (#60)

- Worker logs in the admin console: Celery workers mirror their log output into a new
  `worker_log_entries` Postgres table (portable — no docker.sock; identical under Compose
  and Helm/EKS), exposed via the admin-only endpoint `GET /api/v1/auth/admin/worker-logs`
  with level/worker/text/time filters and pagination, and a terminal-style "Logs" tab at
  Admin → Logs with auto-refresh, expandable tracebacks, and "load older" paging (#57)
- New worker tunables `WORKER_LOG_CAPTURE_LEVEL` (default `INFO`, genuinely independent of
  the worker `--loglevel` — console verbosity is unaffected) and
  `WORKER_LOG_RETENTION_MAX_ROWS` (default 20000), in compose env and Helm values (#57)

### Changed
- Result markdown frontmatter is now proper YAML (`yaml.safe_dump`) and carries
  `job_id`, `document_version`, `content_sha256`, `previous_job_id`, `uploaded_by`, `team`,
  `tags`, `processed_at` and `engine` in addition to the previous keys; plain-text fallback
  results now get a frontmatter header too (previously none) (#60)
- The sidebar is now a permanently visible rail on desktop viewports (≥1024px); small
  screens keep the burger-toggled drawer (#57)
- Snappier navigation: a dependency-free stale-while-revalidate cache renders Home, Tasks,
  and Processing instantly from cached data and refreshes in the background; polling is
  adaptive (fast only while jobs are pending/running) and pauses while the tab is hidden;
  the job detail page lazy-loads the markdown renderer and shows loading skeletons instead
  of blank states (#57)
- The dashboard degrades honestly when the backend becomes unreachable: service status,
  stats, and job state are marked as "last known" instead of continuing to display the
  pre-outage values as current (#57)

### Fixed
- The delete-confirmation modal could render beneath the (now permanent) sidebar on desktop (#57)
- Filter "Reset" buttons (document list, admin logs) fetched with the pre-reset filter
  values due to a stale closure, leaving the list filtered while the inputs showed cleared (#57)

## [1.2.0] - 2026-08-05

### Added
- Confluence → Markdown import: managed sources, chunked crawler runs with live progress,
  import wizard, rendered markdown view, and optional attachment OCR (#53, #54)
- OCR fallback visibility: when a job silently degrades to plain-text extraction (no OCR
  ran — e.g. the worker cannot download model weights), the job detail page now shows a
  warning banner with the real failure reason and the document list marks the job instead
  of displaying a profile that never ran (#55)
- Helm: PVC-backed worker model cache (`worker.modelCache.persistence.*`) so model weights
  survive pod restarts, `worker.extraEnv` for proxy/model-source configuration behind
  restricted egress, and `worker.updateStrategy` (#55)
- Firewall connection matrix per component in `docs/firewall-requirements.md` (#55)

### Changed
- Dashboard links consolidated into a single "Tasks" entry; the tasks page gains a
  "New Task" button that opens the upload flow (#55)
- Worker Deployment defaults to `strategy: Recreate` when the model-cache PVC has no
  ReadWriteMany access mode, so image upgrades cannot deadlock on the volume attachment (#55)

### Fixed
- `ppocrv6_small` profiles referenced model names that exist in no PaddleOCR release and
  always failed into the plain-text fallback; corrected to `PP-OCRv6_small_det`/`_rec` (#55)
- Docker Compose: the worker now waits for the backend healthcheck (i.e. completed Alembic
  migrations) before starting — fixes the `column jobs.owner_id does not exist` race on
  stack boot after the v1.1.0 upgrade (#55)

## [1.1.0] - 2026-08-04

### Added
- User accounts with authentication: every page and API endpoint now requires a login
- First-run `/setup` flow that bootstraps the initial admin account
- Local username/password login (rate-limited, no account enumeration)
- Runtime-configurable OIDC SSO (Keycloak, Microsoft Entra ID): providers are managed,
  tested, and enabled in the admin UI without redeploying; client secrets stored encrypted
- Admin console at `/admin`: users, teams, and identity providers
- Per-user data visibility; teams share access to all team jobs; pre-existing jobs stay
  admin-only until assigned via "Assign ownerless jobs"
- DB-backed httpOnly sessions (7-day sliding expiry, 30-day cap)

### Changed
- `SECRET_KEY` is now required (compose env var; Helm `auth.secretKey.*` — the chart fails
  to render without it). Set it once and never rotate it casually: rotation invalidates all
  sessions and makes stored OIDC client secrets unreadable
- Redis now requires a password (`REDIS_PASSWORD` / Helm `redis.auth.*`)
- `CORS_ORIGINS` must list concrete frontend origins (credentialed cookies; no wildcard)
- `PUBLIC_API_URL` must point at the externally reachable backend URL for OIDC redirects

### Security
- SSRF-safe OIDC discovery/token fetching, CSRF origin guard, trusted-proxy handling for
  `X-Forwarded-*`, Celery task time limits

## [0.1.0] - 2026-06-17

### Added
- Initial release of PaddleDoc
- Document processing with PaddleOCR support
- Web UI for uploading and managing documents
- FastAPI backend with Celery workers for async processing
- Support for PDFs, Office files, and images
- Structured Markdown output generation
- Folder organization and tagging system
- Password protection for sensitive documents
- Job tracking and status monitoring
- Docker and Docker Compose support
- Helm charts for Kubernetes deployment
- Database migrations with Alembic
- Comprehensive API endpoints
- Frontend dashboard with Next.js

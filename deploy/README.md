# Weave Platform Deployment

## Overview

`docker-compose.weave.yml` is the Docker Compose configuration for the full Weave platform: the six core services (Weave-Ingest, Weave-Knowledge, Weave-Retrieval, Weave-Runtime, Weave-Tools, Weave-API), the chat UI, and the two optional CPU model services (Weave-Embeddings, Weave-Reranker). Every variable it reads is declared once in `weave.yaml` at the repo root; `deploy/.env` is generated from it (see "Quick Start") and never edited by hand.

## What's Here

Infrastructure:
- **postgres**: PostgreSQL 16 with pgvector extension. Hosts three databases (`weave_ingest`, `weave_knowledge`, `weave_api`), each owned by its own non-superuser service role, plus the read-only `weave_retrieval_ro` role — see "Database roles" below.
- **redis**: Redis 7 for Celery broker/result backend and caching. Used only by Weave-Ingest (logical DB 0) and Weave-Knowledge (logical DB 1) — see `docs/adr/0001`. None of Weave-Retrieval, Weave-Runtime, Weave-Tools, or Weave-API use Redis.

Services, in the order they depend on each other (see "Startup order" below):
- **weave-ingest-backend** / **weave-ingest-worker** (OCR) / **weave-ingest-worker-io** (imports, webhooks, releases, ticks) / **weave-ingest-frontend**: document ingestion, async extraction, upload UI.
- **weave-knowledge** / **weave-knowledge-worker** / **weave-knowledge-worker-background**: consumes `document.released` events (a release is an immutable, manually approved snapshot -- see `docs/wissensportal.md`), chunks + embeds documents into its own `weave_knowledge` database (pgvector). `document.processed` is only acknowledged (`awaiting_release`) and indexes nothing.
- **weave-retrieval**: hybrid search (pgvector KNN + tsvector ranking, RRF fusion). Owns no schema — reads Weave-Knowledge's `documents`/`chunks`/`collections` tables directly, read-only. This is the one named exception to "no shared tables" (`docs/adr/0004`), documented in full in `docs/adr/0005`.
- **weave-runtime**: chat/agent execution — intent routing, LLM calls, retrieval-augmented answers, optional delegation of a turn to an n8n agent flow.
- **weave-tools-backend**: REST tool surface (`list_collections`, `search`) for delegated-, personal- or technical-identity-scoped callers. `weave-tools-mcp` is the same image running the MCP transport (`app/mcp_server.py`, streamable HTTP at `/mcp`) as its own container/process — enabled by default so an external integration or AI agent can reach Weave-Tools over MCP, not only REST. `weave-tools-frontend` is its chat UI, talking only to Weave-API. Technical identities themselves (issue/rotate/revoke, granted collections, audit log) are administered in Weave-Ingest's admin UI, not here — see `contracts/technical-identities.md`.
- **weave-api**: the unified public gateway — owns its own `users`/`api_tokens`/`conversations` schema, proxies into Weave-Runtime and Weave-Retrieval.
- **weave-embeddings** / **weave-reranker**: optional, self-hosted CPU model services (`services/embeddings`, `services/reranker` in this monorepo) for `intfloat/multilingual-e5-small` embeddings and `Alibaba-NLP/gte-multilingual-reranker-base` reranking (both ONNX on onnxruntime). Started like any other service here, but idle by default — nothing calls them until `EMBEDDING_BASE_URL`/`RERANK_BASE_URL` are pointed at them and `EMBEDDING_PROVIDER`/`RERANK_PROVIDER` are switched away from the `fake`/`none` default. See `docs/betrieb.md` section 7 for the full walkthrough.

## Quick Start

1. Generate `deploy/.env` from `weave.yaml`. You do not write that file by hand — `weave.yaml` in the repo root is the declarative source for every variable the compose file reads, and `render` turns it into `deploy/.env`:
   ```bash
   # Secrets are never stored in weave.yaml — it only names the environment
   # variable each one is read from. Export them however you like (direnv, a
   # password manager, a CI secret store) before rendering; `render` lists
   # every missing required value at once instead of writing a partial file.
   export WEAVE_POSTGRES_PASSWORD=... WEAVE_REDIS_PASSWORD=...   # ... and the rest

   python scripts/weave_config.py render        # writes deploy/.env
   python scripts/weave_config.py check         # re-validates an existing deploy/.env
   ```
   `docs/betrieb.md` section 11 ("Deklarative Konfiguration (`weave.yaml`)") has the full list of secrets to export and explains both subcommands. To change a value later, edit `weave.yaml` (or the exported secret) and re-render — do not edit `deploy/.env` itself.

2. `render` computes each shared value once and mirrors it into every variable that needs it, so those values cannot drift within a generated `.env`. Even so, **read the compose file's "SHARED SECRETS" header comment in `docker-compose.weave.yml`** before you generate tokens: it names which services issue and which verify each shared secret, and what the silent 401/503 at a service boundary looks like when one of them does drift. "Environment variables" below remains the per-variable reference for what each value means.

3. Start the stack:
   ```bash
   docker compose -f deploy/docker-compose.weave.yml up -d
   ```
   Compose resolves the `depends_on: ... condition: service_healthy` graph on its own — you do not need to start services one at a time — but see "Startup order" below for what happens in what sequence and how to watch it.

4. Verify services:
   ```bash
   docker compose -f deploy/docker-compose.weave.yml ps
   ```

5. Check logs:
   ```bash
   docker compose -f deploy/docker-compose.weave.yml logs -f weave-ingest-backend
   ```

## Startup order

`depends_on: condition: service_healthy` encodes this dependency chain, so `docker compose up -d` schedules containers correctly on its own — this section is for understanding what's waiting on what, and for diagnosing a stack that won't come up. Each tier below waits on every service named in the tier(s) above it:

1. `postgres`, `redis`
2. `weave-ingest-backend` (needs postgres + redis)
3. `weave-ingest-worker`, `weave-ingest-worker-io`, `weave-ingest-frontend`, `weave-knowledge` (each needs weave-ingest-backend; weave-knowledge also needs postgres + redis directly)
4. `weave-knowledge-worker` and `weave-knowledge-worker-background` (both need weave-knowledge + redis; the background worker runs re-embedding runs and the knowledge memory build on `weave.knowledge.background`, so they never hold the index slots — start both), `weave-retrieval` (needs weave-knowledge **and** postgres directly — it reads `weave_knowledge`'s tables straight from Postgres, not through Weave-Knowledge's API)
5. `weave-runtime` (needs weave-retrieval)
6. `weave-api` (needs postgres + weave-runtime + weave-retrieval)
7. `weave-tools-backend`, `weave-tools-mcp` (each needs weave-api + weave-retrieval + weave-ingest-backend — the last one for Schritt 5's technical-identity introspection)
8. `weave-tools-frontend` (needs weave-api — it talks only to the gateway, never to weave-tools-backend, weave-tools-mcp or weave-retrieval directly)

Notes:
- `postgres`'s own healthcheck (`pg_isready`) only proves the server accepts connections — the three databases and the service roles come from `postgres-init/01-create-databases.sh` (see "Database initialization"), which runs as part of postgres's *first-ever* startup, before `pg_isready` starts succeeding.
- `weave-knowledge`'s healthcheck round-trips its own `/health`, which does **not** touch the database (see that service's `app/main.py`) — a healthy `weave-knowledge` proves the process is up, not that Alembic already created `documents`/`chunks`. In practice this is fine because Alembic runs synchronously in `entrypoint.sh` *before* uvicorn starts serving, so "healthy" already implies "migrated". `weave-retrieval`'s own `/health` **does** run a real `SELECT 1` against `weave_knowledge`, so it will report unhealthy (not just slow) if the read-only role or the tables aren't there yet.
- `weave-runtime` has no database at all — its healthcheck only proves the process answers HTTP.

## Verifying the chain end-to-end

Once `docker compose ps` shows every service `healthy`:

1. **Each service's own health:**
   ```bash
   curl -sf http://localhost:8000/api/v1/health   # weave-ingest-backend
   curl -sf http://localhost:8004/health          # weave-api (SELECT 1 against weave_api)
   curl -s 'http://localhost:8004/health?deep=1'  # weave-api: can it search, do embeddings/reranker answer? 503 if no search is possible; not for probes
   # Internal services publish no host port; each one answers from inside its own container
   # (the images have Python, not curl):
   get() { docker compose -f deploy/docker-compose.weave.yml exec "$1" python -c "import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).read().decode())" http://localhost:8000/health; }
   get weave-knowledge; get weave-retrieval; get weave-runtime; get weave-tools-backend
   ```
   Any non-2xx here means that service itself is broken, before you even get to cross-service auth.

2. **The shared-secret chain (the failure mode that looks confusing):** if every `/health` above is green but a real request through the stack still 401s/503s, it's almost always one of the shared secrets drifting between services — see the compose file's "SHARED SECRETS" header comment for exactly which pair to compare. A quick way to check for drift without printing secrets to a terminal:
   ```bash
   # Same value everywhere? (prints only whether they match, not the value)
   for svc in weave-runtime weave-tools-backend; do
     docker compose -f deploy/docker-compose.weave.yml exec "$svc" \
       sh -c 'echo -n "$WEAVE_DELEGATION_SECRET" | sha256sum'
   done
   ```
   Matching hashes on both lines means `WEAVE_DELEGATION_SECRET` is consistent; repeat the same pattern for `INTROSPECTION_SERVICE_TOKEN` (weave-tools-backend vs. weave-api), `RETRIEVAL_API_TOKEN` (weave-retrieval vs. weave-api), `RUNTIME_API_TOKEN` (weave-runtime vs. weave-api), and each service-token pair in the table below (e.g. `RUNTIME_RETRIEVAL_TOKEN` in weave-retrieval vs. `RETRIEVAL_API_TOKEN` in weave-runtime).

3. **The read-model itself is live** (the thing `docs/adr/0005` is actually about): ingest a document through Weave-Ingest, wait for Weave-Knowledge to index it (`docker compose logs -f weave-knowledge-worker`), then confirm Weave-Retrieval can see it without going through Weave-Knowledge at all:
   ```bash
   # from inside weave-runtime, with its own Retrieval token (no host port)
   docker compose -f deploy/docker-compose.weave.yml exec \
     -e Q="<something from the document you just ingested>" weave-runtime \
     python -c "import json,os,urllib.request as u; r=u.Request('http://weave-retrieval:8000/api/v1/search', data=json.dumps({'query': os.environ['Q']}).encode(), headers={'Authorization': 'Bearer ' + os.environ['RETRIEVAL_API_TOKEN'], 'Content-Type': 'application/json'}); print(u.urlopen(r, timeout=30).read().decode())"
   ```
   A result here proves the read-only role can actually see rows Weave-Knowledge's writer wrote — the whole point of `docs/adr/0005`.

## Environment Variables

### Shared secrets (must be IDENTICAL across the services listed)

See the compose file's own "SHARED SECRETS" header comment for the full explanation of what breaks on a mismatch. Summary:

| Variable | Set identically on | Wrong value looks like |
|---|---|---|
| `WEAVE_DELEGATION_SECRET` | `weave-runtime` (issuer), `weave-tools-backend` and `weave-tools-mcp` (verifiers) — **never** n8n | every n8n-delegated bot turn fails with one generic error |
| `WEAVE_N8N_WEBHOOK_SECRET` | `weave-runtime` only (+ the n8n flows); must differ from `WEAVE_DELEGATION_SECRET` | n8n rejects every request (`X-Weave-Signature`); empty or equal to the delegation key → Runtime refuses to call n8n |
| `INTROSPECTION_SERVICE_TOKEN` | `weave-tools-backend` (caller), `weave-api` (verifier) | Personal-Token-scoped Weave-Tools calls fail (503-ish, looks like Weave-Tools misconfiguration) |
| `TOOLS_INTROSPECTION_TOKEN` | `weave-tools-backend`/`weave-tools-mcp` (caller), `weave-ingest-backend` (verifier) | Technical-identity-scoped Weave-Tools calls (`wti_...` tokens) fail (503-ish) |
| `RETRIEVAL_API_TOKEN` | `weave-retrieval` (verifier), `weave-api` (caller) | weave-api's collection, search and passage calls fail with 401/503 |
| `WEAVE_RUNTIME_RETRIEVAL_TOKEN` | `weave-retrieval` (`RUNTIME_RETRIEVAL_TOKEN`, verifier: `/search`, `/collections`, `/collections/lookup`, `/memory`), `weave-runtime` (`RETRIEVAL_API_TOKEN`, caller) | Chat answers without knowledge |
| `WEAVE_TOOLS_RETRIEVAL_TOKEN` | `weave-retrieval` (`TOOLS_RETRIEVAL_TOKEN`, verifier: `/search`, `/collections`, `/collections/lookup`), `weave-tools-backend`/`weave-tools-mcp` (`RETRIEVAL_API_TOKEN`, caller) | Every Weave-Tools search fails |
| `RUNTIME_API_TOKEN` | `weave-runtime` (verifier, every `/internal` route except `/internal/bot-configs`), `weave-api` (caller) | weave-api's `/v1/bots` proxy fails with 401/503 |
| `WEAVE_INGEST_RUNTIME_TOKEN` | `weave-runtime` (verifier, `/internal/bot-configs` only), `weave-ingest-backend` (caller), both `INGEST_RUNTIME_TOKEN` | The bot administration lists only Ingest-managed bots |
| `CHAT_CONFIG_SERVICE_TOKEN` | `weave-ingest-backend` (verifier: chat provider, `/internal/bots`), `weave-runtime` (caller) | Direct chats fail with 503/502 |
| `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` | `weave-ingest-backend` (`KNOWLEDGE_INGEST_API_TOKEN`, verifier), `weave-knowledge`/`weave-knowledge-worker`/`weave-knowledge-worker-background` (`WEAVE_INGEST_API_TOKEN`, caller) | No new releases get indexed |
| `WEAVE_API_INGEST_TOKEN` | `weave-ingest-backend` (`API_INGEST_TOKEN`, verifier: release images, quality signals, technical-identity introspection, spaces a person owns), `weave-api` (`INGEST_SERVICE_TOKEN`, caller) | Source images in chat are missing; quality signals stay queued; `wti_...` tokens at `/v1` answer 503 |
| `WEAVE_RETRIEVAL_INGEST_TOKEN` | `weave-ingest-backend` (`RETRIEVAL_INGEST_TOKEN`, verifier: `/internal/retrieval-provider`), `weave-retrieval` (`INGEST_API_TOKEN`, caller) | Retrieval falls back to its environment defaults |
| `WEAVE_KNOWLEDGE_ADMIN_TOKEN` | `weave-knowledge` (verifier: `/api/v1/internal/...`), `weave-ingest-backend` (caller), both `KNOWLEDGE_ADMIN_TOKEN` | Reindex, statistics and knowledge-memory admin views answer 503 |

Generate each with `openssl rand -hex 32` — `WEAVE_DELEGATION_SECRET` and `WEAVE_N8N_WEBHOOK_SECRET` with two separate calls: `render`, `check` and the chart refuse equal, blank, placeholder or shorter-than-32-character values. Changing those two keys is a hard cutover (`docs/betrieb.md` §9.0: block regular traffic, stop and remove every old instance — Compose: only within this installation's project, selected by project and service label —, replace every source, validate, start recreated — `up -d --force-recreate`, not `restart` — and reopen only after every replica passed the key and token checks). Never reuse one shared secret's value for another — they protect different trust boundaries; `render` and `check` refuse two different secrets with the same value and report only `weave.yaml` positions and a fingerprint.

### Required (block startup if unset)

- `POSTGRES_PASSWORD` – password of the `weave` superuser. Only the `postgres` container and its init script use it; no application service connects as the superuser
- `INGEST_DB_PASSWORD`, `KNOWLEDGE_DB_PASSWORD`, `API_DB_PASSWORD` – passwords of the service roles `weave_ingest`, `weave_knowledge`, `weave_api` (see "Database roles"); each goes to `postgres` (init script) and to its one service
- `REDIS_PASSWORD` – Redis authentication password
- `SECRET_KEY` – Weave-Ingest's own session signing + credential encryption (`docs/adr/0003`: one `SECRET_KEY` per service, never shared)
- `RETRIEVAL_DB_PASSWORD` – password for the read-only `weave_retrieval_ro` Postgres role (`docs/adr/0005`); set on **both** `postgres` (consumed by the init script that creates the role) and `weave-retrieval` (its `DATABASE_URL`). The role name is fixed
- `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` – Knowledge's deployment-generated service credential towards Ingest (collection registry, approved snapshots, contradiction reports, internal projections). `render` mirrors it into Ingest's `KNOWLEDGE_INGEST_API_TOKEN`; Knowledge receives it as `WEAVE_INGEST_API_TOKEN`. No administrator account or UI-issued token is required. With an external Helm Secret, provide both declared secret keys with the same value.
- `WEAVE_API_INGEST_TOKEN` – Api's own credential towards Ingest: `render` writes it as Ingest's `API_INGEST_TOKEN` and Api's `INGEST_SERVICE_TOKEN`, used to fetch released document images on a chat user's behalf (`GET /v1/portal/releases/{id}/artifacts/{filename}` — see `services/api/backend/app/api/portal_artifacts.py`), to forward quality signals, to resolve technical identities (`wti_...`) calling `/v1` and to read which knowledge spaces a person owns (search statistics). It opens nothing else on Ingest.
- `WEAVE_KNOWLEDGE_WEBHOOK_SECRET` – required: the internal event ingress fails closed (503) while it is unset, since that route writes into the index. `render` mirrors it into Ingest's `PORTAL_KNOWLEDGE_WEBHOOK_SECRET` for `document.released` and the ACL-free `collection.updated` registry hint. Both use the dedicated Ingest→Knowledge channel; no user-managed webhook or n8n configuration is involved. It is only an HMAC key — Knowledge's admin routes take `WEAVE_KNOWLEDGE_ADMIN_TOKEN` instead
- `WEAVE_RETRIEVAL_INGEST_TOKEN`, `WEAVE_KNOWLEDGE_ADMIN_TOKEN`, `WEAVE_INGEST_RUNTIME_TOKEN`, `WEAVE_RUNTIME_RETRIEVAL_TOKEN`, `WEAVE_TOOLS_RETRIEVAL_TOKEN` – per-caller service tokens, see "Shared secrets" above
- `RETRIEVAL_API_TOKEN`, `RUNTIME_API_TOKEN`, `WEAVE_DELEGATION_SECRET`, `WEAVE_N8N_WEBHOOK_SECRET`, `INTROSPECTION_SERVICE_TOKEN`, `TOOLS_INTROSPECTION_TOKEN` – see "Shared secrets" above
- `WEAVE_API_SECRET_KEY` – Weave-API's own `SECRET_KEY`: a random value of at least 32 characters (`openssl rand -hex 32`). Weave-API refuses to start with a missing, shorter, or built-in default key. **Upgrade note (Helm):** a `secrets.existingSecret` without this key, or with a shorter value, now crash-loops the `weave-api` pod at startup instead of running on the public default — add/rotate it before upgrading.
- `TOOLS_API_TOKEN` – gates Weave-Tools' REST surface (not shared with any other service in this compose file — e.g. an n8n HTTP-node credential); not checked when `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false`, where REST callers authenticate with `Authorization: Bearer` alone

### Optional (have sensible defaults)

- `BOOTSTRAP_ADMIN_USERNAME`, `BOOTSTRAP_ADMIN_EMAIL`, `BOOTSTRAP_ADMIN_PASSWORD`: set together to provision the first Ingest admin after migrations. The renderer reads the password from `WEAVE_BOOTSTRAP_ADMIN_PASSWORD`. Existing users are never overwritten. Remove bootstrap credentials after provisioning.
- Helm: `WEBHOOK_PRIVATE_HOST_ALLOWLIST`, `RUNTIME_BOTS_BASE_URL` and the Compose name in `MCP_ALLOWED_HOSTS` follow the release name automatically; `weave.yaml` keeps the Compose names.
- Provision runtime secrets through the secret manager and `secrets.existingSecret`, never image builds or committed Helm values. Keep them stable across deployments and roll out all consumers on rotation. Replace and revoke any previously used Knowledge administrator PAT.

- `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PORT` – default `weave_ingest` / `weave` / `5432`
- `BACKEND_PORT` (8000), `FRONTEND_PORT` (3000), `API_PORT` (8004), `TOOLS_FRONTEND_PORT` (3001), `TOOLS_MCP_PORT` (8008) – host ports of the five public services. Knowledge, Retrieval, Runtime, Tools-Backend, Embeddings, Reranker, Postgres and Redis publish none; a debug port mapping belongs in a local override file, never in this one
- `INGEST_TIMEOUT_SECONDS` (10) – HTTP-Timeout für Weave-Tools' Aufrufe der technischen-Identitäten-Introspektion bei Weave-Ingest
- `TECHNICAL_IDENTITY_CACHE_SECONDS` (45) – die eine bewusste Ausnahme von `app/services/scope.py`'s „nie cachen"-Regel, nur für den Technische-Identitäten-Pfad; siehe `services/tools/README.md`. Weave-API liest dieselbe Variable für ihren eigenen Cache (0–60)
- `WEAVE_INGEST_TAG`, `WEAVE_KNOWLEDGE_TAG`, `WEAVE_RETRIEVAL_TAG`, `WEAVE_RUNTIME_TAG`, `WEAVE_API_TAG`, `WEAVE_TOOLS_TAG`, `WEAVE_TOOLS_FRONTEND_TAG`, `WEAVE_EMBEDDINGS_TAG`, `WEAVE_RERANKER_TAG` – image tags, default `latest`. All images here are pulled prebuilt from GHCR, never built from this checkout; `latest` (or any tag) is only refreshed by `.github/workflows/release.yml`, which runs on a `vX.Y.Z` tag push or manual `workflow_dispatch` — not on every commit to `main`. A `docker compose pull` will not pick up unreleased source changes; for local development against this stack, build the relevant service from source instead (e.g. `services/ingest/docker-compose.dev.yml` for the Ingest frontend) and point this compose file at that image, or run the service directly.
- `EMBEDDING_PROVIDER` / `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL` / `EMBEDDING_DIMENSION` / `EMBEDDING_BATCH_SIZE` – defined ONCE as the `x-embedding-env` anchor at the top of `docker-compose.weave.yml` and merged into `weave-knowledge` (+worker) and `weave-retrieval` with `<<: *embedding-env`, so the three services cannot technically drift from each other; default `fake` / `fake-embed` / `1536`. **Not** in the shared-secrets table above (it's not a credential), but just as cross-service: change it and every service that merges the anchor changes with it, or vector search silently becomes meaningless (see the anchor's own comment).
- `EMBEDDING_REQUEST_TIMEOUT_SECONDS` (180), `EMBEDDING_MAX_ATTEMPTS` (6) – `weave-knowledge` (+worker) only: client read timeout and retry ceiling for a single call into the embedding provider (incident 2026-09-22 — see `EMBEDDINGS_MAX_CONCURRENT_REQUESTS` below); the timeout must stay above `weave-embeddings`' own `EMBEDDINGS_QUEUE_TIMEOUT_SECONDS`
- `REINDEX_STALE_SECONDS` (300) – `weave-knowledge` and its worker (both must agree): a re-embedding run of the guided embedding change without a worker heartbeat for this long counts as orphaned and may be started again
- `CELERY_WORKER_CONCURRENCY` (2) – Celery worker process concurrency for `weave-knowledge-worker` only (siehe [„Indexierung unter Last"](#indexierung-unter-last) unten). Weave-Ingest's own OCR worker knob below is deliberately named `INGEST_WORKER_CONCURRENCY` instead, so the two cannot collide once docker compose resolves `${VAR:-default}` from the one shared variable pool this stack renders into `deploy/.env`
- `KNOWLEDGE_BACKGROUND_WORKER_CONCURRENCY` (1) – concurrency of `weave-knowledge-worker-background` (re-embedding runs, knowledge memory build). One slot is enough: a memory build that waits behind a long re-embedding run is skipped once its collection was claimed again.
- `RERANK_PROVIDER` / `RERANK_BASE_URL` / `RERANK_API_KEY` / `RERANK_MODEL`, `SEARCH_TOP_K` (20), `SEARCH_FINAL_K` (5), `RRF_K` (60) – Weave-Retrieval's hybrid-search tuning (`SEARCH_TOP_K`/`SEARCH_FINAL_K` can be overridden centrally in Ingest's admin UI, *Suche und Modelle › Trefferzahl*; empty there = these values); `RERANK_BASE_URL` can point at this stack's own `weave-reranker` service (`http://weave-reranker:8000`) or a hosted Cohere/jina.ai-compatible endpoint
- `EMBEDDINGS_MODEL` / `EMBEDDINGS_API_TOKEN` / `EMBEDDINGS_BATCH_SIZE` / `EMBEDDINGS_THREADS` / `EMBEDDINGS_MAX_INPUTS` / `EMBEDDINGS_NORMALIZE` – `weave-embeddings` only (the model this container itself loads, default `intfloat/multilingual-e5-small`); `EMBEDDINGS_API_TOKEN` empty by default like `RERANKER_API_TOKEN` below, not `:?required` — see the compose file's comment on that service for why
- `EMBEDDINGS_MAX_CONCURRENT_REQUESTS` (1), `EMBEDDINGS_QUEUE_TIMEOUT_SECONDS` (90) – `weave-embeddings` only: bounds concurrent `encoder.encode()` calls so a burst of Knowledge indexing cannot OOM this container again (incident 2026-09-22); once more requests wait than fit in the timeout, the service answers `503` with `Retry-After: 5`
- `EMBEDDINGS_QUERY_MAX_CONCURRENT` (1), `EMBEDDINGS_QUERY_LANE_MAX_INPUTS` (8), `EMBEDDINGS_QUERY_QUEUE_TIMEOUT_SECONDS` (1.0) – `weave-embeddings` only: a reserved lane for search queries (`input_type: "query"`, at most 8 texts), so Weave-Retrieval's query embeddings do not queue behind indexing batches; a lane request waits at most 1 s, then `503` with `Retry-After: 1`. `0` turns the lane off: queries then wait in the shared queue, and Retrieval gives up after 2.5 s, answers from full-text search alone (`trace.embedding_error`) and skips the provider for 10 s
- `RERANKER_MODEL` / `RERANKER_API_TOKEN` / `RERANKER_BATCH_SIZE` / `RERANKER_THREADS` / `RERANKER_MAX_DOCUMENTS` – `weave-reranker` only, default model `onnx-community/gte-multilingual-reranker-base`; `RERANKER_ONNX_FILE` picks the ONNX file in it (default `onnx/model_int8.onnx`)
- `RERANKER_MAX_CONCURRENT` (1), `RERANKER_QUEUE_WAIT_SECONDS` (1.5) – `weave-reranker` only: scorings at once and the wait for a free slot before `503`; the wait stays under Weave-Retrieval's 3.5 s rerank budget so its one retry still fits. A request that got the slot only more than the wait plus 0.5 s after it arrived (e.g. after a slow model start) is not scored (`503`); a retry that gets the slot late within its own wait is still scored and may finish after Retrieval gave up
- `RETRIEVAL_TIMEOUT_SECONDS` (10) – HTTP timeout used by both Weave-Runtime's and Weave-Tools' calls into Weave-Retrieval
- `CHAT_CONFIG_SERVICE_TOKEN` – gemeinsames Secret von Ingest und Runtime für die zentrale **Administration → Chat & LLM**; `CHAT_CONFIG_BASE_URL` (intern standardmäßig Ingest), `CHAT_CONFIG_TIMEOUT_SECONDS` und `CHAT_LLM_PRIVATE_HOST_ALLOWLIST` steuern den Abruf und private Providerziele
- `LLM_PROVIDER` / `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_DEFAULT_MODEL` / `LLM_TIMEOUT_SECONDS` – Standalone-Fallback der Runtime, wenn keine zentrale Chat-Konfiguration verdrahtet ist; `ROUTER_MODE`, `N8N_ALLOWED_BASE_URLS`, `TOOLS_BASE_URL`, `DELEGATION_TOKEN_TTL_SECONDS` bleiben Runtime-Einstellungen
- Lange n8n-Streaming-Turns halten den SSE-Body ggf. sehr lange offen: Runtime und API senden dabei alle paar Sekunden (aktuell ein fester Default von 5s, noch nicht als Umgebungsvariable exponiert) eine Keepalive-Zeile, damit kein Proxy dazwischen abbricht. Der ingress-nginx-Controller braucht dafür `proxy-buffering: "off"` sowie `proxy-read-timeout`/`proxy-send-timeout: "3600"` (siehe `ingress.chat.annotations` / `ingress.api.annotations` in `deploy/charts/weave/values.yaml`); die tatsächliche Obergrenze bleibt der Leerlauf-Timeout des jeweiligen n8n-Bots (`timeout_seconds`, siehe `contracts/n8n-flow.md`).
- `WEAVE_API_TIMEOUT_SECONDS` (10) – HTTP timeout for Weave-Tools' calls into Weave-API's introspection endpoint
- `RATE_LIMIT_PER_MINUTE` (30), `HISTORY_MAX_MESSAGES` (20), `MAX_REQUEST_BODY_BYTES` (1048576; larger bodies get 413 — raise it for OpenAI-compatible clients replaying long histories) – Weave-API
- `API_DOCS_ENABLED` (false in `weave.yaml` and in both services' code; the compose file's own fallback `true` applies only when the value is missing from `.env`) – Weave-Ingest und Weave-API: Swagger UI `/docs`, ReDoc `/redoc` und `/openapi.json`; aus = alle drei antworten `404` (z. B. für öffentliche Produktions-Hosts)
- `SELF_SERVICE_API_TOKENS_ENABLED` (false) – Weave-API: Selbstverwaltung persönlicher API-Tokens (`/v1/me/tokens`, Knopf „API-Zugang“ im Chat); aus = Knopf ausgeblendet, Endpunkte `403`, bereits ausgestellte Tokens bleiben gültig
- OCR model warm-up: in the Helm chart the OCR pod's init container `model-warmup` (`ingestWorker.modelWarmup`, on by default, needs `modelCache.enabled`) downloads the models of the admin default profile and its lower-profile retry targets into the model cache before the worker starts (each job still loads its pipeline). In Compose, run it once after an image update: `docker compose -f docker-compose.weave.yml run --rm weave-ingest-worker python -m app.workers.model_warmup` (it fills the `paddlex_models` volume).
- `WORKER_IO_MEMORY_LIMIT` (1g), `INGEST_IO_WORKER_CONCURRENCY` (2) – Compose only: the IO worker `weave-ingest-worker-io` (queue `weave.ingest.default`; `CELERY_MAX_TASKS_PER_CHILD` fixed at 100 there, stop grace 360 s, the OCR worker 120 s). Helm: `ingestWorkerIo.resources` and `ingestWorkerIo.concurrency`
- `WORKER_MEMORY_LIMIT` (3g), `WORKER_CPUS` (2.0), `INGEST_WORKER_CONCURRENCY` (1), `CELERY_PREFETCH_MULTIPLIER` (1), `CELERY_MAX_TASKS_PER_CHILD` (5) – Weave-Ingest OCR worker; rendered into the container as `CELERY_WORKER_CONCURRENCY` (matching `worker.Dockerfile`'s own default fallback), just under a different externally-facing variable name — see the `CELERY_WORKER_CONCURRENCY` entry above. Like the Helm chart's two pools, this worker (`weave-ingest-worker`) serves only the OCR lanes (`weave.ingest.ocr` and `weave.ingest.ocr.interactive`); imports, webhooks, releases and the tick chains run in `weave-ingest-worker-io` (see the entry above).
- `PUBLIC_API_URL`, `WEAVE_INGEST_PUBLIC_API_URL`, `CORS_ORIGINS` – Weave-Ingest frontend/OIDC URLs
- `TRUSTED_PROXY_IPS`, `TRUSTED_PROXY_HOPS` – reverse proxies (IPs/CIDRs) allowed to set `X-Forwarded-For`/`-Proto` for Weave-Ingest. Empty behind an ingress or load balancer means every client shares one login rate-limit bucket; never wider than the proxy range (see `docs/betrieb.md`, "Stille Fallen")

See `docker-compose.weave.yml` for the complete list and inline documentation — every variable above is documented in place, next to the service that reads it.

## Indexierung unter Last

Incident 2026-09-22: viele gleichzeitig ausgelieferte Releases ließen den unbegrenzten Weave-Knowledge-Worker Dutzende parallele Embedding-Requests gegen `weave-embeddings` feuern, das daraufhin OOMKilled wurde — Dokumente blieben dauerhaft `failed`. `CELERY_WORKER_CONCURRENCY` (2) begrenzt jetzt die Worker-Nebenläufigkeit, `EMBEDDINGS_MAX_CONCURRENT_REQUESTS` (1) / `EMBEDDINGS_QUEUE_TIMEOUT_SECONDS` (90) serialisieren `weave-embeddings` selbst (`503` + `Retry-After` statt OOM), und `EMBEDDING_REQUEST_TIMEOUT_SECONDS` (180) / `EMBEDDING_MAX_ATTEMPTS` (6, Backoff bis 60min) lassen Retries einen Pod-Neustart überstehen statt sofort dauerhaft auf `failed` zu setzen. Alle fünf Werte sind oben unter Environment Variables dokumentiert.

## SSO einrichten

Weave-API kann zusätzlich zum Personal-Token-Login eine browserbasierte OIDC-Anmeldung anbieten (`OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_REDIRECT_URL`, `OIDC_SCOPES`, `OIDC_POST_LOGIN_ALLOWED_URLS` bei `weave-api`; `WEAVE_API_OIDC_ENABLED` und `WEAVE_API_PUBLIC_BASE_URL` bei `weave-tools-frontend`). Alle diese Variablen sind optional und leer per Default — ohne sie startet der Stack unverändert nur mit Personal-Token-Login. Beim Einrichten zwei Punkte beachten, die erfahrungsgemäß die naheliegendste Fehlkonfiguration sind:

1. **Redirect-URL**: Die beim OIDC-Provider (Keycloak, Entra, …) für diesen Client hinterlegte Redirect-URI muss byte-genau `OIDC_REDIRECT_URL` entsprechen — sonst lehnt der Provider den Code-Austausch beim Login rundweg ab.
2. **Callback-URL der Oberfläche**: Die öffentlich erreichbare Callback-URL von `weave-tools-frontend` (dessen eigene `APP_BASE_URL` plus `/api/auth/sso/callback`) muss als Eintrag in `OIDC_POST_LOGIN_ALLOWED_URLS` stehen. Fehlt der Eintrag, gibt es keine Fehlermeldung — `return_to` wird von Weave-API still ignoriert, und der Nutzer landet nach dem Login auf dem Gateway statt zurück in der Oberfläche.

Für die Desktop-App ([bl0rb/WeaveDesktop](https://github.com/bl0rb/WeaveDesktop)) zusätzlich `NATIVE_LOGIN_ENABLED=true` bei `weave-api`; ihr „Im Web öffnen“-Link braucht `CHAT_PUBLIC_URL` bei `weave-api` — die öffentliche Adresse des Web-Chats, derselbe Wert wie dessen `APP_BASE_URL` (`CHAT_APP_BASE_URL` in `weave.yaml`). Compose und Helm übernehmen beide Werte aus `weave.yaml`.

Personal-Tokens für maschinelle Zugriffe (CLI, n8n, MCP, …) bleiben von alledem vollständig unberührt — SSO ist ein rein zusätzlicher Weg für menschliche Browser-Logins.

## Database roles

Three databases live on one Postgres cluster (`docs/adr/0004`), and every service connects with its own role. None of them is a superuser; each has `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`:

| Role | Rights |
|---|---|
| `weave_ingest` | owner of `weave_ingest` (`$POSTGRES_DB`) |
| `weave_knowledge` | owner of `weave_knowledge` |
| `weave_api` | owner of `weave_api` |
| `weave_retrieval_ro` | `CONNECT` on `weave_knowledge`, `SELECT` on the contract tables of `contracts/chunk-store.md` only (`collections`, `documents`, `chunks`, `knowledge_memory`, `knowledge_cards`) |
| `weave_keda_ro` (Helm, KEDA only) | `CONNECT` on `weave_ingest`, `SELECT (status)` on `jobs` |

`PUBLIC` loses `CONNECT` and `TEMPORARY` on all three databases, so no role reaches another service's database. The superuser (`POSTGRES_USER`, default `weave`) is used by the init script only. Grants on tables that Alembic creates later come from the migrations themselves (Weave-Knowledge `0014`, Weave-Ingest `0070`); there is no default privilege for future tables.

**New installation (Compose):** `postgres-init/01-create-databases.sh` runs automatically the first time the `postgres` container starts against an empty `pgdata` volume, creates the roles and databases, and installs pgvector. Every statement is idempotent.

**New installation (Helm):** the `db-bootstrap` job (post-install/post-upgrade hook) does the same in all three `postgresql.mode`s and needs the platform secret keys `INGEST_DB_PASSWORD`, `KNOWLEDGE_DB_PASSWORD`, `API_DB_PASSWORD`, `RETRIEVAL_DB_PASSWORD` (plus `KEDA_DB_PASSWORD` with `autoscaling.ingestWorker.engine=keda`).

### Upgrading an installation from before the per-service database roles (manual, once)

Existing installations are **not** converted automatically (hard cut). Until the steps below are done, the services cannot log in with their new roles. Take a backup first.

Compose:
1. Generate the three new passwords and add them to the secret source: `WEAVE_INGEST_DB_PASSWORD`, `WEAVE_KNOWLEDGE_DB_PASSWORD`, `WEAVE_API_DB_PASSWORD` (`openssl rand -hex 32` each; `[A-Za-z0-9]` only, they go into URLs). Re-render the `.env` (`scripts/weave_config.py render`).
2. Recreate only `postgres` so it sees the new variables: `docker compose -f deploy/docker-compose.weave.yml up -d --force-recreate postgres`.
3. Run the init script once by hand — it creates the roles, makes them owners of their databases and transfers every table, sequence, type and function still owned by the superuser (pgvector's own objects stay):
   ```bash
   docker compose -f deploy/docker-compose.weave.yml exec postgres \
     sh /docker-entrypoint-initdb.d/01-create-databases.sh
   ```
4. `docker compose -f deploy/docker-compose.weave.yml up -d --force-recreate` for the rest of the stack.

Helm:
1. Add the four role passwords to the platform secret (`secrets.existingSecret`, or `secrets.values`).
2. Upgrade **once** with `--set dbBootstrap.adoptExistingObjects=true`. Without it the job finds tables owned by the old shared role, stops with "… gehoeren … nicht …" and changes nothing. With it, it transfers them to the service roles. With `postgresql.mode=cnpg`, the `bootstrap.initdb.owner` default is now `weave_ingest`; an existing cluster keeps its old owner role, which simply no longer owns anything.
3. Drop the flag again on the next upgrade.

The old `weave` role (Compose: the superuser; Helm `cnpg`/`external`: the former shared owner) is not deleted.

## Volumes

- **pgdata** – PostgreSQL data directory (all three databases)
- **redisdata** – Redis persistence: append-only file (`--appendonly yes`, `everysec`) plus RDB snapshots (`--save 60 1`)
- **backups** – Admin backup archives of the Weave-Ingest backend (`BACKUP_DIR`). Uploads, results and images live in PostgreSQL; backend and worker share no files, and `weave-ingest-worker` / `weave-knowledge-worker` can be scaled with `docker compose up --scale`.
- **paddlex_models** – PaddleOCR model cache (Weave-Ingest worker)
- **runtime_bots** – Weave-Runtime's bot configuration directory (`BOTS_DIR`). Docker seeds a fresh volume from the image's own bundled example bots on first mount — edit/add YAML files here (`docker compose exec weave-runtime sh`, or bind-mount your own directory instead) for a real bot roster; no restart needed, it's re-read per request.
- **embeddings_models** / **reranker_models** – model caches of `weave-embeddings` and `weave-reranker`, filled from `huggingface.co` on their first start (created even while the `fake`/`none` provider defaults leave both services idle)

All are Docker-managed named volumes. For host-based storage (NAS, dedicated disk), create a `docker-compose.override.yml` overlay or migrate to Kubernetes PersistentVolumes.

## Production Notes

When deploying to production:
1. Use external secret management (AWS Secrets Manager, HashiCorp Vault, etc.) instead of `.env` files — especially for the shared secrets above, where an operator manually copy-pasting the same value into multiple places is exactly the failure mode this file's "Startup order"/"Verifying the chain" sections exist to help debug.
2. Add a reverse proxy (Nginx, Traefik) for TLS termination
3. Configure resource limits per environment (dev/staging/prod)
4. Set up monitoring (Prometheus, ELK, etc.)
5. Consider Kubernetes deployment for scaling beyond single-host

**Hostnames and cookies.** The plain-HTTP single-host
setup of this compose file (ports `3000`, `8000`, `8004`, `8008`, `3001`) is
for local evaluation only. In production:

- Every public service — Ingest UI, Ingest API, Weave-API, chat, MCP — gets
  its **own hostname behind TLS**, and no other application runs on those
  hostnames. Browsers scope cookies by host only: splitting services by port
  or by path does not isolate their session cookies. The Helm chart refuses
  to render two enabled ingresses on the same host.
- With `https://` public URLs (`PUBLIC_API_URL`, `WEAVE_API_PUBLIC_BASE_URL`,
  `APP_BASE_URL`) the session cookies carry the `__Host-` prefix and the
  short-lived flow cookies `__Secure-`: `__Host-weave_ingest_session`,
  `__Secure-weave_ingest_oidc_state`, `__Host-weave_api_session`,
  `__Secure-weave_api_oidc_state`, `__Secure-weave_api_ingest_state`,
  `__Host-weave_api_token`, `__Host-weave_api_token_kind`,
  `__Secure-weave_sso_pkce`, `__Secure-weave_sso_conversation`. The Ingest
  UI's language cookie is now `weave_ingest_lang`. Existing sessions end with
  the rename; everybody signs in once more.
- `WEAVE_API_PUBLIC_BASE_URL` must be the same for Weave-API and chat: each
  derives the session cookie name from its own value, and a mismatch turns
  every chat request after login into a 401. The Helm chart refuses to render
  when `config.api.*` and `config.chat.*` (or any other shared setting listed
  under `sharedConfig` in `values.generated.yaml`) differ.
- The Helm ingress for the Ingest backend publishes only an allowlist of
  public `/api/v1` prefixes and refuses `paths` overrides that expose
  `/api/v1/internal` or `/api/v1/quality`; the Weave-API ingress publishes
  only `/v1` and `/health`. **Compose publishes the Ingest backend (`8000`)
  and Weave-API (`8004`) directly with all routes**, including the internal
  routes protected only by a service token. Residual risk: bind these ports
  to `127.0.0.1` (or firewall them) and put a TLS reverse proxy with a path
  allowlist in front.
- Service-to-service traffic is plain HTTP with static bearer tokens that do
  not expire; there is no mTLS or service mesh. The only protection is network
  isolation (see "Network" below; Helm NetworkPolicies need a CNI plugin
  that enforces them). The residual risk and the conditions for
  accepting it are described in `docs/adr/0002-auth-strategie.md` and
  `docs/betrieb.md` section 6.4; manual token changes in section 12.

### Produktionsbetrieb / Hochverfügbarkeit

Die Vorgaben dieses Stacks (Compose wie Helm-Defaults) sind ein
Evaluierungspfad: eine PostgreSQL- und eine Redis-Instanz, eine Replik je
Dienst, Autoscaling aus. Das reicht für einen Neustart, nicht für
unterbrechungsfreien Failover. Für echten Produktivbetrieb: `postgresql.mode`
auf `cnpg` (drei Instanzen) oder `external` stellen, `redis.mode` auf
`external` mit überwachter Instanz, `redis.bundled.persistence.enabled`
setzen, und Repliken/HPA erst hochsetzen, nachdem Failover und Restore
tatsächlich gemessen wurden — AV-01 im Review nennt das explizit. Für
Compose ist AOF im Redis-Command jetzt fest aktiv; im Helm-Pfad greift es
nur, wenn `redis.bundled.persistence.enabled=true` gesetzt ist (Default:
false, dann emptyDir und kein AOF/RDB-Erhalt über einen Pod-Ersatz hinaus).
Mehrere Ingest-Worker sind sicher: jeder Auftrag trägt ein Übernahme-Token
mit Heartbeat (alle 30 s) in der Datenbank. Ein Auftrag ohne Heartbeat seit
`job_stale_seconds` (120 s) gilt als verloren; der Reaper läuft beim
Worker-Start und alle 30 s in der `publication_tick`-Kette (im Helm-Pfad auf
dem IO-Pool) und stellt ihn dann neu ein. Während der Stop-Frist läuft der
Heartbeat weiter. Im Helm-Pfad ist sie beim OCR-Pool ab Werk 1830 s bei
RollingUpdate (ein laufender Auftrag endet selbst; Rollouts dauern so bis
zu 30,5 min) und 120 s bei Recreate (RWO-Modell-Cache); Compose:
Docker-Standard 10 s. Freiwillige Evictions begrenzt das Chart mit
PodDisruptionBudgets (sobald ein Workload mehr als eine Replik haben kann,
`maxUnavailable: 1`), und
OCR-Pods tragen ab Werk Annotationen gegen den Knotenabbau durch
Cluster-Autoscaler und Karpenter (Kosten und Karpenter-Drift:
`docs/betrieb.md` §13, „Node-Drains und Spot“). Ein Auftrag, der beim
Warm-Shutdown seines Workers (Rollout, Scale-in, Drain) nicht fertig wird,
zählt nicht als Absturz: Der Worker markiert ihn (`jobs.drained_at`), und
der Reaper stellt ihn neu ein, ohne `recovery_count` zu erhöhen; erst nach
mehr als 2 × `job_max_recoveries` solchen Abbrüchen endet er als FAILED.
Wird ein Auftrag
abgebrochen (Recreate, Eviction, Spot), ist er etwa 1,5 bis 2,5 Minuten nach
dem harten Beenden wieder eingestellt (bei Recreate also ca. 3,5 bis 4,5
Minuten nach SIGTERM). Er beginnt von
vorn. Abbrüche nach einem Warm-Shutdown (Recreate, Rollout, Scale-in,
Drain, Eviction) zählen nur gegen die Drain-Grenze (mehr als
2 × `job_max_recoveries` in Folge). Abbrüche ohne vorheriges SIGTERM
(Absturz, OOM des Containers, Spot ohne Vorwarnung, Cold Shutdown) zählen als
Verlust: beim vierten in Folge (`job_max_recoveries` = 3) endet der Auftrag
als FAILED, mit den schweren Profilen `ppocrv6_medium`/`ppocrv6_small` (auch
`_structurev3`) schon nach dem zweiten mit dem Hinweis auf ein kleineres
Profil. Ein Auftrag am harten Celery-Limit (1800 s) endet sofort als
FAILED (`hard_time_limit`) statt erneut zu laufen; ein gestorbener
Kindprozess (SIGKILL, OOM des Kindes allein) steht als `worker_died` mit
Signal in `processing_info.attempts`. Unter cgroup v2 beendet ein OOM bei
gesetztem Speicherlimit den ganzen Container; dann steht dort
`heartbeat_stale`, der Grund nur am Pod (`OOMKilled`). Mit
`CELERY_WORKER_POOL=solo` gibt es weder Zeitlimits noch diese Einträge. Der Knowledge-Worker hat 300 s für den Warm-Shutdown
(Helm und Compose). Im Chat-Pfad laufen begonnene Antworten samt Streams
bei einem Rollout zu Ende: runtime 210 s, api 240 s, retrieval 30 s (Helm
und Compose), das Chat-Frontend 240 s (nur Helm); im Helm-Pfad hält vorher
ein `preStop`-`sleep` (5–10 s) den Pod erreichbar, bis er aus den Endpoints
ausgetragen ist (`docs/betrieb.md` §13). Im Helm-Pfad gibt es zwei Worker-Pools
(`ingestWorker` für OCR, `ingestWorkerIo` für alles andere; der OCR-Pool
optional mit KEDA ab 2.14, `autoscaling.ingestWorker.engine: keda`,
das wartende Aufträge beider OCR-Spuren und laufende summiert); in Compose
gibt es dieselbe Trennung mit `weave-ingest-worker` (OCR-Spuren) und
`weave-ingest-worker-io` (`weave.ingest.default`). Reserve plus maximale
Repliken × Verbindungen je Pod müssen in `postgresql.maxConnections`
passen, sonst bricht `helm template` ab.

Im Helm-Pfad hat jeder Pod ab Werk CPU- und Speicher-Requests (zusammen
3,45 CPU und 7,25 GiB bei je einer Replik, mit Embeddings und Reranker 6,45
CPU und 9,75 GiB); ein CPU-Limit setzt das Chart nie, das OCR-Speicherlimit
bleibt bis zu einer Messung offen. Ein knapper Cluster lässt Pods sonst auf
`Pending` stehen. `global.requireResources=true` macht Requests und
Speicherlimit für jeden ausgerollten Pod zur Pflicht. Wer bisher nur
`limits` gesetzt hat, setzt beim Upgrade auch `requests`: Liegen die
Vorgaben über dem Limit, bricht das Rendern mit dem Pfad ab. Werte, Summe
und das Verschmelzen eigener `resources` (Schlüssel entfernen nur mit
`null`): `docs/betrieb.md` §13. Ebenso bricht das Rendern ab bei einer HPA
ohne CPU-Request, bei einer OCR-HPA nach CPU ohne
`ingestWorker.resources.limits.cpu`, bei `ingestBackend` ohne einen der
beiden Worker-Pools und bei einem geteilten Volume (Modell-Caches,
Bot-Roster) mit mehreren Repliken ohne `ReadWriteMany` (Ausweg
`sameNodeReplicas`; ein vorhandenes PVC ändert seine `accessModes` nicht,
siehe §13).

Solange eine HPA einen Dienst skaliert, steht `replicas` nicht im
Deployment, damit `helm upgrade` die Zahl der HPA nicht zurücksetzt (Helm
3) bzw. nicht an einem Konflikt auf `.spec.replicas` scheitert (Helm 4).
Das gilt auch für api, chat, runtime, tools-backend und
tools-mcp. Entfernt Helm das Feld aus einem laufenden Deployment — beim
ersten Upgrade danach oder beim Einschalten des Autoscalings —, fällt es
auf 1 Replik (Helm 3 immer, Helm 4 nur, solange die HPA das Feld noch nicht
übernommen hat), bis die HPA nachzieht. In einer lastarmen Zeit ausrollen;
Einzelheiten in `docs/betrieb.md` §13.

**AV-02 Migrationswarnung (existierende Redis-Instanz):** Auf einem bereits
laufenden Redis mit befülltem Volume (bisher nur RDB, `--save 60 1`, nie
`appendonly yes`) verliert ein einfacher Neustart auf das neue Compose-
Kommando bzw. ein `helm upgrade` auf das neue Template den kompletten
Broker-/Result-Backend-Zustand: Redis initialisiert beim Start mit aktivem
AOF und fehlendem `appendonlydir` eine leere AOF-Basis und lädt **nicht**
zusätzlich die vorhandene `dump.rdb` nach. Vor einem Rollout gegen eine
bestehende Instanz daher zuerst live migrieren, während der alte (noch
`--save`-only laufende) Container aktiv ist:

```
redis-cli -a "$REDIS_PASSWORD" CONFIG SET appendonly yes
redis-cli -a "$REDIS_PASSWORD" BGREWRITEAOF
```

Erst danach den Container/Pod mit dem neuen Command bzw. Template neu
starten. Ein `docker compose up -d` oder `helm upgrade` ohne diesen Schritt
gegen eine bereits populierte Instanz ist kein Routine-Rollout.

## Architecture References

- **docs/adr/0001** – Queue topology (Celery queues, Redis logical DBs)
- **docs/adr/0002** – Auth strategy (login via Ingest/OIDC, personal tokens, static service-to-service tokens, residual risk)
- **docs/adr/0003** – Secrets strategy (per-service `SECRET_KEY`, manual key change)
- **docs/adr/0004** – Data ownership (one database per service, no shared tables)
- **docs/adr/0005** – The one named exception to 0004: Weave-Retrieval's read-only access to Weave-Knowledge's chunk store
- **contracts/chunk-store.md** – the full schema contract behind `docs/adr/0005`
- **contracts/n8n-flow.md** – the delegation-token contract behind `WEAVE_DELEGATION_SECRET`

## Troubleshooting

- **Port conflicts**: change the relevant `*_PORT` variable in `.env` (see "Optional" above for the full list and defaults)
- **Out of memory**: increase `WORKER_MEMORY_LIMIT`
- **Redis auth fails**: ensure `REDIS_PASSWORD` matches between the `redis` service's `command` and every `REDIS_URL` that references it
- **Database won't start**: check `pgdata` volume permissions; `docker volume rm weave-ingest_pgdata` to reset (this also wipes `weave_knowledge`/`weave_api` and re-runs `postgres-init/` from scratch on next start)
- **`weave-retrieval` never becomes healthy**: its healthcheck runs `SELECT 1` against `weave_knowledge` — check `docker compose logs weave-retrieval` for a Postgres auth/role error first; the most common cause is `RETRIEVAL_DB_PASSWORD` differing between `postgres` (where the init script set the role's actual password) and `weave-retrieval` (where `DATABASE_URL` tries to connect with it). This only matters on a *fresh* volume, though — the password is set once at role creation, so changing `RETRIEVAL_DB_PASSWORD` later requires an `ALTER ROLE ... PASSWORD` by hand, not just an env var edit.
- **401/503 that isn't a broken health check**: see "Verifying the chain end-to-end" above — almost always one of the shared secrets drifting between services.
- **n8n-delegated bot turns fail with a generic error**: `WEAVE_DELEGATION_SECRET` differs between `weave-runtime` and `weave-tools-backend` (see "Shared secrets" above) — deliberately the same generic error whether the cause is a mismatch, an expired token, or a wrong format, so check the secret first.

## Network

Two networks:

- `weave_netbridge` – service-to-service traffic and egress. Services reach each other by container name on their **internal** port (always `8000`/`3000`, e.g. `http://weave-retrieval:8000`).
- `weave_data` – `internal: true`, so it has no route outside the host. Postgres and Redis sit **only** here, together with their consumers (Ingest backend and worker, Knowledge and worker, Retrieval, API). Runtime, Tools, Embeddings, Reranker and the frontends cannot reach the databases at all.

Only five services publish a host port: `weave-ingest-frontend`, `weave-ingest-backend`, `weave-tools-frontend` (chat), `weave-api` and `weave-tools-mcp`. In Helm, `templates/networkpolicy.yaml` applies the same boundary (`networkPolicy.enabled`, default on).

---

Die vollständige Betriebsdoku steht in [../docs/betrieb.md](../docs/betrieb.md):
Pflicht- und geteilte Variablen, Erstinbetriebnahme, stille Fehlkonfigurationen
und ein Selbsttest der ganzen Kette.

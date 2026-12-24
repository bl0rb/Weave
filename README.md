# Weave

![Two colleagues beside a stack of binders. One asks "Wer kennt den aktuellen Stand?" — who knows the current state? The other, holding a laptop, answers "Der Kollege. Auf Bali." — our colleague. He is on Bali. The chair between them is empty.](docs/teaser.jpeg)

## What Weave is for

Every organisation keeps its real knowledge in two places: in documents nobody
can find, and in the heads of people who are not at their desk. The first place
is searchable in theory and unusable in practice; the second goes on holiday.

Weave turns the documents into something that answers. It reads PDFs, Office
files, scans, e-mails, Confluence pages and web pages, converts them into
structured text with their metadata intact, and makes them answerable in a
chat — with the source next to every answer, so a reader can check where a
statement comes from instead of trusting it.

Three decisions shape the product, and they are the ones worth understanding
before anything technical:

| Decision | What it means in practice |
|---|---|
| **Nothing is indexed by accident** | A processed document is not a published one. Someone reviews it and releases it explicitly; only then does it become findable. Uploading a folder does not expose it. The one opt-in exception: an import (Confluence, website, REST API) started with automatic release (`auto_release`, off by default) releases every finished document of that run and of its syncs without a review; only the portal's release checks (release rights, quality gate) still apply. |
| **Permissions are part of the search, not a filter afterwards** | What a person may read is decided inside the database query. Someone outside a knowledge space gets no results — not a hidden result, and not an error that reveals one exists. |
| **No sources, no answer** | When the search finds nothing, the bot says so. It does not produce a fluent, unsourced answer, which is the failure mode that makes such systems untrustworthy in the first place. |

The platform runs on your own infrastructure. The language model is
exchangeable and can be one you host yourself; out of the box the stack starts
with placeholder models and sends no user data to any external service, so it
can be evaluated before any data or budget leaves the building. The only
downloads on a default start are container images and model weights: the
self-hosted embedding and reranker services fetch theirs from `huggingface.co`
on first start, the OCR worker its PaddleOCR weights (see
[Outbound connections](#outbound-connections)).

**What it is not:** Weave does not replace the people who know things, and it
does not decide anything. It answers questions from documents that someone
deliberately published, and it shows its work.

The current release is **v0.7.42** — nine services, running and tested end to
end, and each one can run as several replicas. The [wiki](https://github.com/bl0rb/Weave/wiki) is the place to
start reading; this README covers the repository itself.

## The services

Six application services, two optional CPU model services and two web
interfaces. Each runs as its own process and container image, with its own
dependencies and its own test suite; the runtimes stay isolated from one
another.

| Path | Responsibility |
|---|---|
| `services/ingest` | Document ingestion: OCR with PaddleOCR, Markdown and frontmatter, quality gate, Confluence and website imports, the source catalog, and the knowledge portal with manual release. **Owns users, teams, OIDC connections, and knowledge spaces (collections)** and is the platform identity provider (ADR-0006). |
| `services/knowledge` | Indexing pipeline: consumes released `document.released` snapshots, chunks and embeds them, writes the pgvector chunk store, and mirrors the collection registry. |
| `services/retrieval` | Hybrid search using pgvector, tsvector, RRF fusion, and cross-encoder reranking. Reads the Knowledge chunk store through a read-only database role (ADR-0005). |
| `services/runtime` | LLM executor: intent routing, YAML-defined bots, Retrieval calls, and delegated n8n turns. The central chat-provider configuration comes from Ingest (ADR-0007). |
| `services/api` | Gateway for API tokens, sessions, and conversations. Identities originate in Ingest and are mirrored here. |
| `services/tools` | Stateless MCP server and REST mirror for permission-bound `list_collections` and `search` tools; MCP clients can sign in through the organisation's SSO. |
| `services/chat` | Next.js chat interface. It talks only to `services/api` and signs users in through **Sign in with Weave**. |
| `services/embeddings` | Optional OpenAI-compatible CPU embedding service using `intfloat/multilingual-e5-small` and ONNX Runtime at `/v1/embeddings`. |
| `services/reranker` | Optional Cohere/Jina-compatible CPU reranking service using `Alibaba-NLP/gte-multilingual-reranker-base` (ONNX, onnxruntime) at `/rerank`. |
| `contracts/` | Cross-service contracts: `frontmatter.schema.json`, `openapi.json`, `chunk-store.md`, `internal-chat.md`, `n8n-flow.md`, `indexing-status.md`, `technical-identities.md`, `bot-document.md` (with its schema), and event contracts. |
| `deploy/` | Docker Compose stack, local build override, and PostgreSQL initialization. `deploy/.env` is generated and ignored by Git. |
| `docs/` | Operations guide, knowledge-portal guide, ADRs, browser-readable architecture artifacts, and the screenshot-based user wiki. |
| `weave.yaml`, `scripts/` | The single configuration source and its `render` and `check` commands. |

The [knowledge portal guide](docs/wissensportal.md) explains the separation
between processing and publication. Under the normal workflow, only content
that a user explicitly releases is indexed.

### Knowledge memory (opt-in, unreleased)

With `KNOWLEDGE_MEMORY_MODE` set to `extractive` or `llm` in `weave.yaml`, Weave
keeps a condensed summary of every released document and an overview of every
knowledge space, rebuilt automatically after each change. Bots then answer
overview questions such as "Was ist im Wissensbereich X?" or "Welche Dokumente
gibt es zu Y?" from it, with sources, and only within what the asking person may
read ([ADR-0009](docs/adr/0009-wissensgedaechtnis.md)). Admins adjust mode, model and
limits and watch coverage and LLM usage under *Administration › KI ›
Wissensgedächtnis*.

### New in v0.7.42: search API for integrations

**`POST /v1/search` on Weave-API** returns passages instead of a bot answer —
for voice bots, agents and own services, with a personal API token or a
technical identity (`wti_…`, scope `search`). A request can skip reranking,
leave out weak hits (`min_score`), choose hybrid, semantic or lexical search,
set a time budget (`timeout_ms`), return one hit per document, and narrow the
search with `collections` and `filters` (`tags`, `document_type`, `language`,
`source`, `document_ids`, `max_classification`, `valid_at`) — never beyond the
caller's rights. Documents that are not valid today (frontmatter `valid_from`,
`valid_until` or `valid_to`) are left out unless `filters.valid_at` is `null`. Each hit says
how it may be used: `classification`, review and validity dates,
`document_status` and `answer_hint` from the frontmatter, `quality_grade`, and
a `citation_id` that survives re-indexing.

**Classification.** Owners mark a knowledge space, with exceptions per
document, as `public` (may be told to customers), `internal` or
`confidential`. It reaches the search through the signed event
[`document.metadata`](contracts/events/document.metadata.md) without
re-indexing and changes nobody's read access. Every existing space starts as
`internal`, so `max_classification: "public"` finds nothing until owners
change it. Search statistics per space (`GET /v1/search/statistics`) are
described in [ADR-0013](docs/adr/0013-such-statistik.md); the full reference
is [docs/api-referenz.md](docs/api-referenz.md).

Since v0.7.40, no LLM sees a knowledge space unless its owners set up their own
endpoint or an admin approved the global one
([ADR-0011](docs/adr/0011-llm-zugang-je-wissensbereich.md)); after that
upgrade no existing space is approved.

### New in v0.7.26: feedback, answer quality and freshness

**Feedback and knowledge gaps.** Under every chat answer people mark it as
*Hilfreich*, *Falsch* or *Veraltet*, optionally with a comment. Weave-API keeps
the rating and forwards it, together with every question the bot could not
answer from sources ("no sources, no answer"), to Weave-Ingest — anonymously,
without the name, account or team of the person who asked. Ingest bundles
similar unanswered questions per knowledge space and turns them, wrong or
outdated ratings, due reviews and possible contradictions into
**Prüfaufgaben** for the owners and members of the space (portal page
*Prüfaufgaben*, with a quality summary). `QUALITY_SIGNALS_ENABLED=false` on
Weave-API stops forwarding; ratings are still kept.

**Answer quality.** Citation markers and source cards open the cited passage
in place — the chunk highlighted between its neighbours, with heading path,
page and a link to the original — always within the reader's own rights. The
retrieval harness (`python -m app.cli eval`) adds Precision@k, nDCG@k and JSON
output; golden entries may carry an `answer:` block. Weave-Runtime evaluates
answers on the same golden set and compares models side by side
(`python -m app.eval_cli answers --bot … --endpoint A --endpoint B`), scoring
retrieval (context recall/precision), factual correctness (key facts, token
F1, optional LLM judge) and source grounding (faithfulness, citation coverage
and precision) separately, plus abstention on unanswerable questions. See
[services/retrieval/README.md](services/retrieval/README.md) and
[services/runtime/README.md](services/runtime/README.md).

**Freshness and changes.** Documents get a review date — from the frontmatter
field `review_due` or a space's review interval — and a reminder for the
responsible people when it comes up (Prüfaufgabe plus the webhook event
[`document.review_due`](contracts/events/document.review_due.md), e.g. to
n8n for mail). Versions can be compared section by section with a plain-language
summary. On the portal page *Änderungen* people ask "Was hat sich an unseren
Reiseregeln geändert?", subscribe to topics or spaces and get a feed of new and
changed documents they may read. After indexing, Weave-Knowledge flags passages
in different documents of one space that are very similar but state different
figures or dates as a *possible* contradiction for review — a heuristic, never
an automatic decision.

### New in v0.7.17

**Websites and intranet pages as sources.** Next to files and Confluence, a
knowledge space can import web pages: a website connection (no credentials,
HTTP Basic or a bearer token; form logins, SSO and Kerberos/NTLM are marked
unsupported) plus a source with a start page, a crawl scope (this page, its
section, or the whole host), linked PDF/Office documents and a refresh
schedule. Pages are fetched through the SSRF-safe fetcher, private-network
targets stay blocked until an admin releases them per connection, links to
other hosts are never followed and `robots.txt` is honoured. A refresh
re-imports only changed pages as a new document version.

**Source catalog.** *Wissensbereiche › Quellenkatalog* holds curated,
reusable sources (selected laws from gesetze-im-internet.de are seeded;
bylaws, public-authority information or vendor documentation fit the same
shape) with categories and search. Everyone may import from an entry into a
space they control, with the scope confirmed; only admins manage entries. An
entry is a template and never imports a whole domain.

**Provenance in the chat.** Sources from a website show the link and the
fetch date; a source marked as legal shows the legal status the page states
(`fetched_at`, `legal_status`, `source_kind: website`,
[contracts/internal-chat.md](contracts/internal-chat.md)).

### New in v0.7.16

**Running configuration and S3 backups.** *Betrieb & Sicherheit ›
Konfiguration* shows every setting with secrets masked, runs connection
checks for the database, Redis, S3 and the backup directory and exports the
configuration as `.env` or JSON; backups can be written to, listed in,
restored from and deleted in an S3 bucket
([docs/betrieb.md](docs/betrieb.md)).

Releases v0.7.3 to v0.7.15 are listed in
[services/ingest/CHANGELOG.md](services/ingest/CHANGELOG.md).

### New in v0.7.2

**Review portal.** Reviewers can *park* a document (decide later) next to
*don't release*; parked documents leave the "To review" list and have their own
filter. The review page pages through the queue ("document n of m"), the task
inbox collects open work and errors in one place, and a bulk release no longer
releases documents a reviewer skipped or parked
([docs/wissensportal.md](docs/wissensportal.md)). The bulk endpoint accepts the
new action `park`; `POST /api/v1/portal/documents/{job_id}/park` is new.
Knowledge-space names must be unique among the spaces a user can see.

### New in v0.7.1

**LLM endpoints per bot.** Under *Administration › Chat & LLM*, admins add
further named, OpenAI-compatible endpoints next to the central one, for
example a model with native tool calls. Each bot answers with the central
endpoint or one of these and can offer users a choice per chat; the chat
composer then shows a model picker. An agent-mode subagent can run on its own
endpoint, which must support tool calls. YAML bots set `model.endpoint` and
`model.endpoints` (`['*']` offers every enabled endpoint). An endpoint a bot
still uses cannot be deleted, and n8n bots keep the model of their flow.

**Documents without a knowledge space.** Documents that Knowledge indexed
before knowledge spaces existed carry no space and therefore no grants. New
bots now leave them out by default (`include_uncollected`); existing bots and
YAML bots without the setting keep them. After the update, run
`python -m app.cli reconcile-collections` in Weave-Knowledge once to move them
into their space ([docs/betrieb.md](docs/betrieb.md) section 3.2).

**Withdrawing orphaned documents.** `POST /api/v1/admin/knowledge/orphans`
compares the Knowledge index with Ingest and withdraws documents whose job or
knowledge space no longer exists: a dry run by default, then apply
([docs/betrieb.md](docs/betrieb.md) section 3.3).

Both web interfaces now lint with ESLint 10 and type-check with TypeScript 7.

### New in v0.7

**Horizontal scaling.** Every API service, both worker kinds and the MCP
server can run as several replicas. Ingest keeps originals, results and
images in PostgreSQL instead of on a shared file volume, so backend and
worker pods share no files; the Helm chart no longer creates the
`ingest-storage` PVC. In the chart, OCR runs in its own worker pool on the
queue `weave.ingest.ocr`; imports, webhooks and releases run in a second pool on
`weave.ingest.default` and never wait behind an OCR job; Compose has the same
split (`weave-ingest-worker` and `weave-ingest-worker-io`). An upload of up
to three files in the portal (API uploads opt in with `interactive=true`), a
reprocess or a profile comparison runs on the interactive OCR lane
`weave.ingest.ocr.interactive`, which every OCR worker serves in turn with the
bulk lane, so it does not wait behind a collection start. Each job carries a
claim token with a heartbeat, so a job interrupted by a crash or a scale-down
is requeued automatically and starts over. Autoscaling is off by default; when
enabled, the pools scale through a CPU HPA (it needs CPU `requests`, which the
chart leaves unset) or, for the OCR pool only, through KEDA by queue length
and running jobs. The chart computes the PostgreSQL connection
budget at render time and refuses to deploy when the replicas would exceed
`postgresql.maxConnections` (default 200). Rate limits (Weave-API in the
database, Weave-Ingest in Redis), runtime settings and
migration locks live in shared stores, so no replica holds state of its own
([docs/betrieb.md](docs/betrieb.md) section 13). This chart version is meant
for new installations: files stored on disk by earlier versions are not
migrated.

**SSO for MCP clients.** An MCP client such as VS Code can sign in through
Entra ID or Keycloak with OAuth (authorization code with PKCE). Weave-MCP
publishes OAuth protected-resource metadata, and Ingest verifies the access
token and maps it to an existing, active user — no account is created and no
team membership is taken from token claims
([docs/integrations/vscode-mcp-sso.md](docs/integrations/vscode-mcp-sso.md)).

The backup export is now streamed straight to the browser as an encrypted
archive from one consistent database snapshot; the separate ZIP download of
the `uploads/` and `results/` folders is gone, because those folders are.

### What has shipped since v0.2

Runtime can route a chat turn to an agent-mode bot with one or more configured
subagents: each has its own research scope (collections, filters, model,
search and time budget), and a bot with more than one subagent runs a
LangGraph orchestrator-worker pipeline that fans research out, merges the
results, and re-researches gaps within budget — with progress events streamed
to the chat while it runs (`services/runtime/README.md`). n8n-backed bots
stream incrementally instead of blocking for the whole turn, with a keepalive
so an hour-long turn stays connected. Besides a signed-in user and an n8n
delegation there is a third kind of caller: a **technical identity** — a
standalone, administered credential for an external integration, with
explicitly granted scopes (search, chat, documents), collections and bots, a
one-time `wti_...` token, rotation, revocation and an audit log. It works at
Weave-Tools (MCP and REST), Weave-API and the document routes of Weave-Ingest
([contracts/technical-identities.md](contracts/technical-identities.md)).
Weave-Ingest exports and imports every user, knowledge space, connection and
file into one passphrase-encrypted archive for disaster recovery
([docs/betrieb.md](docs/betrieb.md) section 12), and its admin console gained
on-demand index maintenance — re-embed everything, or rebuild the index from
stored releases — alongside a **Neu indizieren** action that re-delivers a
single already-released document, or a whole knowledge space, without
reprocessing it. The review portal filters documents by quality grade,
explains the grade it assigned, and can release, skip, or delete several
documents at once; each document shows where it came from and, once released,
who released it. A release can carry image artifacts — for example from a
Confluence page — which the chat then renders inline next to the answer.

### Administration and retrieval controls

The Ingest administration UI supports persistent overrides for bundled Runtime
bots. No admin file browser or unrestricted individual-file read endpoint is
exposed.
The **Suche & Modelle** screen configures embedding providers and optional
reranking, including an explicit **Aus** mode (`RERANK_PROVIDER=none`) and a
slider between lexical full-text and semantic vector search. Embedding model
or dimension changes require a complete reindex; reranking can be disabled
without reindexing.

The Helm chart exposes the deployment-level choice through `reranker.enabled`
and `config.retrieval.RERANK_PROVIDER`; use `reranker.enabled=false` and
`RERANK_PROVIDER=none` when reranking is not desired.

Each service also has its own README for service-specific details. Its
`.env.example` file applies when that service is run independently. The Compose
stack receives its configuration from `weave.yaml`.

### One configuration for all of them

`weave.yaml` declares each value once and maps the shared ones into every
service that consumes them. `scripts/weave_config.py render` writes the
gitignored `deploy/.env` from it; the file is never edited by hand. Secrets are
not stored in the repository — `weave.yaml` holds only the name of the
environment variable a secret is read from. The companion `check` command finds
the mismatches that would otherwise surface at a service boundary as an
unexplained 401 or 503.

## Technology stack

| Layer | Technology |
|---|---|
| APIs and workers | Python, FastAPI, Pydantic Settings, SQLAlchemy, Alembic, Celery |
| Web interfaces | Node.js 26, Next.js, React, TypeScript, Tailwind CSS |
| Persistent data | PostgreSQL with pgvector; separate `weave_ingest`, `weave_knowledge`, and `weave_api` databases |
| Queues and coordination | Redis with isolated logical databases and named Celery queues |
| Retrieval | HNSW vector search, PostgreSQL full-text search, Reciprocal Rank Fusion, cross-encoder reranking |
| Local CPU models | ONNX Runtime for multilingual E5 embeddings and the GTE multilingual cross-encoder for reranking |
| Integrations | Confluence, n8n, OpenAI-compatible chat endpoints, MCP |
| Deployment target | Container images, local Docker Compose, and Kubernetes/Helm for enterprise operation |

## Quick start

```bash
# 1. Provide secrets as environment variables through direnv, a password
#    manager, or a CI secret store. `render` reports every missing value at once.
python scripts/weave_config.py render      # writes deploy/.env
python scripts/weave_config.py check       # checks cross-service consistency

# 2. Build and start the stack. The large OCR worker is opt-in.
docker compose --env-file deploy/.env \
  -f deploy/docker-compose.weave.yml \
  -f deploy/docker-compose.local.yml \
  up -d --build

# 3. Start both ingest workers (OCR and IO). Without them, uploaded jobs remain
#    PENDING and imports, webhooks and releases do not run.
docker compose --env-file deploy/.env \
  -f deploy/docker-compose.weave.yml \
  -f deploy/docker-compose.local.yml \
  --profile ocr up -d weave-ingest-worker weave-ingest-worker-io
```

If port 3000 is already in use, export `FRONTEND_PORT=3002` and
`CORS_ORIGINS='["http://localhost:3002"]'` before rendering. `check` reports
when only one of these values is set. The knowledge portal then opens at
`http://localhost:3002`, and the chat interface at `http://localhost:3001`.
For the first administrator, set `BOOTSTRAP_ADMIN_USERNAME`, `BOOTSTRAP_ADMIN_EMAIL`
and `WEAVE_BOOTSTRAP_ADMIN_PASSWORD` before rendering. Ingest creates the account
after migrations when the user table is empty.

[docs/betrieb.md](docs/betrieb.md) documents all required and optional values,
shared-secret relationships, silent misconfiguration risks, authentication,
real model services, and the end-to-end self-test.

## Network design

The application containers share **one bridge network** (`weave_netbridge`),
so any of them can reach any other on its container port. PostgreSQL and Redis
sit only on a second, `internal: true` network (`weave_data`) together with the
services that own data. Between the application services, what
separates them is therefore **not the network but the bearer token each one
demands** — every service token is checked fail-closed, and an unset token
yields `503` rather than an open door.

![Weave network topology: browsers, n8n and MCP clients reach the five services published on
the host; Knowledge, Retrieval, Runtime, Tools REST and the model services have no host port,
and PostgreSQL and Redis sit on their own internal network.](docs/diagrams/network-topology.svg)

*Source: [docs/diagrams/network-topology.html](docs/diagrams/network-topology.html)*

Note what the diagram does *not* contain: Runtime never calls Tools. It only
hands the address on to an n8n flow, which then comes back into the platform
from the outside.

### What is published on the host

The Compose stack (`deploy/docker-compose.weave.yml`) publishes five host
ports, one per service that a client outside the stack needs:

| Port | Service | Who needs it |
|---|---|---|
| 3000 | Ingest portal UI | Users |
| 8000 | Ingest API | **Users** — the portal UI does not proxy; the browser calls this directly, so both 3000 and 8000 must be reachable |
| 3001 | Chat UI | Users |
| 8004 | Weave-API gateway | Browsers during the login redirect, plus optional OpenAI-compatible clients |
| 8008 | Tools MCP server (`/mcp`) | MCP clients and agents running outside the stack |

Knowledge, Retrieval, Runtime, Tools REST, Embeddings and Reranker publish no
host port; they are reachable only on the Compose networks. An n8n
instance that calls the Tools REST API has to join `weave_netbridge` (it is a
named network for exactly that purpose); a debug port mapping belongs in a
local override file.

Two warnings follow from this, and both apply to the shipped configuration:

- **Every published port binds `0.0.0.0`.** No `ports:` entry carries a bind
  address, so on a reachable host all five are exposed to the network. Prefix
  them with `127.0.0.1:` where a port only needs to be reachable locally, or
  keep the host behind a firewall.
- **There is no TLS anywhere.** The Compose stack in `deploy/` contains no reverse
  proxy, no ingress and no certificate handling (the Helm chart `deploy/charts/weave`
  can render Ingress objects, off by default and without hosts or TLS); every published port and every internal hop is
  plain HTTP. Terminating TLS in front of the stack is left to the operator
  (see [deploy/README.md](deploy/README.md)).

PostgreSQL and Redis have no host port either and sit only on the internal
`weave_data` network.

### Internal calls and how each one authenticates

| From | To | Purpose | Credential |
|---|---|---|---|
| Chat UI | Weave-API | Every chat request; the API base URL never reaches the browser | The user's session, forwarded server-side |
| Weave-API | Runtime | Run a chat turn, list bots (every `/internal` route except `/internal/bot-configs`) | `RUNTIME_API_TOKEN` |
| Weave-API | Retrieval | Resolve readable collections and forward search requests (`POST /api/v1/search`), always restricted to the caller's readable collections | `RETRIEVAL_API_TOKEN` |
| Weave-API | Ingest | Redeem the single-use login handoff code (ADR-0006) | `HANDOFF_SECRET` |
| Weave-API | Retrieval | Load a cited passage with its neighbouring chunks for the "open at passage" view, within the caller's read rights | `RETRIEVAL_API_TOKEN` |
| Weave-API | Ingest | Forward anonymous quality signals (answer feedback, unanswered questions), fetch released document images, resolve technical identities and read which knowledge spaces a person owns (search statistics) | `INGEST_SERVICE_TOKEN` (= `WEAVE_API_INGEST_TOKEN`, Ingest: `API_INGEST_TOKEN`) |
| Runtime | Retrieval | Hybrid search, collection scope, memory | `RETRIEVAL_API_TOKEN` (= `WEAVE_RUNTIME_RETRIEVAL_TOKEN`, Retrieval: `RUNTIME_RETRIEVAL_TOKEN`) |
| Runtime | Ingest | Fresh chat-provider snapshot and the managed n8n bots (ADR-0007) | `CHAT_CONFIG_SERVICE_TOKEN` |
| Ingest | Runtime | List the YAML bots for the bot administration (`/internal/bot-configs` only) | `INGEST_RUNTIME_TOKEN` (= `WEAVE_INGEST_RUNTIME_TOKEN`) |
| Ingest | Knowledge | Reindex, inventory, statistics, knowledge-memory status and rebuild (`/api/v1/internal/...`) | `Authorization: Bearer` `KNOWLEDGE_ADMIN_TOKEN` (= `WEAVE_KNOWLEDGE_ADMIN_TOKEN`) |
| Retrieval | Ingest | Effective retrieval settings (`/internal/retrieval-provider` only) | `INGEST_API_TOKEN` (= `WEAVE_RETRIEVAL_INGEST_TOKEN`, Ingest: `RETRIEVAL_INGEST_TOKEN`) |
| Runtime | n8n | Delegate a whole turn | `X-Weave-Signature` (HMAC over the exact body) and a target that must match `N8N_ALLOWED_BASE_URLS` |
| Tools | Retrieval | Search on the caller's behalf (`/search`, `/collections`, `/collections/lookup`) | `RETRIEVAL_API_TOKEN` (= `WEAVE_TOOLS_RETRIEVAL_TOKEN`, Retrieval: `TOOLS_RETRIEVAL_TOKEN`) |
| Tools | Weave-API | Resolve who owns a personal token | `INTROSPECTION_SERVICE_TOKEN` |
| Tools | Ingest | Resolve a technical identity or an MCP OAuth access token to a user and scope | `TOOLS_INTROSPECTION_TOKEN` |
| Ingest | Knowledge | `document.released` (the only regular indexing trigger), `document.metadata` (classification and review dates without re-indexing), `document.withdrawn`, `collection.updated`, indexing status | Events: `X-Weave-Ingest-Signature: v2=…`, an HMAC-SHA256 over timestamp, event id and raw body, with a ±60 s window and replay protection; indexing status: `X-Weave-Status-Signature` with the same key in its own signature context (the key is never sent as a header or bearer) |
| Knowledge | Ingest | Fetch the released Markdown snapshot and the collection registry | `WEAVE_INGEST_API_TOKEN` (= `WEAVE_KNOWLEDGE_INGEST_API_TOKEN`) |
| Knowledge | Ingest | Report possible contradictions; read the embedding, memory and chat-provider projections | `WEAVE_INGEST_API_TOKEN` |
| Knowledge, Retrieval | Embeddings, Reranker | Embed chunks and queries (Knowledge, Retrieval); rerank hits (Retrieval). Only once `EMBEDDING_PROVIDER`/`RERANK_PROVIDER` point at these services; the defaults `fake`/`none` never call them | `EMBEDDING_API_KEY` (Embeddings: `EMBEDDINGS_API_TOKEN`), `RERANK_API_KEY` (Reranker: `RERANKER_API_TOKEN`) |
| n8n | Tools REST | Search as the person who asked | `Authorization: Bearer` with a short-lived delegation token, plus `X-Tools-Service-Token` (`TOOLS_API_TOKEN`) unless `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false` |
| MCP client, n8n | Tools MCP | Search via MCP | `Authorization: Bearer` only (delegation, personal, technical-identity or MCP OAuth token), resolved on every tool call; no `X-Tools-Service-Token` |

Three of these are effectively master keys and deserve the strictest handling:
`INTROSPECTION_SERVICE_TOKEN` resolves the identity behind any personal token,
`WEAVE_INGEST_API_TOKEN` pulls the complete collection access map, and
`CHAT_CONFIG_SERVICE_TOKEN` retrieves the decrypted LLM provider key.
Every service token is one caller × one target and opens only that caller's
routes; no value may serve two of them (`render`/`check` refuse it). The
matrix lives in [contracts/technical-identities.md](contracts/technical-identities.md).

### Data stores

Three databases share one PostgreSQL cluster (ADR-0004): `weave_ingest`,
`weave_knowledge`, and `weave_api`. Ingest, Knowledge, and Weave-API each
connect with their own non-superuser role (`weave_ingest`, `weave_knowledge`,
`weave_api`) that owns only its own database; `PUBLIC` has no `CONNECT` on
them ([deploy/README.md](deploy/README.md), "Database roles"). Retrieval
reads Knowledge's database directly through the
`SELECT`-only role `weave_retrieval_ro`, because pgvector similarity and tsvector ranking have to run
as SQL *inside* the database (ADR-0005). The schema is therefore a contract —
[contracts/chunk-store.md](contracts/chunk-store.md).

Ingest stores uploaded originals, conversion results and extracted images in
`weave_ingest` itself, split into 4 MiB chunks; unreferenced objects are
garbage-collected. No service needs a shared file volume, and a worker copies
a job's original into a per-task temporary directory that it deletes
afterwards. Apart from the OCR worker's model cache (`paddlex_models`), the
only Ingest volume left in Compose holds backup archives
uploaded for a restore.

Redis is split by logical database only: `0` for Ingest, `1` for Knowledge
(ADR-0001), both behind one shared password. Retrieval, Runtime, Tools, and
Weave-API never touch Redis.

### Outbound connections

Required for a default start:

| From | To | Why |
|---|---|---|
| Docker host | `ghcr.io`, Docker Hub | Image pulls |
| Embeddings, Reranker | `huggingface.co` and its CDN | Model weights, downloaded on first start; cached in a volume afterwards |
| Ingest worker | `*.bcebos.com` (or `huggingface.co` with `PADDLE_PDX_MODEL_SOURCE=HuggingFace`) | PaddleOCR weights. Without this egress, jobs silently fall back to plain-text extraction |

Optional, and each one off by default: the LLM endpoint (`LLM_PROVIDER=fake`
until configured), n8n webhooks (`N8N_ALLOWED_BASE_URLS` empty disables
n8n-backed bots entirely), OIDC providers, Confluence imports, an
OpenAI-compatible vision endpoint, hosted embedding or rerank providers, and
user-configured export webhooks. Imports (Confluence, websites, REST APIs),
export webhooks, OIDC discovery and Ingest's own LLM calls (connection test,
document analysis, transcript refinement) go through an SSRF-hardened fetcher
that rejects private addresses unless the specific host is allowlisted —
opening the firewall alone is not enough. The LLM endpoint used by Runtime, the
embedding and rerank endpoints and the S3 endpoint are not filtered: an admin
chooses them as trusted targets, and they may be internal. Their secrets are
bound to the configured target instead: the environment/vault embedding or
rerank key is only sent while the endpoint equals the environment URL, a stored
key is dropped when its endpoint changes, the S3 connection test reuses the
running secret only for the running endpoint and access key ID, and an import
connection's credential must be re-entered when its base URL or OAuth token URL
changes.

Optional, AWS only, off by default (`VECTOR_BACKEND=pgvector`):

| From | To | Why |
|---|---|---|
| Knowledge (API + worker), Retrieval | `s3vectors.<region>.api.aws` (HTTPS); with IRSA also `sts.<region>.amazonaws.com` | Amazon S3 Vectors as an optional vector index ([ADR-0010](docs/adr/0010-s3-vectors-index.md), [betrieb.md §7.8](docs/betrieb.md)). Knowledge writes the index, Retrieval queries it; Postgres stays authoritative, and on an S3 error search falls back to pgvector |

[docs/firewall-requirements.md](docs/firewall-requirements.md) holds a
port-by-port connection matrix, but note its scope: it predates this repository
layout and covers only the Ingest service and its own Compose files. The section above is
the platform-wide picture.

## Authentication and authorization

Weave provides one account experience across the platform. Administrators
manage local users, teams, and OIDC providers in Ingest. Anyone who can sign in
there can use the chat with the same identity, regardless of whether the
account is local or federated. The API gateway does not maintain a second user
directory; it receives the identity through a short-lived, single-use handoff
code (ADR-0006).

Teams grant access to knowledge spaces. Runtime intersects the user's readable
collections with the bot configuration and any request filter before search.
n8n and MCP receive short-lived delegated scopes and cannot widen them. An
MCP client can also sign in with an OAuth access token from the configured
Entra ID or Keycloak provider; it resolves to an existing user, whose teams
come from Weave, not from the token. Shared
service credentials remain server-side and are checked fail-closed. Run
`python scripts/weave_config.py check` after every secret or endpoint change.

## Roadmap

Agent-mode bots, their LangGraph multi-subagent orchestration, and their
administration are implemented (`services/runtime/README.md`, "Agentenmodus
(LangGraph)"). What is still open:

- **Broader agent tool access** — a subagent calls exactly one tool today,
  `search_knowledge`. Letting a bot allowlist approved MCP servers or other
  explicit tools per subagent is not yet built; scope and permissions would
  still never exceed the requesting user's own team and collection access.
- **A real LLM provider in production for agent mode** — tested against
  `fake` and, where a bot declares `model.supports_tools`, `openai`; Ingest's
  central chat-provider configuration does not yet expose `supports_tools`
  itself, so Runtime falls back to the safe RAG path until that field exists.
- **`document`, `action`, and `complex` intents outside agent mode** — a bot
  that is neither n8n-backed nor agent-mode still answers these intents with
  a placeholder pointing to a later version.

## Testing

Every Python service has its own virtual environment and pinned requirements.
The Python version and exact test command may differ by service; the CI workflow
in `.github/workflows/pr-ci.yml` is the executable reference.

```bash
# services/tools, services/embeddings, services/reranker
cd services/<service>
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest -q

# services/ingest, services/knowledge, services/retrieval, services/runtime,
# and services/api
cd services/<service>
python -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
.venv/bin/pytest -q backend/tests

# services/chat and services/ingest/frontend
npm install
npm run lint
npm run typecheck   # TypeScript 7; `next build` and ESLint use the 6.0 API
npm test

# Configuration renderer and validator
services/tools/.venv/bin/python -m pytest scripts/tests -q
```

Pull-request CI runs only the service suites affected by a path change —
`.github/workflows/pr-ci.yml` has one job per service, gated on a path filter —
and fails a frontend build when `npm audit` reports a known high-severity
issue in a dependency that ships (devDependencies are not audited). The two model services skip their real-weight tests there
(`RUN_REAL_MODEL_TESTS`, `RERANKER_SKIP_MODEL_TESTS`) rather than download
several gigabytes per commit.

## Documentation

| Location | Contents |
|---|---|
| [docs/betrieb.md](docs/betrieb.md) | Authoritative operations guide |
| [docs/betriebshandbuch.html](docs/betriebshandbuch.html) | Browser-readable operations handbook |
| [docs/architektur.html](docs/architektur.html), [docs/architektur-detail.html](docs/architektur-detail.html) | System architecture and the detailed sequence of a knowledge query |
| [docs/bauplan.html](docs/bauplan.html) | Transformation plan and implementation status |
| [docs/glossar.html](docs/glossar.html) | Technical terms and their role in Weave |
| [docs/wissensportal.md](docs/wissensportal.md) | Knowledge spaces, release workflow, and indexing status |
| [docs/api-referenz.md](docs/api-referenz.md) | APIs for integrators: chat, OpenAI-compatible access, search, knowledge spaces and documents |
| [docs/integrations/vscode-mcp-sso.md](docs/integrations/vscode-mcp-sso.md) | Connecting VS Code to Weave-MCP through Entra ID or Keycloak SSO |
| [docs/plan-skalierung-datenbank.md](docs/plan-skalierung-datenbank.md) | Scaling over PostgreSQL: decisions, connection budget, and what is left for later |
| [docs/diagrams/](docs/diagrams/) | Standalone network-topology, platform, document-journey, agent-mode, external-access, user-flow and coding-agent diagrams |
| [docs/screenshots/user-wiki/](docs/screenshots/user-wiki/) | Sanitized screenshots covering the user and administrator interfaces |
| [docs/adr/](docs/adr/) | Architecture decision records |
| [contracts/](contracts/) | Data and API contracts between services |
| [SECURITY.md](SECURITY.md) | How to report a vulnerability, and what is in scope |
| [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) | Bundled and runtime-downloaded third-party components and their terms |

## License

From the next release on, Weave is licensed under the MIT License with the
[Commons Clause](https://commonsclause.com/) license condition ([LICENSE](LICENSE)):
you may use, modify and run it, including inside your organization, but not
sell it or a product or service (hosting, consulting, support) whose value
derives entirely or substantially from it. Releases published before this
change remain available under the plain MIT License.

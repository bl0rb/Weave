# <img src="docs/logo.svg" width="30" alt="" align="top"> Weave Ingest

[![License](https://img.shields.io/badge/License-MIT%20%2B%20Commons%20Clause-6C7686?style=flat-square)](../../LICENSE)

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white&style=flat-square)](backend/Dockerfile)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.141-009688?logo=fastapi&logoColor=white&style=flat-square)](backend/requirements.in)
[![Celery](https://img.shields.io/badge/Celery-5.6-37814A?logo=celery&logoColor=white&style=flat-square)](backend/worker.Dockerfile)
[![Next.js](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white&style=flat-square)](frontend/package.json)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white&style=flat-square)](docker-compose.yml)
[![Redis](https://img.shields.io/badge/Redis-7-FF4438?logo=redis&logoColor=white&style=flat-square)](docker-compose.yml)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white&style=flat-square)](docker-compose.yml)
[![Kubernetes](https://img.shields.io/badge/Kubernetes-Helm%20chart-326CE5?logo=kubernetes&logoColor=white&style=flat-square)](charts/weave-ingest)


Weave Ingest is a document processing platform powered by PaddleOCR that converts PDFs, Office files, Mails and images into structured Markdown for RAG and AI pipelines.

It is built for teams that need reliable ingestion quality, searchable outputs, and simple deployment options from standalone NAS Docker to Kubernetes.

Weave Ingest is the document compiler of the Weave system and is based on PaddleDoc. Its
frontmatter and event contracts — the shape every other Weave component relies on — live
in [`contracts/`](../../contracts/); the architectural decisions behind this transformation are
recorded in [`docs/adr/`](../../docs/adr/).

![Home page](../../docs/screenshots/user-wiki/01-portal-overview.png)

## Why Weave Ingest

Managing OCR and document normalization at scale gets messy fast. Weave Ingest gives you one workflow for ingestion, extraction, quality scoring, versioning, and retrieval-ready output.

- AI-first Markdown output with rich YAML frontmatter (source, hash, version, uploader, team, engine)
- **Document versioning built in** — re-uploading a changed file becomes version N+1 with full history; byte-identical re-uploads are detected and skipped
- Multiple OCR and vision profiles (fast OCR, layout-aware, VL, OpenAI-compatible) — **VL connections work as normal processing profiles**: any admin-configured vision-language endpoint shows up as `VL: <name>` in the File Task wizard and every re-run picker
- **Personal API tokens** — programmatic access via `Authorization: Bearer`, no cookie handling
- **Email files** — upload an `.eml` like any other file: the body and every supported
  attachment become one Markdown document (the former raw-mail API `POST /api/v1/mail/messages` is removed)
- **Confluence import with real hierarchy** — imported pages carry breadcrumb frontmatter (`space`, `confluence_path`, `parent_title`, `depth`), navigation pages are flagged, parents get `children_titles`, and an opt-in toggle turns the breadcrumb into filterable job tags; runs can be edited and re-run from their own history
- Folder and tag organization, search, quality grades, JSON export per job
- Queue-based processing with backend + worker separation; worker logs live in the admin console
- User accounts with team visibility, local login and OIDC SSO (Keycloak, Microsoft Entra ID), with Entra-friendly claim resolution and sign-in events visible in the admin Logs tab

## Get Started

Choose your deployment mode:

| Mode | Best for | Command |
|---|---|---|
| Standalone Docker | Everyone — Windows, macOS, Linux, NAS | `./scripts/init-env.sh && docker compose up -d` |
| Docker (Dev/Single Host) | Contributors building the images from source | `./scripts/init-env.sh && docker compose -f docker-compose.dev.yml up --build` |
| Docker + NVIDIA GPU | Windows Docker Desktop with GPU-enabled worker profile | `wsl bash scripts/init-env.sh; docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d` |
| Kubernetes (Helm) | k3s/k8s clusters and scale-out deployments | `helm upgrade --install weave-ingest ./charts/weave-ingest -n weave-ingest --create-namespace --set auth.secretKey.value=$(openssl rand -hex 32) --set redis.auth.password=… --set database.host=… --set database.passwordSecret.name=…` (see [Kubernetes (Helm)](#kubernetes-helm)) |

### Standard Deployment (No Kubernetes)

One file, every platform: `docker-compose.yml` pulls the prebuilt GHCR images and
keeps all data in Docker-managed volumes, so the same `docker compose up -d` works
on Windows, macOS, Linux and a NAS — no directory to create, no ownership to fix.
To place the data on a specific share or disk instead, see
[Storing data on a NAS share](#storing-data-on-a-nas-share) below.

```bash
# Generates SECRET_KEY, POSTGRES_PASSWORD and REDIS_PASSWORD into .env.
# The compose files have no fallback values for these on purpose — a default
# that ships in the repository is a published secret, and SECRET_KEY is the
# key every stored OIDC client secret, Confluence credential and VL API key
# is encrypted under. Compose refuses to start until they are set.
./scripts/init-env.sh
# In .env set BOOTSTRAP_ADMIN_USERNAME, BOOTSTRAP_ADMIN_EMAIL and BOOTSTRAP_ADMIN_PASSWORD.
docker compose up -d
```

Further environment values go into the same `.env` next to the compose file — see `.env.example`:

```bash
POSTGRES_USER=weave_ingest
POSTGRES_PASSWORD=change-this
POSTGRES_DB=weave_ingest
WEAVE_INGEST_TAG=latest
WEAVE_INGEST_PUBLIC_API_URL=http://NAS_IP:8000    # optional — see below

# Since v1.1.0 (authentication):
SECRET_KEY=generate-with-openssl-rand-hex-32   # signs OIDC state, encrypts stored secrets — always required; change only via docs/betrieb.md
REDIS_PASSWORD=change-this-too
PUBLIC_API_URL=http://NAS_IP:8000              # backend URL used for OIDC redirect URIs
CORS_ORIGINS=["http://NAS_IP:3000"]            # your frontend origin(s); no wildcard — cookies are credentialed
```

**The two API URLs are different variables and easy to mix up:**

| Variable | Read by | Must be reachable by |
|---|---|---|
| `PUBLIC_API_URL` | backend, server-side | your OIDC provider (builds the redirect URI) |
| `WEAVE_INGEST_PUBLIC_API_URL` | frontend, handed to the browser | the browser (and it goes into the CSP `connect-src`) |

`WEAVE_INGEST_PUBLIC_API_URL` is optional. Left unset, the frontend derives
`<page protocol>//<page hostname>:8000`, which is correct whenever backend and
frontend share a host — the usual case. Set it only when a reverse proxy serves
the API under a different name, and then give it the **same host as the page in
the address bar**: mixing `localhost` and an IP makes the browser treat the
session cookie as cross-site, `SameSite=lax` drops it, and login succeeds with
200 while every following request returns 401. Every origin you open the UI
under also has to be listed in `CORS_ORIGINS`.

Endpoints:

- Frontend: `http://NAS_IP:3000`
- Backend: `http://NAS_IP:8000`

First run: set `BOOTSTRAP_ADMIN_USERNAME`, `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD` in `.env` before the first start; the backend creates that admin once while no user exists (there is no anonymous setup page). Everything else requires a login from then on. Database migrations run automatically on backend startup.

### Storing data on a NAS share

The named volumes of the standard file live wherever Docker keeps its data and are
the right default everywhere. When the data has to sit on a particular share —
because that is what your backup covers, or because the volume needs to be on a
larger disk — overlay `docker-compose.nas.example.yml`, which redirects the four
volumes to host paths and changes nothing else:

```bash
# copy it, point it at your own share, then:
docker compose -f docker-compose.yml -f docker-compose.nas.example.yml up -d
```

The directories must exist and belong to the container UIDs (999 for Postgres and
Redis, 1000 for backend and worker) — the file spells the commands out. Linux hosts
and NAS boxes only: on Docker Desktop a bind mount cannot be `chmod`ed to `0700`,
which Postgres requires for `PGDATA`, so `initdb` fails there. Windows and macOS
should stay on the named volumes.

### Docker (Local Build)

For contributors changing backend, worker or frontend code — builds every image from
this checkout and publishes Postgres and Redis on the host. It runs under its own
compose project name, so it never touches the volumes of a standard install on the
same machine.

```bash
docker compose -f docker-compose.dev.yml up --build
```

Endpoints:

- Frontend: `http://localhost:3000`
- Backend: `http://localhost:8000`

### Kubernetes (Helm)

Quick install from local chart:

```bash
helm upgrade --install weave-ingest ./charts/weave-ingest \
  --namespace weave-ingest --create-namespace \
  --set auth.secretKey.value=$(openssl rand -hex 32) \
  --set redis.auth.password=$(openssl rand -hex 32) \
  --set database.host=<postgres-host> \
  --set database.passwordSecret.name=weave-ingest-db-secret
```

Install from GHCR OCI chart (chart version = release tag without `v`, e.g. `0.7.42`):

```bash
helm install weave-ingest oci://ghcr.io/bl0rb/charts/weave-ingest --version 0.7.42 \
  --namespace weave-ingest --create-namespace \
  --set auth.secretKey.value=$(openssl rand -hex 32) \
  --set redis.auth.password=$(openssl rand -hex 32) \
  --set database.host=<postgres-host> \
  --set database.passwordSecret.name=weave-ingest-db-secret
```

Since chart 1.1.0 a `SECRET_KEY` is required — the chart refuses to render without `auth.secretKey.value` or `auth.secretKey.existingSecret` (prefer the latter in real deployments, e.g. provisioned via External Secrets Operator). The chart also no longer generates a Redis password: set `redis.auth.existingSecret` or `redis.auth.password`, otherwise rendering fails; an existing installation keeps its previously generated Secret `<release>-redis-auth` and names it in `redis.auth.existingSecret` to keep the password. More chart options and examples are in [charts/weave-ingest/README.md](charts/weave-ingest/README.md).

## Core Features

- Upload via drag and drop or file picker (PDF, DOCX, PPTX, XLSX, XLS, PNG, JPG, JPEG, EML, MD, XML, VTT). Of an uploaded `.md` file's own frontmatter only `valid_from`, `valid_until`, `valid_to`, `document_status`, `answer_hint`, `document_type` and `language` are kept; every other key, `tags` included, is dropped
- **Content-hash document versioning**: same-named uploads within a team become version chains with full history; identical content is deduplicated
- Job lifecycle `PENDING -> RUNNING -> FINISHED / FAILED` with adaptive live updates, owner attribution on every row
- Folder tree navigation, tags, search and filtering, date ranges, status chips and a job-type filter (single file / collection / Confluence import / mail)
- A/B/C document quality gate per job
- Versioned markdown editing on the job detail page, reachable straight from a jobs-table row action
- **JSON export per job** — metadata, uploader, processing details, and markdown in one file
- VL connections double as selectable processing profiles for regular uploads
- **Personal API tokens** for programmatic access (created on the Settings page, shown once, stored hashed)
- **Individual email uploads** — upload `.eml` files in the knowledge portal; body and supported attachments form one document, reviewed and released like other files. The separate Mail API has been removed.
- **Confluence import** with hierarchy-aware frontmatter, an opt-in hierarchy-as-tags toggle, and an "Edit & run again" action that reopens a past run's settings
- Jobs can be re-run with a different profile from either the jobs table or the job detail page
- **Worker logs in the admin console** — level/worker/text filters, auto-refresh, tracebacks — alongside a Logs tab entry for every sign-in (OIDC and local)
- Password-gated view/download/edit/delete per job
- OpenAI-compatible page-by-page vision profile
- User accounts with per-user/team data visibility, local login and OIDC SSO
- Admin console for knowledge areas, n8n-backed bots, agent-mode subagents, users, teams, identity providers, worker logs, sign-in logs, Paddle runtime settings, VL connections, retrieval providers, technical identities, disaster-recovery backup/restore, and a read-only view of the running configuration with connection checks
- Retrieval provider keys use a clear precedence: an encrypted Admin-UI override wins; otherwise the key and provider settings come from the deployment environment or Vault-injected environment variables. The UI shows only the source (`admin`, `env/vault`, or `none`) and never exposes the secret.
- **Encrypted, authenticated disaster recovery**: export/import every user, knowledge space, connection and file into one `.weave-backup` archive (format 2, AES-256-GCM over the whole archive; format-1 `.weave-backup.tar.gz` archives are no longer restored), downloaded or written to an S3 bucket from the admin console, or with `python -m app.cli backup export|import` — see `docs/betrieb.md` section 12.
- **Index maintenance**: re-embed the whole corpus or rebuild the index from stored releases on demand, and re-index a single document or an entire knowledge space from the review page without reprocessing it.
- **Technical identities**: standalone credentials for an integration outside Weave — explicitly granted scopes (search, chat, documents), knowledge spaces and bots, a one-time `wti_...` token, rotation, revocation and an audit log. Each can have its own search defaults, filters, a `max_classification` limit and a rate limit for Weave-API. See `contracts/technical-identities.md`.
- **Classification**: every knowledge space says whether its content may be told to customers (`public`), is for staff only (`internal`, the default) or `confidential`, and a document can have its own exception. It travels to the search without a new index run and limits `POST /v1/search` of Weave-API; it changes nobody's read access.
- **Quality-grade filtering, explanations and bulk actions** in the review portal: filter any document list by grade (A/B/C/none), see the signals and thresholds behind a grade, and release, skip or delete several documents at once.
- **Document provenance**: every portal document shows its source (upload, Confluence, website, API record, mail) and, once released, who released it.

## Product Walkthrough

### Navigation

The main navigation follows the knowledge workflow: **Übersicht**, **Wissensbereiche**, **Quelle hinzufügen**, **Verarbeitung**, **Prüfen & freigeben**, and **Chat**. Administration opens the inventory of all knowledge areas, owners, reader teams, and processing counts. Technical tools are under **Administration → Werkzeuge**; Confluence connections are also linked from the source form.

### Home (`/`)

The 1–2–3 journey starts with **Wissensbereich anlegen**, which opens `/knowledge/new` directly. Saving continues to source selection with that area preselected. Repeated header actions are omitted when the same action appears in the empty state.

### Sources (`/sources/new`)

Choose the knowledge area, the source (files, Confluence, website/intranet, API/REST interface or an entry of the source catalog), and a processing profile. **Standard – schnell** maps to StructureV3 tiny, **Gründlich – komplexe Dokumente** to StructureV3 medium; enabled VL connections are also offered. Confluence page text is imported directly and the profile applies to supported attachments. On upload completion the form is replaced by a brief result and two next steps: add more sources or inspect processing. Email files use this same flow.

### Processing (`/processing`)

Search and filter waiting, running, finished and failed jobs, including older jobs without an area. Visibility follows the existing owner/team/admin boundary. Polling runs only while the tab is visible. Processing, manual approval, handoff and indexing are distinct states; finished processing never claims completed indexing. See [Wissensportal](../../docs/wissensportal.md).

### Jobs (`/jobs`)

![Jobs](../../docs/screenshots/user-wiki/13-job-management.png)

Browse all jobs with folder tree, All/Running/Completed/Failed filter chips with counts, a job-type filter, quality grades, and version badges — `v2` marks documents that were re-uploaded with changed content. Every row action is an icon button with a hover tooltip: download, restart, retry with a lower profile, re-run with a different profile, edit markdown, send to an explicitly selected export webhook, delete. The Used Profile column shows compact codes like `ocr6m+v3` (full name on hover), and jobs processed by a VL connection show its name.

### Job Detail (`/jobs/{id}`)

Review metadata, quality gate, and processing info; preview or edit markdown (an "Edit markdown" toolbar button jumps straight into edit mode); download the result as Markdown or JSON; re-run with a different profile. The **Versions** table shows the full history of the document — who uploaded which version when, with content hashes — and links to every prior version.

The job's `processing_info.attempts` (API: `GET /api/v1/jobs/{id}`) lists every processing attempt: worker host, queue, publish time, start and end, and how it ended (`finished`, `fallback`, `failed`, `stopped`, or `lost` with a cause: `heartbeat_stale`, `reclaimed`, `worker_died` with its signal, `hard_time_limit` or `admin_requeue`). `execution.recoveries` counts the worker losses in a row that count toward `JOB_MAX_RECOVERIES` (`heartbeat_stale`, `reclaimed`, `worker_died`); manual requeues show only in `attempts`.

### Email uploads

Upload individual `.eml` files through `/sources/new`. Supported attachments are processed into the same Markdown document; unsupported or failed attachments are marked as skipped. Review and release the whole result. The separate `/api/v1/mail/*` API and inbox are removed; existing database rows and attachment jobs remain. See [Email file uploads](../../docs/integrations/mail-ingestion.md).

### Imports (`/imports`)

Confluence import runs, each with a status and page count. Every imported page's frontmatter carries `space`, `confluence_path` (ancestor titles down to its parent), `parent_title`, and `depth`, plus a `> Confluence: A › B › C` breadcrumb line at the top of the body — so RAG chunking keeps hierarchical context beyond the first chunk. Pages that are essentially link lists are flagged `is_navigation: true`; parents get `children_titles`. An opt-in **Use hierarchy as tags** toggle on the import wizard turns breadcrumb parts into job tags so the Jobs list can filter by section; at release the snapshot carries them like every document's tags, so they also reach the search's `tags` filter. Any run can be reopened via **Edit & run again**, which prefills the wizard with that run's connection, scope, and options and starts a fresh run — history and page-version chaining stay intact.

### Connections (`/connections`)

Every user configures the external systems their account talks to, in two groups of tabs: **External services** (Confluence — create, test, rename, delete connections, and per connection any number of imports with their target knowledge space, auto-sync interval, last run, "sync now", edit and remove; generic signed export webhooks for explicitly selected jobs/import runs) and **AI models** (**VL Models** — administrators get the full CRUD panel, everyone else a read-only list of the enabled connections so they can see what a processing profile can run against). These export webhooks are optional integration adapters; they are not the n8n chat-agent path.

**Portal publication is explicit.** `document.processed` acknowledges authenticated processing with `awaiting_release`; Weave-Knowledge indexes only the immutable, owner/admin-approved [`document.released`](../../contracts/events/document.released.md) snapshot. Delivery status is not index completion.

### Settings (`/settings`)

Create personal API tokens for programmatic access. Tokens are shown exactly once, stored as a hash, support optional expiry, and can be revoked anytime. Token management itself requires a browser session — a leaked token cannot mint replacements.

### Admin Console (`/admin`)

Tabs: **Knowledge Areas** (all collections including other owners' and empty ones), **Users** (roles, teams, activation, password resets, assigning legacy ownerless jobs), **Teams**, **Bots** (n8n-backed bots and agent-mode subagents), **Technical Identities** (standalone credentials for integrations — scopes, granted knowledge spaces and bots, one-time token, rotation, revocation, audit log), **Identity Providers**, **Chat & LLM** (the central chat-provider configuration Weave Runtime reads, ADR-0007), **Search & Models** (embedding/reranker provider, the lexical/semantic slider, and **Index Maintenance** — re-embed everything or rebuild the index from stored releases), **Logs**, **VL Connections**, **Paddle** (default OCR profile; the time limit shown read-only is the enforced Celery soft limit, `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS`, by default 1500 s, hard 1800 s), **Backup & Restore** (disaster-recovery export/import as a download or to S3, see `docs/betrieb.md` section 12), **Configuration** (running settings with secrets masked, UI-managed settings, checks for database/Redis/S3/backup directory, an S3 test with a copyable env block, `.env`/JSON export; see `docs/betrieb.md` section 11.1), and **Tools**.

**Registering an OIDC provider (Keycloak, Microsoft Entra ID, ...):** add it under **Admin → Identity Providers** with the issuer URL, client ID/secret and scopes from your IdP. In the IdP's app registration, set the redirect URI / callback URL to:

```
{PUBLIC_API_URL}/api/v1/auth/oidc/{slug}/callback
```

`{slug}` is the URL-safe identifier you choose in the "Slug" field (e.g. `entra`), and `{PUBLIC_API_URL}` is the backend's externally reachable base URL (`PUBLIC_API_URL` above / `auth.publicApiUrl` in the Helm chart). Example for slug `entra`: `https://weave-ingest.example.com/api/v1/auth/oidc/entra/callback`.

For IdPs like Microsoft Entra ID whose `preferred_username` is a UPN rather than an email, a per-provider **"Use email as username"** switch makes the claimed email the account's username at provisioning (and renames existing accounts on their next login, skipped safely on a collision). Claim resolution itself falls back through `email`, `upn`, `unique_name`, and `preferred_username`, then queries the userinfo endpoint as a last resort — best effort, never blocking the login.

**VL Connections** hold OpenAI-compatible vision endpoints: base URL, model, API key (encrypted at rest, never displayed again), and a per-connection system prompt — with a test button that reports latency. Internal endpoints (vLLM, LiteLLM, Ollama) are first-class citizens. Since 1.3.3, every enabled connection is usable as a normal processing profile (`VL: <name>`) in the File Task wizard, re-run dialogs, mail ingestion, Confluence attachment OCR and a portal document's profile comparison (the separate VL Benchmark has been removed).

**Logs** covers both worker output and sign-ins: worker logs stream the processing containers' output — level/worker/text filtering, auto-refresh, expandable tracebacks, identical under Docker Compose and Kubernetes (persisted via the database, no docker.sock required) — and sign-in events (OIDC and local logins, account provisioning, username/email syncs, failures and lockouts) are logged alongside them, with an OIDC claim diagnostic and no tokens, passwords, or full subject identifiers in the message text.

## OCR Profiles

| Profile | Typical Use |
|---|---|
| PP-OCRv6 Tiny | Fastest throughput, lowest resource usage |
| PP-OCRv6 Small | Balanced speed and quality |
| PP-OCRv6 Medium | Higher OCR quality |
| PP-StructureV3 variants | Stronger table/layout extraction |
| PaddleOCR-VL 1.6 (0.9B) | Rich document understanding, best on GPU |
| OpenAI-compatible Vision API | Route each page to an OpenAI-compatible endpoint |

## API Quickstart

The fastest way to use the API programmatically is a **personal API token** (Settings → API tokens):

```bash
TOKEN=pd_your-token-here

# Upload a document
curl -H "Authorization: Bearer $TOKEN" \
  -F "file=@invoice.pdf" -F "profile_id=ppocrv6_tiny" -F "folder=finance" \
  http://localhost:8000/api/v1/upload

# Poll the job, then fetch the result as markdown or JSON
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/jobs/<job_id>
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/jobs/<job_id>/preview
curl -H "Authorization: Bearer $TOKEN" -o result.json \
  http://localhost:8000/api/v1/jobs/<job_id>/export.json
```

For individual email files, use the same collection upload as the portal (`POST /api/v1/collections/{id}/upload` with `profile_id`, which also starts the new job). See [Email file uploads](../../docs/integrations/mail-ingestion.md).

Browser-style session login works too (`POST /api/v1/auth/login` with a cookie jar); token management endpoints themselves always require a session.

Common endpoints:

- `POST /api/v1/upload` — upload one document (409 with `duplicate_of` if content is identical to the latest version). Optional form field `tags` (comma- or newline-separated, lowercased, deduplicated) becomes the job's tags and the `tags` frontmatter of the result; `POST /api/v1/collections/{id}/upload` accepts the same field. A new version of a document keeps its predecessor's tags and adds these. `GET /api/v1/jobs?tag=<name>` filters by tag. Tags hold for every version of a document: `PUT /api/v1/portal/documents/{job_id}/tags` replaces them, `GET /api/v1/portal/collections/{id}/tags` lists those in use; the snapshot stamps them from the job's tags at release, and changes reach Weave-Knowledge with `document.metadata` without indexing again
- `GET /api/v1/jobs` / `GET /api/v1/jobs/{id}` — list/detail
- `GET /api/v1/jobs/{id}/versions` — version history of the document
- `GET /api/v1/jobs/{id}/preview` / `/download` — markdown result
- `GET /api/v1/jobs/{id}/export.json` — structured JSON export (metadata + markdown)
- `PUT /api/v1/jobs/{id}/save` — edit markdown (creates an edit version)
- `GET /api/v1/vl-connections` — enabled VL connections (id, name, model)
- `PATCH /api/v1/auth/me` — change the caller's own preferences; fields left out stay unchanged, an empty body is a 422. `locale` sets or clears the UI language (`"de" | "en" | null`, 422 for any other value); `advanced_options_enabled` (`true | false`, browser session only) makes the portal's profile selectors list every processing profile the server offers instead of the curated ones, without changing any access right. `GET /api/v1/auth/me` and the admin user endpoints return both fields
- `POST /api/v1/auth/tokens` / `GET` / `DELETE /api/v1/auth/tokens/{id}` — API token management (session only)
- `GET` / `POST /api/v1/auth/admin/bots`, `PUT` / `DELETE /api/v1/auth/admin/bots/{id}` — centrally manage n8n-backed bots (admin; secret values are write-only), including who may use them: `public` or `grants` to persons and teams with the role `owner` or `user` (ADR 0008). The list sets `runtime_rejected` on an enabled bot missing from Weave Runtime's validated roster (usually a webhook URL outside `N8N_ALLOWED_BASE_URLS`); the Bots tab shows it as "Not in Chat"
- `GET /api/v1/auth/admin/bots/{id}/export?format=yaml|json`, `POST /api/v1/auth/admin/bots/import` — export a bot (managed or Runtime YAML) as a portable bot document and import one (multipart `file`, `dry_run`, `on_conflict=fail|overwrite`, optional `bot_id`; see `contracts/bot-document.md`). The secret becomes the `${WEAVE_SECRET}` placeholder and grants never travel; the import answers with a report of warnings and errors
- `GET /api/v1/bots`, `PATCH /api/v1/bots/{id}` — bot owners maintain description, system prompt, knowledge spaces (only ones they may read), source requirement and the users of their bot; the connection and the owners stay with the administrators
- `GET /api/v1/internal/bots` — enabled bot projection for Weave Runtime (service token; `Cache-Control: no-store`)
- `GET /api/v1/auth/admin/worker-logs` — worker logs (admin); `?job_id=` shows one job's lines from every worker it ran on (records written before migration 0079, and records outside a task, have no `job_id`)
- `GET` / `PUT /api/v1/auth/admin/retrieval-provider` — embedding, hybrid-search, and reranker configuration (admin; API keys are write-only)
- `POST /api/v1/admin/retrieval-provider/reindex`, `GET .../reindex-status` — guided embedding change: re-embed every chunk and knowledge card (`only_stale: true`: only those not on the configured model yet; `409` while a run is in progress), and poll progress counted by Knowledge (chunks and cards on the configured model, run phase, failures)
- `POST /api/v1/admin/knowledge/rebuild`, `GET .../rebuild-status` — admin index maintenance: rebuild the whole index from stored releases, and poll progress
- `POST /api/v1/admin/knowledge/orphans` — admin index maintenance: dry-run, then withdraw Knowledge documents whose job or space no longer exists (see `docs/betrieb.md` §3.3)
- `POST /api/v1/portal/documents/{job_id}/park` — set a review-portal document aside to decide later (clear it with the unskip endpoint)
- `POST /api/v1/portal/documents/bulk` — release, skip, park, unskip or delete several review-portal documents in one call
- `POST /api/v1/portal/documents/{job_id}/reindex`, `POST /api/v1/portal/collections/{collection_id}/reindex` — re-deliver an already-released document, or every release in a knowledge space, for re-indexing without reprocessing
- `PUT /api/v1/portal/documents/{job_id}/classification` — the document's exception to its space's classification, for all its versions: `{"classification": "public" | "internal" | "confidential" | null}` (`null` removes it; owners of the space and admins; 409 for a superseded version). `GET /api/v1/portal/documents/{job_id}` shows it as `classification: {classification, space_classification, can_edit}`
- `GET /api/v1/internal/owned-collections/{user_id}` — slugs of the knowledge spaces a person owns, for Weave-API's search statistics (service token of Weave-API; 404 for no valid person)
- `GET` / `POST /api/v1/auth/admin/technical-identities`, `PUT` / `POST .../rotate` / `POST .../revoke`, `GET .../audit` — manage technical identities and their `scopes`, `allowed_collections`, `allowed_bots`, `search_defaults`, `rate_limit_per_minute` and `log_search_questions` (admin; the raw `wti_...` token is shown once, on create or rotate). The last three apply to Weave-API only. In a `PUT`, a field left out stays unchanged, a sent `search_defaults` replaces the whole object, and `rate_limit_per_minute: null` removes the limit
- `Authorization: Bearer wti_...` — a technical identity with a `documents:read` / `documents:write` scope may read documents, releases and job status, upload (`profile_id` required) and re-index, only in its granted spaces and only on the routes listed in `TECHNICAL_IDENTITY_ROUTES` (`backend/app/api/deps.py`); everything else answers 403 (`contracts/technical-identities.md`)
- `GET` / `POST /api/v1/auth/admin/client-certificates`, `PUT` / `DELETE .../{id}` — central store of public client certificates for mTLS on the MCP server; a technical identity selects one with `auth_mode` `mtls` or `bearer_mtls` (admin browser session; 409 on delete while selected)
- `python -m app.cli backup export|import` — passphrase-encrypted disaster-recovery export/import of users, knowledge spaces, connections and stored documents (see `docs/betrieb.md` section 12; also reachable from **Backup & Restore** in the admin console)
- `GET /api/v1/stats`, `GET /api/v1/health`, `GET /api/v1/paddle/status`, `GET /api/v1/paddle/capabilities`

## Collections

A **collection** is a named batch-upload target with its own storage path, department/email defaults, and an optional password — the same thing behind the upload wizard's "collection" mode and `POST /collections/{id}/upload` / `/start`. Every collection now also carries a **slug** (a stable, lowercase-hyphen identifier — auto-derived from its name if you don't set one) and a **name**, a `description` (its purpose, required for new collections), `visibility`, `grants`, a `responsible_team` and its creator (`created_by`).

Rights on a knowledge space come only from its **grants** ([ADR 0008](../../docs/adr/0008-besitz-freigaben-metadaten.md)): a person (local or SSO account, by Weave-Ingest user id) or a team, with the role **owner** (settings, sharing, deletion), **member** (upload and maintain documents) or **reader** (use it in chat and search). Teams can be members or readers, never owners; for a team grant each person gets the lower of the grant's role and their own team role, and with several grants the highest wins. Administrators may do everything. `visibility: "public"` makes every user a reader; `"restricted"` leaves reading to the grants (fail closed). `POST /collections` makes the caller an owner, requires a non-empty `description`, and defaults `visibility` to `"public"` unless further `grants` are named. `PATCH /collections/{id}` replaces the whole `grants` list, validates every user/team id (422 on an unknown one) and keeps at least one owner. The registry's `read_teams`/`read_users` are computed from the grants, since every role includes reading.

Every document processed through a collection carries that collection's slug in its frontmatter (`collection: <slug>`, plus `collection_name` for display) — this is what lets a downstream RAG pipeline resolve "which collection is this chunk from" back to an access policy, without ever needing to look inside the document itself.

- `POST /api/v1/collections` — create (`name`, optional `slug`, required `description`, `visibility`, `responsible_team_id`, `grants`, `classification` (default `internal`), plus the existing `email`/`department`/`folder`/`subfolder`/`password`)
- `GET /api/v1/collections` — list collections the caller may read (grants, public spaces; admins see all). Each item carries the space's size for every role, readers included: `document_count` (current versions of all states; superseded versions and benchmark variants do not count) and `total_upload_bytes` (sum of their upload sizes). Both are `null` on every other collection response
- `PATCH /api/v1/collections/{id}` — rename or change the description/`visibility`/`responsible_team_id`/`grants`/`classification` (owner or admin; the stable slug never changes). Also queues the internal [`collection.updated`](../../contracts/events/collection.updated.md) freshness notification for Weave-Knowledge.
- `DELETE /api/v1/collections/{id}` — delete an empty knowledge area (owner or admin); with `with_content=true&confirm_name=<exact name>` also every document in it, released ones withdrawn from Knowledge first. Password-protected documents, active imports and assignments to a bot or an active technical identity always block deletion (ADR 0008)
- `GET /api/v1/collections/{id}` — detail, including the ids of jobs uploaded into it, the caller's `role`, `visibility` and `grants` (`[{user_id, team_id, role, name, team, is_active}]` — never email or any other personal field)
- `GET /api/v1/collections/registry` — **admin-only.** `{"items": [{slug, name, description, visibility, read_teams, read_users, memory_cards_enabled, chat_only, classification}, ...]}` for every collection, unfiltered by caller visibility; `read_teams` holds stable team ids (`teams.id`), never names, so renaming a team changes no access (same `{items: [...]}` envelope every other list endpoint here uses). `memory_cards_enabled` is the per-space switch for Knowledge's question/answer cards ("Wissenskarten", default `false`; consumers treat a missing field as `false`). `classification` (`public`, `internal` or `confidential`; missing or unknown counts as `internal`) says who the content may be told to and has nothing to do with `visibility: "public"`. This is the sync endpoint **Weave-Knowledge** polls to populate its own `collections` registry table, which **Weave-Retrieval** then reads to decide which collections a caller may search. It intentionally returns no document content or job data — identity/ACL metadata only, but that ACL metadata is the complete cross-team/cross-person access map of the system, so a non-admin caller gets 403. **The account whose token Weave-Knowledge uses for this sync must be an admin.**
- `GET /api/v1/directory/users?q=<text>&limit=<1..50>` / `GET /api/v1/directory/teams` — the person/team picker behind the grants: case-insensitive search over active users' username/team, and every team with its id and member count. This is where an operator looks up the team ids that file-defined Runtime bots (`permissions.teams`, `retrieval.filters.team`) need. Allowed for admins and for owners of at least one collection or bot (403 otherwise); never returns email or any other personal field, and `display_name` is always `null` today (this service has no per-user display name field yet).

Rather than relying solely on Weave-Knowledge's periodic poll against the endpoint above, `POST /api/v1/collections` and `PATCH /api/v1/collections/{id}` also queue a dedicated, signed [`collection.updated`](../../contracts/events/collection.updated.md) notification to Weave-Knowledge. Its payload contains only `event`, `timestamp`, and `slug`; it deliberately carries no ACL data (`visibility`/`read_teams`/`read_users`). Knowledge responds by re-pulling the admin-protected registry. This internal notification is not exposed through user-managed webhook subscriptions and is never sent to n8n.

## n8n agent access

The agent path starts at a chat request. Ingest does not push Collections or documents into n8n:

```mermaid
flowchart LR
   A[Chat] --> B[Weave API]
   B --> C[Weave Runtime]
   C -->|signed turn + delegated Collection scope| D[n8n agent flow]
   D -->|MCP or REST + delegated token| E[Weave Tools]
   E --> F[Retrieval]
   F --> G[Permitted Collections]
   G --> D
   D --> C
   C --> B
   B --> A
```

Runtime first resolves the intersection of user permissions, bot scope, and the optional per-request filter. It signs exactly that result into a short-lived Delegations-Token. n8n can then call Weave-Tools over MCP or REST, but it cannot widen the signed Collection scope. Runtime validates the sources reported by n8n against the same scope before returning an answer to the chat. See [`contracts/n8n-flow.md`](../../contracts/n8n-flow.md).

Generic user-managed webhooks remain available as an optional export adapter for explicitly selected jobs and import runs. They do not receive Collection ACL changes and are not required for the platform's indexing or chat flow. A job's or import run's delivery row is written in the same commit as its final status and enqueued only after it (outbox); a pending row whose message was lost is re-sent by the publication tick. Every attempt of one delivery carries the same `X-Weave-Ingest-Delivery-Id` header (the row id, not signed), the receiver's key for spotting a repeat; a manual resend is a new delivery with a new id. Over the per-user pending cap an event leaves a `failed` row with `pending-delivery cap reached`.

Portal-backed RAG ingestion still requires an explicit manual `document.released` snapshot after processing. Downloading an export or receiving `document.processed` does not grant publication.

## Deployment and Runtime Notes

### Upgrading an existing installation

Three changes in this release need a one-time step on hosts that were set up earlier:

1. **`docker-compose.nas.yml` is now just `docker-compose.yml`, and its data lives in named volumes.** The old name suggested the file was NAS-specific when it was in fact the deployment everyone should use, and its `./nas-data/` directory was a folder Windows and macOS hosts only ever created because a compose file demanded it. The standard file now uses Docker-managed volumes; the local-build file that previously held the `docker-compose.yml` name moved to `docker-compose.dev.yml`.

   Copy your existing data across once, then start the renamed stack:

   ```bash
   docker compose -f docker-compose.nas.yml down     # still the old file name
   for v in postgres:pgdata redis:redisdata storage:storage paddlex_models:paddlex_models; do
     docker run --rm -v "$PWD/nas-data/${v%%:*}:/from" -v "weave_ingest_${v##*:}:/to" \
       alpine sh -c 'cp -a /from/. /to/ 2>/dev/null || true'
   done
   docker compose up -d                              # new file name, no -f needed
   ```

   Verify the app comes up, then `rm -rf ./nas-data`. To keep the data on a host path instead of migrating it, use the `docker-compose.nas.example.yml` overlay — see [Storing data on a NAS share](#storing-data-on-a-nas-share).

2. **The containers no longer run as root** (UID/GID 1000 now, matching what the Helm chart already enforced). Named volumes need nothing from you — Docker seeds them from the image with the right ownership. Only if you bind-mount host directories via the NAS overlay do they have to be handed over:

   ```bash
   sudo chown -R 999:999   /your/share/postgres /your/share/redis
   sudo chown -R 1000:1000 /your/share/storage  /your/share/models
   ```

   The PaddleOCR model cache moved from `/root/.paddlex` to `/home/weave-ingest` inside the container; the compose files mount the new path already. Kubernetes deployments are unaffected — the chart set `runAsUser: 1000` all along.

3. **The compose files no longer carry fallback secrets.** If you never overrode `SECRET_KEY`, `POSTGRES_PASSWORD` or `REDIS_PASSWORD`, the stack was running with the values from this repository. Compose now refuses to start without them:

   ```bash
   ./scripts/init-env.sh   # fills in only the keys that are missing
   ```

   Careful with `SECRET_KEY`: keep the old value if you have stored OIDC client secrets, Confluence credentials or VL API keys — they are encrypted under a key derived from it and cannot be read with a new one. If it was the repository default, treat those credentials as compromised, generate a fresh key and re-enter them.

Firewall rules for restricted networks: see
[docs/firewall-requirements.md](../../docs/firewall-requirements.md) for the full
inbound/outbound connection matrix per component.

### Architecture

```text
frontend  (Next.js + TypeScript + Tailwind)
backend   (FastAPI + SQLAlchemy + Alembic + Celery)
postgres  (default in Docker compose)
redis     (queue/broker)
worker    (Celery worker; mirrors its logs into Postgres for the admin console)
```

Migrations run automatically on backend startup (Alembic, currently `0001` … `0084`).

### GPU Runtime (Windows + NVIDIA)

The published `weave-ingest-worker` image is CPU-only (`paddlepaddle` from PyPI). For a GPU worker, build the image locally with the CUDA wheel (amd64 only) and stack the runtime overlay `docker-compose.gpu.yml` (NVIDIA device reservation, VL default profile, solo worker pool) on top:

```powershell
# generate SECRET_KEY / POSTGRES_PASSWORD / REDIS_PASSWORD into .env
# (bash script: run via WSL as shown — needs an installed distro like Ubuntu —
# or from Git Bash without the wsl prefix)
wsl bash scripts/init-env.sh

docker compose -f docker-compose.dev.yml -f docker-compose.gpu.yml build --build-arg PADDLE_GPU=true worker
docker compose -f docker-compose.dev.yml -f docker-compose.gpu.yml up -d --build
```

The defaults target a desktop setup (`http://localhost:3000` / `http://localhost:8000`), so no further URL configuration is needed. Prerequisite: an NVIDIA driver for CUDA 12.9 (R575 or newer) on the Windows host — the GPU build installs `paddlepaddle-gpu` 3.4.0 from Paddle's `cu129` index; Docker Desktop's WSL2 integration handles the CUDA passthrough itself.

Behavior summary:

- Worker image includes `paddlepaddle-gpu` only when built with `--build-arg PADDLE_GPU=true` on amd64 (the published image and arm64 builds ship the CPU wheel)
- Runtime auto-detects CUDA and falls back to CPU
- GPU override switches default profile to `paddlevl_1_6_0_9b`
- Uses safer worker settings for CUDA stability (`solo`, concurrency `1`)

### Worker Scaling and Tuning

Scale workers (local-build dev compose only — `docker-compose.yml` pins `container_name: weave_ingest_worker`, which cannot be scaled, and the GPU overlay's solo-pool settings assume a single worker):

```bash
docker compose -f docker-compose.dev.yml up --build -d --scale worker=2
```

Memory-constrained baseline:

- `WORKER_MEMORY_LIMIT=2g` to `3g`
- `CELERY_WORKER_CONCURRENCY=1`
- `CELERY_MAX_TASKS_PER_CHILD=5`
- `OMP_NUM_THREADS=1`
- `ONNXRUNTIME_INTRA_OP_NUM_THREADS=1`

Memory and model load per job: a job that finishes, or fails with an error inside the worker child, records `execution.worker_memory`
(`rss_mb`: the worker child's resident memory at the end, from `/proc`, `null` without it;
`rss_peak_mb`: the child's peak since it started, `ru_maxrss`, the value Celery's
`--max-memory-per-child` compares; `tasks_in_child`: tasks this child has run, every task as
`--max-tasks-per-child` counts them; `ocr_jobs_in_child`: how many of them converted a document).
The peak covers every job the child ran so far, not only this one: with
`CELERY_MAX_TASKS_PER_CHILD=5` up to five. A job lost with its child (`worker_died`, an OOM kill, the
hard time limit) cannot report and has none. A job that finished on the PP-Structure or
PaddleOCR-VL pipeline also records `execution.pipeline_load` (`pipeline`, `cache_hit`,
`load_seconds`). PP-Structure is still built for every job (`cache_hit: false`); PaddleOCR-VL keeps
its pipeline per child. Failed jobs, the pypdf fallback (even after the pipeline was built), e-mails
with OCR'd attachments, remote VL profiles and Office and text formats record none. Queries:
`docs/betrieb.md` §13.

Queue wait: every Celery message carries the header `weave_enqueued_at`, the time it was published (ISO 8601, UTC). A redelivered message keeps it; a `task.retry()` is a new publish and gets a new one. A publication tick that starts more than `PUBLICATION_TICK_SECONDS` (30 s) after it was due logs the warning `publication tick started … s late` (only the tick that holds the chain's lock): usually the default queue is backed up or no I/O worker is free, sometimes the tick was redelivered after its worker was lost. The reaper, reconcilers and deliveries run late by as much.

Worker log capture (admin console): `WORKER_LOG_CAPTURE_LEVEL` (default `INFO`, independent of the console `--loglevel`) and `WORKER_LOG_RETENTION_MAX_ROWS` (default `20000`).

## OpenAI-Compatible Vision

Two ways to use vision-language models:

**1. VL connections (recommended)** — admins add any number of OpenAI-compatible endpoints under Admin → VL Connections (base URL, model, encrypted API key, per-connection system prompt) and test them from the UI. Every enabled connection is usable as a regular processing profile (`VL: <name>`) in the File Task wizard, re-run dialogs, mail ingestion, Confluence attachment OCR and a portal document's profile comparison — key decryption stays strictly inside the worker either way. Internal endpoints like vLLM/LiteLLM/Ollama work out of the box. The connection appends `/v1/chat/completions` to the base URL.

**2. `openai_vision` profile (env-based)** — a single global endpoint for regular processing:

```dotenv
OPENAI_API_BASE_URL=https://api.openai.com
OPENAI_API_BEARER_TOKEN=sk-your-key-here
```

Ollama example:

```dotenv
OPENAI_API_BASE_URL=http://host.docker.internal:11434
OPENAI_API_BEARER_TOKEN=ollama
```

Apply env changes without rebuilding images (pass the same `-f` file list your deployment uses, e.g. `-f docker-compose.yml -f docker-compose.gpu.yml`):

```bash
docker compose up -d --no-deps backend worker
```

**Errors and retries.** Each page is one request, bounded to 120 s in total. HTTP 429, 502, 503
and 504 and network errors are retried twice per page, a timeout once (the endpoint may already
have billed the page); the wait follows `Retry-After` (seconds or an HTTP date, at most 30 s),
otherwise 5 s and then 10 s. Any other error fails the page at once. When a page still fails, a
PDF ends `FAILED` with the endpoint's label and the page number in the message and
`execution.failure_kind: vl_extraction`, `vl_pages_done`, `vl_pages_total` and `vl_failed_page`
in its processing details; there is no pypdf fallback for these endpoint errors (PDFs over the
1000-page budget and unreadable PDFs still use it). The same holds for a missing
`OPENAI_API_BASE_URL`/`OPENAI_API_BEARER_TOKEN` on the env-based profile. Spreadsheets under a VL
profile keep their spreadsheet fallback. A PDF attached to an `.eml` is the exception: its failure
marks that attachment `(skipped: …)` and the mail still finishes. If the soft time limit stops a
VL PDF, the same page counters are recorded next to `failure_kind: soft_time_limit`.

**Time budget.** Each page is timed (rendering, request and retry waits); a finished VL job carries
`vl_timing` (`pages`, `seconds_total`, `seconds_max`) in its processing details. From the third
page on, and again after every page, the time so far plus the remaining pages at the median of
the last three page times is the projection. If it exceeds 80 % of the Celery soft time limit
(default 1500 s, so 1200 s), the PDF stops right away and ends `FAILED` with
`failure_kind: vl_time_budget`, the projection in the message, and the page counters and
`vl_timing` so far. A document that is too slow from the start stops after three paid pages; a
later slowdown stops it after the page whose projection crosses the budget; one slow page (a cold
model, one `Retry-After` wait) does not. A retry that could not finish before 95 % of the soft
limit is not attempted either and stops the PDF the same way. The budget follows the worker's
`CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` (not a declared switch in `weave.yaml` or the Weave chart;
the legacy chart sets it via `worker.celery.taskSoftTimeLimitSeconds`); there is no fixed page cap
below the 1000-page OCR budget. The budget is per document: several large VL PDFs attached to one
`.eml` share the task's soft limit without a joint projection.

## Security

Weave Ingest is built to run inside your own network. What is wired in by default:

| Area | Implementation |
| --- | --- |
| Sessions | Opaque database-backed tokens (not JWTs), stored as SHA-256, `HttpOnly` · `SameSite=Lax`, fixed 12-hour lifetime without sliding extension, revoked instantly on logout or deactivation. Sessions and personal tokens of an SSO account count only within 12 hours of its last SSO login (`users.oidc_validated_at`). `Secure` only when `PUBLIC_API_URL` is https or the request arrived over TLS (directly or via a proxy listed in `TRUSTED_PROXY_IPS`). With an https `PUBLIC_API_URL` the cookie is `__Host-weave_ingest_session` and the OIDC flow cookie `__Secure-weave_ingest_oidc_state`; the UI language cookie is `weave_ingest_lang` |
| Login | bcrypt, one constant-time verification on every path (no username enumeration), one generic error for every failure mode, a per-account lockout after 10 failed attempts, and a per-client rate limit. Behind a reverse proxy that limit is per client only once `TRUSTED_PROXY_IPS` names the proxy -- otherwise all clients share the proxy's one bucket. The first admin comes only from `BOOTSTRAP_ADMIN_*` |
| API tokens | `Authorization: Bearer`, stored as SHA-256, optional expiry, never mixed up with a browser session |
| Outbound requests | Every admin-supplied URL (OIDC discovery, Confluence import, VL endpoints) goes through `safe_fetch`: connection pinned to the validated IP (no DNS rebinding), every redirect hop re-checked, credentials dropped on origin change, cloud-metadata addresses blocked unconditionally |
| Secrets at rest | Every stored credential (OIDC client secrets, import credentials, VL, chat and retrieval provider API keys, managed-bot tokens, webhook secrets) under its own HKDF-separated Fernet key derived from the one `SECRET_KEY` ([ADR-0003](../../docs/adr/0003-secrets-strategie.md)) |
| Rows | Jobs, collections and mail scoped by owner and team; ownerless legacy rows are admin-only |
| HTTP | CSP, `X-Frame-Options`, `nosniff`, `Referrer-Policy`, `Permissions-Policy`, HSTS over TLS; CSRF checked via `Origin`/`Referer` on every state-changing request |
| Containers | All three images run as UID/GID 1000, `no-new-privileges` and `cap_drop: ALL` in compose, matching `securityContext` in the Helm chart |
| Supply chain | Actions pinned to commit SHAs, backend and worker dependencies hash-locked, `pip-audit` and `npm audit` run on every PR |

**Reviewed by:** the codebase was put through a security audit by **Claude Opus 5** on 2026-09-10 (authentication and authorization, injection, SSRF, secret handling, containers, CI and supply chain). Some findings from that audit are fixed and covered by the test suite; the rest are tracked internally.

**Two things worth knowing when you deploy:**

- `SECRET_KEY` is what makes the stored third-party credentials readable. Set it once via `scripts/init-env.sh` (or your secret manager) and keep it — changing it makes every stored credential unreadable (they have to be entered again) and is only done with the manual procedure in [docs/betrieb.md](../../docs/betrieb.md), section „Schlüsselwechsel Ingest-SECRET_KEY“ (backup export, new key, backup import).
- Self-hosted VL endpoints (vLLM, Ollama, LiteLLM) live on private addresses, which `safe_fetch` blocks by default. List them in `VL_PRIVATE_HOST_ALLOWLIST` (`["vl.internal:8000"]`), the same way `IMPORT_PRIVATE_HOST_ALLOWLIST` works for an internal Confluence. Cloud-metadata addresses stay blocked either way.
- Any private-address target needs an app-level allowlist on top of the firewall rule: an internal Confluence in `IMPORT_PRIVATE_HOST_ALLOWLIST`, a self-hosted VL endpoint in `VL_PRIVATE_HOST_ALLOWLIST`, or a generic export receiver in `WEBHOOK_PRIVATE_HOST_ALLOWLIST`. Entries are always `host:port` (a bare host is rejected at startup, it would open every port). A target that is reachable from inside the pod is still rejected with `is not an allowed target` until it is listed. Set the relevant value on every component that makes that outbound request and restart it — see [docs/firewall-requirements.md](../../docs/firewall-requirements.md#privateinternal-targets-need-an-app-level-allowlist-too).

To report a vulnerability, please open a GitHub Security Advisory rather than a public issue.

## Container images

This service's three images — `ghcr.io/bl0rb/weave-ingest-backend`, `-worker`
and `-frontend` — are published from the repository root, together with the
other eight and the Helm chart. Pushing a tag `vX.Y.Z` runs
[`.github/workflows/release.yml`](../../.github/workflows/release.yml): it runs
every service's test suite first, then builds and pushes each image tagged with
the version, and `latest` alongside it unless the tag is a pre-release.

`-backend` and `-frontend` are amd64 and arm64; `-worker` is amd64 only,
because building the paddlepaddle tree for arm64 under emulation costs hours
for an image whose GPU variant is amd64-only anyway.

To run an untagged state, or while changing something locally, use
`deploy/docker-compose.local.yml` — it overrides every `image:` with a build
context, so nothing is pulled.

## Troubleshooting

### Dashboard loads but stats/profiles/jobs stay empty (Windows)

Symptom: UI loads but API requests to localhost fail intermittently due to WSL2/IPv6 loopback forwarding.

Fix backend port forward — use the same `-f` file list your deployment runs with, or compose will silently switch the backend to the other stack's configuration:

```powershell
# prebuilt-image deployment (recommended GPU path):
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --force-recreate --no-deps backend

# local-build deployment:
docker compose -f docker-compose.dev.yml -f docker-compose.gpu.yml up -d --force-recreate --no-deps backend
```

IPv4 health check:

```powershell
curl.exe -s -o NUL -w "%{http_code}\n" http://127.0.0.1:8000/api/v1/health
```

### Worker warnings about model hosters (restricted egress)

If worker egress to the model download hosts is blocked and models come from a pre-warmed cache, set `PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True` in the worker environment (Helm: via `worker.extraEnv`; Compose: add it to the worker service's `environment:` block) to skip the ~9s connectivity check per model instantiation. Egress rules per component: [docs/firewall-requirements.md](../../docs/firewall-requirements.md).

## Local Development

Backend:

```bash
cd backend
python -m pip install -r requirements.txt
pytest -q
uvicorn app.main:app --reload
```

Frontend:

```bash
cd frontend
npm install
npm run build
npm run dev
```

## Roadmap

### RAG Quality Foundation

- [ ] Define measurable quality and retrieval benchmarks
- [x] Grade A/B/C document quality gate
- [x] Multi-model VL benchmark with comparison reports
- [ ] Add a regression-focused RAG evaluation harness

### Reliability and Operations

- [x] Worker logs in the admin console (portable, DB-backed)
- [x] Sign-in audit trail (OIDC and local logins, provisioning, lockouts) in the admin Logs tab
- [ ] Add deeper observability (queue depth, latency, retries, failures)
- [ ] Add stronger governance (stricter validation, RBAC)

### Delivery and Workflow

- [x] Automate multi-arch GHCR image publishing on release tags
- [x] Automate Helm OCI chart publishing to GHCR on release tags
- [x] Add PR CI gates (lint, tests, and build checks) via `.github/workflows/pr-ci.yml`
- [x] Pre-release (rc) tags that never move `latest`
- [ ] Add image signing/provenance verification and immutable release policy
- [ ] Expand security scanning and SBOM coverage

### Product and Ecosystem

- [x] Personal API tokens for programmatic pipelines
- [x] Document versioning with content hashes
- [x] JSON export per job
- [x] VL connections usable as normal processing profiles, not just benchmark participants
- [x] Confluence import hierarchy metadata (breadcrumbs, navigation flags, hierarchy-as-tags) for RAG chunking
- [ ] Improve batch progress and operator feedback UX
- [ ] Add vector DB export/webhook integrations

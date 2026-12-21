# Firewall / Network Requirements

Connection matrix for Weave Ingest deployments (Docker Compose and Kubernetes/Helm).
All rows are TCP. "Required" means the app cannot operate without it; "optional"
rows depend on the listed feature being used.

> **Scope.** This document predates the monorepo and covers **only the Ingest
> service** — its own `docker-compose.yml`, `docker-compose.dev.yml` and
> `docker-compose.nas.example.yml`, none of which are the platform stack under
> `deploy/`. For the platform-wide picture — all nine services, which host
> ports the Compose stack publishes, and the outbound connections the whole
> stack needs — see **[Network design](../README.md#network-design)** in the
> root README.

An important architectural note up front: **the browser talks to the backend
API directly** — the frontend container does not proxy API requests. Users
therefore need network access to *both* the frontend and the backend (or to
both ingress hosts).

## Frontend (Next.js)

| Direction | Peer | Port | Purpose | Needed |
|---|---|---|---|---|
| Inbound | User browsers / ingress controller | 3000 (or 443 via ingress) | Web UI | Required |
| Outbound | — | — | None. The frontend serves static/SSR content only; API calls originate from the browser. | — |

## Backend (FastAPI)

| Direction | Peer | Port | Purpose | Needed |
|---|---|---|---|---|
| Inbound | User browsers / ingress controller | 8000 (or 443 via ingress) | REST API (UI, session auth) | Required |
| Inbound | API clients and scripts | 8000 (or 443 via ingress) | REST API (personal-token or session auth) | Optional |
| Outbound | PostgreSQL | 5432 | Jobs, users, sessions, results | Required |
| Outbound | Redis | 6379 | Celery broker/results, runtime settings | Required |
| Outbound | OIDC identity provider (e.g. `login.microsoftonline.com` for Entra ID, or your Keycloak host) | 443 | OIDC discovery, JWKS, token exchange | Optional — only when OIDC login is configured |
| Outbound | Import sources: Confluence (`*.atlassian.net` for Cloud, or internal Server/DC `host:port`), websites, REST APIs | 443 / custom | Import source validation and synchronous test probes | Optional — imports |

## Worker (Celery)

No inbound connections — the worker listens on no port.

| Direction | Peer | Port | Purpose | Needed |
|---|---|---|---|---|
| Outbound | Redis | 6379 | Celery broker/results, runtime settings | Required |
| Outbound | PostgreSQL | 5432 | Job state, results | Required |
| Outbound | PaddleOCR model hosts: `*.bcebos.com` (default BOS source, e.g. `paddle-model-ecology.bj.bcebos.com`); `huggingface.co` + `cdn-lfs*.huggingface.co` when `PADDLE_PDX_MODEL_SOURCE=HuggingFace` | 443 | Runtime download of OCR model weights on first use / cold cache | Required for `ppocrv6_*`/`paddlevl` profiles unless the model cache is pre-warmed (persistent PVC / compose volume) or models are baked into the image. In the Helm chart the OCR pod's init container `model-warmup` (`ingestWorker.modelWarmup`, P3-23) downloads them (including the local `paddlevl` model) before the worker starts; without egress it logs an ERROR per profile and, unless `required: true`, the pod still starts: PDF/XLS(X) jobs then fall back to text extraction without OCR (empty for scans) with a WARNING, image jobs fail. |
| Outbound | Import sources: Confluence (`*.atlassian.net` for Cloud, or internal Server/DC `host:port`), websites, REST APIs | 443 / custom | Import crawl: page + attachment downloads run on the worker | Optional — imports |
| Outbound | OpenAI-compatible vision endpoint (host from `OPENAI_API_BASE_URL`) | 443 / custom | `openai_vision` profile sends page images for OCR | Optional — only with the `openai_vision` profile |

## PostgreSQL

| Direction | Peer | Port | Purpose | Needed |
|---|---|---|---|---|
| Inbound | Backend, Worker | 5432 | Application database | Required |
| Inbound | Migration job (Kubernetes only; runs the backend image) | 5432 | Alembic migrations | Required (K8s with `migrationJob.enabled`) |
| Outbound | — | — | None | — |

## Redis

| Direction | Peer | Port | Purpose | Needed |
|---|---|---|---|---|
| Inbound | Backend, Worker | 6379 | Celery broker/result backend, runtime settings, locks | Required |
| Outbound | — | — | None | — |

## Private/internal targets need an app-level allowlist too

Opening the firewall is necessary but **not sufficient** for any outbound peer
on a private address (RFC1918 `10/8`, `172.16/12`, `192.168/16`, loopback,
link-local, IPv6 ULA). Every admin-supplied URL goes through the backend's
SSRF-safe fetcher, which rejects such targets by default — so a host can be
perfectly reachable at the TCP level from inside the pod and the app will still
refuse it with `... resolves to a blocked address (<ip>)`.

Allow the specific host per integration (exact hostname match, no wildcards;
a bare `host` entry matches any port, `host:port` pins the port):

| Integration | Env var | Helm value |
|---|---|---|
| Confluence, website and REST-API imports | `IMPORT_PRIVATE_HOST_ALLOWLIST` | `importer.privateHostAllowlist` |
| Generic export webhook | `WEBHOOK_PRIVATE_HOST_ALLOWLIST` | `webhooks.privateHostAllowlist` |
| Vision-language endpoint | `VL_PRIVATE_HOST_ALLOWLIST` | `vl.privateHostAllowlist` |
| Chat LLM endpoints (central and per knowledge space: connection test, document analysis, transcript clean-up, contradiction check) | `CHAT_LLM_PRIVATE_HOST_ALLOWLIST` | not wired in this chart; platform chart `config.ingest.CHAT_LLM_PRIVATE_HOST_ALLOWLIST` |

A website or REST-API connection can instead be released for its own internal
target by an administrator; that adds exactly the connection's `host:port`,
never the whole host.

The env values are JSON lists (`["wiki.corp.internal"]`); the Helm values are
YAML lists rendered into them. Set them for **both** the backend and the worker
deployment — the test probe runs in the backend, while import crawls and export
delivery run in the worker (the chart wires the relevant values into both). The change is an
environment variable, so the pods must restart to pick it up.

The allowlist is re-evaluated on every redirect hop against that hop's own
hostname: if the internal server 3xx-redirects to a *different* internal host
(e.g. a canonical name or an SSO host), that host needs its own entry.
Cloud-metadata addresses stay blocked unconditionally and cannot be allowlisted.

## Deployment-specific notes

**Kubernetes / Helm chart**

- Only the frontend and backend Services need to be reachable from outside the
  cluster (via their ingresses, typically 443). Redis (bundled) and the model
  cache stay cluster-internal.
- With external PostgreSQL (the only mode the chart supports), backend, worker,
  and migration-job pods need egress to that database host on 5432.
- If worker egress to the model hosts is blocked, either allow the hosts above,
  route through a proxy (`worker.extraEnv`: `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`),
  switch the source (`PADDLE_PDX_MODEL_SOURCE`), and/or persist the cache
  (`worker.modelCache.persistence`) so the download happens once. These keys
  belong to the standalone chart `services/ingest/charts/weave-ingest`. In the
  platform chart `deploy/charts/weave` the cache is
  `ingestWorker.modelCache.persistence` (OCR pool only), and proxy and model
  source go through `config.ingest.HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` and
  `config.ingest.PADDLE_PDX_MODEL_SOURCE`. These reach every ingest pod
  (backend and both worker pools), so `NO_PROXY` must cover the in-cluster
  service names. With more than one OCR replica (`ingestWorker.replicas` or
  `autoscaling.ingestWorker.maxReplicas` > 1) the cache's `accessModes` must
  name `ReadWriteMany` (or `ReadOnlyMany` for a pre-filled `existingClaim`),
  or the render fails (see `docs/betrieb.md` §13).
- Cluster nodes additionally need registry access to pull images
  (`ghcr.io` + `pkg-containers.githubusercontent.com`, 443) — usually covered
  by cluster-level infrastructure rules.

**Docker Compose (standard: `docker-compose.yml`)**

- Published host ports: `3000` (frontend) and `8000` (backend) only. PostgreSQL
  and Redis stay on the internal compose network and must not be exposed.
- The worker persists models in the `weave-ingest_paddlex_models` volume, so
  model-host egress is only needed until the cache is populated. The
  `docker-compose.nas.example.yml` overlay moves the PostgreSQL, Redis,
  storage and model-cache volumes to host paths; it changes no ports and no
  egress.

**Docker Compose (development: `docker-compose.dev.yml`)**

- Additionally publishes `5432` and `6379` on the host's loopback interface
  (`127.0.0.1`) for local development convenience; `3000` and `8000` bind all
  interfaces as in the standard file. Use this file for development only.

# Weave Ingest Helm Chart

This chart deploys Weave Ingest in Kubernetes with a queue-style topology:

- `frontend` (Next.js)
- `backend` (FastAPI)
- `worker` (Celery)
- external PostgreSQL (required)
- optional bundled `redis`
- optional pre-install/pre-upgrade migration hook job

## Weave Ingest HA Queue Profile

This chart includes a Weave Ingest HA queue profile for production-oriented deployments:

- scale API (`backend.replicaCount`) and workers (`worker.replicaCount`) independently
- autoscale each with HPA
- run migrations once via a Helm hook job (`migrationJob.enabled: true`)
- no enterprise license feature flags

## Quick Start

Since chart 1.1.0 a `SECRET_KEY` is required (see [Authentication](#authentication)) —
every install/upgrade needs `auth.secretKey.value` or `auth.secretKey.existingSecret`,
and the value must stay stable across upgrades. Rendering also fails without a
Redis password (see [Redis authentication](#redis-authentication)) and without
`database.host` / `database.passwordSecret.name` (PostgreSQL is always external,
see [Database Configuration](#database-configuration-external-only)).

```bash
helm upgrade --install weave-ingest ./charts/weave-ingest \
  --namespace weave-ingest --create-namespace \
  --set auth.secretKey.value=<openssl rand -hex 32> \
  --set redis.auth.password=<openssl rand -hex 32> \
  --set database.host=<postgres-host> \
  --set database.passwordSecret.name=weave-ingest-db-secret
```

Install from GHCR OCI registry. A release publishes the chart with chart and
app version equal to the repository tag (e.g. `0.7.42` for `v0.7.42`), and
empty `*.image.tag` values default to that app version:

```bash
helm install weave-ingest oci://ghcr.io/bl0rb/charts/weave-ingest --version 0.7.42 \
  --namespace weave-ingest --create-namespace \
  --set auth.secretKey.value=<openssl rand -hex 32> \
  --set redis.auth.password=<openssl rand -hex 32> \
  --set database.host=<postgres-host> \
  --set database.passwordSecret.name=weave-ingest-db-secret
```

## Production-like Example

```bash
helm upgrade --install weave-ingest ./charts/weave-ingest \
  --namespace weave-ingest --create-namespace \
  -f ./charts/weave-ingest/examples/weave-ingest-ha-queue-oss.yaml \
  --set auth.secretKey.existingSecret=weave-ingest-auth
```

## Small Kubernetes Example (CPU + External PostgreSQL)

This example is for Kubernetes clusters (including lightweight k3s on NAS
hardware). It is not for standalone NAS Docker deployments.

Keep one replica per component, use conservative resources, and default to a
CPU OCR profile.

```bash
helm upgrade --install weave-ingest ./charts/weave-ingest \
  --namespace weave-ingest --create-namespace \
  -f ./charts/weave-ingest/examples/nas-cpu-external-postgres.yaml \
  --set auth.secretKey.value=<openssl rand -hex 32>
```

## GPU Worker Example (NVIDIA)

Runs the worker on NVIDIA GPU nodes with the PaddleOCR-VL profile; backend and
frontend stay on regular nodes. The published worker image is CPU-only: build
your own amd64 image with `--build-arg PADDLE_GPU=true`
(`services/ingest/backend/worker.Dockerfile`) and point `worker.image.repository`/`tag` at it.
The runtime falls back to CPU when no GPU is present.

```bash
helm upgrade --install weave-ingest ./charts/weave-ingest \
  --namespace weave-ingest --create-namespace \
  -f ./charts/weave-ingest/examples/gpu-worker-nvidia.yaml \
  --set auth.secretKey.value=<openssl rand -hex 32> \
  --set redis.auth.password=<openssl rand -hex 32> \
  --set database.host=<postgres-host> \
  --set database.passwordSecret.name=weave-ingest-db-secret
```

What the example sets ([examples/gpu-worker-nvidia.yaml](examples/gpu-worker-nvidia.yaml)):

- `worker.resources.limits."nvidia.com/gpu": 1` — schedules onto a GPU node
  (requires the NVIDIA device plugin / GPU Operator on the cluster)
- `worker.runtimeClassName` — set to `nvidia` only where the NVIDIA runtime
  is a dedicated RuntimeClass (typical with the GPU Operator); the example
  leaves it empty, which is correct on clusters whose GPU nodes default to
  the NVIDIA runtime (e.g. EKS accelerated AMIs, GKE GPU node pools)
- `worker.paddleDefaultProfile: paddlevl_1_6_0_9b` plus solo-pool Celery
  settings via `worker.extraEnv`, mirroring `docker-compose.gpu.yml`
- a toleration for the common `nvidia.com/gpu` node taint — adjust
  `nodeSelector`/`tolerations` to your cluster's GPU node labels
- a 30Gi model cache (`worker.modelCache.sizeLimit`); consider
  `worker.modelCache.persistence` so VL weights survive pod restarts

Keep `worker.replicaCount: 1` and `autoscaling.worker` disabled with this
preset: every additional replica demands a full `nvidia.com/gpu` (and stays
`Pending` without one), and the HPA's CPU-utilization metric is a poor
scaling signal for a GPU-bound solo worker.

## Important Notes

1. If `persistence.enabled=true`, your StorageClass should support `ReadWriteMany` so backend and worker can access shared files. With `persistence.enabled=false`, backend and worker fall back to per-pod `emptyDir` volumes at the storage path (non-persistent, not shared between pods) so they keep working as non-root.
2. Set `frontend.apiUrl` to a browser-reachable backend URL (usually your backend ingress host).
   The backend ingress routes only the public `/api/v1/<segment>` paths by
   default (`weave-ingest.backendPublicPaths` in `templates/_helpers.tpl`);
   `/api/v1/internal` and `/api/v1/quality` are service-token routes for other
   Weave services and stay inside the cluster. Leave
   `ingress.backend.hosts[].paths` empty to use that list; own paths `/`,
   `/api`, `/api/v1` or anything under `/api/v1/internal` or `/api/v1/quality`
   fail rendering, and `pathType` must be `Prefix` or `Exact`.
3. PostgreSQL must be external. Configure `database.*` and provide `database.passwordSecret`.
4. Default mode runs Alembic in backend startup (`backend.runAlembicOnStartup=true`).
5. For multi-replica backend setups, prefer `migrationJob.enabled=true` with `backend.runAlembicOnStartup=false`.
6. OCR profile defaults to CPU-safe `ppocrv6_tiny`; switch to a GPU-oriented profile only when your cluster nodes provide NVIDIA runtime/device plugin — see the [GPU Worker Example](#gpu-worker-example-nvidia) above.
7. Portal release (`document.released` to Weave-Knowledge) needs both `portal.knowledgeBaseUrl` (`PORTAL_KNOWLEDGE_BASE_URL`) and the shared secret from `portal.knowledgeWebhookSecret.existingSecret` (`PORTAL_KNOWLEDGE_WEBHOOK_SECRET`); without the secret `POST /api/v1/portal/documents/{job_id}/release` answers 503. `portal.privateHostAllowlist` is merged into `WEBHOOK_PRIVATE_HOST_ALLOWLIST` so the in-cluster Knowledge address is reachable. `frontend.chatUrl` becomes `WEAVE_CHAT_PUBLIC_URL`, the Weave Chat address the portal points to.

## Running without shared storage

Since app v1.0.12, `persistence.enabled=false` is a fully supported deployment
mode, not just a fallback: each `backend` and `worker` pod gets its own
private, non-persistent `emptyDir` at the storage path, and no volume is
shared between pods. This works because uploads, OCR results, and editor
versions are all persisted to PostgreSQL (as the single source of truth for
shared artifacts) rather than to the filesystem — the `emptyDir` is only used
as transient scratch space during a job's processing.

Practical implications:

- No `ReadWriteMany` StorageClass is required; `persistence.enabled=false`
  works on any cluster, including single-node/NAS setups with only
  `ReadWriteOnce` storage.
- Backend and worker pods can scale, restart, and reschedule independently
  without losing or diverging on uploaded files or results.
- If you front the backend with an ingress, the ingress controller's
  request body-size limit must be raised to cover `backend.maxUploadBytes`
  (or the app default of 100 MiB if unset). For ingress-nginx, set:

  ```yaml
  ingress:
    backend:
      annotations:
        nginx.ingress.kubernetes.io/proxy-body-size: "100m"
  ```

  Keep this value at least as large as `backend.maxUploadBytes` so large
  uploads aren't rejected by the ingress controller before they reach the
  backend.

  This also covers `.eml` mail files: they are ordinary uploads, capped by
  `backend.maxUploadBytes`. `mail.maxMessageBytes` is deprecated and has no
  effect (the raw-mail route `POST /api/v1/mail/messages` it capped has been
  removed).

## Scaling Logic

This chart supports two scaling modes for backend and worker:

1. Manual replicas:
  - Set `autoscaling.backend.enabled=false` and `autoscaling.worker.enabled=false`
  - Use `backend.replicaCount` and `worker.replicaCount`
2. HPA-managed replicas:
  - Set `autoscaling.backend.enabled=true` and/or `autoscaling.worker.enabled=true`
  - Deployments start at `minReplicas`
  - HPA scales up to `maxReplicas` based on CPU target — this needs
    `resources.requests.cpu` on the deployment; the chart defaults and
    `examples/weave-ingest-ha-queue-oss.yaml` leave `resources: {}`, and
    without a request the HPA has no utilization to act on

When HPA is enabled, deployment `replicas` is automatically aligned to `minReplicas`.

## Pod security / PSA

All templates (`frontend`, `backend`, `worker`, `redis`, and the
`migrationJob` hook) set restricted-compliant `securityContext` defaults, so
this chart passes the Pod Security Admission `restricted:latest` profile
out of the box on a namespace that enforces it:

- pod-level: `runAsNonRoot: true`, an explicit `runAsUser`/`runAsGroup`, and
  `seccompProfile.type: RuntimeDefault`
- container-level: `allowPrivilegeEscalation: false` and
  `capabilities.drop: ["ALL"]`

Defaults per component:

| Component | `runAsUser`/`runAsGroup` | `fsGroup` | Notes |
|---|---|---|---|
| `frontend` | 1000/1000 | - | matches the `node` uid in the `node:26-alpine` image |
| `backend` | 1000/1000 | 1000 (`fsGroupChangePolicy: OnRootMismatch`) | `fsGroup` keeps the storage PVC writable for a non-root user |
| `worker` | 1000/1000 | 1000 (`fsGroupChangePolicy: OnRootMismatch`) | same as backend; also runs the OCR model cache (see below) |
| `redis` | 999/999 | - | 999 is the `redis` user baked into the official `redis:7` image |
| `migrationJob` | 1000/1000 | 1000 (`fsGroupChangePolicy: OnRootMismatch`) | runs the backend image, so it mirrors `backend`'s context |

Every value is overridable, e.g. `frontend.podSecurityContext`,
`backend.containerSecurityContext`, `worker.podSecurityContext`,
`redis.containerSecurityContext`, `migrationJob.podSecurityContext`, etc.
`readOnlyRootFilesystem: true` is set only for `redis`, which runs with
`--save ""` (no RDB snapshots; the broker state never outlived the pod anyway)
and therefore writes nothing to disk. It stays unset for the backend, worker
and migration job (they write to `/tmp` and application directories at
runtime) and for the frontend (Next.js writes `.next/cache` at runtime).

No component talks to the Kubernetes API: the chart's ServiceAccount and every
pod set `automountServiceAccountToken: false`. Every `emptyDir` carries a
`sizeLimit` (`worker.modelCache.sizeLimit`, and `persistence.size` for the
storage `emptyDir` when `persistence.enabled=false`), so a runaway pod is
evicted instead of filling the node disk.

### NetworkPolicies

The chart always renders ingress NetworkPolicies (a CNI that enforces them is
required for any effect): a default deny for every pod of the release, then
the `http` port of `frontend` and `backend` open to any source (ingress
controller, other namespaces), and the bundled `redis` reachable only from the
release's `backend` and `worker` pods. The worker and the migration job accept
no ingress. Egress is not restricted (PostgreSQL, IdP, LLM/VL endpoints,
webhook targets, model downloads).

### Worker model cache

PaddleOCR downloads model weights at runtime into `$HOME/.paddlex` and
`$HOME/.paddleocr`. Because the worker container now runs as a non-root user
(uid 1000) without a writable home directory baked into the image, the chart
mounts a writable `emptyDir` at `/home/weave-ingest` and sets `HOME` to that
path so model downloads succeed:

- `worker.modelCache.enabled` (default `true`) adds the `model-cache`
  `emptyDir` volume and mount, and sets `HOME=/home/weave-ingest` on the worker
  container. Set to `false` if you bake models into the image or provide
  your own writable `$HOME` some other way.
- `worker.modelCache.sizeLimit` (default `10Gi`, required) sets the
  `emptyDir.sizeLimit`.
- `worker.modelCache.persistence.enabled` (default `false`) backs the model
  cache with a PVC (`<release>-worker-model-cache`, or
  `worker.modelCache.persistence.existingClaim`) instead of the `emptyDir`.
  Without it, every pod restart/rollout/scale-up starts with an empty cache
  and re-downloads all model weights from the internet — on clusters with
  restricted egress that download fails and jobs silently degrade to the
  plain-text fallback (no OCR runs; the job detail page shows a fallback
  warning). `worker.modelCache.persistence.storageClassName`,
  `accessModes` (default `ReadWriteOnce`) and `size` (default `10Gi`) mirror
  the shared-storage `persistence.*` values. `sizeLimit` is ignored in PVC
  mode. With more than one worker replica the accessModes must be
  `ReadWriteMany` — with `ReadWriteOnce`, replicas scheduled to other nodes
  fail to attach the volume and never start.
- When the model-cache PVC has no `ReadWriteMany` access mode, the chart
  defaults the worker Deployment to `strategy: Recreate` — the default
  RollingUpdate would wedge image upgrades on attach-limited storage (EBS):
  the surge pod on another node can never attach the volume, so the old pod
  is never terminated. Set `worker.updateStrategy` to override (it is
  rendered verbatim as `spec.strategy`).
- `ReadWriteMany` caveats: common RWX providers (e.g. AWS EFS) ignore
  `fsGroup`, so a fresh volume rooted `root:root` is not writable by the
  uid-1000 worker — provision storage writable by uid/gid 1000 (e.g. an EFS
  access point). And since the PVC is the workers' shared `$HOME`, several
  replicas hitting a cold cache download the same model archives
  concurrently without coordination — warm the cache with one replica
  before scaling up.

If the cluster cannot reach the public model hosts directly, use
`worker.extraEnv` to route the download through a proxy
(`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`) or switch the model source
(`PADDLE_PDX_MODEL_SOURCE`, e.g. `HuggingFace`); the entries are rendered
verbatim into the worker container's `env`.

This volume is independent of `persistence.enabled` (which controls the
shared `/app/backend/storage` PVC) — it is added whenever
`worker.modelCache.enabled` is `true`, regardless of the persistence setting.

### Redis authentication

Redis is both the Celery broker/result backend and reachable from every
backend/worker pod, so it should not sit open on the network. Auth is
mandatory:

- **Bundled and external redis alike**: `redis.auth.existingSecret` or
  `redis.auth.password` is required; rendering fails otherwise. The chart
  does not generate a password: a generated one would differ on
  every `helm template`, `--dry-run` and GitOps (e.g. Argo CD) render, so the
  same values always render the same manifests. The password goes to the
  bundled redis container as `--requirepass` and into backend/worker's
  `REDIS_URL` via a `REDIS_PASSWORD` env + Kubernetes `$(REDIS_PASSWORD)`
  substitution (the same pattern already used for
  `DATABASE_URL`/`DATABASE_PASSWORD`) — so the password itself is never
  duplicated as a literal string anywhere in the rendered manifests.
- `redis.auth.existingSecret` points at a secret you manage yourself
  (key `redis.auth.existingSecretKey`, default `password`). It must exist
  before the pods start, and it takes priority over `redis.auth.password`.
- `redis.auth.password` is a plaintext value (mainly for local/CI use); only
  when `existingSecret` is empty the chart creates a `<release>-redis-auth`
  Secret from it.
- **Upgrading from an earlier chart version** that generated the password:
  that `<release>-redis-auth` Secret carries `helm.sh/resource-policy: keep`
  and stays in the cluster. Set `redis.auth.existingSecret` to its name to
  keep the password.

`redis.auth.enabled=false` is the only opt-out, for a trusted,
network-isolated redis.

### Migration hook

`migrationJob.enabled=true` runs `alembic upgrade head` as a
`pre-install,pre-upgrade` hook. Hooks run before any regular resource of the
release exists, so the job references only objects created outside the
release: `auth.secretKey.existingSecret` is required (a chart-managed
`<release>-auth` Secret from `auth.secretKey.value` would not exist yet on the
first install; rendering fails otherwise), it gets no redis credentials
(Alembic needs no redis), and it uses the chart's ServiceAccount only when
`serviceAccount.create=false` (a pre-existing account), otherwise the
namespace's `default` account — without a token either way.

### Authentication

Every UI/API action requires login (there is no anonymous or job-password-only
access path). Wiring:

- **`auth.required`** (default `true`): the chart fails `helm template`/
  `install`/`upgrade` immediately with a clear message if no `SECRET_KEY` is
  configured, rather than deploying pods that crash-loop at startup. Set
  `auth.secretKey.existingSecret` (name + `existingSecretKey` of a
  pre-existing Secret you manage) or `auth.secretKey.value` (plaintext,
  local/CI use — the chart then creates and manages a `<release>-auth`
  Secret from it; prefer `existingSecret` for real deployments so the key
  doesn't live in plaintext values/Helm release history). Like the redis
  password, `SECRET_KEY` is **never auto-generated** — it must be
  supplied explicitly, since a value that silently changed between renders
  would invalidate every session and break decryption of stored OIDC client
  secrets. `SECRET_KEY` is wired into `backend`, `worker` (parity — it
  imports the same config module), and the migration Job (`alembic/env.py`
  also imports it). Set `auth.required=false` only for trusted,
  non-production use; the app itself still fails fast at its own startup for
  any non-sqlite database if `SECRET_KEY` ends up unset.
- **`auth.publicApiUrl`**: base URL the backend is externally reachable at,
  used to build the OIDC `redirect_uri`
  (`{publicApiUrl}/api/v1/auth/oidc/{slug}/callback`). Defaults to a URL
  derived from `ingress.backend.hosts[0]` (`https://` if `ingress.backend.tls`
  is set, else `http://`) when `ingress.backend.enabled=true`, otherwise
  `http://localhost:<backend.service.port>`. Set it explicitly if your
  externally visible hostname differs from the ingress host configured here
  (e.g. a separate DNS/load-balancer front-end), or OIDC login redirects will
  target the wrong host.
- **First run**: set `backend.bootstrapAdmin.username`, `.email` and
  `.passwordSecret.name` (an existing Secret); the backend creates that admin
  once while no user exists. There is no anonymous setup page.
- **Behind an ingress**: set `backend.trustedProxyIps` to the ingress
  controller's pod CIDR, or every client shares one rate-limit bucket.
- **Upgrading an existing install**: after upgrading to an auth-enabled
  version, every previously existing job has no owner and is visible to
  admins only until an admin explicitly bulk-assigns ownership
  (`POST /auth/admin/jobs/claim-ownerless`); regular users won't see legacy
  jobs until then.

### Celery task time limits

`worker.celery.taskSoftTimeLimitSeconds` / `worker.celery.taskTimeLimitSeconds`
(defaults 1500s/1800s) bound how long a single OCR task may run before Celery
raises `SoftTimeLimitExceeded` inside it (soft) or SIGKILLs the worker child
(hard), so no task hangs a worker slot indefinitely. After the soft limit the
job is marked `FAILED` with `processing_info.execution.failure_kind:
soft_time_limit` and a message naming the limit, for PDF/XLS/XLSX and `.eml`
attachments too (no pypdf/spreadsheet fallback). After the hard kill the
job stays `RUNNING` until the stale-job reaper (no heartbeat for 120s)
requeues it to start over; the fourth loss in a row marks it `FAILED` (the
heavy `ppocrv6_medium`/`ppocrv6_small` profiles already after the second).
`worker.celery.visibilityTimeoutSeconds` (default 1800s) is the
matching Redis broker `visibility_timeout`; it must stay `>=` the hard limit
so a still-running long task isn't considered lost and redelivered to another
worker before its own hard limit fires (`app/workers/celery_app.py` also
clamps this defensively even if misconfigured here).

## Database Configuration (External Only)

This chart uses an external-database pattern and supports only external PostgreSQL:

```yaml
database:
  type: postgresdb
  useExternal: true
  host: "your-postgres-host.com"
  port: 5432
  database: weave_ingest
  schema: "public"
  user: weave_ingest
  passwordSecret:
    name: "weave-ingest-db-secret"
    key: "password"
  sslMode: verify-full
  caSecret:
    name: ""
    key: ca.crt
```

The connection is always encrypted: `database.sslMode` is
`verify-full` (default; certificate chain and hostname checked against the
system CAs via `sslrootcert=system`, libpq >= 16) or `require` (encryption
only). For a server with a private CA, put its root certificate (PEM) into a
Secret you manage and set `database.caSecret.name` (and `key`, default
`ca.crt`): it is mounted read-only at `/etc/weave/pg-ca` into backend, worker
and migration job, and `sslrootcert` points at it instead of the system CAs.

Example secret:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: weave-ingest-db-secret
type: Opaque
stringData:
  password: "change-me"
```

## Full Configuration Reference (All Values)

The following list contains all configurable parameters currently supported by this chart (from `values.yaml`).

| Key | Type | Default |
|---|---|---|
| `nameOverride` | string | `""` |
| `fullnameOverride` | string | `""` |
| `imagePullSecrets` | list | `[]` |
| `serviceAccount.create` | bool | `true` |
| `serviceAccount.name` | string | `""` |
| `serviceAccount.annotations` | map | `{}` |
| `global.podAnnotations` | map | `{}` |
| `global.podLabels` | map | `{}` |
| `frontend.enabled` | bool | `true` |
| `frontend.replicaCount` | int | `1` |
| `frontend.image.repository` | string | `ghcr.io/bl0rb/weave-ingest-frontend` |
| `frontend.image.tag` | string | `""` (chart `appVersion`) |
| `frontend.image.pullPolicy` | string | `IfNotPresent` |
| `frontend.service.type` | string | `ClusterIP` |
| `frontend.service.port` | int | `3000` |
| `frontend.apiUrl` | string | `http://localhost:8000` |
| `frontend.chatUrl` | string | `http://localhost:3001` |
| `frontend.resources` | map | `{}` |
| `frontend.nodeSelector` | map | `{}` |
| `frontend.tolerations` | list | `[]` |
| `frontend.affinity` | map | `{}` |
| `frontend.podSecurityContext` | map | `{runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, seccompProfile: {type: RuntimeDefault}}` |
| `frontend.containerSecurityContext` | map | `{allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}` |
| `backend.enabled` | bool | `true` |
| `backend.replicaCount` | int | `1` |
| `backend.image.repository` | string | `ghcr.io/bl0rb/weave-ingest-backend` |
| `backend.image.tag` | string | `""` (chart `appVersion`) |
| `backend.image.pullPolicy` | string | `IfNotPresent` |
| `backend.service.type` | string | `ClusterIP` |
| `backend.service.port` | int | `8000` |
| `backend.corsOrigins` | string | `["http://localhost:3000"]` |
| `backend.trustedProxyIps` | string | `[]` |
| `backend.trustedProxyHops` | int | `1` |
| `backend.bootstrapAdmin.username` | string | `""` |
| `backend.bootstrapAdmin.email` | string | `""` |
| `backend.bootstrapAdmin.passwordSecret.name` | string | `""` |
| `backend.bootstrapAdmin.passwordSecret.key` | string | `password` |
| `backend.runAlembicOnStartup` | bool | `true` |
| `backend.maxUploadBytes` | string | `""` |
| `backend.resources` | map | `{}` |
| `backend.nodeSelector` | map | `{}` |
| `backend.tolerations` | list | `[]` |
| `backend.affinity` | map | `{}` |
| `backend.podSecurityContext` | map | `{runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000, fsGroupChangePolicy: OnRootMismatch, seccompProfile: {type: RuntimeDefault}}` |
| `backend.containerSecurityContext` | map | `{allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}` |
| `portal.knowledgeBaseUrl` | string | `http://weave-knowledge:8000` |
| `portal.knowledgeWebhookSecret.existingSecret` | string | `""` |
| `portal.knowledgeWebhookSecret.existingSecretKey` | string | `webhook-secret` |
| `portal.privateHostAllowlist` | list | `[weave-knowledge:8000]` |
| `worker.enabled` | bool | `true` |
| `worker.replicaCount` | int | `1` |
| `worker.image.repository` | string | `ghcr.io/bl0rb/weave-ingest-worker` |
| `worker.image.tag` | string | `""` (chart `appVersion`) |
| `worker.image.pullPolicy` | string | `IfNotPresent` |
| `worker.paddleDefaultProfile` | string | `ppocrv6_tiny` |
| `worker.resources` | map | `{}` |
| `worker.nodeSelector` | map | `{}` |
| `worker.tolerations` | list | `[]` |
| `worker.affinity` | map | `{}` |
| `worker.runtimeClassName` | string | `""` |
| `worker.podSecurityContext` | map | `{runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000, fsGroupChangePolicy: OnRootMismatch, seccompProfile: {type: RuntimeDefault}}` |
| `worker.containerSecurityContext` | map | `{allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}` |
| `worker.modelCache.enabled` | bool | `true` |
| `worker.modelCache.sizeLimit` | string | `10Gi` |
| `worker.modelCache.persistence.enabled` | bool | `false` |
| `worker.modelCache.persistence.storageClassName` | string | `""` |
| `worker.modelCache.persistence.accessModes` | list | `[ReadWriteOnce]` |
| `worker.modelCache.persistence.size` | string | `10Gi` |
| `worker.modelCache.persistence.existingClaim` | string | `""` |
| `worker.updateStrategy` | map | `{}` |
| `worker.extraEnv` | list | `[]` |
| `worker.celery.taskSoftTimeLimitSeconds` | int | `1500` |
| `worker.celery.taskTimeLimitSeconds` | int | `1800` |
| `worker.celery.visibilityTimeoutSeconds` | int | `1800` |
| `worker.log.captureLevel` | string | `INFO` |
| `worker.log.retentionMaxRows` | int | `20000` |
| `mail.maxMessageBytes` | string | `""` (deprecated, no effect) |
| `importer.enabled` | bool | `true` |
| `importer.privateHostAllowlist` | list | `[]` |
| `importer.maxPages` | int | `200` |
| `importer.attachmentMaxBytes` | int | `20971520` |
| `importer.runMaxTotalBytes` | int | `524288000` |
| `webhooks.enabled` | bool | `true` |
| `webhooks.privateHostAllowlist` | list | `[]` |
| `webhooks.maxPendingPerUser` | int | `50` |
| `vl.privateHostAllowlist` | list | `[]` |
| `auth.required` | bool | `true` |
| `auth.secretKey.existingSecret` | string | `""` |
| `auth.secretKey.existingSecretKey` | string | `secret-key` |
| `auth.secretKey.value` | string | `""` |
| `auth.publicApiUrl` | string | `""` |
| `migrationJob.enabled` | bool | `false` |
| `migrationJob.backoffLimit` | int | `2` |
| `migrationJob.podSecurityContext` | map | `{runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000, fsGroupChangePolicy: OnRootMismatch, seccompProfile: {type: RuntimeDefault}}` |
| `migrationJob.containerSecurityContext` | map | `{allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}` |
| `persistence.enabled` | bool | `true` |
| `persistence.storageClassName` | string | `""` |
| `persistence.accessModes` | list | `[ReadWriteMany]` |
| `persistence.size` | string | `20Gi` |
| `persistence.existingClaim` | string | `""` |
| `database.type` | string | `postgresdb` |
| `database.useExternal` | bool | `true` |
| `database.host` | string | `""` |
| `database.port` | int | `5432` |
| `database.database` | string | `weave_ingest` |
| `database.schema` | string | `public` |
| `database.user` | string | `weave_ingest` |
| `database.passwordSecret.name` | string | `""` |
| `database.passwordSecret.key` | string | `password` |
| `database.sslMode` | string | `verify-full` |
| `database.caSecret.name` | string | `""` |
| `database.caSecret.key` | string | `ca.crt` |
| `redis.enabled` | bool | `true` |
| `redis.image.repository` | string | `redis` |
| `redis.image.tag` | string | `7` |
| `redis.image.pullPolicy` | string | `IfNotPresent` |
| `redis.host` | string | `""` |
| `redis.port` | int | `6379` |
| `redis.auth.enabled` | bool | `true` |
| `redis.auth.existingSecret` | string | `""` |
| `redis.auth.existingSecretKey` | string | `password` |
| `redis.auth.password` | string | `""` |
| `redis.resources` | map | `{}` |
| `redis.podSecurityContext` | map | `{runAsNonRoot: true, runAsUser: 999, runAsGroup: 999, seccompProfile: {type: RuntimeDefault}}` |
| `redis.containerSecurityContext` | map | `{allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}` |
| `autoscaling.backend.enabled` | bool | `false` |
| `autoscaling.backend.minReplicas` | int | `1` |
| `autoscaling.backend.maxReplicas` | int | `5` |
| `autoscaling.backend.targetCPUUtilizationPercentage` | int | `70` |
| `autoscaling.worker.enabled` | bool | `false` |
| `autoscaling.worker.minReplicas` | int | `1` |
| `autoscaling.worker.maxReplicas` | int | `10` |
| `autoscaling.worker.targetCPUUtilizationPercentage` | int | `75` |
| `ingress.frontend.enabled` | bool | `false` |
| `ingress.frontend.className` | string | `""` |
| `ingress.frontend.annotations` | map | `{}` |
| `ingress.frontend.hosts` | list | `[{host: weave-ingest.local, paths:[{path:/, pathType:Prefix}]}]` |
| `ingress.frontend.tls` | list | `[]` |
| `ingress.backend.enabled` | bool | `false` |
| `ingress.backend.className` | string | `""` |
| `ingress.backend.annotations` | map | `{}` |
| `ingress.backend.hosts` | list | `[{host: api.weave-ingest.local}]` (no `paths`: the public API paths) |
| `ingress.backend.tls` | list | `[]` |

## Full Values Example

For convenience, here is the current complete default values file (comments stripped; [`values.yaml`](values.yaml) has them):

```yaml
nameOverride: ""
fullnameOverride: ""

imagePullSecrets: []

serviceAccount:
  create: true
  name: ""
  annotations: {}

global:
  podAnnotations: {}
  podLabels: {}

frontend:
  enabled: true
  replicaCount: 1
  image:
    repository: ghcr.io/bl0rb/weave-ingest-frontend
    tag: ""
    pullPolicy: IfNotPresent
  service:
    type: ClusterIP
    port: 3000
  apiUrl: http://localhost:8000
  chatUrl: http://localhost:3001
  resources: {}
  nodeSelector: {}
  tolerations: []
  affinity: {}
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    seccompProfile:
      type: RuntimeDefault
  containerSecurityContext:
    allowPrivilegeEscalation: false
    capabilities:
      drop: ["ALL"]

backend:
  enabled: true
  replicaCount: 1
  image:
    repository: ghcr.io/bl0rb/weave-ingest-backend
    tag: ""
    pullPolicy: IfNotPresent
  service:
    type: ClusterIP
    port: 8000
  corsOrigins: '["http://localhost:3000"]'
  trustedProxyIps: '[]'
  trustedProxyHops: 1
  bootstrapAdmin:
    username: ""
    email: ""
    passwordSecret:
      name: ""
      key: password
  runAlembicOnStartup: true
  maxUploadBytes: ""
  resources: {}
  nodeSelector: {}
  tolerations: []
  affinity: {}
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    fsGroupChangePolicy: OnRootMismatch
    seccompProfile:
      type: RuntimeDefault
  containerSecurityContext:
    allowPrivilegeEscalation: false
    capabilities:
      drop: ["ALL"]

portal:
  knowledgeBaseUrl: "http://weave-knowledge:8000"
  knowledgeWebhookSecret:
    existingSecret: ""
    existingSecretKey: "webhook-secret"
  privateHostAllowlist:
    - weave-knowledge:8000

worker:
  enabled: true
  replicaCount: 1
  image:
    repository: ghcr.io/bl0rb/weave-ingest-worker
    tag: ""
    pullPolicy: IfNotPresent
  paddleDefaultProfile: ppocrv6_tiny
  celery:
    taskSoftTimeLimitSeconds: 1500
    taskTimeLimitSeconds: 1800
    visibilityTimeoutSeconds: 1800
  log:
    captureLevel: INFO
    retentionMaxRows: 20000
  resources: {}
  nodeSelector: {}
  tolerations: []
  affinity: {}
  runtimeClassName: ""
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    fsGroupChangePolicy: OnRootMismatch
    seccompProfile:
      type: RuntimeDefault
  containerSecurityContext:
    allowPrivilegeEscalation: false
    capabilities:
      drop: ["ALL"]
  modelCache:
    enabled: true
    sizeLimit: 10Gi
    persistence:
      enabled: false
      storageClassName: ""
      accessModes:
        - ReadWriteOnce
      size: 10Gi
      existingClaim: ""
  updateStrategy: {}
  extraEnv: []

mail:
  maxMessageBytes: ""

importer:
  enabled: true
  privateHostAllowlist: []
  maxPages: 200
  attachmentMaxBytes: 20971520
  runMaxTotalBytes: 524288000

webhooks:
  enabled: true
  privateHostAllowlist: []
  maxPendingPerUser: 50

vl:
  privateHostAllowlist: []

auth:
  required: true
  secretKey:
    existingSecret: ""
    existingSecretKey: secret-key
    value: ""
  publicApiUrl: ""

migrationJob:
  enabled: false
  backoffLimit: 2
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    fsGroupChangePolicy: OnRootMismatch
    seccompProfile:
      type: RuntimeDefault
  containerSecurityContext:
    allowPrivilegeEscalation: false
    capabilities:
      drop: ["ALL"]

persistence:
  enabled: true
  storageClassName: ""
  accessModes:
    - ReadWriteMany
  size: 20Gi
  existingClaim: ""

database:
  type: postgresdb
  useExternal: true
  host: ""
  port: 5432
  database: weave_ingest
  schema: public
  user: weave_ingest
  passwordSecret:
    name: ""
    key: password
  sslMode: verify-full
  caSecret:
    name: ""
    key: ca.crt

redis:
  enabled: true
  image:
    repository: redis
    tag: "7"
    pullPolicy: IfNotPresent
  host: ""
  port: 6379
  auth:
    enabled: true
    existingSecret: ""
    existingSecretKey: password
    password: ""
  resources: {}
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 999
    runAsGroup: 999
    seccompProfile:
      type: RuntimeDefault
  containerSecurityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities:
      drop: ["ALL"]

autoscaling:
  backend:
    enabled: false
    minReplicas: 1
    maxReplicas: 5
    targetCPUUtilizationPercentage: 70
  worker:
    enabled: false
    minReplicas: 1
    maxReplicas: 10
    targetCPUUtilizationPercentage: 75

ingress:
  frontend:
    enabled: false
    className: ""
    annotations: {}
    hosts:
      - host: weave-ingest.local
        paths:
          - path: /
            pathType: Prefix
    tls: []
  backend:
    enabled: false
    className: ""
    annotations: {}
    hosts:
      - host: api.weave-ingest.local
    tls: []
```

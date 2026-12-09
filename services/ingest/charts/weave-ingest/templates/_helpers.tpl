{{- define "weave-ingest.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "weave-ingest.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "weave-ingest.labels" -}}
helm.sh/chart: {{ include "weave-ingest.chart" . }}
app.kubernetes.io/name: {{ include "weave-ingest.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "weave-ingest.selectorLabels" -}}
app.kubernetes.io/name: {{ include "weave-ingest.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "weave-ingest.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "weave-ingest.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.redisHost" -}}
{{- if .Values.redis.enabled -}}
{{- printf "%s-redis" (include "weave-ingest.fullname" .) -}}
{{- else -}}
{{- required "redis.host is required when redis.enabled=false" .Values.redis.host -}}
{{- end -}}
{{- end -}}

{{/*
Redis auth is mandatory, for the bundled and an external redis alike: the
password comes from redis.auth.existingSecret (wins when set) or
redis.auth.password, otherwise rendering fails. The chart does not generate
one: a generated password differs on every `helm template`,
`--dry-run` and GitOps render (Argo CD), so backend, worker and redis could
end up with different values. redis.auth.enabled=false is the only, explicit
opt-out for a trusted, network-isolated redis.
*/}}
{{- define "weave-ingest.redisAuthEffective" -}}
{{- if not .Values.redis.auth.enabled -}}
{{- else if or .Values.redis.auth.existingSecret .Values.redis.auth.password -}}
true
{{- else if .Values.redis.enabled -}}
{{- fail (printf "redis.enabled=true (bundled redis) requires a stable redis password: set redis.auth.existingSecret (name of a pre-existing Secret, key redis.auth.existingSecretKey) or redis.auth.password. The chart no longer generates one. An installation from an earlier chart version keeps its generated Secret %s-redis-auth (resource-policy keep): name it in redis.auth.existingSecret to keep the password." (include "weave-ingest.fullname" .)) -}}
{{- else -}}
{{- fail "redis.enabled=false (external redis) requires redis authentication: set redis.auth.existingSecret (name of a pre-existing Secret, key redis.auth.existingSecretKey) or redis.auth.password. Set redis.auth.enabled=false only for a trusted, network-isolated redis." -}}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.redisAuthSecretName" -}}
{{- if .Values.redis.auth.existingSecret -}}
{{- .Values.redis.auth.existingSecret -}}
{{- else -}}
{{- printf "%s-redis-auth" (include "weave-ingest.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.redisAuthSecretKey" -}}
{{- default "password" .Values.redis.auth.existingSecretKey -}}
{{- end -}}

{{/*
REDIS_URL as an env `value:`, relying on Kubernetes' $(VAR) env-substitution
(the same trick backend/worker/migration-job already use for
DATABASE_URL/$(DATABASE_PASSWORD)) so the real password -- read from a
Secret via a sibling REDIS_PASSWORD env entry -- is spliced in by the
kubelet, never re-derived here.
*/}}
{{- define "weave-ingest.redisUrl" -}}
{{- if include "weave-ingest.redisAuthEffective" . -}}
redis://:$(REDIS_PASSWORD)@{{ include "weave-ingest.redisHost" . }}:{{ .Values.redis.port }}/0
{{- else -}}
redis://{{ include "weave-ingest.redisHost" . }}:{{ .Values.redis.port }}/0
{{- end -}}
{{- end -}}

{{/*
TLS to the external PostgreSQL server, appended to DATABASE_URL
in backend, worker and migration job. verify-full (default) checks the
certificate chain and the hostname -- against the system CAs
(sslrootcert=system, libpq >= 16) or, with database.caSecret.name, against
that CA mounted read-only at /etc/weave/pg-ca; require only encrypts (with a
caSecret libpq still verifies the chain). Plaintext is not offered: this
chart only ever talks to a database on a network it does not control.
*/}}
{{- define "weave-ingest.databaseSslQuery" -}}
{{- $mode := .Values.database.sslMode | default "verify-full" -}}
{{- if not (has $mode (list "verify-full" "require")) -}}
{{- fail "database.sslMode: allowed are verify-full (default) and require. A plaintext connection to the database is not offered." -}}
{{- end -}}
{{- if .Values.database.caSecret.name -}}
?sslmode={{ $mode }}&sslrootcert=/etc/weave/pg-ca/ca.crt
{{- else if eq $mode "verify-full" -}}
?sslmode=verify-full&sslrootcert=system
{{- else -}}
?sslmode={{ $mode }}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.databaseUrl" -}}
postgresql+psycopg://{{ required "database.user is required" .Values.database.user }}:$(DATABASE_PASSWORD)@{{ required "database.host is required" .Values.database.host }}:{{ .Values.database.port }}/{{ required "database.database is required" .Values.database.database }}{{ include "weave-ingest.databaseSslQuery" . }}
{{- end -}}

{{/* volumeMounts / volumes entry for database.caSecret; empty without it. */}}
{{- define "weave-ingest.databaseCaVolumeMount" -}}
{{- if .Values.database.caSecret.name -}}
- name: pg-ca
  mountPath: /etc/weave/pg-ca
  readOnly: true
{{- end -}}
{{- end -}}

{{- define "weave-ingest.databaseCaVolume" -}}
{{- if .Values.database.caSecret.name -}}
- name: pg-ca
  secret:
    secretName: {{ .Values.database.caSecret.name | quote }}
    items:
      - key: {{ .Values.database.caSecret.key | default "ca.crt" | quote }}
        path: ca.crt
{{- end -}}
{{- end -}}

{{/*
Public backend paths: every /api/v1/<segment> that browsers, the
frontend and API clients call -- NOT /api/v1/internal (service-token routes
for chat, runtime, tools, knowledge) and NOT /api/v1/quality (service-token
quality signals), no docs paths. Used when an ingress.backend.hosts entry has
no paths. Same list as weave.ingestBackendPublicPaths in
deploy/charts/weave; services/ingest/backend/tests/test_ingress_allowlist.py
checks both against the app's routes.
*/}}
{{- define "weave-ingest.backendPublicPaths" -}}
- path: /api/v1/admin
  pathType: Prefix
- path: /api/v1/auth
  pathType: Prefix
- path: /api/v1/bots
  pathType: Prefix
- path: /api/v1/branding
  pathType: Prefix
- path: /api/v1/collections
  pathType: Prefix
- path: /api/v1/directory
  pathType: Prefix
- path: /api/v1/folders
  pathType: Prefix
- path: /api/v1/glossary
  pathType: Prefix
- path: /api/v1/health
  pathType: Exact
- path: /api/v1/import
  pathType: Prefix
- path: /api/v1/jobs
  pathType: Prefix
- path: /api/v1/join-requests
  pathType: Prefix
- path: /api/v1/paddle
  pathType: Prefix
- path: /api/v1/portal
  pathType: Prefix
- path: /api/v1/ready
  pathType: Exact
- path: /api/v1/search
  pathType: Prefix
- path: /api/v1/source-catalog
  pathType: Prefix
- path: /api/v1/stats
  pathType: Prefix
- path: /api/v1/system-status
  pathType: Prefix
- path: /api/v1/upload
  pathType: Prefix
- path: /api/v1/vl-connections
  pathType: Prefix
- path: /api/v1/webhooks
  pathType: Prefix
{{- end -}}

{{/*
Operator-supplied ingress.backend paths must not re-expose the internal
routes: no "/", "/api", "/api/v1" (a prefix on those covers
/api/v1/internal too) and nothing under /api/v1/internal or /api/v1/quality.
Only Prefix and Exact: an ImplementationSpecific path (a regex with
ingress-nginx) cannot be checked this way.
*/}}
{{- define "weave-ingest.requireBackendPaths" -}}
{{- range $p := . -}}
{{- $path := default "/" $p.path -}}
{{- if not (has $p.pathType (list "Prefix" "Exact")) -}}
{{- fail "ingress.backend.hosts[].paths: pathType must be Prefix or Exact." -}}
{{- end -}}
{{- if or (has (trimSuffix "/" $path) (list "" "/api" "/api/v1")) (hasPrefix "/api/v1/internal" $path) (hasPrefix "/api/v1/quality" $path) -}}
{{- fail (printf "ingress.backend.hosts[].paths: %q would publish the internal routes /api/v1/internal or /api/v1/quality (service token only). Leave paths empty to use the default list of public paths." $path) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
True/non-empty when a SECRET_KEY source is actually configured, i.e. when
auth.secretKey.existingSecret or auth.secretKey.value is set. Used both to
gate whether the SECRET_KEY env entry is rendered and, combined with
auth.required, to `fail` template rendering with a clear message instead of
shipping pods that crash-loop at startup (see app/core/config.py's own
fail-fast for the same condition).
*/}}
{{- define "weave-ingest.secretKeyEffective" -}}
{{- if .Values.auth.secretKey.existingSecret -}}
true
{{- else if .Values.auth.secretKey.value -}}
true
{{- end -}}
{{- end -}}

{{- define "weave-ingest.secretKeySecretName" -}}
{{- if .Values.auth.secretKey.existingSecret -}}
{{- .Values.auth.secretKey.existingSecret -}}
{{- else -}}
{{- printf "%s-auth" (include "weave-ingest.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "weave-ingest.secretKeySecretKey" -}}
{{- if .Values.auth.secretKey.existingSecret -}}
{{- default "secret-key" .Values.auth.secretKey.existingSecretKey -}}
{{- else -}}
secret-key
{{- end -}}
{{- end -}}

{{/*
The fail-fast guard shared by backend/worker/migration-job: SECRET_KEY is
required by the app itself for any non-sqlite deployment, and this chart
only ever deploys against external PostgreSQL (see database.useExternal),
so auth.required=true (the default) turns a missing SECRET_KEY into an
immediate, clear `helm template`/`install` failure rather than a runtime
crash-loop discovered later. Usage: {{ include "weave-ingest.requireSecretKey" . }}
*/}}
{{- define "weave-ingest.requireSecretKey" -}}
{{- if and .Values.auth.required (not (include "weave-ingest.secretKeyEffective" .)) -}}
{{- fail "auth.required=true (the default) but no SECRET_KEY is configured. Set auth.secretKey.existingSecret (name of a pre-existing Secret) or auth.secretKey.value. SECRET_KEY signs session cookies/OIDC state and derives the OIDC client-secret encryption key. Set auth.required=false only for trusted, non-production use -- the app itself still fails fast at startup for any non-sqlite database." -}}
{{- end -}}
{{- end -}}

{{/*
PUBLIC_API_URL: the base URL the backend is externally reachable at, used to
build the OIDC redirect_uri. Explicit auth.publicApiUrl always wins; else
derive from ingress.backend.hosts[0] (https if ingress.backend.tls is set,
else http) when ingress.backend.enabled; else fall back to
http://localhost:<backend.service.port>, matching app/core/config.py's own
default so a bare `helm template` (no ingress, no override) still renders a
sensible value.
*/}}
{{- define "weave-ingest.publicApiUrl" -}}
{{- if .Values.auth.publicApiUrl -}}
{{- .Values.auth.publicApiUrl -}}
{{- else if and .Values.ingress.backend.enabled .Values.ingress.backend.hosts -}}
{{- $scheme := "http" -}}
{{- if .Values.ingress.backend.tls -}}
{{- $scheme = "https" -}}
{{- end -}}
{{- printf "%s://%s" $scheme (index .Values.ingress.backend.hosts 0).host -}}
{{- else -}}
{{- printf "http://localhost:%v" .Values.backend.service.port -}}
{{- end -}}
{{- end -}}

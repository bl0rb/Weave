{{/*
weave.generated (ctx) -- die im Chart mitgelieferte values.generated.yaml.

Helm merged automatisch NUR values.yaml. Ohne diesen Zugriff scheitert der
veroeffentlichte Weg

    helm install weave oci://ghcr.io/bl0rb/charts/weave --version X

daran, dass der Installierende die erzeugte Datei gar nicht lokal hat --
sie liegt im Paket, aber Helm liest sie nicht von selbst. .Files.Get holt
sie aus genau diesem Paket, sodass ein Install ohne -f funktioniert.
*/}}
{{- define "weave.generated" -}}
{{- $raw := .Files.Get "values.generated.yaml" -}}
{{- if $raw -}}
{{- toYaml (fromYaml $raw) -}}
{{- else -}}
{{- toYaml dict -}}
{{- end -}}
{{- end -}}

{{/*
weave.configFor (ctx, service) / weave.secretsFor (ctx, service)

Die erzeugte Datei ist die Grundlage, explizit gesetzte Werte gewinnen --
so kann ein Wrapper einzelne Eintraege ueberschreiben, ohne die ganze
Datei nachbauen zu muessen.
*/}}
{{- define "weave.mergedConfig" -}}
{{- $gen := (include "weave.generated" . | fromYaml) -}}
{{- $g := (get $gen "config") | default dict -}}
{{- $v := .Values.config | default dict -}}
{{- $merged := mergeOverwrite (deepCopy $g) (deepCopy $v) -}}
{{- range $vars := $merged -}}
{{- if kindIs "map" $vars -}}
{{- range $var, $val := $vars -}}
{{- if not (or (kindIs "invalid" $val) (typeIs "string" $val)) -}}
{{- $_ := set $vars $var (toRawJson $val) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toYaml $merged -}}
{{- end -}}

{{- define "weave.mergedSecrets" -}}
{{- $gen := (include "weave.generated" . | fromYaml) -}}
{{- $g := (get $gen "secrets") | default dict -}}
{{- $v := .Values.secrets | default dict -}}
{{- toYaml (mergeOverwrite (deepCopy $g) $v) -}}
{{- end -}}

{{/*
===========================================================================
Der Vertrag, gegen den alle Workload-Templates dieses Charts geschrieben
sind.

JEDER Helper mit Parametern nimmt GENAU EIN dict entgegen, und dessen erster
Schluessel heisst immer "ctx" und traegt den Wurzel-Kontext ($). Also:

    {{- include "weave.labels" (dict "ctx" $ "component" "ingest-backend") | nindent 4 }}

Helper ohne Parameter nehmen den Kontext direkt:

    {{- include "weave.fullname" . }}

---------------------------------------------------------------------------
Workload -> Dienstname in config/secrets -> Komponentenname im Objektnamen

  Werte-Pfad         config/secrets       Komponente          Port
  ingestBackend      ingest               ingest-backend      8000
  ingestWorker       ingest               ingest-worker       -
  ingestFrontend     ingest + chat        ingest-frontend     3000
  knowledge          knowledge            knowledge           8000
  knowledgeWorker    knowledge            knowledge-worker    -
  knowledgeWorkerBackground knowledge     knowledge-worker-background -
  retrieval          retrieval            retrieval           8000
  runtime            runtime              runtime             8000
  api                api                  api                 8000
  toolsBackend       tools                tools-backend       8000
  toolsBackend.mcp   tools                tools-mcp           8000
  chat               chat                 chat                3000
  embeddings         embeddings           embeddings          8000
  reranker           reranker             reranker            8000

Die Dienstnamen der mittleren Spalte sind die aus weave.yaml und damit die
Schluessel in values.generated.yaml. Der Compose-Stack nennt die
Chat-Oberflaeche weave-tools-frontend, weave.yaml nennt sie "chat" -- hier
gilt weave.yaml.

Ingest-Backend, -Worker und -Frontend teilen sich EINEN config-Block
(config.ingest), weil weave.yaml sie als einen Dienst fuehrt. Deshalb nimmt
weave.env ein "only", mit dem ein Workload sich auf die Variablen
beschraenkt, die er wirklich braucht.

---------------------------------------------------------------------------
WARUM ES "rename" GIBT

weave.yaml benennt eine Variable so, wie der Schluessel in der .env heisst.
Das ist NICHT immer der Name, unter dem der Container sie liest: die
Compose-Datei benennt beim Durchreichen um, damit zwei Dienste je einen
eigenen .env-Schluessel fuer ihr jeweils eigenes SECRET_KEY haben koennen
(ADR-0003) und trotzdem beide im Container SECRET_KEY lesen. Genau
diese Umbenennungen muss auch das Chart machen -- sonst startet der Dienst
und findet seine Pflichtwerte nicht.

Vollstaendige Liste, aus deploy/docker-compose.weave.yml abgeglichen:

  knowledge / knowledgeWorker (secretEnv):
      WEAVE_KNOWLEDGE_INGEST_API_TOKEN  -> WEAVE_INGEST_API_TOKEN
      WEAVE_KNOWLEDGE_WEBHOOK_SECRET    -> WEAVE_INGEST_WEBHOOK_SECRET
  api (secretEnv):
      WEAVE_API_SECRET_KEY              -> SECRET_KEY
  runtime (secretEnv):
      WEAVE_RUNTIME_RETRIEVAL_TOKEN     -> RETRIEVAL_API_TOKEN
  toolsBackend / toolsBackend.mcp (secretEnv):
      WEAVE_TOOLS_RETRIEVAL_TOKEN       -> RETRIEVAL_API_TOKEN
      (je Aufrufer ein eigenes Retrieval-Token, gelesen unter dem
      bisherigen Namen; api behaelt RETRIEVAL_API_TOKEN)
  chat (env):
      CHAT_APP_BASE_URL                 -> APP_BASE_URL
  knowledge / knowledgeWorker (env):
      KNOWLEDGE_VECTOR_BACKEND          -> VECTOR_BACKEND
  retrieval (env):
      RETRIEVAL_VECTOR_BACKEND          -> VECTOR_BACKEND
      (ADR-0010: zwei .env-Schluessel, damit Knowledge vor Retrieval auf
      s3vectors umgestellt werden kann)

Sonst nirgends. Insbesondere ingest liest SECRET_KEY und
PORTAL_KNOWLEDGE_WEBHOOK_SECRET schon unter dem Namen, den weave.yaml
vergibt.

---------------------------------------------------------------------------
DIE REIHENFOLGE: ERST weave.secretEnv, DANN weave.env

Nicht Geschmackssache. DATABASE_URL und REDIS_URL enthalten $(POSTGRES_PASSWORD)
bzw. $(REDIS_PASSWORD), damit das Passwort nie im gerenderten Manifest steht.
Kubernetes loest ein $(VAR) in einem env-Wert AUSSCHLIESSLICH aus Eintraegen
auf, die in derselben Liste WEITER OBEN stehen. Steht das Geheimnis weiter
unten, bleibt die Referenz als Text stehen -- der Dienst verbindet sich dann
mit dem Passwort "$(POSTGRES_PASSWORD)" und meldet einen
Authentifizierungsfehler, ohne dass irgendwo steht, warum.

weave.env sortiert alphabetisch, DATABASE_URL kaeme also vor
POSTGRES_PASSWORD. Deshalb in JEDEM Workload-Template:

    env:
      {{- include "weave.secretEnv" (...) | nindent 12 }}
      {{- include "weave.env" (...) | nindent 12 }}

---------------------------------------------------------------------------
DER AUFRUF JE WORKLOAD

Was jedes Workload-Template an weave.env/weave.secretEnv uebergeben muss.
"override" heisst: das Chart bestimmt den Wert, weil weave.yaml dort die
Adressierung des Compose-Stacks beschreibt (Docker-Servicenamen), die es im
Cluster nicht gibt.

  ingestBackend / ingestWorker
    env      service "ingest"
             overrides POSTGRES_HOST = weave.postgresHost
                       POSTGRES_PORT = weave.postgresPort
                       REDIS_URL     = weave.redisUrl db 0
                       PORTAL_KNOWLEDGE_BASE_URL = weave.internalUrl knowledge
    secretEnv service "ingest"   (REDIS_PASSWORD muss dabei sein: REDIS_URL
             enthaelt $(REDIS_PASSWORD) und Kubernetes ersetzt das nur aus
             einem Eintrag DERSELBEN env-Liste)
    Der Worker (beide Pools) bekommt davon nur "only" [POSTGRES_PASSWORD,
    REDIS_PASSWORD, SECRET_KEY, S3_SECRET_ACCESS_KEY,
    PORTAL_KNOWLEDGE_WEBHOOK_SECRET] -- was Worker-Code liest, wie
    weave-ingest-worker in der Compose-Datei. Kein Dienst-Token.

  ingestFrontend
    env      service "ingest", only [WEAVE_INGEST_PUBLIC_API_URL]
    env      service "chat",   only [WEAVE_CHAT_PUBLIC_URL]
             (WEAVE_CHAT_PUBLIC_URL steht in weave.yaml beim Dienst chat,
             gelesen wird sie aber vom Ingest-Frontend -- zwei Aufrufe)
    keine Geheimnisse

  knowledge / knowledgeWorker / knowledgeWorkerBackground
    env      service "knowledge", except [POSTGRES_USER, POSTGRES_PORT]
             (die beiden gehen nur in die DATABASE_URL ein),
             rename KNOWLEDGE_VECTOR_BACKEND -> VECTOR_BACKEND
             overrides DATABASE_URL = weave.databaseUrl mit
                         database postgresql.databases.knowledge,
                         user weave.postgresUser,
                         passwordVar POSTGRES_PASSWORD
                       REDIS_URL = weave.redisUrl db 1  (NICHT 0, ADR-0001)
                       WEAVE_INGEST_BASE_URL = weave.internalUrl ingestBackend
    secretEnv service "knowledge" mit der rename-Tabelle oben
             (POSTGRES_PASSWORD und REDIS_PASSWORD bleiben drin, s.o.)
    knowledgeWorker(Background) zusaetzlich: command aus <pool>.queue/logLevel

  retrieval
    env      service "retrieval", except [RETRIEVAL_DB_USER],
             rename RETRIEVAL_VECTOR_BACKEND -> VECTOR_BACKEND
             overrides DATABASE_URL = weave.databaseUrl mit
                         database postgresql.databases.knowledge,
                         user weave.retrievalDbUser,
                         passwordVar RETRIEVAL_DB_PASSWORD
    secretEnv service "retrieval"

  runtime
    env      service "runtime"
             overrides RETRIEVAL_BASE_URL = weave.internalUrl retrieval
                       CHAT_CONFIG_BASE_URL = weave.internalUrl ingestBackend
                       TOOLS_BASE_URL = weave.internalUrl toolsBackend
    secretEnv service "runtime"

  api
    env      service "api", except [POSTGRES_USER, POSTGRES_PORT]
             overrides DATABASE_URL = weave.databaseUrl mit
                         database postgresql.databases.api,
                         user weave.postgresUser,
                         passwordVar POSTGRES_PASSWORD
                       RUNTIME_BASE_URL   = weave.internalUrl runtime
                       RETRIEVAL_BASE_URL = weave.internalUrl retrieval
                       INGEST_API_URL     = weave.internalUrl ingestBackend
             (INGEST_LOGIN_URL bleibt aus der Konfiguration: das ist die
             Adresse, die ein BROWSER aufruft, kein Clusterinterna)
    secretEnv service "api", rename WEAVE_API_SECRET_KEY -> SECRET_KEY

  toolsBackend (und toolsBackend.mcp mit demselben Image, anderem command)
    env      service "tools"
             overrides WEAVE_API_BASE_URL = weave.internalUrl api
                       RETRIEVAL_BASE_URL = weave.internalUrl retrieval
    secretEnv service "tools"

  chat
    env      service "chat", except [WEAVE_CHAT_PUBLIC_URL],
             rename CHAT_APP_BASE_URL -> APP_BASE_URL
             overrides WEAVE_API_BASE_URL = weave.internalUrl api
    keine Geheimnisse

  embeddings / reranker
    env      service "embeddings" bzw. "reranker"
    secretEnv dito
===========================================================================
*/}}

{{- define "weave.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "weave.fullname" -}}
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

{{- define "weave.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Der Objektname eines Workloads: <fullname>-<komponente>.
Usage: {{ include "weave.componentName" (dict "ctx" $ "component" "ingest-backend") }}
*/}}
{{- define "weave.componentName" -}}
{{- printf "%s-%s" (include "weave.fullname" .ctx) .component | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Labels fuer jedes Objekt. "component" ist optional -- ein Objekt ohne
Komponente (das Plattform-Secret) laesst es weg.
Usage: {{- include "weave.labels" (dict "ctx" $ "component" "api") | nindent 4 }}
*/}}
{{- define "weave.labels" -}}
helm.sh/chart: {{ include "weave.chart" .ctx }}
app.kubernetes.io/name: {{ include "weave.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/version: {{ .ctx.Chart.AppVersion | quote }}
app.kubernetes.io/part-of: weave
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
{{- if .component }}
app.kubernetes.io/component: {{ .component }}
{{- end }}
{{- with .ctx.Values.global.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/*
Nur das, was einen Pod einem Workload zuordnet. Ein Selector ist nach dem
Anlegen unveraenderlich, also darf hier NICHTS stehen, was sich zwischen zwei
Releases aendern kann -- insbesondere nicht die Chart-Version und nicht
global.commonLabels.
Usage: {{- include "weave.selectorLabels" (dict "ctx" $ "component" "api") | nindent 6 }}
*/}}
{{- define "weave.selectorLabels" -}}
app.kubernetes.io/name: {{ include "weave.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/*
Annotationen fuer ein Objekt: global.commonAnnotations plus die des
Workloads. Damit setzt ein Wrapper-Chart z.B. argocd.argoproj.io/sync-wave,
ohne dieses Chart zu aendern. Die spezifischen gewinnen.

Gibt NICHTS aus, wenn beide leer sind -- deshalb gehoert der
`annotations:`-Schluessel im aufrufenden Template in ein `with`:

    {{- $ann := include "weave.annotations" (dict "ctx" $ "extra" .Values.api.podAnnotations) }}
    {{- with $ann }}
    annotations:
      {{- . | nindent 4 }}
    {{- end }}
*/}}
{{- define "weave.annotations" -}}
{{- $merged := merge (deepCopy (default dict .extra)) (default dict .ctx.Values.global.commonAnnotations) -}}
{{- with $merged }}
{{- toYaml . }}
{{- end }}
{{- end -}}

{{/*
Pod-Annotationen: global.commonAnnotations, global.podAnnotations und die
podAnnotations des Workloads. Gleiche Aufrufform wie weave.annotations.
Usage: {{ include "weave.podAnnotations" (dict "ctx" $ "extra" .Values.api.podAnnotations) }}
*/}}
{{- define "weave.podAnnotations" -}}
{{- $merged := merge (deepCopy (default dict .extra)) (default dict .ctx.Values.global.podAnnotations) (default dict .ctx.Values.global.commonAnnotations) -}}
{{- with $merged }}
{{- toYaml . }}
{{- end }}
{{- end -}}

{{/*
Pod-Labels: Selector-Labels plus global.podLabels plus die des Workloads.
Usage: {{- include "weave.podLabels" (dict "ctx" $ "component" "api" "extra" .Values.api.podLabels) | nindent 8 }}
*/}}
{{- define "weave.podLabels" -}}
{{- include "weave.selectorLabels" (dict "ctx" .ctx "component" .component) }}
{{- with .ctx.Values.global.podLabels }}
{{ toYaml . }}
{{- end }}
{{- with .extra }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{- define "weave.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "weave.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/*
Vollstaendige Image-Referenz. image.tag leer heisst appVersion des Charts;
global.imageRegistry wird, wenn gesetzt, vor das Repository gestellt.
Usage: image: {{ include "weave.image" (dict "ctx" $ "image" .Values.api.image) | quote }}
*/}}
{{- define "weave.image" -}}
{{- $registry := .ctx.Values.global.imageRegistry -}}
{{- $repo := required "image.repository darf nicht leer sein" .image.repository -}}
{{- $tag := .image.tag | default .ctx.Chart.AppVersion -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" (trimSuffix "/" $registry) $repo $tag -}}
{{- else -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end -}}
{{- end -}}

{{/*
Usage: imagePullPolicy: {{ include "weave.imagePullPolicy" (dict "ctx" $ "image" .Values.api.image) }}
*/}}
{{- define "weave.imagePullPolicy" -}}
{{- .image.pullPolicy | default .ctx.Values.global.imagePullPolicy | default "IfNotPresent" -}}
{{- end -}}

{{/*
Usage:
    {{- with (include "weave.imagePullSecrets" . ) }}
    imagePullSecrets:
      {{- . | nindent 8 }}
    {{- end }}
*/}}
{{- define "weave.imagePullSecrets" -}}
{{- with .Values.global.imagePullSecrets }}
{{- toYaml . }}
{{- end }}
{{- end -}}

{{/*
===========================================================================
env aus der generierten Konfiguration
===========================================================================
*/}}

{{/*
Rendert die NICHT-geheimen Einstellungen eines Dienstes aus
.Values.config.<dienst> als env-Liste.

Parameter:
  ctx        Wurzelkontext ($), Pflicht.
  service    Dienstname aus weave.yaml, Pflicht (siehe Tabelle oben).
  only       Liste: nur diese Variablen. Leer/fehlend = alle.
  except     Liste: diese zusaetzlich zu .Values.env.exclude weglassen.
  overrides  dict: Variablen, die das Chart selbst bestimmt. Sie GEWINNEN
             gegenueber dem generierten Wert und gehen an only/except vorbei.
  rename     dict {alterName: neuerName}: die Variable geht unter dem neuen
             Namen in den Container. Siehe die Umbenennungstabelle am Kopf
             dieser Datei; wird nach only/except/overrides angewandt.

`overrides` ist der Platz fuer alles, was Compose als Docker-Servicename
kennt und im Cluster anders heisst -- POSTGRES_HOST, DATABASE_URL,
REDIS_URL, und die internen Basis-URLs. Das ist kein zweiter
Konfigurationsort: weave.yaml beschreibt dort die Adressierung des
Compose-Stacks, dieses Chart die des Clusters (siehe values.yaml,
internalUrls).

Usage (secretEnv IMMER zuerst, siehe den Abschnitt zur Reihenfolge oben):
    env:
      {{- include "weave.secretEnv" (dict "ctx" $ "service" "api"
            "rename" (dict "WEAVE_API_SECRET_KEY" "SECRET_KEY")) | nindent 12 }}
      {{- include "weave.env" (dict "ctx" $ "service" "api"
            "except" (list "POSTGRES_USER" "POSTGRES_PORT")
            "overrides" (dict
              "DATABASE_URL" (include "weave.databaseUrl" (dict "ctx" $ "database" $.Values.postgresql.databases.api "user" (include "weave.postgresUser" $) "passwordVar" "POSTGRES_PASSWORD"))
            )) | nindent 12 }}
*/}}
{{- define "weave.env" -}}
{{- $ctx := .ctx -}}
{{- $service := required "weave.env: 'service' fehlt" .service -}}
{{- $config := get (include "weave.mergedConfig" $ctx | fromYaml) $service -}}
{{- if and $config (not (kindIs "map" $config)) -}}
{{- fail (printf "config.%s ist kein Abbildungsblock. values.generated.yaml sieht nicht so aus, wie 'weave_config.py helm-values' sie schreibt." $service) -}}
{{- end -}}
{{- $config = default dict $config -}}
{{- $only := default (list) .only -}}
{{- $except := concat (default (list) $ctx.Values.env.exclude) (default (list) .except) -}}
{{- $out := dict -}}
{{/* Betreiberwerte sind woertlich: Kubernetes ersetzt $(VAR) in einem
     env-Wert durch eine weiter oben stehende Variable desselben Containers
     -- auch durch einen Signaturschluessel, der dann unter einem anderen Namen
     weiterginge. Keine config-Variable braucht das; nur
     die chart-eigenen URLs (weave.databaseUrl/redisUrl, als overrides)
     tragen $(VAR). "$$" ist die Kubernetes-Maskierung fuer ein woertliches
     "$". */}}
{{- range $var, $val := $config -}}
{{- if and (or (empty $only) (has $var $only)) (not (has $var $except)) -}}
{{- if not (kindIs "invalid" $val) -}}{{- $val = toString $val | replace "$" "$$" -}}{{- end -}}
{{- $_ := set $out $var $val -}}
{{- end -}}
{{- end -}}
{{- range $var, $val := (default dict .overrides) -}}
{{- $_ := set $out $var $val -}}
{{- end -}}
{{/* Umbenennung: weave.yaml benennt eine Variable so, wie der Schluessel in
     der .env heisst -- was nicht immer der Name ist, unter dem der Container
     sie liest (die Compose-Datei benennt sie beim Durchreichen um). Siehe
     die Tabelle am Kopf dieser Datei. */}}
{{- range $from, $to := (default dict .rename) -}}
{{- if hasKey $out $from -}}
{{- $_ := set $out $to (get $out $from) -}}
{{- $_ := unset $out $from -}}
{{- end -}}
{{- end -}}
{{/* Als Liste zusammengesetzt und erst am Ende verbunden, damit die
     Ausgabe weder mit einem Zeilenumbruch beginnt noch mit einem endet --
     sonst reisst jedes `| nindent` eine Leerzeile ins Manifest. */}}
{{- $lines := list -}}
{{- range $var := (keys $out | sortAlpha) -}}
{{- include "weave.requireEnvName" (list (printf "weave.env (%s)" $service) $var) -}}
{{- $lines = append $lines (printf "- name: %s\n  value: %s" ($var | quote) (get $out $var | quote)) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/*
===========================================================================
Secrets
===========================================================================
*/}}

{{/*
Der Name des Secrets, aus dem JEDES Geheimnis dieser Plattform kommt:
entweder das fremde aus secrets.existingSecret oder das vom Chart
angelegte. Ein Wrapper-Chart, das den External Secrets Operator benutzt,
setzt secrets.existingSecret auf den Namen, den sein ExternalSecret
erzeugt -- dieses Chart rendert dafuer nichts.
*/}}
{{- define "weave.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "weave.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Rendert aus .Values.secrets.<dienst> die valueFrom-secretKeyRef-Eintraege.
Der Schluessel im Secret heisst wie die Variable.

Parameter: ctx (Pflicht), service (Pflicht), only, except, rename -- wie bei
weave.env, nur ohne overrides: ein Geheimnis kommt immer aus dem Secret,
nie aus einem Wert im Chart. "rename" aendert nur den Namen der
Umgebungsvariable, nie den Schluessel im Secret.

Usage:
      {{- include "weave.secretEnv" (dict "ctx" $ "service" "api"
            "rename" (dict "WEAVE_API_SECRET_KEY" "SECRET_KEY")) | nindent 12 }}
*/}}
{{- define "weave.secretEnv" -}}
{{- $ctx := .ctx -}}
{{- $service := required "weave.secretEnv: 'service' fehlt" .service -}}
{{- $names := get (include "weave.mergedSecrets" $ctx | fromYaml) $service -}}
{{- if and $names (not (kindIs "slice" $names)) -}}
{{- fail (printf "secrets.%s ist keine Liste von Variablennamen. Reserviert sind in diesem Block nur existingSecret, create, values und optional; alles andere ist ein Dienstname und kommt aus values.generated.yaml." $service) -}}
{{- end -}}
{{- $names = default (list) $names -}}
{{- $only := default (list) .only -}}
{{- $except := default (list) .except -}}
{{- $secretName := include "weave.secretName" $ctx -}}
{{- $optional := "" -}}
{{- if $ctx.Values.secrets.optional -}}
{{- $optional = "\n      optional: true" -}}
{{- end -}}
{{/* Datenbank- und Redis-Passwort nie optional: ohne Schluessel liefe
     Redis sonst mit dem woertlichen Passwort "$(REDIS_PASSWORD)". */}}
{{- $neverOptional := list "POSTGRES_PASSWORD" "INGEST_DB_PASSWORD" "KNOWLEDGE_DB_PASSWORD" "API_DB_PASSWORD" "RETRIEVAL_DB_PASSWORD" "REDIS_PASSWORD" -}}
{{- $alwaysOptional := list "OTEL_EXPORTER_OTLP_HEADERS" "QUALITY_EXPORT_TOKEN" -}}
{{/* Wie bei weave.env: ohne fuehrenden und abschliessenden Zeilenumbruch,
     damit `| nindent` keine Leerzeile erzeugt. */}}
{{- $rename := default dict .rename -}}
{{- $lines := list -}}
{{- range $var := ($names | sortAlpha) -}}
{{- if and (or (empty $only) (has $var $only)) (not (has $var $except)) -}}
{{/* Umbenannt wird nur der NAME der Umgebungsvariable. Der Schluessel im
     Secret heisst weiter wie in values.generated.yaml -- sonst muesste
     derselbe Wert unter zwei Schluesseln im Secret liegen. */}}
{{- $envName := $var -}}
{{- if hasKey $rename $var -}}
{{- $envName = get $rename $var -}}
{{- end -}}
{{- include "weave.requireEnvName" (list (printf "weave.secretEnv (%s)" $service) $var) -}}
{{- include "weave.requireEnvName" (list (printf "weave.secretEnv (%s)" $service) $envName) -}}
{{- $keyOptional := ternary "\n      optional: true" $optional (has $var $alwaysOptional) -}}
{{- $lines = append $lines (printf "- name: %s\n  valueFrom:\n    secretKeyRef:\n      name: %s\n      key: %s%s" ($envName | quote) ($secretName | quote) ($var | quote) (ternary "" $keyOptional (has $var $neverOptional))) -}}
{{- end -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/*
Alle Variablennamen, die in dem einen Plattform-Secret vorkommen muessen --
ueber alle Dienste hinweg, entdoppelt und sortiert. Benutzt von
templates/secret.yaml und von NOTES/Pruefungen.
*/}}
{{- define "weave.allSecretNames" -}}
{{- $names := list -}}
{{- $reserved := list "existingSecret" "create" "values" "optional" -}}
{{- range $service, $value := (include "weave.mergedSecrets" . | fromYaml) -}}
{{- if not (has $service $reserved) -}}
{{- if kindIs "slice" $value -}}
{{- $names = concat $names $value -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toYaml ($names | uniq | sortAlpha) -}}
{{- end -}}

{{/*
===========================================================================
Delegations- und n8n-Webhook-Schluessel (docs/betrieb.md 9.0)
===========================================================================

Beide Schluessel sind FEST und gehoeren nicht zur generischen Konfiguration:
sie stehen weder in weave.yaml noch in den
Namenslisten von values.generated.yaml. Feste Namen, feste Quelle (der
Eintrag gleichen Namens im Plattform-Secret: secrets.values bzw.
secrets.existingSecret), feste Empfaenger:

  runtime  (Runtime)               WEAVE_DELEGATION_SECRET, WEAVE_N8N_WEBHOOK_SECRET
  tools    (Tools REST und MCP)    WEAVE_DELEGATION_SECRET
  jeder andere Dienst              keiner
  n8n und seine Runner             nur WEAVE_N8N_WEBHOOK_SECRET -- nicht Teil
                                   dieses Charts, dort gilt 9.0

runtime-deployment.yaml und tools-deployment.yaml geben sie per
weave.signingKeyEnv aus: secretKeyRef unter eigenem Namen, nie optional. Kein
Template bietet envFrom oder frei waehlbare Zusatz-Umgebungen an. Die einzige
Regel fuer die generischen Wege ist weave.requireReservedNames: die zwei
Namen sind dort reserviert. Ein Kubernetes-Administrator, der Manifeste oder
das Secret selbst aendert, bleibt ausserhalb dessen, was ein Template
verhindern kann (docs/betrieb.md 9.0, "Vertrauensgrenze").

Meldungen: feste Texte, Pfade des
Chart-Schemas, chartbekannte Namen, Positionen. Kein Wert und kein frei
eingegebener Name erscheint in einer Meldung.
*/}}
{{- define "weave.signingKeyRecipients" -}}
runtime: [WEAVE_DELEGATION_SECRET, WEAVE_N8N_WEBHOOK_SECRET]
tools: [WEAVE_DELEGATION_SECRET]
{{- end -}}

{{/*
Die festen secretKeyRef-Eintraege eines Empfaengers. Parameter: ctx,
service (runtime oder tools). Wie weave.secretEnv ohne fuehrenden und
abschliessenden Zeilenumbruch.
*/}}
{{- define "weave.signingKeyEnv" -}}
{{- $secretName := include "weave.secretName" .ctx -}}
{{- $lines := list -}}
{{- range $k := get (include "weave.signingKeyRecipients" .ctx | fromYaml) .service -}}
{{- $lines = append $lines (printf "- name: %s\n  valueFrom:\n    secretKeyRef:\n      name: %s\n      key: %s" $k ($secretName | quote) $k) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/*
Jeder Variablenname, den weave.env/weave.secretEnv ausgeben, und jeder
Eintrag einer secrets.<dienst>-Liste muss ein schlichter Bezeichner sein. Ein
Name mit Leer-, Steuer- oder Nicht-ASCII-Zeichen koennte erst beim
YAML-Parsen (Trimmen) oder im Dienst (Kleinschreibung) zu einem
Signaturschluessel werden oder per Zeilenumbruch weitere env-Eintraege
einschleusen. Die Meldung nennt die Position, nicht den Namen.
*/}}
{{- define "weave.requireEnvName" -}}
{{- $where := index . 0 -}}
{{- $name := index . 1 -}}
{{- if not (and (kindIs "string" $name) (regexMatch "^[A-Za-z_][A-Za-z0-9_]*$" $name)) -}}
{{- fail (printf "%s: ein Variablenname ist ungueltig (erlaubt: A-Z, a-z, 0-9, _; nicht mit Ziffer beginnend). Der Name wird nicht ausgegeben." $where) -}}
{{- end -}}
{{- end -}}

{{- define "weave.isSigningKeyName" -}}
{{- if has (upper .) (list "WEAVE_DELEGATION_SECRET" "WEAVE_N8N_WEBHOOK_SECRET") -}}true{{- end -}}
{{- end -}}

{{/*
R-Name: die zwei Namen sind an jeder generischen Namensposition reserviert,
in jeder Schreibweise -- in den zusammengefuehrten secrets.<dienst>-Listen
(Schluessel im Secret und Variablenname zugleich), als Schluessel in
config.<dienst> (Klartext-Umgebung) und in den wertgesteuerten
secretKeyRef-Schluesseln von DB-Bootstrap-Job und CNPG-Backup. Damit kann
kein generischer Weg einen der Schluessel an einen weiteren Container geben;
weave.signingKeyEnv ist der einzige.
*/}}
{{- define "weave.requireReservedNames" -}}
{{- $generated := include "weave.generated" . | fromYaml -}}
{{- $knownSecrets := keys ((get $generated "secrets") | default dict) -}}
{{- $knownConfig := keys ((get $generated "config") | default dict) -}}
{{- $reserved := list "existingSecret" "create" "values" "optional" -}}
{{- range $service, $names := (include "weave.mergedSecrets" . | fromYaml) -}}
{{- if and (not (has $service $reserved)) (kindIs "slice" $names) -}}
{{- $where := ternary (printf "secrets.%s" $service) "secrets.<weiterer Dienst>" (has $service $knownSecrets) -}}
{{- range $i, $n := $names -}}
{{- include "weave.requireEnvName" (list (printf "%s[%d]" $where $i) $n) -}}
{{- if include "weave.isSigningKeyName" $n -}}
{{- fail (printf "%s[%d]: %s ist reserviert -- die Signaturschluessel gehen fest und nur an ihre Empfaenger, nie ueber secrets.<dienst> (docs/betrieb.md 9.0)." $where $i (upper $n)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $service, $cfg := (include "weave.mergedConfig" . | fromYaml) -}}
{{- if kindIs "map" $cfg -}}
{{- $where := ternary (printf "config.%s" $service) "config.<weiterer Dienst>" (has $service $knownConfig) -}}
{{- range $var, $_ := $cfg -}}
{{- if include "weave.isSigningKeyName" $var -}}
{{- fail (printf "%s: %s ist reserviert -- Signaturschluessel nie als Klartextwert, sie kommen fest per secretKeyRef aus dem Secret (docs/betrieb.md 9.0)." $where (upper $var)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $cnpg := .Values.postgresql.cnpg -}}
{{- $refs := dict
      "dbBootstrap.superuser.passwordSecret.key" .Values.dbBootstrap.superuser.passwordSecret.key
      "postgresql.cnpg.backup.s3CredentialsSecret.accessKeyIdKey" $cnpg.backup.s3CredentialsSecret.accessKeyIdKey
      "postgresql.cnpg.backup.s3CredentialsSecret.secretAccessKeyKey" $cnpg.backup.s3CredentialsSecret.secretAccessKeyKey
      "postgresql.cnpg.barmanCloudPlugin.s3CredentialsSecret.accessKeyIdKey" $cnpg.barmanCloudPlugin.s3CredentialsSecret.accessKeyIdKey
      "postgresql.cnpg.barmanCloudPlugin.s3CredentialsSecret.secretAccessKeyKey" $cnpg.barmanCloudPlugin.s3CredentialsSecret.secretAccessKeyKey -}}
{{- range $path := (keys $refs | sortAlpha) -}}
{{- if include "weave.isSigningKeyName" (trim (toString (get $refs $path))) -}}
{{- fail (printf "%s verweist auf einen Signaturschluessel -- den duerfen nur Runtime und Tools lesen (docs/betrieb.md 9.0)." $path) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
PostgreSQL
===========================================================================
*/}}

{{/*
Die Rolle, unter der Ingest, Knowledge und API schreiben. Steht in
weave.yaml (config.postgres.POSTGRES_USER) und wird deshalb von dort
gelesen, nicht in values.yaml wiederholt.
*/}}
{{- define "weave.postgresUser" -}}
{{- $pg := get (include "weave.mergedConfig" . | fromYaml) "postgres" | default dict -}}
{{- $user := get $pg "POSTGRES_USER" -}}
{{- if not $user -}}
{{- fail "config.postgres.POSTGRES_USER fehlt. Diese Datei erzeugt 'python scripts/weave_config.py helm-values --out deploy/charts/weave/values.generated.yaml'; sie muss beim Installieren mit -f uebergeben werden." -}}
{{- end -}}
{{- $user -}}
{{- end -}}

{{/*
Die Datenbank, die Weave-Ingest besitzt -- POSTGRES_DB aus weave.yaml. Die
beiden anderen Datenbanknamen kennt weave.yaml nicht und stehen deshalb in
values.yaml unter postgresql.databases.
*/}}
{{- define "weave.postgresIngestDatabase" -}}
{{- $pg := get (include "weave.mergedConfig" . | fromYaml) "postgres" | default dict -}}
{{- $db := get $pg "POSTGRES_DB" -}}
{{- if not $db -}}
{{- fail "config.postgres.POSTGRES_DB fehlt -- values.generated.yaml wurde nicht mit -f uebergeben." -}}
{{- end -}}
{{- $db -}}
{{- end -}}

{{/*
Die Dienstrollen haben feste Namen, wie im Compose-Stack
(deploy/postgres-init/01-create-databases.sh): weave_ingest,
weave_knowledge, weave_api, weave_retrieval_ro, weave_keda_ro. Angelegt
werden sie vom db-bootstrap-Job; config.postgres.POSTGRES_USER ist nur noch
die Verwaltungsrolle des Servers, mit der kein Dienst verbindet.
*/}}

{{/* "true", wenn der KEDA-Trigger auf Postgres gerendert wird. */}}
{{- define "weave.kedaEnabled" -}}
{{- $auto := .Values.autoscaling.ingestWorker -}}
{{- if and .Values.ingestWorker.enabled $auto.enabled (eq ($auto.engine | default "hpa") "keda") -}}true{{- end -}}
{{- end -}}

{{/*
Der Name des CNPG-Cluster-Objekts. CNPG legt dazu die Services
<name>-rw (Primary, schreibend), <name>-ro (Repliken) und <name>-r (alle) an.
*/}}
{{- define "weave.cnpgClusterName" -}}
{{- printf "%s-pg" (include "weave.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "weave.postgresHost" -}}
{{- $mode := .Values.postgresql.mode -}}
{{- if eq $mode "cnpg" -}}
{{- printf "%s-rw" (include "weave.cnpgClusterName" .) -}}
{{- else if eq $mode "external" -}}
{{- if not .Values.postgresql.external.host -}}
{{- fail "postgresql.mode=external, aber postgresql.external.host ist leer. Ohne Host weiss kein Dienst, wohin er verbinden soll." -}}
{{- end -}}
{{- .Values.postgresql.external.host -}}
{{- else -}}
{{- include "weave.componentName" (dict "ctx" . "component" "postgres") -}}
{{- end -}}
{{- end -}}

{{/*
Der Port ist im Cluster eine Eigenschaft des Services, den dieses Chart
anlegt (immer 5432), und nur im Modus external eine freie Angabe. Deshalb
NICHT aus config.*.POSTGRES_PORT: dort steht der Port des Compose-Stacks.
*/}}
{{- define "weave.postgresPort" -}}
{{- if eq .Values.postgresql.mode "external" -}}
{{- .Values.postgresql.external.port | default 5432 -}}
{{- else -}}
5432
{{- end -}}
{{- end -}}

{{/*
Eine DATABASE_URL im Format, das Weave-Knowledge, -Retrieval und -API
erwarten (postgresql+psycopg://...).

Das Passwort wird NICHT eingesetzt, sondern als $(VAR) stehen gelassen:
Kubernetes ersetzt $(VAR) in einem env-Wert durch einen zuvor in derselben
env-Liste definierten Eintrag. Der aufrufende Workload muss also den
Eintrag <passwordVar> per weave.secretEnv VOR dieser Variable haben. So
steht das Passwort nie im gerenderten Manifest.

Achtung: ein Passwort mit Sonderzeichen aus dem Zeichenvorrat, den eine URL
selbst benutzt (@ : / ? #), zerlegt diese URL falsch. Passwoerter aus
[A-Za-z0-9] halten dieses Format aus.

Parameter: ctx, database, user, passwordVar.
*/}}
{{- define "weave.databaseUrl" -}}
{{- $user := required "weave.databaseUrl: 'user' fehlt" .user -}}
{{- $db := required "weave.databaseUrl: 'database' fehlt" .database -}}
{{- $var := required "weave.databaseUrl: 'passwordVar' fehlt" .passwordVar -}}
{{- printf "postgresql+psycopg://%s:$(%s)@%s:%v/%s%s" $user $var (include "weave.postgresHost" .ctx) (include "weave.postgresPort" .ctx) $db (include "weave.postgresSslQuery" .ctx) -}}
{{- end -}}

{{/*
TLS zum Datenbankserver. Nur im Modus external: dort laeuft die
Verbindung ueber ein Netz, das dieses Chart nicht kennt. verify-full prueft
Zertifikat UND Hostnamen gegen die System-CAs; require verschluesselt nur.
Ein Server mit privater CA
gibt ihr Wurzelzertifikat ueber postgresql.external.caSecret: das Secret
wird in jeden Pod mit DATABASE_URL (und den db-bootstrap-Job) read-only
eingehaengt, sslrootcert zeigt dann auf diese Datei.
bundled und cnpg sprechen nur innerhalb des Namespace, hinter den
NetworkPolicies dieses Charts.
*/}}
{{- define "weave.postgresSslMode" -}}
{{- if eq .Values.postgresql.mode "external" -}}
{{- $mode := .Values.postgresql.external.sslMode | default "verify-full" -}}
{{- if not (has $mode (list "verify-full" "require")) -}}
{{- fail "postgresql.external.sslMode: erlaubt sind verify-full (Vorgabe) und require. Eine unverschluesselte Verbindung zu einem fremden Server bietet dieses Chart nicht an." -}}
{{- end -}}
{{- $mode -}}
{{- end -}}
{{- end -}}

{{- define "weave.postgresSslQuery" -}}
{{- $mode := include "weave.postgresSslMode" . -}}
{{- if include "weave.postgresCaEnabled" . -}}?sslmode={{ $mode }}&sslrootcert={{ include "weave.postgresCaFile" . }}
{{- else if eq $mode "verify-full" -}}?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt
{{- else if $mode -}}?sslmode={{ $mode }}
{{- end -}}
{{- end -}}

{{/*
"true", wenn postgresql.external.caSecret.name gesetzt ist (nur im Modus
external; bundled und cnpg haben kein TLS nach aussen). Mit eigener CA prueft
libpq auch bei sslmode=require die Zertifikatskette gegen diese Datei.
*/}}
{{- define "weave.postgresCaEnabled" -}}
{{- $ca := .Values.postgresql.external.caSecret | default dict -}}
{{- if and (eq .Values.postgresql.mode "external") $ca.name -}}true{{- end -}}
{{- end -}}

{{- define "weave.postgresCaFile" -}}/etc/weave/pg-ca/ca.crt{{- end -}}

{{- define "weave.postgresSystemCas" -}}
{{- if and (eq (include "weave.postgresSslMode" .) "verify-full") (not (include "weave.postgresCaEnabled" .)) -}}true{{- end -}}
{{- end -}}

{{/*
volumeMounts- bzw. volumes-Eintrag fuer das CA-Secret; leer ohne caSecret.
Usage: {{- with include "weave.postgresCaVolumeMount" $ }} ... {{- end }}
*/}}
{{- define "weave.postgresCaVolumeMount" -}}
{{- if include "weave.postgresCaEnabled" . -}}
- name: pg-ca
  mountPath: /etc/weave/pg-ca
  readOnly: true
{{- end -}}
{{- end -}}

{{- define "weave.postgresCaVolume" -}}
{{- if include "weave.postgresCaEnabled" . -}}
- name: pg-ca
  secret:
    secretName: {{ .Values.postgresql.external.caSecret.name | quote }}
    items:
      - key: {{ .Values.postgresql.external.caSecret.key | default "ca.crt" | quote }}
        path: ca.crt
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Redis
===========================================================================
*/}}

{{- define "weave.redisHost" -}}
{{- if eq .Values.redis.mode "external" -}}
{{- if not .Values.redis.external.host -}}
{{- fail "redis.mode=external, aber redis.external.host ist leer." -}}
{{- end -}}
{{- .Values.redis.external.host -}}
{{- else -}}
{{- include "weave.componentName" (dict "ctx" . "component" "redis") -}}
{{- end -}}
{{- end -}}

{{- define "weave.redisPort" -}}
{{- if eq .Values.redis.mode "external" -}}
{{- .Values.redis.external.port | default 6379 -}}
{{- else -}}
6379
{{- end -}}
{{- end -}}

{{/*
REDIS_URL mit derselben $(VAR)-Ersetzung wie weave.databaseUrl: der
aufrufende Workload braucht den Eintrag REDIS_PASSWORD (aus
weave.secretEnv) VOR dieser Variable.

Logische Datenbank: 0 fuer Ingest, 1 fuer Knowledge (ADR-0001). Sie ist
Pflichtparameter, damit sie an der Aufrufstelle sichtbar ist statt in einem
Default zu verschwinden.

Usage: {{ include "weave.redisUrl" (dict "ctx" $ "db" 1) }}
*/}}
{{- define "weave.redisUrl" -}}
{{- if kindIs "invalid" .db -}}
{{- fail "weave.redisUrl: 'db' fehlt -- 0 fuer Ingest, 1 fuer Knowledge (ADR-0001)." -}}
{{- end -}}
{{- printf "redis://:$(REDIS_PASSWORD)@%s:%v/%v" (include "weave.redisHost" .ctx) (include "weave.redisPort" .ctx) .db -}}
{{- end -}}

{{/*
===========================================================================
Cluster-interne Adressen
===========================================================================
*/}}

{{/*
Die Adresse, unter der ein Dienst dieses Releases von einem anderen
erreichbar ist. Ein gesetzter Wert in .Values.internalUrls gewinnt; sonst
wird aus Release-Namen und dem Service-Port abgeleitet.

Parameter: ctx, component -- einer der Schluessel aus values.yaml
internalUrls: ingestBackend, knowledge, retrieval, runtime, api,
toolsBackend, embeddings, reranker.

Usage: {{ include "weave.internalUrl" (dict "ctx" $ "component" "retrieval") }}
*/}}
{{- define "weave.internalUrl" -}}
{{- $ctx := .ctx -}}
{{- $key := required "weave.internalUrl: 'component' fehlt" .component -}}
{{- $slugs := dict
      "ingestBackend" "ingest-backend"
      "knowledge" "knowledge"
      "retrieval" "retrieval"
      "runtime" "runtime"
      "api" "api"
      "toolsBackend" "tools-backend"
      "embeddings" "embeddings"
      "reranker" "reranker" -}}
{{- $slug := get $slugs $key -}}
{{- if not $slug -}}
{{- fail (printf "weave.internalUrl: '%s' ist kein bekannter Dienst. Erlaubt: %s" $key (keys $slugs | sortAlpha | join ", ")) -}}
{{- end -}}
{{- $override := get (default dict $ctx.Values.internalUrls) $key -}}
{{- if $override -}}
{{- /* woertlich, wie config-Werte in weave.env: jede Ausgabe landet in einem env-Wert */ -}}
{{- toString $override | replace "$" "$$" -}}
{{- else -}}
{{- $workload := get $ctx.Values $key -}}
{{- $port := 8000 -}}
{{- if and $workload (kindIs "map" $workload) -}}
{{- $svc := get $workload "service" -}}
{{- if and $svc (kindIs "map" $svc) -}}
{{- $port = get $svc "port" | default 8000 -}}
{{- end -}}
{{- end -}}
{{- printf "http://%s:%v" (include "weave.componentName" (dict "ctx" $ctx "component" $slug)) $port -}}
{{- end -}}
{{- end -}}

{{/*
Die Werte, die weave.yaml mit den Docker-Compose-Namen fuellt und
die im Cluster vom Release-Namen abhaengen. Gemeinsam fuer ingest-backend
und beide Worker-Pools, damit sie nicht auseinanderlaufen.

  RUNTIME_BOTS_BASE_URL           weave.internalUrl runtime
  WEBHOOK_PRIVATE_HOST_ALLOWLIST  ["<knowledge-host>:<port>"] -- der einzige
                                  private Webhook-Empfaenger (Weave-Knowledge)
  SYSTEM_STATUS_TARGETS           weave.systemStatusTargets

Gibt ein dict als YAML zurueck (fromYaml an der Aufrufstelle).
*/}}
{{- define "weave.ingestClusterAddresses" -}}
{{- $knowledge := include "weave.internalUrl" (dict "ctx" . "component" "knowledge") -}}
{{- $hostPort := regexReplaceAll "/.*$" (regexReplaceAll "^[a-zA-Z][a-zA-Z0-9+.-]*://" $knowledge "") "" -}}
{{- toYaml (dict
      "RUNTIME_BOTS_BASE_URL" (include "weave.internalUrl" (dict "ctx" . "component" "runtime"))
      "WEBHOOK_PRIVATE_HOST_ALLOWLIST" (list $hostPort | toJson)
      "SYSTEM_STATUS_TARGETS" (include "weave.systemStatusTargets" .)) -}}
{{- end -}}

{{/*
===========================================================================
Die mitgelieferten Modelldienste an ihre Verbraucher haengen
===========================================================================

EMBEDDING_BASE_URL und RERANK_BASE_URL sind in weave.yaml mit dem Wert ""
deklariert -- im Compose-Stack traegt der Betrieb dort von Hand
http://weave-embeddings:8000 bzw. http://weave-reranker:8000 ein. Das ist
genau die Sorte Adresse, die es im Cluster nicht gibt: Servicename und
Port haengen am Release-Namen.

Deshalb setzt das Chart die Adresse selbst -- aber NUR, wenn beides gilt:

  - der Dienst ist in diesem Release ueberhaupt eingeschaltet, und
  - die Konfiguration laesst die Adresse leer.

Steht in der Konfiguration eine Adresse, gewinnt sie. Ein Anbieter
ausserhalb des Clusters (OpenAI, ein eigener Gateway) ist damit weiter
moeglich, und weave.yaml bleibt die Quelle fuer alles, was sie wirklich
sagt. Ohne diese Naht rendert embeddings.enabled=true einen Dienst, mit
dem niemand spricht -- und ein EMBEDDING_PROVIDER=openai mit leerer
Basis-URL laeuft still gegen die echte OpenAI-API.

Parameter: ctx, service ("knowledge" oder "retrieval"). Gibt "" zurueck,
wenn nichts zu setzen ist -- die Aufrufstelle prueft das mit `with`.
*/}}
{{- define "weave.embeddingBaseUrl" -}}
{{- $ctx := .ctx -}}
{{- $service := required "weave.embeddingBaseUrl: 'service' fehlt" .service -}}
{{- if $ctx.Values.embeddings.enabled -}}
{{- $cfg := get (include "weave.mergedConfig" $ctx | fromYaml) $service | default dict -}}
{{- if not (get $cfg "EMBEDDING_BASE_URL") -}}
{{- include "weave.internalUrl" (dict "ctx" $ctx "component" "embeddings") -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.rerankBaseUrl" -}}
{{- $ctx := .ctx -}}
{{- if $ctx.Values.reranker.enabled -}}
{{- $cfg := get (include "weave.mergedConfig" $ctx | fromYaml) "retrieval" | default dict -}}
{{- if not (get $cfg "RERANK_BASE_URL") -}}
{{- include "weave.internalUrl" (dict "ctx" $ctx "component" "reranker") -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
db-bootstrap-Job: mit welchen Zugangsdaten er verbindet
===========================================================================
Der Job braucht CREATE DATABASE und CREATE ROLE. Im Modus cnpg hat der
initdb-owner die nicht -- dort ist es die postgres-Rolle aus dem
superuserSecret.
*/}}

{{- define "weave.dbBootstrapUser" -}}
{{- if .Values.dbBootstrap.superuser.username -}}
{{- .Values.dbBootstrap.superuser.username -}}
{{- else if eq .Values.postgresql.mode "cnpg" -}}
postgres
{{- else -}}
{{- include "weave.postgresUser" . -}}
{{- end -}}
{{- end -}}

{{- define "weave.dbBootstrapSecretName" -}}
{{- if .Values.dbBootstrap.superuser.passwordSecret.name -}}
{{- .Values.dbBootstrap.superuser.passwordSecret.name -}}
{{- else if eq .Values.postgresql.mode "cnpg" -}}
{{- if not .Values.postgresql.cnpg.superuserSecret.name -}}
{{- fail "postgresql.mode=cnpg und dbBootstrap.enabled=true, aber weder postgresql.cnpg.superuserSecret.name noch dbBootstrap.superuser.passwordSecret.name ist gesetzt. Der Job muss CREATE DATABASE und CREATE ROLE ausfuehren; der von bootstrap.initdb angelegte Owner darf das nicht. Entweder ein kubernetes.io/basic-auth-Secret fuer die postgres-Rolle hinterlegen oder dbBootstrap.enabled=false setzen und die drei Datenbanken samt weave_retrieval_ro von Hand anlegen (die SQL steht in deploy/postgres-init/01-create-databases.sh)." -}}
{{- end -}}
{{- .Values.postgresql.cnpg.superuserSecret.name -}}
{{- else -}}
{{- include "weave.secretName" . -}}
{{- end -}}
{{- end -}}

{{- define "weave.dbBootstrapSecretKey" -}}
{{- if .Values.dbBootstrap.superuser.passwordSecret.key -}}
{{- .Values.dbBootstrap.superuser.passwordSecret.key -}}
{{- else if eq .Values.postgresql.mode "cnpg" -}}
password
{{- else -}}
POSTGRES_PASSWORD
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Fail-fast
===========================================================================
Lieber ein `helm template`, das mit einem Satz abbricht, als ein Release,
das erst im Cluster als CrashLoopBackOff auffaellt.
*/}}

{{/*
Ohne values.generated.yaml haette jeder Container eine leere Umgebung und
jeder Dienst wuerde beim Start ueber einen fehlenden Pflichtwert
stolpern -- ohne Hinweis darauf, dass schlicht eine Datei fehlt.
*/}}
{{- define "weave.requireGeneratedValues" -}}
{{- if not (include "weave.mergedConfig" . | fromYaml) -}}
{{- fail "Die Konfiguration ist leer. Normalerweise liegt values.generated.yaml im Chart und wird von selbst gelesen; fehlt sie, neu erzeugen mit\n    python scripts/weave_config.py helm-values --out deploy/charts/weave/values.generated.yaml\nDiese Datei ist die zweite Ansicht derselben weave.yaml, aus der auch deploy/.env entsteht -- sie gehoert nicht von Hand gepflegt." -}}
{{- end -}}
{{- if not (include "weave.mergedSecrets" . | fromYaml) -}}
{{- fail "Die Geheimnis-Namen fehlen: weder das Chart noch die uebergebenen Werte enthalten einen secrets-Block. values.generated.yaml neu erzeugen mit\n    python scripts/weave_config.py helm-values --out deploy/charts/weave/values.generated.yaml" -}}
{{- end -}}
{{- end -}}

{{- define "weave.requireSecrets" -}}
{{- $s := .Values.secrets -}}
{{- if and $s.existingSecret $s.create -}}
{{- fail "secrets.existingSecret UND secrets.create sind gesetzt. Genau eines von beidem: entweder ein Secret, das jemand anders fuellt (External Secrets Operator, Vault, Wrapper-Chart), oder eines, das dieses Chart aus secrets.values anlegt." -}}
{{- end -}}
{{- if and (not $s.existingSecret) (not $s.create) -}}
{{- fail "Weder secrets.existingSecret noch secrets.create ist gesetzt. Ohne Geheimnisse startet kein einziger Dienst dieser Plattform. Entweder\n    --set secrets.existingSecret=weave-platform-secrets\n(das Secret muss existieren und je Eintrag aus secrets.<dienst> einen gleichnamigen Schluessel tragen), oder\n    --set secrets.create=true --set secrets.values.POSTGRES_PASSWORD=...\n(dann steht der Wert im Klartext in der Helm-Release-Historie -- fuer den Produktivbetrieb ist existingSecret der richtige Weg)." -}}
{{- end -}}
{{- if and $s.create $s.values (not (kindIs "map" $s.values)) -}}
{{- fail "secrets.values ist keine Abbildung (NAME: wert). Der Wert wird nicht ausgegeben." -}}
{{- end -}}
{{- if and $s.create (not $s.values) -}}
{{- fail "secrets.create=true, aber secrets.values ist leer. Die Schluessel heissen wie die VARIABLEN aus secrets.<dienst>, nicht wie die Eintraege in weave.yaml -- also POSTGRES_PASSWORD, REDIS_PASSWORD, SECRET_KEY, RETRIEVAL_API_TOKEN und so weiter." -}}
{{- end -}}
{{- end -}}

{{/*
Bytes einer Kubernetes-Mengenangabe (Ki/Mi/Gi/Ti, K/M/G/T, oder ganze
Bytes). Andere Schreibweisen (Dezimalbrueche, Exponenten) brechen ab.
*/}}
{{- define "weave.quantityBytes" -}}
{{- $q := toString . -}}
{{- $m := regexFindAll "^([0-9]+)(Ki|Mi|Gi|Ti|K|M|G|T)?$" $q -1 -}}
{{- if not $m -}}
{{- fail (printf "'%s' ist keine ganzzahlige Mengenangabe (z.B. 6Gi)." $q) -}}
{{- end -}}
{{- $num := regexReplaceAll "[^0-9]" $q "" | int64 -}}
{{- $unit := regexReplaceAll "^[0-9]+" $q "" -}}
{{- $mult := get (dict "" 1 "Ki" 1024 "Mi" 1048576 "Gi" 1073741824 "Ti" 1099511627776 "K" 1000 "M" 1000000 "G" 1000000000 "T" 1000000000000) $unit -}}
{{- mul $num $mult -}}
{{- end -}}

{{/*
/scratch von Weave-Ingest muss begrenzt sein UND eine
Wiederherstellung fassen: Upload-Puffer plus geprueftes Klartext-Archiv,
je hoechstens BACKUP_MAX_UPLOAD_BYTES (2 GiB, fest in
services/ingest/backend/app/core/config.py), plus 1 GiB fuer gleichzeitige
Dokument-Uploads. Gibt die Angabe zurueck.
*/}}
{{- define "weave.requireIngestScratch" -}}
{{- $limit := .Values.ingestBackend.scratch.sizeLimit -}}
{{- if not $limit -}}
{{- fail "ingestBackend.scratch.sizeLimit ist leer. Ohne Grenze fuellt ein grosser Upload den fluechtigen Speicher des Knotens; mindestens 5Gi, Vorgabe 6Gi." -}}
{{- end -}}
{{- $min := mul 5 1073741824 -}}
{{- if lt (include "weave.quantityBytes" $limit | int64) $min -}}
{{- fail "ingestBackend.scratch.sizeLimit ist kleiner als 5Gi. Eine Wiederherstellung braucht dort bis zu 4 GiB (Upload-Puffer plus gepruefte Kopie, je bis BACKUP_MAX_UPLOAD_BYTES = 2 GiB) plus Platz fuer Dokument-Uploads; das Pod wuerde mitten in der Wiederherstellung verdraengt." -}}
{{- end -}}
{{- $limit -}}
{{- end -}}

{{- define "weave.requirePostgresMode" -}}
{{- $mode := .Values.postgresql.mode -}}
{{- if not (has $mode (list "cnpg" "external" "bundled")) -}}
{{- fail "postgresql.mode ist unbekannt (der Wert wird nicht ausgegeben). Erlaubt sind cnpg (Produktivbetrieb, setzt den CloudNativePG-Operator im Cluster voraus), external (bestehender Server, nichts wird gerendert) und bundled (Evaluierungspfad, ein Deployment plus PVC, kein HA)." -}}
{{- end -}}
{{- end -}}

{{/*
SEARCH_TOP_K Dokumente gehen an den Reranker, der ueber
RERANKER_MAX_DOCUMENTS mit 413 antwortet. Weave-Retrieval faengt das ab und
liefert die UNRERANKTE Reihenfolge -- die Suche funktioniert also weiter,
nur schlechter, und nichts sagt es. `weave_config.py check` prueft genau
das fuer die .env; hier gilt es fuer die Chart-Werte, sobald der
mitgelieferte Reranker ueberhaupt laeuft.
*/}}
{{- define "weave.requireRerankerLimits" -}}
{{- if .Values.reranker.enabled -}}
{{- $cfg := include "weave.mergedConfig" . | fromYaml -}}
{{- $r := get $cfg "retrieval" | default dict -}}
{{- $k := get $cfg "reranker" | default dict -}}
{{- $top := get $r "SEARCH_TOP_K" -}}
{{- $max := get $k "RERANKER_MAX_DOCUMENTS" -}}
{{- if and $top $max -}}
{{- if gt (int $top) (int $max) -}}
{{- fail "config.retrieval.SEARCH_TOP_K ist groesser als config.reranker.RERANKER_MAX_DOCUMENTS. Der Reranker antwortet dann mit 413, Weave-Retrieval faengt das ab und liefert die unrerankte Reihenfolge -- die Suche wird still schlechter. Beide Werte stehen in weave.yaml." -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.requireRedisMode" -}}
{{- $mode := .Values.redis.mode -}}
{{- if not (has $mode (list "bundled" "external")) -}}
{{- fail "redis.mode ist unbekannt (der Wert wird nicht ausgegeben). Erlaubt sind bundled und external." -}}
{{- end -}}
{{- end -}}

{{/*
Ein eingeschalteter Ingress ohne Hostnamen rendert eine Regel ohne host --
also einen Catch-all, der jede Anfrage an diesen Controller auf diesen
Dienst zieht. Das faellt erst auf, wenn eine andere Anwendung im selben
Cluster nicht mehr erreichbar ist.
Usage: {{ include "weave.requireIngressHosts" (dict "ctx" $ "name" "api") }}
*/}}
{{- define "weave.requireIngressHosts" -}}
{{- $ing := get .ctx.Values.ingress .name -}}
{{- if and $ing $ing.enabled -}}
{{- if not $ing.hosts -}}
{{- fail (printf "ingress.%s.enabled=true, aber ingress.%s.hosts ist leer. Dieses Chart bringt bewusst keinen Vorgabe-Hostnamen mit -- ein Ingress ohne host faengt jede Anfrage dieses Controllers ab." .name .name) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Oeffentliche Pfade von ingest-backend: jedes /api/v1/<segment>,
das Browser, Frontends und API-Clients aufrufen -- NICHT /api/v1/internal
(Dienst-Token fuer chat, runtime, tools, knowledge) und NICHT
/api/v1/quality (Qualitaetssignale per Service-Token), auch keine Doku-Pfade.
Neue oeffentliche Router in services/ingest/backend/app/main.py muessen hier
nachgetragen werden; services/ingest/backend/tests/test_ingress_allowlist.py
vergleicht die Liste mit den Routen der App. Gleiche Liste im Chart
services/ingest/charts/weave-ingest (weave-ingest.backendPublicPaths).
*/}}
{{- define "weave.ingestBackendPublicPaths" -}}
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
Eigene hosts[].paths duerfen die internen Routen nicht wieder freigeben
Bei ingestBackend weder "/", "/api", "/api/v1" (ein Prefix
darauf deckt /api/v1/internal mit ab) noch etwas unter /api/v1/internal oder
/api/v1/quality; bei api weder "/" noch etwas unter /internal. Nur Prefix
und Exact, weil ein ImplementationSpecific-Pfad (bei ingress-nginx ein
regulaerer Ausdruck) sich so nicht pruefen laesst.
Usage: {{ include "weave.requireIngressPaths" (dict "name" "api" "paths" $h.paths) }}
*/}}
{{- define "weave.requireIngressPaths" -}}
{{- if has .name (list "ingestBackend" "api") -}}
{{- range $p := .paths -}}
{{- $path := default "/" $p.path -}}
{{- $trimmed := trimSuffix "/" $path -}}
{{- if not (has (default "Prefix" $p.pathType) (list "Prefix" "Exact")) -}}
{{- fail (printf "ingress.%s.hosts[].paths: pathType muss Prefix oder Exact sein." $.name) -}}
{{- end -}}
{{- if eq $.name "ingestBackend" -}}
{{- if or (has $trimmed (list "" "/api" "/api/v1")) (hasPrefix "/api/v1/internal" $path) (hasPrefix "/api/v1/quality" $path) -}}
{{- fail (printf "ingress.ingestBackend.hosts[].paths: %q wuerde die internen Routen /api/v1/internal bzw. /api/v1/quality (nur per Service-Token) oeffentlich machen. Ohne paths gilt die Vorgabe-Liste der oeffentlichen Pfade." $path) -}}
{{- end -}}
{{- else if or (eq $trimmed "") (hasPrefix "/internal" $path) -}}
{{- fail (printf "ingress.api.hosts[].paths: %q wuerde die internen Routen unter /internal oeffentlich machen. Ohne paths gelten /v1 und /health." $path) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Jeder oeffentliche Dienst braucht einen eigenen Hostnamen:
Cookies gelten je Host, ohne Port und ohne Pfad. Teilen sich zwei Dienste
einen Host, sieht jeder die Sitzungs-Cookies des anderen.
Usage: {{ include "weave.requireDistinctIngressHosts" (dict "ctx" $ "keys" (list "api" "chat")) }}
*/}}
{{- define "weave.requireDistinctIngressHosts" -}}
{{- $seen := dict -}}
{{- range $key := .keys -}}
{{- $ing := get $.ctx.Values.ingress $key -}}
{{- if and $ing $ing.enabled -}}
{{- range $h := $ing.hosts -}}
{{- $host := lower (toString $h.host) -}}
{{- $other := get $seen $host -}}
{{- if and $other (ne $other $key) -}}
{{- fail (printf "ingress.%s und ingress.%s teilen den Host %q. Cookies gelten je Host (ohne Port und Pfad); jeder oeffentliche Dienst braucht einen eigenen Hostnamen." $other $key $h.host) -}}
{{- end -}}
{{- $_ := set $seen $host $key -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Ein Backup, das nirgendwohin schreibt oder sich nirgends anmelden kann, ist
kein Backup -- und es faellt erst auf, wenn eines gebraucht wird.
*/}}
{{- define "weave.requireCnpgBackup" -}}
{{- $b := .Values.postgresql.cnpg.backup -}}
{{- if $b.enabled -}}
{{- if not $b.destinationPath -}}
{{- fail "postgresql.cnpg.backup.enabled=true, aber destinationPath ist leer. Ohne Ziel (z.B. s3://mein-bucket/weave) schreibt Barman nirgendwohin." -}}
{{- end -}}
{{- if not $b.inheritFromIAMRole -}}
{{- if not $b.s3CredentialsSecret.name -}}
{{- fail "postgresql.cnpg.backup.enabled=true mit inheritFromIAMRole=false, aber s3CredentialsSecret.name ist leer. Entweder inheritFromIAMRole=true setzen (Anmeldung ueber die IAM-Rolle des ServiceAccounts, IRSA/Workload Identity) oder ein Secret mit accessKeyId und secretAccessKey hinterlegen. Dieses Chart legt dieses Secret nicht an." -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Dieselben Regeln wie der CNPG-Webhook (internal/webhook/v1/cluster_webhook.go,
validateConfiguration und validateSynchronousReplicaConfiguration), nur
frueher: beim helm template statt erst beim Apply.
*/}}
{{- define "weave.requireCnpgSynchronous" -}}
{{- $cnpg := .Values.postgresql.cnpg -}}
{{- $sync := $cnpg.synchronous -}}
{{- if $sync -}}
{{- if or (gt (int $cnpg.minSyncReplicas) 0) (gt (int $cnpg.maxSyncReplicas) 0) -}}
{{- fail "postgresql.cnpg.synchronous ist gesetzt, zugleich aber minSyncReplicas/maxSyncReplicas ungleich 0. Der CNPG-Webhook lehnt altes und neues API zusammen ab. Entweder minSyncReplicas und maxSyncReplicas auf 0 setzen (empfohlen) oder synchronous leeren." -}}
{{- end -}}
{{- if hasKey $sync "number" -}}
{{- $limit := add (int $cnpg.instances) (len (default list $sync.standbyNamesPre)) (len (default list $sync.standbyNamesPost)) -}}
{{- if ge (int $sync.number) (int $limit) -}}
{{- fail "postgresql.cnpg.synchronous.number ist nicht kleiner als die Zahl der Kandidaten (instances plus standbyNamesPre/Post). number muss kleiner sein, sonst lehnt der CNPG-Webhook den Cluster ab -- eine Instanz ist immer der Primary." -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Gleicher Grundsatz wie bei weave.requireCnpgBackup: ein Backup, das
nirgendwohin schreibt, faellt erst auf, wenn eines gebraucht wird.
*/}}
{{- define "weave.requireCnpgBarmanCloudPlugin" -}}
{{- $cnpg := .Values.postgresql.cnpg -}}
{{- $p := $cnpg.barmanCloudPlugin -}}
{{- if $p.enabled -}}
{{- if $cnpg.backup.enabled -}}
{{- fail "postgresql.cnpg.barmanCloudPlugin.enabled=true und postgresql.cnpg.backup.enabled=true. Das Chart erlaubt nur einen der beiden Wege; mit archiving=true lehnt auch der CNPG-Webhook einen WAL-Archiver-Plugin neben barmanObjectStore ab (\"Cannot enable a WAL archiver plugin when barmanObjectStore is configured\"). backup.enabled=false setzen -- das eingebaute Backup ist ohnehin veraltet und entfaellt mit CloudNativePG 1.31." -}}
{{- end -}}
{{- if not $p.destinationPath -}}
{{- fail "postgresql.cnpg.barmanCloudPlugin.enabled=true, aber destinationPath ist leer. Ohne Ziel (z.B. s3://mein-bucket/) schreibt das Plugin nirgendwohin." -}}
{{- end -}}
{{- if and (not $p.inheritFromIAMRole) (not $p.s3CredentialsSecret.name) -}}
{{- fail "postgresql.cnpg.barmanCloudPlugin.enabled=true mit inheritFromIAMRole=false, aber s3CredentialsSecret.name ist leer. Entweder inheritFromIAMRole=true setzen (Anmeldung ueber die IAM-Rolle des Cluster-ServiceAccounts, IRSA/Workload Identity) oder ein Secret mit Access-Key-ID und Secret-Access-Key hinterlegen. Dieses Chart legt dieses Secret nicht an." -}}
{{- end -}}
{{- if and $p.kmsKeyId (ne $p.encryption "aws:kms") -}}
{{- fail "postgresql.cnpg.barmanCloudPlugin.kmsKeyId ist gesetzt, encryption aber nicht aws:kms. Ein KMS-Key wirkt nur mit encryption: aws:kms." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Sammelpruefung. Jedes Workload-Template ruft sie als erste Zeile auf, damit
die Meldung kommt, egal welches Objekt zuerst gerendert wird.
Usage: {{- include "weave.validate" . }}
*/}}
{{- define "weave.validate" -}}
{{- include "weave.requireGeneratedValues" . -}}
{{- include "weave.requireSecrets" . -}}
{{- include "weave.requireReservedNames" . -}}
{{- include "weave.requirePostgresMode" . -}}
{{- include "weave.requireRedisMode" . -}}
{{- include "weave.requireRerankerLimits" . -}}
{{- include "weave.requireWorkerStrategies" . -}}
{{- include "weave.requireDbBudget" . -}}
{{- include "weave.requireSharedConfig" . -}}
{{- include "weave.requireRequestsWithinLimits" . -}}
{{- include "weave.requireResources" . -}}
{{- include "weave.requireIngestWorkerPools" . -}}
{{- include "weave.requireReplicaSafeVolumes" . -}}
{{- end -}}

{{/*
===========================================================================
Ingest braucht beide Worker-Pools
===========================================================================

Das Chart setzt CELERY_QUEUES je Pool selbst (ingestWorker: weave.ingest.ocr und
weave.ingest.ocr.interactive,
ingestWorkerIo: weave.ingest.default); einen Einzelpool-Betrieb gibt es hier
nicht. Fehlt ein Pool, bleibt seine Queue ohne Konsument: ohne OCR-Pool
bleibt jeder Upload liegen, ohne IO-Pool laufen weder Importe noch Webhooks,
Freigaben, die Tick-Ketten oder der Reaper.
*/}}
{{- define "weave.requireIngestWorkerPools" -}}
{{- if .Values.ingestBackend.enabled -}}
{{- range $pool := list "ingestWorker" "ingestWorkerIo" -}}
{{- if not (get $.Values $pool).enabled -}}
{{- fail (printf "ingestBackend.enabled=true, aber %s.enabled=false. Die Queue dieses Pools haette dann keinen Konsumenten (ingestWorker: alle Uploads; ingestWorkerIo: Importe, Webhooks, Freigaben, Ticks und Reaper)." $pool) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Replikasichere Volumes
===========================================================================

Vier Volumes teilen sich ALLE Repliken ihres Deployments: embeddings und
reranker (Modellgewichte), runtime.botsPersistence (Bot-Roster) und der
OCR-Modell-Cache. ReadWriteOnce gilt pro Knoten: eine Replik auf einem
anderen Knoten kann das Volume nicht anhaengen und bleibt Pending.

Abbruch, wenn das Volume aktiv ist, mehr als eine Replik moeglich ist
(replicas > 1, bzw. mit Autoscaling maxReplicas > 1 -- replicas zaehlt dann
nicht) und accessModes kein ReadWriteMany nennt. ReadOnlyMany zaehlt nur
mit existingClaim: alle vier Dienste schreiben in ihr Volume (Modelle beim
ersten Start, Bots), ein vom Chart angelegtes ReadOnlyMany-PVC waere leer
und nicht beschreibbar; ein vorbefuellter fremder Claim geht. Ausweg
sameNodeReplicas=true fuer Installationen, deren Repliken sicher auf einem
Knoten laufen (Einzelknoten, Affinity).

Bei existingClaim kennt das Chart den Claim nicht: es zaehlt, was in
accessModes steht. Die Meldung nennt nur Feldnamen.
*/}}
{{- /* Die Volumes, die alle Repliken eines Workloads gemeinsam anhaengen
       (JSON-Liste; "key" ist der Workload, "shared" sagt, ob mehrere
       Knoten es zugleich nutzen koennen). Genutzt von
       weave.requireReplicaSafeVolumes und templates/pdb.yaml. */ -}}
{{- define "weave.replicaVolumes" -}}
{{- $v := .Values -}}
{{- $volumes := list
      (dict "key" "embeddings" "path" "embeddings.persistence" "on" (and $v.embeddings.enabled $v.embeddings.persistence.enabled) "p" $v.embeddings.persistence "replicas" "embeddings.replicas" "n" $v.embeddings.replicas "auto" "")
      (dict "key" "reranker" "path" "reranker.persistence" "on" (and $v.reranker.enabled $v.reranker.persistence.enabled) "p" $v.reranker.persistence "replicas" "reranker.replicas" "n" $v.reranker.replicas "auto" "")
      (dict "key" "runtime" "path" "runtime.botsPersistence" "on" (and $v.runtime.enabled $v.runtime.botsPersistence.enabled) "p" $v.runtime.botsPersistence "replicas" "runtime.replicas" "n" $v.runtime.replicas "auto" "runtime")
      (dict "key" "ingestWorker" "path" "ingestWorker.modelCache.persistence" "on" (and $v.ingestWorker.enabled $v.ingestWorker.modelCache.enabled $v.ingestWorker.modelCache.persistence.enabled) "p" $v.ingestWorker.modelCache.persistence "replicas" "ingestWorker.replicas" "n" $v.ingestWorker.replicas "auto" "ingestWorker") -}}
{{- range $vol := $volumes -}}
{{- $modes := $vol.p.accessModes | default list -}}
{{- $_ := set $vol "shared" (or (has "ReadWriteMany" $modes) (and (has "ReadOnlyMany" $modes) (not (empty $vol.p.existingClaim)))) -}}
{{- end -}}
{{- toJson $volumes -}}
{{- end -}}

{{- define "weave.requireReplicaSafeVolumes" -}}
{{- $v := .Values -}}
{{- $volumes := include "weave.replicaVolumes" . | fromJsonArray -}}
{{- range $vol := $volumes -}}
{{- if $vol.on -}}
{{- $auto := dict -}}
{{- if $vol.auto -}}{{- $auto = get $v.autoscaling $vol.auto -}}{{- end -}}
{{- $several := false -}}
{{- $field := $vol.replicas -}}
{{- if $auto.enabled -}}
{{- $several = gt (int $auto.maxReplicas) 1 -}}
{{- $field = printf "autoscaling.%s.maxReplicas" $vol.auto -}}
{{- else -}}
{{- $several = gt (int $vol.n) 1 -}}
{{- end -}}
{{- if and $several (not $vol.shared) (not $vol.p.sameNodeReplicas) -}}
{{- fail (printf "%s ist groesser als 1, aber %s.accessModes nennt weder ReadWriteMany noch (mit existingClaim) ReadOnlyMany. Alle Repliken haengen dasselbe Volume an; ReadWriteOnce bindet es an einen Knoten, Repliken auf anderen Knoten bleiben Pending. Auswege: %s.sameNodeReplicas=true, wenn alle Repliken sicher auf einem Knoten laufen; eine Replik; oder ReadWriteMany -- bei %s.existingClaim muessen die accessModes den Modus des Claims nennen, ein vom Chart angelegtes PVC laesst seine accessModes nicht aendern (neu anlegen, siehe docs/betrieb.md Abschnitt 13)." $field $vol.path $vol.path $vol.path) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Ressourcen der ausgerollten Pods
===========================================================================

Ab Werk haben alle Pods Requests (values.yaml). Ein eigenes resources-Map
eines Wrappers verschmilzt Helm mit diesen Vorgaben; nur null entfernt
einen Schluessel.

weave.resourceChecks liefert (als JSON) jeden resources-Block, den dieses
Release in einen Pod schreibt, mit seinem Pfad in values.yaml. Nicht
ausgerollt und deshalb nicht dabei: abgeschaltete Workloads, Redis bei
mode=external, Postgres bei mode=external (der jeweils andere
Postgres-Modus ebenso), db-bootstrap bei dbBootstrap.enabled=false, der
Barman-Cloud-Sidecar ohne barmanCloudPlugin.enabled.

weave.requireRequestsWithinLimits (immer): ein Request ueber seinem Limit
wird vom API-Server abgelehnt. Das trifft vor allem Installationen, die
frueher nur limits gesetzt hatten -- Kubernetes uebernahm sie damals als
Requests, jetzt kommen die Vorgaben dazu.

weave.requireResources (global.requireResources=true): jeder Block braucht
requests.cpu, requests.memory und limits.memory.

Die Meldungen nennen Pfade in values.yaml, nie Werte.
*/}}
{{- define "weave.resourceChecks" -}}
{{- $v := .Values -}}
{{- $checks := list -}}
{{- range $key := list "ingestBackend" "ingestWorker" "ingestWorkerIo" "ingestFrontend" "knowledge" "knowledgeWorker" "knowledgeWorkerBackground" "retrieval" "runtime" "api" "toolsBackend" "chat" "embeddings" "reranker" "dbBootstrap" -}}
{{- $c := get $v $key -}}
{{- /* Der Hintergrund-Pool laeuft nur zusammen mit knowledgeWorker. */ -}}
{{- if and $c.enabled (or (ne $key "knowledgeWorkerBackground") $v.knowledgeWorker.enabled) -}}
{{- $checks = append $checks (dict "path" (printf "%s.resources" $key) "resources" $c.resources) -}}
{{- end -}}
{{- end -}}
{{- if and $v.toolsBackend.enabled $v.toolsBackend.mcp.enabled -}}
{{- $checks = append $checks (dict "path" "toolsBackend.mcp.resources" "resources" $v.toolsBackend.mcp.resources) -}}
{{- end -}}
{{- if eq $v.redis.mode "bundled" -}}
{{- $checks = append $checks (dict "path" "redis.bundled.resources" "resources" $v.redis.bundled.resources) -}}
{{- end -}}
{{- if eq $v.postgresql.mode "bundled" -}}
{{- $checks = append $checks (dict "path" "postgresql.bundled.resources" "resources" $v.postgresql.bundled.resources) -}}
{{- else if eq $v.postgresql.mode "cnpg" -}}
{{- $checks = append $checks (dict "path" "postgresql.cnpg.resources" "resources" $v.postgresql.cnpg.resources) -}}
{{- if $v.postgresql.cnpg.barmanCloudPlugin.enabled -}}
{{- $checks = append $checks (dict "path" "postgresql.cnpg.barmanCloudPlugin.sidecarResources" "resources" $v.postgresql.cnpg.barmanCloudPlugin.sidecarResources) -}}
{{- end -}}
{{- end -}}
{{- toJson $checks -}}
{{- end -}}

{{/*
Eine Kubernetes-Quantity als Zahl (CPU in Milli-Kernen, Speicher in Bytes),
oder "" fuer eine Schreibweise, die diese Pruefung nicht kennt -- dann wird
nicht verglichen, statt falsch abzubrechen.
Usage: {{ include "weave.quantity" (dict "value" "512Mi" "kind" "memory") }}
*/}}
{{- define "weave.quantity" -}}
{{- $v := .value -}}
{{- if not (kindIs "string" $v) -}}
{{- if eq .kind "cpu" -}}{{- mulf (float64 $v) 1000.0 -}}{{- else -}}{{- float64 $v -}}{{- end -}}
{{- else -}}
{{- $num := regexFind "^[0-9]+(\\.[0-9]+)?" $v -}}
{{- $suffix := trimPrefix $num $v -}}
{{- if $num -}}
{{- if eq .kind "cpu" -}}
{{- if eq $suffix "" -}}{{- mulf (float64 $num) 1000.0 -}}{{- else if eq $suffix "m" -}}{{- float64 $num -}}{{- end -}}
{{- else -}}
{{- $units := dict "" 1.0 "k" 1e3 "M" 1e6 "G" 1e9 "T" 1e12 "P" 1e15 "E" 1e18 "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 -}}
{{- if hasKey $units $suffix -}}{{- mulf (float64 $num) (get $units $suffix) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.requireRequestsWithinLimits" -}}
{{- range $c := include "weave.resourceChecks" . | fromJsonArray -}}
{{- $r := $c.resources | default dict -}}
{{- $requests := get $r "requests" | default dict -}}
{{- $limits := get $r "limits" | default dict -}}
{{- range $kind := list "cpu" "memory" -}}
{{- $req := get $requests $kind -}}
{{- $lim := get $limits $kind -}}
{{- if and $req $lim -}}
{{- $reqN := include "weave.quantity" (dict "value" $req "kind" $kind) -}}
{{- $limN := include "weave.quantity" (dict "value" $lim "kind" $kind) -}}
{{- if and $reqN $limN -}}
{{- if gt (float64 $reqN) (float64 $limN) -}}
{{- fail (printf "%s.requests.%s ist groesser als %s.limits.%s; der API-Server lehnt den Pod ab. Seit dieser Chart-Version hat jeder Workload Requests ab Werk, und Helm verschmilzt sie mit eigenen resources: wer nur limits gesetzt hat, setzt jetzt auch requests (oder %s.requests.%s=null). Siehe docs/betrieb.md Abschnitt 13." $c.path $kind $c.path $kind $c.path $kind) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.requireResources" -}}
{{- if .Values.global.requireResources -}}
{{- range $c := include "weave.resourceChecks" . | fromJsonArray -}}
{{- $r := $c.resources | default dict -}}
{{- $requests := get $r "requests" | default dict -}}
{{- $limits := get $r "limits" | default dict -}}
{{- range $field := list (list "requests.cpu" (get $requests "cpu")) (list "requests.memory" (get $requests "memory")) (list "limits.memory" (get $limits "memory")) -}}
{{- if not (index $field 1) -}}
{{- fail (printf "global.requireResources=true, aber %s.%s ist nicht gesetzt. Ohne Requests plant Kubernetes den Pod blind ein (BestEffort, zuerst verdraengt) und eine HPA hat keinen Bezugswert; ohne Speicherlimit kann ein Pod den Knoten so weit fuellen, dass der Kernel andere Pods beendet. Startwerte und Summe: docs/betrieb.md Abschnitt 13." $c.path (index $field 0)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Geteilte Werte muessen uebereinstimmen
===========================================================================

weave.yaml fuehrt manche Einstellung EINMAL fuer mehrere Dienste
(`targets`), etwa WEAVE_API_PUBLIC_BASE_URL fuer api und chat oder
EMBEDDING_MODEL fuer ingest, knowledge und retrieval. Das Chart bekommt sie
als getrennte Schluessel config.<dienst>.<VAR>; values.generated.yaml
listet unter sharedConfig, welche zusammengehoeren.

Setzt ein Wrapper nur einen davon, laufen die Dienste still auseinander.
Beispiel 0.7.37: WEAVE_API_PUBLIC_BASE_URL nur beim Chat gesetzt -- der
Chat schickt die Sitzung als __Host-weave_api_session, die API sucht
weave_api_session, und jeder Aufruf nach dem Login endet mit 401.

Verglichen werden nur Dienste, die dieses Release ausrollt, und nur
Variablen, die nicht per env.exclude herausgenommen sind. Die Werte selbst
stehen nicht in der Meldung (ein Feld kann versehentlich einen Schluessel
tragen), nur ob sie leer sind.

POSTGRES_PORT bleibt aussen vor: das Chart liest den Port nie aus config.*,
sondern aus weave.postgresPort (dort steht der Port des Compose-Stacks).
*/}}
{{- define "weave.configServiceActive" -}}
{{- $v := .ctx.Values -}}
{{- $components := dict
      "api" (list "api")
      "chat" (list "chat")
      "embeddings" (list "embeddings")
      "ingest" (list "ingestBackend" "ingestWorker" "ingestWorkerIo")
      "knowledge" (list "knowledge" "knowledgeWorker" "knowledgeWorkerBackground")
      "reranker" (list "reranker")
      "retrieval" (list "retrieval")
      "runtime" (list "runtime")
      "tools" (list "toolsBackend") -}}
{{- if hasKey $components .service -}}
{{- range $c := get $components .service -}}
{{- /* Der Hintergrund-Pool laeuft nur zusammen mit knowledgeWorker. */ -}}
{{- if and (get $v $c | default dict).enabled (or (ne $c "knowledgeWorkerBackground") $v.knowledgeWorker.enabled) -}}true{{- end -}}
{{- end -}}
{{- else -}}
{{- /* postgres und alle unbekannten Dienste: immer vergleichen. config.postgres.POSTGRES_DB benennt die Ingest-Datenbank in jedem Modus. */ -}}
true
{{- end -}}
{{- end -}}

{{- define "weave.requireSharedConfig" -}}
{{- $ctx := . -}}
{{- $shared := get (include "weave.generated" . | fromYaml) "sharedConfig" | default dict -}}
{{- $cfg := include "weave.mergedConfig" . | fromYaml -}}
{{- $excluded := default (list) .Values.env.exclude -}}
{{- $problems := list -}}
{{- range $key := keys $shared | sortAlpha -}}
{{- if ne $key "POSTGRES_PORT" -}}
{{- $compared := list -}}
{{- $distinct := dict -}}
{{- range $target := get $shared $key -}}
{{- $parts := splitList "." $target -}}
{{- $service := index $parts 0 -}}
{{- $var := index $parts 1 -}}
{{- if and (include "weave.configServiceActive" (dict "ctx" $ctx "service" $service)) (not (has $var $excluded)) -}}
{{- $raw := get (get $cfg $service | default dict) $var -}}
{{- $val := ternary "" (toString $raw) (kindIs "invalid" $raw) -}}
{{- $_ := set $distinct $val true -}}
{{- $compared = append $compared (printf "config.%s.%s (%s)" $service $var (ternary "leer" "gesetzt" (eq $val ""))) -}}
{{- end -}}
{{- end -}}
{{- if gt (len $distinct) 1 -}}
{{- $problems = append $problems (printf "%s: %s" $key (join ", " $compared)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $problems -}}
{{- fail (printf "Geteilte Werte aus weave.yaml sind je Dienst unterschiedlich gesetzt -- jeder davon gilt fuer ALLE genannten Dienste und muss dort denselben Wert haben (sharedConfig in values.generated.yaml):\n  %s" (join "\n  " $problems)) -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Verbindungsbudget der Datenbank
===========================================================================

Ingest, Knowledge, Retrieval und API teilen sich EINEN Datenbankserver, und
dessen max_connections gilt fuer alle zusammen. Jeder Pod oeffnet hoechstens
(Prozesse x Pool je Prozess) Verbindungen. Die Summe ueber alle
eingeschalteten Workloads bei MAXIMALER Replikenzahl (autoscaling.<x>.
maxReplicas, sonst <x>.replicas) plus postgresql.reservedConnections darf
postgresql.maxConnections nicht ueberschreiten -- sonst scheitern Pods beim
Hochskalieren mit "too many clients", und zwar erst unter Last.

Verbindungen je Pod:
  uvicorn-Dienste   dbPool.size + dbPool.maxOverflow (ein Prozess)
  Ingest-Worker     Concurrency x (dbPool + 1 Log-Spiegelung) + 1 Log-
                    Spiegelung im Hauptprozess (WORKER_LOG_DB_POOL_SIZE=1)
  Knowledge-Worker  Concurrency x dbPool + 1 (Hauptprozess)

Ohne Pooler ist das die harte Grenze; mit PgBouncer & Co. zaehlt der
Pooler, dann postgresql.maxConnections auf dessen Client-Limit setzen.
*/}}
{{/*
Recreate-Entscheidung eines Ingest-Worker-Pools: OCR-Pool bei einem
Modell-Cache auf einem Volume ohne ReadWriteMany (sonst bliebe der neue Pod
Pending), IO-Pool nach ingestWorkerIo.strategyType. Liefert "true" oder "".
Usage: {{ include "weave.ingestWorkerRecreate" (dict "ctx" $ "key" "ingestWorker") }}
*/}}
{{- define "weave.ingestWorkerRecreate" -}}
{{- $w := get .ctx.Values .key -}}
{{- if eq .key "ingestWorker" -}}
{{- $cache := $w.modelCache -}}
{{- if and $cache.enabled $cache.persistence.enabled (not (has "ReadWriteMany" $cache.persistence.accessModes)) -}}true{{- end -}}
{{- else if eq ($w.strategyType | default "Recreate") "Recreate" -}}true{{- end -}}
{{- end -}}

{{/*
Grace-Frist eines Ingest-Worker-Pools in Sekunden: der gesetzte Wert, sonst
automatisch -- bei Recreate 120 s, bei RollingUpdate das wirksame
Celery-Hard-Limit plus 30 s. Wirksam ist wie in app/workers/celery_app.py
max(Soft-Limit, Hard-Limit), Vorgaben 1500 und 1800 s.
Usage: {{ include "weave.ingestWorkerGrace" (dict "ctx" $ "key" "ingestWorker") }}
*/}}
{{- define "weave.ingestWorkerGrace" -}}
{{- $w := get .ctx.Values .key -}}
{{- with $w.terminationGracePeriodSeconds -}}
{{- if not (regexMatch "^[0-9]+$" (toString .)) -}}
{{- fail (printf "%s.terminationGracePeriodSeconds muss eine ganze Zahl Sekunden sein (oder leer fuer automatisch)." $.key) -}}
{{- end -}}
{{- end -}}
{{- $ingestCfg := get (include "weave.mergedConfig" .ctx | fromYaml) "ingest" | default dict -}}
{{- $softLimit := ternary (int (get $ingestCfg "CELERY_TASK_SOFT_TIME_LIMIT_SECONDS")) 1500 (hasKey $ingestCfg "CELERY_TASK_SOFT_TIME_LIMIT_SECONDS") -}}
{{- $hardSet := ternary (int (get $ingestCfg "CELERY_TASK_TIME_LIMIT_SECONDS")) 1800 (hasKey $ingestCfg "CELERY_TASK_TIME_LIMIT_SECONDS") -}}
{{- $hardLimit := max (max 1 $softLimit) $hardSet -}}
{{- $recreate := eq (include "weave.ingestWorkerRecreate" .) "true" -}}
{{- $w.terminationGracePeriodSeconds | default (ternary 120 (add $hardLimit 30) $recreate) | int -}}
{{- end -}}

{{- define "weave.requireWorkerStrategies" -}}
{{- range $key := list "ingestWorkerIo" "knowledgeWorker" "knowledgeWorkerBackground" -}}
{{- $w := get $.Values $key -}}
{{- if not (has $w.strategyType (list "Recreate" "RollingUpdate")) -}}
{{- fail (printf "%s.strategyType muss Recreate oder RollingUpdate sein." $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "weave.requireDbBudget" -}}
{{- $v := .Values -}}
{{- $cfg := include "weave.mergedConfig" . | fromYaml -}}
{{- $ingestCfg := get $cfg "ingest" | default dict -}}
{{- $knowledgeCfg := get $cfg "knowledge" | default dict -}}
{{- $ocrConcurrency := int (get $ingestCfg "INGEST_WORKER_CONCURRENCY" | default 1) -}}
{{- $knowledgeConcurrency := int ($v.knowledgeWorker.concurrency | default (get $knowledgeCfg "CELERY_WORKER_CONCURRENCY") | default 2) -}}
{{- $backgroundConcurrency := int ($v.knowledgeWorkerBackground.concurrency | default (get $knowledgeCfg "KNOWLEDGE_BACKGROUND_WORKER_CONCURRENCY") | default 1) -}}
{{- $logPool := 1 -}}
{{- $rows := list
      (dict "key" "ingestBackend"   "perPod" (add $v.ingestBackend.dbPool.size $v.ingestBackend.dbPool.maxOverflow))
      (dict "key" "ingestWorker"    "perPod" (add (mul $ocrConcurrency (add $v.ingestWorker.dbPool.size $v.ingestWorker.dbPool.maxOverflow $logPool)) $logPool)
            "grace" (include "weave.ingestWorkerGrace" (dict "ctx" . "key" "ingestWorker")) "recreate" (eq (include "weave.ingestWorkerRecreate" (dict "ctx" . "key" "ingestWorker")) "true"))
      (dict "key" "ingestWorkerIo"  "perPod" (add (mul (int $v.ingestWorkerIo.concurrency) (add $v.ingestWorkerIo.dbPool.size $v.ingestWorkerIo.dbPool.maxOverflow $logPool)) $logPool)
            "grace" (include "weave.ingestWorkerGrace" (dict "ctx" . "key" "ingestWorkerIo")) "recreate" (eq (include "weave.ingestWorkerRecreate" (dict "ctx" . "key" "ingestWorkerIo")) "true"))
      (dict "key" "knowledge"       "perPod" (add $v.knowledge.dbPool.size $v.knowledge.dbPool.maxOverflow))
      (dict "key" "knowledgeWorker" "perPod" (add (mul $knowledgeConcurrency (add $v.knowledgeWorker.dbPool.size $v.knowledgeWorker.dbPool.maxOverflow)) 1)
            "grace" (toString $v.knowledgeWorker.terminationGracePeriodSeconds) "recreate" (eq $v.knowledgeWorker.strategyType "Recreate"))
      (dict "key" "knowledgeWorkerBackground" "perPod" (add (mul $backgroundConcurrency (add $v.knowledgeWorkerBackground.dbPool.size $v.knowledgeWorkerBackground.dbPool.maxOverflow)) 1)
            "grace" (toString $v.knowledgeWorkerBackground.terminationGracePeriodSeconds) "recreate" (eq $v.knowledgeWorkerBackground.strategyType "Recreate")
            "parent" "knowledgeWorker")
      (dict "key" "retrieval"       "perPod" (add $v.retrieval.dbPool.size $v.retrieval.dbPool.maxOverflow))
      (dict "key" "api"             "perPod" (add $v.api.dbPool.size $v.api.dbPool.maxOverflow)) -}}
{{- $total := int $v.postgresql.reservedConnections -}}
{{- $counted := list -}}
{{- $overlapping := list -}}
{{- range $row := $rows -}}
{{- $w := get $v $row.key -}}
{{- if and $w.enabled (or (not $row.parent) (get $v $row.parent).enabled) -}}
{{- $auto := get $v.autoscaling $row.key | default dict -}}
{{- $replicas := ternary $auto.maxReplicas $w.replicas (default false $auto.enabled) | int -}}
{{- $sum := mul $replicas $row.perPod -}}
{{- $total = add $total $sum -}}
{{- $counted = append $counted $row.key -}}
{{- /* Ueberlappung drainender Worker-Pods: ein Pod im Zustand Terminating
       haelt seine Verbindungen bis zum Ende der Grace-Frist, zaehlt aber
       nicht mehr zu den Repliken seines Deployments. Bei RollingUpdate
       koennen alle Pods zugleich drainen, waehrend ihre Nachfolger schon
       laufen. Bei Recreate mit Autoscaling ebenso: die HPA baut ab Werk 1
       Pod je 120 s ab, bei langer Frist drainen aber trotzdem mehrere
       zugleich, und behavior ist ueberschreibbar (null: bis zu 100 % je
       15 s, also alle ueber minReplicas auf einmal). Nur Recreate
       ohne Autoscaling laesst alte und neue Pods nie nebeneinander laufen.
       Fristen bis 120 s zaehlen nicht (das deckt die Reserve). Nicht
       gezaehlt: Knotenabbau und Eviction (der Ersatz startet sofort). */ -}}
{{- if $row.grace -}}
{{- $grace := int $row.grace -}}
{{- if gt $grace 120 -}}
{{- $drain := 0 -}}
{{- if or (not $row.recreate) $auto.enabled -}}
{{- $drain = $replicas -}}
{{- end -}}
{{- if gt $drain 0 -}}
{{- $total = add $total (mul $drain $row.perPod) -}}
{{- $overlapping = append $overlapping $row.key -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if gt $total (int $v.postgresql.maxConnections) -}}
{{- /* Nur feste Feldbezeichnungen, keine (abgeleiteten) Eingabewerte */ -}}
{{- $drainNote := "" -}}
{{- if $overlapping -}}
{{- $drainNote = printf " plus Ueberlappung drainender Pods von %s (lange Grace-Frist bei RollingUpdate oder Autoscaling)" (join ", " $overlapping) -}}
{{- end -}}
{{- fail (printf "Verbindungsbudget ueberschritten: postgresql.reservedConnections plus maximale Replikenzahl x Verbindungen je Pod von %s%s liegt ueber postgresql.maxConnections (Werte werden nicht ausgegeben; Rechnung in docs/betrieb.md). maxReplicas/replicas senken, dbPool verkleinern, ingestWorkerIo bzw. knowledgeWorker ohne Autoscaling auf strategyType Recreate stellen, beim OCR-Pool eine kurze Grace-Frist oder einen Modell-Cache auf ReadWriteOnce (Recreate) waehlen, oder postgresql.maxConnections erhoehen (bzw. einen Pooler vorschalten)." (join ", " $counted) $drainNote) -}}
{{- end -}}
{{- end -}}

{{/*
===========================================================================
Systemstatus: welche Dienste Weave-Ingest prueft
===========================================================================

SYSTEM_STATUS_TARGETS nennt in weave.yaml die Compose-Hostnamen. Die gibt
es im Cluster nicht -- Servicename und Port haengen am Release-Namen, und
nicht jeder Dienst ist in jedem Release eingeschaltet. Deshalb baut das
Chart die Liste selbst: ein Eintrag "komponente=Basis-URL" je
eingeschaltetem Dienst. internalUrls-Overrides gelten wie ueberall.
*/}}
{{- define "weave.systemStatusTargets" -}}
{{- $ctx := . -}}
{{- $out := list -}}
{{- if $ctx.Values.ingestFrontend.enabled -}}
{{- $out = append $out (printf "ingest-frontend=http://%s:%v" (include "weave.componentName" (dict "ctx" $ctx "component" "ingest-frontend")) $ctx.Values.ingestFrontend.service.port) -}}
{{- end -}}
{{- range $pair := list (list "knowledge" "knowledge") (list "embeddings" "embeddings") (list "retrieval" "retrieval") (list "reranker" "reranker") (list "runtime" "runtime") (list "api" "api") (list "tools" "toolsBackend") -}}
{{- $component := index $pair 1 -}}
{{- if (get $ctx.Values $component).enabled -}}
{{- $out = append $out (printf "%s=%s" (index $pair 0) (include "weave.internalUrl" (dict "ctx" $ctx "component" $component))) -}}
{{- end -}}
{{- end -}}
{{- if and $ctx.Values.toolsBackend.enabled $ctx.Values.toolsBackend.mcp.enabled -}}
{{- $out = append $out (printf "tools-mcp=http://%s:%v" (include "weave.componentName" (dict "ctx" $ctx "component" "tools-mcp")) $ctx.Values.toolsBackend.mcp.service.port) -}}
{{- end -}}
{{- if $ctx.Values.chat.enabled -}}
{{- $out = append $out (printf "chat=http://%s:%v" (include "weave.componentName" (dict "ctx" $ctx "component" "chat")) $ctx.Values.chat.service.port) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
===========================================================================
Abschalten der Dienste im Chat-Pfad (runtime, api, retrieval, chat)
===========================================================================

Auf SIGTERM nehmen uvicorn bzw. Next.js keine neuen Verbindungen mehr an
und lassen laufende Antworten -- auch SSE-Streams eines Chat-Turns -- zu
Ende laufen, hoechstens bis terminationGracePeriodSeconds. Davor haelt
preStop den Pod preStopSleepSeconds lang erreichbar: so lange brauchen
Endpoints, kube-proxy und Ingress, um ihn auszutragen; ohne die Pause
liefen dort noch Anfragen auf einen Pod, der schon nichts mehr annimmt.
Die Pause zaehlt in die Frist.

weave.drainGrace prueft beide Werte (ganze Zahlen, hoechstens 9 Stellen)
und gibt die Frist aus; weave.preStopSleep gibt den lifecycle-Block aus
(leer bei 0; runtime mit Recreate laesst ihn weg).
Usage: (dict "ctx" $ "key" "runtime")
*/}}
{{- define "weave.drainGrace" -}}
{{- $c := get .ctx.Values .key -}}
{{- $grace := $c.terminationGracePeriodSeconds -}}
{{- if or (kindIs "invalid" $grace) (not (regexMatch "^[0-9]{1,9}$" (toString $grace))) -}}
{{- fail (printf "%s.terminationGracePeriodSeconds muss eine ganze Zahl Sekunden sein (Frist fuer laufende Antworten nach SIGTERM)." .key) -}}
{{- end -}}
{{- $sleep := $c.preStopSleepSeconds -}}
{{- if kindIs "invalid" $sleep -}}{{- $sleep = 0 -}}{{- end -}}
{{- if not (regexMatch "^[0-9]{1,9}$" (toString $sleep)) -}}
{{- fail (printf "%s.preStopSleepSeconds muss eine ganze Zahl Sekunden sein (0 schaltet die Pause ab)." .key) -}}
{{- end -}}
{{- if and (gt (int $sleep) 0) (ge (int $sleep) (int $grace)) -}}
{{- fail (printf "%s.preStopSleepSeconds muss kleiner als %s.terminationGracePeriodSeconds sein: die Pause zaehlt in die Frist, danach bliebe keine Zeit fuer laufende Antworten." .key .key) -}}
{{- end -}}
{{- int $grace -}}
{{- end -}}

{{- define "weave.preStopSleep" -}}
{{- $c := get .ctx.Values .key -}}
{{- $sleep := int ($c.preStopSleepSeconds | default 0) -}}
{{- if gt $sleep 0 -}}
lifecycle:
  preStop:
    exec:
      command: ["sleep", "{{ $sleep }}"]
{{- end -}}
{{- end -}}

{{- define "weave.startupProbe" -}}
{{- $s := .startup | default dict -}}
{{- if and .liveness.enabled (dig "enabled" true $s) -}}
startupProbe:
  httpGet:
    path: {{ .liveness.path | quote }}
    port: http
  periodSeconds: {{ $s.periodSeconds | default 5 }}
  timeoutSeconds: {{ $s.timeoutSeconds | default 3 }}
  failureThreshold: {{ $s.failureThreshold | default 720 }}
{{- end -}}
{{- end -}}

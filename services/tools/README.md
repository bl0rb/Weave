# Weave-Tools

## Einordnung

Weave-Tools ist die **Tool-Surface** der Weave-Plattform: ein MCP-Server und
ein REST-Spiegel derselben zwei Tools, die beide ausschließlich im Rahmen der
Leserechte dessen antworten, der gerade aufruft. Der Dienst besitzt keine
Datenbank und speichert nichts; jede Angabe, die er ausliefert, holt er frisch
bei Weave-API und Weave-Retrieval — in genau dem Aufruf, der sie braucht
(`app/services/scope.py`, `app/services/tools.py`).

Den Dienst gibt es, damit ein externer Agent — ein n8n-Flow, ein MCP-Client —
die Wissensbasis der Plattform durchsuchen kann, ohne eine Kopie der
langlebigen Zugangsdaten eines Nutzers ausgehändigt zu bekommen und ohne einen
größeren Scope benennen zu können als den der Person, in deren Auftrag er
handelt.

## Zweck

- MCP-Tool `list_collections()`: die Collections, die **dieser Aufrufer** lesen
  darf
- MCP-Tool `search(query, collection=None, top_k=None, final_k=None)`: hybride Suche über
  genau diese Collections
- `GET /api/v1/tools/collections` und `POST /api/v1/tools/search`: der
  REST-Spiegel derselben zwei Tools, für Aufrufer, die kein MCP sprechen
- Prüfung kurzlebiger, von Weave-Runtime ausgestellter Delegations-Token
  (HMAC-SHA256 gegen ein geteiltes Secret)
- Auflösung von Personal-API-Token über die Token-Introspection von Weave-API
- `GET /health`: unauthentifizierter Liveness-Check

## Verantwortlichkeiten

- Den Scope eines Aufrufers bei jedem einzelnen Aufruf frisch auflösen
- Eine angefragte Collection mit diesem Scope schneiden, bevor Weave-Retrieval
  überhaupt kontaktiert wird
- Jede Ablehnung von jeder anderen Ablehnung ununterscheidbar halten
- Die Fehlkonfiguration eines Betreibers (`503`) von den fehlerhaften
  Zugangsdaten eines Aufrufers (`401`) unterscheidbar halten
- Weave-Retrievals Suchtreffer auf die eigene Antwortform der Tools abbilden

## Nicht-Ziele / Abgrenzung

- **Kein Index und keine Such-Implementierung**: Weave-Knowledge indiziert,
  Weave-Retrieval sucht
- **Keine eigene Identität**: Weave-API besitzt Nutzer und Tokens; dieser
  Dienst fragt nur nach
- **Keine Collection-Registry**: Weave-Retrieval ist die Lese-Autorität dafür,
  welches Team welche Collection lesen darf
- **Kein State**: keine Datenbank, kein Cache, keine Session — siehe "Nichts
  wird zwischengespeichert" unten
- Kein Ausstellen von Delegations-Token in Produktion: Weave-Runtime stellt
  aus, dieser Dienst prüft

## Schnittstellen

Optionaler nativer VS-Code-Login über Entra/Keycloak: siehe
[MCP-SSO einrichten](../../docs/integrations/vscode-mcp-sso.md).
Mit `MCP_OAUTH_ISSUER` prüft der MCP-Transport jeden HTTP-Aufruf und liefert
OAuth-Discovery/401-Challenges; bestehende Token-Arten bleiben gültig.

Der MCP-Transport prüft den `Host`-Header (DNS-Rebinding-Schutz, immer aktiv):
erlaubt sind Loopback und — mit OAuth — der Host aus `MCP_OAUTH_RESOURCE_URL`,
jeder andere Host bekommt `421 Invalid Host header`. `MCP_ALLOWED_HOSTS`
(JSON-Liste aus `host`, `host:port` oder `host:*` für jeden Port) erweitert diese
Liste; jeder Eintrag ist zugleich als `http(s)`-`Origin` erlaubt. Compose-Default
`["weave-tools-mcp:*"]` für Aufrufe aus anderen Containern (z. B. n8n); hinter
einem Reverse-Proxy, der den öffentlichen `Host` durchreicht, diesen ergänzen,
unter Helm den Service-Namen `<fullname>-tools-mcp`.

mTLS für externe MCP-Anbindungen (technische Identitäten mit Authentifizierung
mTLS oder Bearer + mTLS): TLS endet am Rand-Proxy, der das geprüfte
Client-Zertifikat im Header `MCP_CLIENT_CERT_HEADER` weiterreicht.
`app/mcp_client_cert.py` übernimmt ihn nur von `MCP_CLIENT_CERT_TRUSTED_PROXIES`
(optional mit `X-Weave-Proxy-Secret` = `MCP_CLIENT_CERT_PROXY_SECRET`), berechnet
den SHA-256-Fingerabdruck und gibt ihn an die Introspektion bei Ingest weiter.
Den MCP-Prozess mit `--no-proxy-headers` starten. Die REST-Spiegelung bleibt
reines Bearer. Details: `docs/betrieb.md` 9.2,
`contracts/technical-identities.md`.

**Input:**

| Surface | Endpunkt | Auth |
|---|---|---|
| MCP (streamable HTTP) | `/mcp`, Tools `list_collections`, `search` | nur `Authorization` |
| REST | `GET /api/v1/tools/collections` | `X-Tools-Service-Token` **und** `Authorization` |
| REST | `POST /api/v1/tools/search` | `X-Tools-Service-Token` **und** `Authorization` |
| REST | `GET /health` | keine |

Body von `POST /api/v1/tools/search`: `{ query, collection?, top_k?, final_k? }` —
`query` hat 1–2000 Zeichen, `top_k`/`final_k` sind auf `1..200` begrenzt,
`final_k > top_k` ist ein `422` (`app/schemas/tools.py`); das MCP-Tool `search`
prüft dieselben Grenzen. Request-Bodies über 1 MiB werden mit `413` abgewiesen
(`app/core/body_limit.py`). Filter wie `tags`, `document_type`, `language`,
`max_classification` oder `valid_at` gibt es hier nicht, und Such-Vorgaben
oder `max_classification` einer technischen Identität wendet dieser Dienst
nicht an; an Weave-Retrieval gehen nur `query`, `allowed_collections`,
`allowed_teams`, `top_k` und `final_k` (`app/services/tools.py`,
`search_for_scope`). Gefilterte Suche bietet Weave-APIs `POST /v1/search`. Ein `team`-, `user_id`- oder
`allowed_collections`-Feld gibt es bewusst nicht; jeder zusätzliche Schlüssel
wird von pydantics Default `extra='ignore'` verworfen, bevor der Handler läuft,
und würde ohnehin nie zur Scope-Bestimmung herangezogen.

**Output:**

- `GET /api/v1/tools/collections`: `[{ slug, name, description }, ...]`
- `POST /api/v1/tools/search`: `{ query, results: [{ rank, text, scores: { vector, fulltext, rrf, rerank }, source: { document, document_id, chunk_id, page, collection, heading_path, document_version, page_start, page_end, chunk_index, title, language, document_type, tags, source_kind, source_url, uploaded_at, fetched_at, legal_status } }], trace? }` (siehe `docs/api-referenz.md`)
- Beide MCP-Tools liefern dieselben Formen als einfache Dicts (`model_dump()`)
- `GET /health`: `{ "status": "healthy" }`

**Abhängigkeiten:**

- Weave-API: `POST /internal/tokens/introspect` — löst ein Personal-Token zu
  einer Identität auf
- Weave-Retrieval: `GET /api/v1/collections` (Metadaten und, auf dem
  Personal-Token-Pfad, die lesbaren Slugs) und `POST /api/v1/search` (die
  hybride Suche selbst)
- Weave-Runtime: der produktive Aussteller der Delegations-Token, teilt sich
  `WEAVE_DELEGATION_SECRET` mit diesem Dienst

## Der Scope kommt immer aus der Identität

Die eine Regel, um die herum dieser Dienst gebaut ist: die Menge der
Collections, die ein Aufruf berühren darf, wird serverseitig aus den
Zugangsdaten des Aufrufers selbst abgeleitet, und Argumente können sie nur
einengen, niemals erweitern.

- Keines der beiden MCP-Tools hat einen `team`-, `user_id`- oder
  `allowed_collections`-Parameter, und der REST-Request-Body hat ebenso wenig
  ein solches Feld. Ein Test prüft dieses Fehlen an der Tool-Signatur selbst
  (`tests/test_mcp_server.py:120`).
- Beide Transporte rufen dasselbe `resolve_scope()` und danach dieselben
  `list_collections_for_scope` / `search_for_scope` auf. Es gibt keine zweite
  Implementierung der Zugriffslogik, die synchron gehalten werden müsste
  (`app/api/tools.py`, `app/mcp_server.py`, `app/services/tools.py`).
- Das optionale `collection` von `search` ist eine Einschränkung *innerhalb*
  des aufgelösten Scopes. Eine Collection außerhalb davon liefert ein leeres
  Ergebnis — keinen Fehler und keinen Hinweis darauf, dass die Collection
  existiert. Geprüft wird das im eigenen Code dieses Dienstes, bevor
  Weave-Retrieval aufgerufen wird (`app/services/tools.py:174`).
- `Scope.allowed_collections` ist immer eine konkrete Liste, nie `None`, denn
  `None` ist Weave-Retrievals eigener Sentinel-Wert für "gar keine
  Einschränkung". Eine leere Liste bedeutet "liest nichts" und wird genau so
  durchgereicht (`app/services/scope.py:247`).
- Einem Aufrufer ohne Team wird aus demselben Grund `allowed_teams: []` statt
  `None` geschickt (`app/services/tools.py:210`); eine technische Identität
bekommt dagegen `allowed_teams: None`, weil für sie nur `allowed_collections`
zählt (`app/services/tools.py:207`).
- `list_collections` holt die Collection-Metadaten von Weave-Retrieval und
  behält dann nur die Zeilen, deren Slug auch in `scope.allowed_collections`
  steht. Für einen Aufrufer mit Personal-Token ist diese Schnittmenge
  wirkungslos; für ein Delegations-Token, dessen eingebettete Liste enger ist
  als das, was der delegierende Mensch sonst lesen könnte, ist sie eine echte
  Einschränkung (`app/services/tools.py:105`).

Weave-Retrievals eigener `allowed_collections`-Filter greift darunter
weiterhin als zweite, unabhängige Grenze — er ist kein Ersatz für die Prüfung
oben.

### Nichts wird zwischengespeichert

Keiner der beiden Scope-Pfade speichert sein Ergebnis über Requests hinweg
zwischen. Ein in Weave-API widerrufenes Personal-Token oder ein in
Weave-Retrievals Registry geänderter Team-Zugriff wirkt beim allernächsten
Aufruf dieses Dienstes, statt erst dann, wenn irgendeine TTL gerade abläuft.
Ein Delegations-Token trägt aus demselben Grund seine eigene kurze TTL
(`app/services/scope.py`, Modul-Docstring).

## Zwei Ausweise am REST-Router

Der REST-Spiegel liest zwei getrennte Header, und sie beantworten zwei
verschiedene Fragen:

| Header | Frage | Konfiguriert als | Fehlerfall |
|---|---|---|---|
| `X-Tools-Service-Token` | Darf dieses Deployment die REST-API von Weave-Tools überhaupt aufrufen? | `TOOLS_API_TOKEN` | `503`, wenn nicht gesetzt; `401`, wenn falsch oder fehlend |
| `Authorization: Bearer …` | Unter wessen Rechten läuft genau dieser Aufruf? | keine Einstellung — das eigene Token des Aufrufers | `401` bei einem ungültigen Token, `503`, wenn dieses Deployment keines prüfen kann |

`require_tools_service_token` hängt am Router selbst, damit beide Routen
abgedeckt sind, und vergleicht mit `hmac.compare_digest`. Geprüft wird bewusst
auf einem eigenen Header und nie auf `Authorization`: eine einzelne Anfrage
muss beide Antworten gleichzeitig tragen können, und beides in einen einzigen
Header zu packen würde genau das unmöglich machen (`app/api/deps.py:25`).

Beide Gates sind fail-closed. Ein nicht gesetztes `TOOLS_API_TOKEN` lässt jeden
REST-Aufruf mit `503` antworten, statt einen leeren Header auf eine leere
Einstellung passen zu lassen (`app/api/deps.py:45`). `ScopeConfigurationError`
wird getrennt von `ScopeError` und vor diesem gefangen, damit die
Fehlkonfiguration eines Deployments den Aufrufer nie als "dein Token ist
falsch" erreicht (`app/api/deps.py:76`).

**Nur Bearer:** Mit `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false` entfällt das
`X-Tools-Service-Token`-Gate; der Header wird dann ignoriert, und REST-Aufrufer
wie n8n authentifizieren sich wie am MCP-Server allein mit
`Authorization: Bearer …` (Delegations-, Personal- oder `wti_`-Token). Die
Rechteprüfung über `get_scope` bleibt unverändert; ohne gültiges Token gibt es
weiterhin `401`. Was wegfällt, ist nur die grobe Vorab-Tür: auch unbekannte
Aufrufer erreichen dann die Token-Prüfung (inkl. Introspection bei Weave-API).

## Asymmetrie: der MCP-Server hat kein Deployment-Gate

`X-Tools-Service-Token` schützt allein den REST-Spiegel. Der MCP-Server
(`app/mcp_server.py`) hat nirgends eine entsprechende Prüfung — ein
Tool-Aufruf wird ausschließlich über den `Authorization`-Header
authentifiziert, den der MCP-Client mitbringt und der für genau diesen Aufruf
aus `Context.headers` gelesen wird. Der Kommentar an der Einstellung selbst
sagt das ausdrücklich (`app/core/config.py:15`), ebenso `.env.example`.

Der Service `weave-tools-backend` in `deploy/docker-compose.weave.yml`
betreibt den REST-Spiegel; die MCP-App läuft seit Schritt 5 standardmäßig
als eigener Dienst `weave-tools-mcp` (derselbe Kommentarblock hält fest,
warum sie bewusst ein eigener uvicorn-Prozess ist). Schritt 5 verlangt
ausdrücklich, dass der MCP-Dienst in der Bereitstellung erreichbar ist,
gerade WEIL die MCP-Surface jeden Aufruf allein über den
`Authorization`-Header authentifiziert, den der Aufrufer ohnehin schon
mitbringt — ein Deployment, das keinen MCP-Client braucht, kann
`weave-tools-mcp` weiterhin weglassen bzw. im Helm-Chart
`toolsBackend.mcp.enabled=false` setzen.

Die beiden Einstiegspunkte sind außerdem aus einem mechanischen Grund getrennte
ASGI-Apps: `MCPServer.streamable_http_app()` liefert eine Starlette-App zurück,
deren Session-Manager nur von den ASGI-Lifespan-Ereignissen genau dieser App
gestartet wird. Wer sie in die FastAPI-App von `app/main.py` mountet, reicht
diesen Lifespan nicht mit weiter — dafür bräuchte es zusätzliche Verdrahtung,
die diese SDK-Version nicht mitbringt — und merkt den Fehler erst beim ersten
Tool-Aufruf statt beim Start (`app/mcp_server.py:23`). Beide Apps sind
gleichermaßen zustandslos, daher ist es gleich richtig, die eine, die andere
oder beide nebeneinander auf verschiedenen Ports zu betreiben.

## Drei Token-Arten auf dem Authorization-Header

`resolve_scope()` entscheidet allein anhand der Form des rohen Bearer-Tokens —
nie anhand eines vom Client deklarierten Typ-Feldes, das nur eine weitere
unauthentifizierte Eingabe wäre, der man vertrauen müsste. Ein Token, das genau
einen `.` enthält, gilt als Delegations-Token; ein Token mit dem Präfix
`wti_` gilt als technische Identität (Schritt 5, siehe unten); alles andere
geht durch die Personal-Token-Introspection (`app/services/scope.py`).

**Delegations-Token.** Ein kurzlebiger, HMAC-signierter Ausweis, den
Weave-Runtime ausstellt, um einem externen Agenten genau die Leserechte des
gerade fragenden Menschen zu leihen. Das Wire-Format kommt bewusst ohne
Abhängigkeiten aus — kein JWT, denn es gibt genau einen Algorithmus und einen
Schlüssel:

```
token = b64url(json(payload)) + "." + b64url(hmac_sha256(secret, b64url(json(payload))))
```

`b64url` ist urlsafe-Base64 ohne Padding; `json(payload)` ist
`json.dumps(payload, sort_keys=True, separators=(',', ':'))`, sodass beide
Seiten den HMAC über byte-identische Eingaben berechnen. Die Payload trägt genau
`v` (immer `2`, Vertrag v3), `typ` (`delegation`), `iss` (`weave-runtime`), `aud`
(`weave-tools`), `sub`, `username`, `team`, `teams` (Weave-Ingest-Team-IDs, nie
Teamnamen), `subject` (Weave-Ingest-ID der Person), `collections`, `bot`, `iat` und `exp`; jedes Feld ist Pflicht, ein
weiteres Feld macht das Token ungültig. Einzige Ausnahme ist `kind: "technical"`, wenn eine technische Identität mit
einem n8n-Bot chattet: dann müssen `team`, `teams` und `subject` leer sein, die `collections` werden per Slug geprüft
(siehe unten) und der Scope hat `kind='technical'`. Das Token *ist* der Scope:
alles Nötige steht in der signierten Payload. Nur `collections` wird bei jedem
Aufruf gegen Weave-Retrievals Registry (mit `teams` und `subject`) geprüft und
dabei höchstens eingeengt – eine entzogene Freigabe wirkt so sofort, nicht erst
nach Ablauf der TTL (ADR 0008). `bot` und
`username` sind Audit-Kontext und werden nie für die Zugriffskontrolle
herangezogen; `kind` (`'delegated'` vs. `'personal'`) wird ebenso nur zur
Observability mitgeführt, denn eine Delegation gewährt genau die Rechte des
delegierenden Menschen und nie eine andere Menge.

Die Prüfung nutzt `hmac.compare_digest` für die Signatur, verlangt `v == 2`,
`typ`, `iss` und `aud` wie oben, `iat <= now + 60` (die einzige Uhrentoleranz),
`exp > now` ohne Toleranz und `0 < exp - iat <= DELEGATION_TOKEN_TTL_SECONDS`
(gemeinsam mit Weave-Runtime, 1–300 s, sonst startet der Dienst nicht). Jeder
Fehlerfall — kaputtes Base64, ungültiges JSON, ein falsch typisiertes Feld,
falsche Version, falsche Signatur, abgelaufenes Token — löst dieselbe Exception
mit derselben generischen Meldung aus (`invalid or expired token`), sodass ein
abgelehntes Token kein Orakel zum Abtasten des Verifiers liefert. Das rohe
Token gelangt nie in eine Exception, in eine Log-Zeile oder in irgendetwas
daraus Abgeleitetes; zwei Tests sichern das für beide Token-Arten ab
(`tests/test_scope.py:540`, `tests/test_scope.py:552`).

`WEAVE_DELEGATION_SECRET` wird auf Leerheit geprüft, bevor auch nur ein Byte
des Tokens angesehen wird, und diese Prüfung löst `ScopeConfigurationError`
(`503`) aus, nicht `ScopeError` (`401`). Der Grund ist ein ganz bestimmter:
`hmac.new(key=b'', ...)` ist kein Fehler, sondern eine gültige, deterministische
Signatur — auf einem Deployment, dessen Secret bloß nicht gesetzt ist, könnte
also jeder, der das dokumentierte Wire-Format gelesen hat, ein Token mit
beliebigen `collections` fälschen. `_sign` verweigert als zweite
Verteidigungslinie, einen HMAC mit leerem Schlüssel zu berechnen
(`app/services/scope.py:432`, `app/services/scope.py:327`). Beide
ASGI-Einstiegspunkte loggen beim Prozessstart eine geheimnisfreie Warnung, wenn
der Wert fehlt, damit ein Deployment, das fail-closed arbeitet, das nicht
stillschweigend tut (`app/services/scope.py:340`).

`issue_delegation_token()` liegt in diesem Modul, damit es vom Wire-Format
genau eine Implementierung gibt, gegen die beide Seiten byte-kompatibel
bleiben, und damit die Testsuite gültige und manipulierte Tokens bauen kann.
Der produktive Aussteller ist Weave-Runtime
(`services/runtime/backend/app/services/delegation.py`).

**Personal-Token.** Das eigene, langlebige API-Token eines Nutzers aus
Weave-API. Dieser Pfad macht jedes Mal zwei ausgehende Aufrufe:
`POST /internal/tokens/introspect` gegen Weave-API (mit
`INTROSPECTION_SERVICE_TOKEN`), um zu erfahren, wem das Token gehört, und
danach `GET /api/v1/collections?team=…` (Weave-Ingest-Team-ID) gegen
Weave-Retrieval, um zu erfahren, welche Collections dieses Team lesen darf. `team=None` wird als überhaupt kein
Query-Parameter übergeben, und genau das wählt "nur öffentliche Collections".
Auf ein unbekanntes, abgelaufenes oder zu einem deaktivierten Nutzer gehörendes
Token antwortet Weave-API mit `{"active": false}` und HTTP 200, woraus dieser
Dienst dieselbe generische Ablehnung macht wie aus allem anderen. Ein nicht
erreichbares Weave-API wird mit der tatsächlichen Exception geloggt, erreicht
den Aufrufer aber trotzdem als dieselbe generische Meldung
(`app/services/scope.py:645`).

**Technische Identität (Schritt 5).** Ein `wti_...`-Token, das eine
eigenständige Integration oder ein externer KI-Agent von Weave-Ingests
Admin-Oberfläche erhalten hat (`services/ingest/backend/app/api/
technical_identities.py`) — nie ein Nutzerkonto, sondern ein administrierter
Berechtigungsnachweis mit explizit gewährten Collections (Default: keine) und
Scopes. Dieser Dienst verlangt den Scope `search` (Default jeder Identität);
ohne ihn antwortet REST mit `403`; MCP antwortet mit `403` (`insufficient_scope`)
nur bei eingerichtetem MCP-OAuth, sonst mit einem Werkzeugfehler
(`isError: true`, `scope not granted`).
Aufgelöst über `POST {INGEST_BASE_URL}/api/v1/internal/technical-identities/
introspect` (mit `TOOLS_INTROSPECTION_TOKEN`, ein von `INTROSPECTION_
SERVICE_TOKEN` getrenntes Secret, da anderer Upstream und anderer
Identitäts-Speicher) — Details, Wire-Format und Audit-Felder stehen in
`contracts/technical-identities.md`.

Dieser Pfad ist die EINE dokumentierte Ausnahme von "nichts wird
zwischengespeichert" oben: ein In-Prozess-Cache mit
`TECHNICAL_IDENTITY_CACHE_SECONDS` (Default 45s) hält sowohl positive als
auch negative Ergebnisse, keyed auf `sha256(token)`, nie den Rohwert selbst.
Begründung und Abgrenzung stehen ausführlich im Docstring von
`_resolve_technical_scope` (`app/services/scope.py`) — Personal- und
Delegations-Token bleiben von dieser Ausnahme unberührt.

`list_collections` holt Name und Beschreibung für `kind='technical'` gezielt
für die freigegebenen Slugs (`POST /api/v1/collections/lookup` bei
Weave-Retrieval): eine Abfrage nach Team oder Person fände nur öffentliche
Bereiche. Die Durchsetzung läuft durch dieselbe generische
`allowed_collections`-Schnittmenge wie jeder andere Aufrufer (Abschnitt "Der
Scope kommt immer aus der Identität" oben) — MCP und REST gewinnen technische
Identitäten dadurch automatisch, ohne eine Zeile in `app/mcp_server.py` oder
`app/api/tools.py` zu ändern.

## Konfiguration

`.env.example` ist für den Betrieb dieses Dienstes allein, außerhalb des
Compose-Stacks. Innerhalb des Stacks kommt jeder Wert aus `weave.yaml` im
Repository-Root, und `python scripts/weave_config.py render` schreibt
`deploy/.env`.

| Variable | Default | Bedeutung |
|---|---|---|
| `TOOLS_API_TOKEN` | leer | Deployment-Gate für den REST-Spiegel, geprüft auf `X-Tools-Service-Token`. Nicht gesetzt heißt `503` bei jedem REST-Aufruf. |
| `TOOLS_REST_REQUIRE_SERVICE_TOKEN` | `true` | `false` schaltet das `X-Tools-Service-Token`-Gate ab; REST-Aufrufer brauchen dann nur `Authorization: Bearer …`. |
| `WEAVE_API_BASE_URL` | `http://localhost:8004` | Weave-API, für die Token-Introspection |
| `INTROSPECTION_SERVICE_TOKEN` | leer | Was dieser Dienst dem Introspection-Endpunkt von Weave-API vorweist |
| `WEAVE_API_TIMEOUT_SECONDS` | `10` | Timeout für diesen Aufruf |
| `RETRIEVAL_BASE_URL` | `http://localhost:8002` | Weave-Retrieval, für Collections und Suche |
| `RETRIEVAL_API_TOKEN` | leer | Tools' eigener statischer Bearer gegenüber Weave-Retrieval (dort `TOOLS_RETRIEVAL_TOKEN`, nur `/search`, `/collections` und `/collections/lookup`; Quelle `WEAVE_TOOLS_RETRIEVAL_TOKEN`) |
| `RETRIEVAL_TIMEOUT_SECONDS` | `10` | Timeout für diese Aufrufe |
| `WEAVE_DELEGATION_SECRET` | leer | Symmetrisches HMAC-Secret, in Weave-Runtime und hier identisch. Nicht gesetzt heißt `503` bei jeder Delegations-Token-Prüfung. |
| `DELEGATION_TOKEN_TTL_SECONDS` | `300` | Höchstlaufzeit eines Delegations-Tokens (`exp - iat`), gleich wie bei Weave-Runtime; 1–300 |
| `INGEST_BASE_URL` | `http://localhost:8000` | Weave-Ingest, für die Introspection technischer Identitäten (Schritt 5) |
| `TOOLS_INTROSPECTION_TOKEN` | leer | Was dieser Dienst dem technical-identities-Introspection-Endpunkt von Weave-Ingest vorweist — ein von `INTROSPECTION_SERVICE_TOKEN` getrenntes Secret |
| `INGEST_TIMEOUT_SECONDS` | `10` | Timeout für diesen Aufruf |
| `TECHNICAL_IDENTITY_CACHE_SECONDS` | `45` | Die eine dokumentierte Cache-Ausnahme, nur für den Technische-Identitäten-Pfad (siehe oben) |

Fünf davon sind eigenständige Geheimnisse, und sie zu verwechseln ist der
häufigste Weg, diesen Dienst falsch zu konfigurieren: `TOOLS_API_TOKEN`
authentifiziert Aufrufer **dieses** Dienstes, `INTROSPECTION_SERVICE_TOKEN`,
`RETRIEVAL_API_TOKEN` und `TOOLS_INTROSPECTION_TOKEN` authentifizieren diesen
Dienst **als Aufrufer von** Weave-API, Weave-Retrieval bzw. Weave-Ingest, und
`WEAVE_DELEGATION_SECRET` geht überhaupt nie über die Leitung — es wird nur
lokal, auf beiden Seiten, zum Berechnen und Prüfen eines HMAC benutzt.

## Entwicklung

Der Dienst hat kein `backend/`-Unterverzeichnis:
`app/{core,schemas,api,services}` und `tests/` liegen direkt unter
`services/tools`. Es gibt keine Datenbank und kein Alembic.

### Setup

```bash
cd services/tools
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # und echte Werte eintragen
```

`requirements.txt` ist ein schlichter `pip freeze` von `requirements.in`, kein
hash-gepinntes Lock. Der `mcp`-Pin (`mcp==2.1.1`) ist das 2.x-SDK, dessen
`MCPServer`-Klasse das ältere `FastMCP` abgelöst hat, das die meisten
vorhandenen Tutorials noch zeigen.

### Tests

```bash
cd services/tools
.venv/bin/pytest -q
```

Die Suite braucht kein Netz und keine Upstream-Dienste: Weave-API und
Weave-Retrieval sind am `httpx`-Aufruf gemockt, und der MCP-Roundtrip läuft
in-process über einen ASGI-Transport. Sie deckt den Delegations-Verifier ab
(inklusive eines gefälschten, mit leerem Schlüssel signierten Tokens, einer
manipulierten Payload, eines abgelaufenen Tokens und der Zusicherung, dass
jeder Fehlerfall dieselbe Meldung erzeugt), den Introspection-Pfad, die
Scope-Schnittmenge, das `TOOLS_API_TOKEN`-Gate, die Trennung zwischen `503` und
`401` sowie einen vollständigen MCP-Client/Server-Roundtrip, der beide Tools
auflistet und eines davon aufruft.

CI führt `pytest -q services/tools/tests` auf Python 3.12 aus, sobald sich
irgendetwas unter `services/tools/**` ändert (`.github/workflows/pr-ci.yml`).

### Lokal starten

Der REST-Spiegel und der MCP-Server sind zwei getrennte uvicorn-Prozesse:

```bash
cd services/tools
.venv/bin/uvicorn app.main:app --reload --port 8005
.venv/bin/uvicorn app.mcp_server:mcp_app --port 8100   # beliebiger freier Port
```

`GET /health` macht keinen Roundtrip nach unten — dieser Dienst besitzt keine
Datenbank, und jede Angabe, die er ausliefert, wird pro Aufruf frisch geholt;
"der Prozess antwortet auf HTTP" ist damit die ganze Liveness-Frage, die er für
sich selbst sinnvoll beantworten kann. Ob seine Upstreams erreichbar sind, ist
eine eigene Prüfung für das Monitoring des Deployments.

Der MCP-Endpunkt ist `/mcp` (streamable HTTP). Der Client muss das
Delegations- oder Personal-Token des Aufrufers als `Authorization: Bearer …`
schicken; der Transport reicht diesen Header bis zu jedem einzelnen
Tool-Aufruf durch.

### REST-Beispiele

```bash
curl -s http://localhost:8005/api/v1/tools/collections \
  -H "X-Tools-Service-Token: $TOOLS_API_TOKEN" \
  -H "Authorization: Bearer $CALLER_TOKEN" | jq
```

```json
[{"slug": "handbuch", "name": "Handbuch", "description": null}]
```

```bash
curl -s http://localhost:8005/api/v1/tools/search \
  -H "X-Tools-Service-Token: $TOOLS_API_TOKEN" \
  -H "Authorization: Bearer $CALLER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query": "Kündigungsfrist", "collection": "handbuch", "top_k": 5}' | jq
```

`source.collection`, `source.document_id` und `source.chunk_id` sind die
tatsächlichen, per-Hit-Werte aus Weave-Retrieval — unabhängig davon, ob der
Aufrufer eine einzelne Collection benannt hat oder scope-weit gesucht wurde.
`source.collection` bleibt nur `null`, wenn Weave-Retrieval selbst keine
Collection für diesen Chunk kennt (unverschlagwortete Altbestände).
`source.document_id`/`source.chunk_id` sind stabile Kennungen, mit denen ein
Aufrufer (z. B. ein orchestrierender Agent) Treffer mehrerer Suchen anhand
ihrer Identität zusammenführen oder deduplizieren kann. `source.document` und
`source.page` bleiben die menschenlesbare Bezeichnung.

### Docker

```bash
docker build -f services/tools/Dockerfile -t weave-tools services/tools
```

Das Image läuft als Non-Root-Nutzer, exponiert `8000` und startet
standardmäßig den REST-Spiegel. Der MCP-Server wird aus demselben Image
gestartet, indem das Kommando überschrieben wird:

```bash
docker run ... weave-tools uvicorn app.mcp_server:mcp_app --host 0.0.0.0 --port 8000
```

In `deploy/docker-compose.weave.yml` läuft der REST-Spiegel als
`weave-tools-backend`, ohne Host-Port (nur in den Compose-Netzen
erreichbar, intern unter `http://weave-tools-backend:8000`), mit einem
Healthcheck gegen `/health` und `depends_on`-Bedingungen auf ein gesundes
`weave-api`, `weave-retrieval` und (seit Schritt 5) `weave-ingest-backend`.
Der MCP-Server läuft dort seit Schritt 5 als eigener Dienst
`weave-tools-mcp` (dasselbe Image, überschriebenes Kommando,
veröffentlicht auf `${TOOLS_MCP_PORT:-8008}`, TCP- statt HTTP-Healthcheck) —
standardmäßig gestartet, denn Schritt 5 verlangt, dass externe
Integrationen und externe KI-Agenten den Dienst tatsächlich per MCP
erreichen können. Im Helm-Chart steuert `toolsBackend.mcp.enabled`
(Default seit Schritt 5: `true`) dasselbe zweite Deployment; siehe den
Asymmetrie-Abschnitt oben für die Begründung, warum es ein eigener Prozess
bleibt.

## Status

Beide Tools sind genau einmal implementiert, in `app/services/tools.py`, und
über zwei dünne Transporte erreichbar. Der Delegations-Token-Verifier, der
Introspection-Pfad, das REST-Service-Gate, die Scope-Schnittmenge und das
MCP-Wire-Protokoll sind von der oben beschriebenen Testsuite abgedeckt. Die
Integration gegen ein laufendes Weave-API und ein laufendes Weave-Retrieval ist
nicht Teil dieser Suite — jeder Upstream ist auf HTTP-Ebene gemockt.

# Vertrag: Technische Identitäten (Schritt 5)

**Vertrag-Version:** 2
**Status:** angenommen (Weave-Ingest, Weave-Tools, Weave-API und Weave-Runtime sind in diesem Monorepo implementiert)
**Anbieter (Owner):** Weave-Ingest — verwaltet technische Identitäten (`services/ingest/backend/app/api/technical_identities.py`: Admin-CRUD, Token-Ausgabe/-Rotation/-Widerruf, Audit-Log) und beantwortet die Introspektion.
**Konsumenten (Caller dieses Vertrags):**

- Weave-Tools (`services/tools/app/services/scope.py`s `_resolve_technical_scope`), als dritter Zweig neben Personal- und Delegations-Token-Auflösung — Suche über MCP und REST.
- Weave-API (`services/api/backend/app/services/technical_identity.py`), als dritter Zweig neben Personal-Token und Browser-Sitzung — Suche und Chat unter `/v1`.
- Weave-Ingest selbst für seine Dokument-APIs: dieselben Regeln, aber ohne HTTP-Aufruf direkt gegen die Datenbank (Abschnitt „Dokument-APIs“).

Warum das Gateway einen eigenen Principal führt und Ingest nicht: `docs/adr/0012-technische-identitaeten-als-principal.md`.

## Zweck

Weave unterscheidet drei Zugriffsmodelle auf sein Wissen:

1. **Anwendung im Auftrag eines Menschen** → kurzlebiges Delegations-Token mit dem eingeschränkten Scope des Nutzers (existiert bereits, siehe `contracts/n8n-flow.md`).
2. **Eigenständige Integration** → **technische Identität** mit explizit gewährten Scopes, Collections und Bots (dieser Vertrag).
3. **Externer KI-Agent** → dieselben Rechte über MCP, mit demselben Token-Format und derselben Prüfung wie 2.

Eine technische Identität ist kein Nutzerkonto und kein Bot: sie ist ein eigenständiger, administrierter Berechtigungsnachweis für ein System AUSSERHALB von Weave — z. B. ein externer MCP-Client, ein Dialogsystem, das mit einem Bot chattet, oder eine Fachanwendung, die Dokumente hochlädt. Eine neu angelegte Identität hat **keinen** Wissenszugriff, bis ein Administrator explizit Collections zuweist (`allowed_collections: []` per Default). Collection-Parameter in einer Anfrage dürfen diesen Umfang nur EINSCHRÄNKEN, nie erweitern — dieselbe Regel wie bei Personal- und Delegations-Token (siehe `contracts/n8n-flow.md`s "Grundregel Rechte").

## Rechte einer Identität

Drei Felder, alle von einem Admin gepflegt (`POST`/`PUT /api/v1/auth/admin/technical-identities`), keines erweitert ein anderes:

| Feld | Vorgabe | Bedeutung |
|---|---|---|
| `scopes` | `["search"]` | Welche APIs die Identität nutzen darf (Tabelle unten). Leer = nichts. |
| `allowed_collections` | `[]` | Wissensbereiche (Slugs). Grenze für Suche, Chat und Dokumente gleichermaßen. |
| `allowed_bots` | `[]` | Bot-IDs für den Chat. Das EINZIGE Kriterium dafür: ein öffentlicher, aber nicht gelisteter Bot ist gesperrt, ein gelisteter Bot mit Team-Freigabe ist nutzbar (`BotConfig.permissions` gilt hier nicht). |

| Scope | Erlaubt | Wo |
|---|---|---|
| `search` | Suche und Liste der Wissensbereiche | Weave-Tools (MCP, REST), Weave-API `/v1/search`, `/v1/collections` |
| `chat` | Chat mit den Bots aus `allowed_bots`, eigene Konversationen und Feedback | Weave-API |
| `documents:read` | Dokumente und Releases der freigegebenen Bereiche lesen | Weave-Ingest |
| `documents:write` | Upload und Neu-Indexierung in den freigegebenen Bereichen | Weave-Ingest |

Die Migration `0081_technical_identity_scopes` gibt Bestandsidentitäten `scopes = ["search"]` und `allowed_bots = []`: sie verhalten sich wie zuvor. Ein unbekannter Scope oder eine unbekannte Bot-ID wird mit `422` abgelehnt; ist die Bot-Liste von Weave-Runtime nicht erreichbar, werden Bots, die Ingest nicht selbst verwaltet, mit `503` abgelehnt statt ungeprüft übernommen. Ein Bot, den eine nicht widerrufene Identität nennt, lässt sich nicht löschen (`409`) — sonst erbte ein späterer Bot mit derselben ID die Freigabe; dieselbe Regel wie bei Wissensbereichen.

**Nie erreichbar**, mit keinem Scope: Admin-Routen (`/api/v1/auth/admin/*`), Benutzer- und Rechteverwaltung, das Ausstellen von Tokens, die Freigabe von Dokumenten und „Nur im Chat“-Bereiche.

Beide Oberflächen von Weave-Tools (MCP und REST) nutzen exakt dieselbe Rechteprüfung (`resolve_scope()`), also gilt dieser Vertrag für beide gleichermaßen — es gibt keinen separaten Code-Pfad für "MCP-Aufrufer" gegenüber "REST-Aufrufer". Ohne Scope `search` lehnen beide ab: REST mit `403` `scope not granted`, MCP mit `403` `insufficient_scope`, aber nur bei eingerichtetem MCP-OAuth; sonst mit HTTP `200` und einem Werkzeugfehler (`isError: true`, Text `scope not granted`).

## Token-Format

Ausgestellt von Weave-Ingest, nie von einem Konsumenten:

```
wti_<32+ Bytes urlsicherer Zufall>
```

Das Präfix `wti_` ("Weave Technical Identity") ist bewusst anders als Ingests eigene Personal-API-Tokens (`pd_...`, `services/ingest/backend/app/api/auth.py`) — Weave-Tools' `resolve_scope()` erkennt eine technische Identität AUSSCHLIESSLICH an diesem Präfix, rein strukturell (nach dem Delegations-Token-Test auf genau einen `.`, vor dem Fallback auf die Personal-Token-Introspektion bei Weave-API), nie an einem client-deklarierten "Typ"-Feld. Weave-API und Weave-Ingests Dokument-APIs verzweigen am selben Präfix.

Wie ApiToken/Session wird NIE der Rohwert gespeichert — nur `sha256(token)` in `technical_identities.token_hash`. Der Rohwert wird genau einmal angezeigt: bei Erstellung (`POST /api/v1/auth/admin/technical-identities`) oder Rotation (`POST .../{id}/rotate`).

## Introspektions-Vertrag

`POST {INGEST_BASE_URL}/api/v1/internal/technical-identities/introspect`

**Auth:** `Authorization: Bearer <Dienst-Token>`, je Aufrufer sein eigenes:

| Aufrufer | Token (Env bei Ingest) | Hinweis |
|---|---|---|
| Weave-Tools | `TOOLS_INTROSPECTION_TOKEN` | gilt zusätzlich für die MCP-OAuth-Introspektion |
| Weave-API (seit v2) | `API_INGEST_TOKEN` (bei der API: `INGEST_SERVICE_TOKEN`) | das bestehende Token API → Ingest, um diese Route erweitert — kein neues Secret; die MCP-OAuth-Introspektion nimmt es NICHT an |

Analog zu `INTROSPECTION_SERVICE_TOKEN` zwischen Weave-Tools und Weave-API, aber eigenständige Secrets (andere Upstream-Instanz, anderer Identitäts-Speicher). `503` nur, wenn keines der beiden konfiguriert ist, sonst `401` bei fehlendem oder falschem Token.

**Request:**

```json
{"token": "wti_<raw-value-vom-aufrufer>"}
```

Seit Migration 0075 (mTLS, additiv) optional mit Fingerabdruck des Client-Zertifikats, oder nur mit diesem:

```json
{"token": "wti_…", "client_cert_fingerprint": "<64 Hex-Zeichen, klein>"}
{"client_cert_fingerprint": "<64 Hex-Zeichen, klein>"}
```

Mindestens eines der beiden Felder ist Pflicht (sonst `422`), ebenso das Format `^[0-9a-f]{64}$` (SHA-256 über das DER des Zertifikats). Den Fingerabdruck berechnet Weave-Tools selbst aus dem Zertifikat, das der TLS-terminierende Rand-Proxy geprüft und weitergereicht hat (siehe „mTLS“ unten) — nie ein Wert des MCP-Aufrufers.

**Response** — nicht-enumerierend, spiegelt Weave-APIs eigenen `/internal/tokens/introspect`-Vertrag exakt: unbekannt, widerrufen, deaktiviert und abgelaufen ergeben alle dieselbe Antwort, niemals unterscheidbar:

```json
{"active": false}
```

oder, für eine aktive Identität:

```json
{
  "active": true,
  "identity_id": "…",
  "name": "n8n-integration",
  "allowed_collections": ["handbuch", "faq"],
  "expires_at": null,
  "auth_mode": "bearer",
  "allowed_bots": ["legal-support"],
  "scopes": ["search", "chat"]
}
```

`allowed_bots` und `scopes` gibt es seit v2 (bei `active: false` `null`). Ein Konsument liest ein FEHLENDES `scopes` als `["search"]` und ein fehlendes `allowed_bots` als `[]` (älteres Ingest, also das Verhalten von v1). Ein vorhandener, aber falsch geformter Wert ist dagegen ein Fehler: das Token wird abgelehnt.

`auth_mode` (seit 0075, additiv; bei `active: false` `null`) ist `bearer`, `mtls` oder `bearer_mtls`. Weave-Tools prüft damit zusätzlich, dass die Antwort zu dem passt, was es vorgelegt hat; fehlt das Feld (älteres Ingest), gilt `bearer`.

`last_used_at` wird dabei höchstens einmal pro Minute aktualisiert (dieselbe Schranke wie bei Personal-API-Tokens). Ein abgelehnter Versuch (gefunden, aber widerrufen/deaktiviert/abgelaufen) erzeugt eine Audit-Zeile (`event: introspected_denied`); eine unbekannte Token-Zeichenkette nicht (es gibt keine `identity_id`, an die sich diese Zeile hängen ließe).

## mTLS (Authentifizierung pro Anbindung, Migration 0075)

Jede technische Identität (= externe MCP-Anbindung) hat `auth_mode`:

| `auth_mode` | Anmeldung am MCP-Server | Token allein | Zertifikat allein |
|---|---|---|---|
| `bearer` (Vorgabe, alle Bestandsanbindungen) | `Authorization: Bearer wti_…` | ja | nein |
| `mtls` | ausgewähltes Client-Zertifikat | nein | ja |
| `bearer_mtls` | Token **und** ausgewähltes Client-Zertifikat | nein | nein |

Regeln der Introspektion, jede Ablehnung ist dasselbe `{"active": false}`:

- **Mit Token:** das Token bestimmt die Identität (widerrufen, deaktiviert, abgelaufen → inaktiv wie bisher). `bearer` ignoriert einen Fingerabdruck. `bearer_mtls` verlangt den Fingerabdruck des ausgewählten Zertifikats. `mtls` lehnt das Token ab — es darf das Zertifikat nicht ersetzen.
- **Nur Fingerabdruck:** gesucht wird die eine nicht widerrufene Identität mit `auth_mode = 'mtls'`, deren Zertifikat diesen Fingerabdruck hat. Mehr als eine Treffer (nur durch Eingriffe an der Admin-API vorbei möglich) → inaktiv und eine Warnung im Log.
- In beiden mTLS-Modi muss das Zertifikat in seinem Gültigkeitszeitraum (`not_before`/`not_after`) liegen.
- Abgelehnte Versuche bekannter Identitäten werden als `introspected_denied` auditiert, mit `auth_mode_mismatch`, `certificate_mismatch`, `certificate_expired` in den Details.

**Zertifikatsspeicher** (`client_certificates`): nur öffentliche Zertifikate, nie ein privater Schlüssel. Verwaltung nur per Admin-Browsersitzung (`require_session_admin` + `origin_guard`), UI unter Administration › Betrieb › Client-Zertifikate:

```
GET    /api/v1/auth/admin/client-certificates          Liste inkl. in_use_by
POST   /api/v1/auth/admin/client-certificates          {name, description?, certificate_pem}
PUT    /api/v1/auth/admin/client-certificates/{id}     {name?, description?} (Zertifikat unveränderlich)
DELETE /api/v1/auth/admin/client-certificates/{id}     409, solange eine Anbindung es auswählt
```

`POST` lehnt mit `422` ab: einen PEM-Block mit privatem Schlüssel, mehr als ein Zertifikat, kein lesbares Zertifikat, ein bereits abgelaufenes Zertifikat; mit `409` einen schon hinterlegten Fingerabdruck. Anlegen und Löschen landen in `technical_identity_audit` mit `identity_id = NULL` (`certificate_created`/`certificate_deleted`). Eine Anbindung wählt das Zertifikat über `auth_mode` und `client_certificate_id` in `POST`/`PUT /api/v1/auth/admin/technical-identities` (beide Felder optional; ohne sie entsteht wie bisher eine Bearer-Anbindung). Pro Zertifikat höchstens eine nicht widerrufene `mtls`-Anbindung (`409`), damit die Suche per Fingerabdruck eindeutig bleibt; `bearer_mtls`-Anbindungen dürfen ein Zertifikat teilen.

**Weave-Tools:** TLS endet am Rand-Proxy (ingress-nginx, Traefik, Caddy, eigener nginx). Er fordert das Client-Zertifikat an und reicht es im Header `MCP_CLIENT_CERT_HEADER` weiter (Vorgabe `ssl-client-cert`, URL-kodiertes PEM; base64-DER wird ebenso verstanden). `app/mcp_client_cert.py` übernimmt den Header nur, wenn der unmittelbare TCP-Peer in `MCP_CLIENT_CERT_TRUSTED_PROXIES` liegt und — falls gesetzt — `X-Weave-Proxy-Secret` gleich `MCP_CLIENT_CERT_PROXY_SECRET` ist; sonst wird er verworfen. Leere Liste (Vorgabe) = nie: mTLS-Anbindungen scheitern, Bearer-Anbindungen bleiben unberührt. Der MCP-Prozess läuft mit `--no-proxy-headers`. Ohne `Authorization`-Header, aber mit Zertifikat geht ein Aufruf in den Zertifikat-Zweig; ein `wti_`-Token wird zusammen mit dem Fingerabdruck introspektiert; alle anderen Token-Arten ignorieren das Zertifikat. Die REST-Spiegelung liest nie ein Zertifikat: `mtls`- und `bearer_mtls`-Anbindungen scheitern dort (fail closed).

**Weave-API und Weave-Ingests Dokument-APIs** sehen ebenfalls kein Client-Zertifikat. Beide nehmen nur `auth_mode = bearer` an; `mtls`- und `bearer_mtls`-Anbindungen bekommen dort `401`, bis es dafür eine geprüfte Zertifikatsweitergabe gibt.

## Scope-Auflösung in Weave-Tools

`app/services/scope.py`s `resolve_scope()` erkennt einen `wti_`-präfigierten Bearer-Token als dritten Zweig (neben genau-einem-Punkt für Delegations-Token und allem anderen für Personal-Token) und liefert:

```python
Scope(
    kind='technical',
    user_id=identity_id,
    username=name,
    team=None,
    teams=None,
    allowed_collections=allowed_collections,  # exakt Ingests Antwort, unverändert
)
```

Enthält `scopes` kein `search`, entsteht kein Scope: der Aufruf wird abgelehnt (Antworten je Oberfläche siehe „Zweck“), auch bei jedem weiteren Aufruf innerhalb der Cache-Zeit.

Eine technische Identität hat kein Team (`team`/`teams` bleiben `None`). Bei
Personal- und Delegations-Token tragen `team`/`teams` Weave-Ingest-Team-IDs
(`teams.id`), keine Teamnamen.

**`list_collections`:** Für `kind == 'technical'` fragt Weave-Tools die Metadaten gezielt für die Slugs aus `allowed_collections` ab (`POST {RETRIEVAL}/api/v1/collections/lookup`, Abschnitt unten) und schneidet das Ergebnis wie bei jedem Aufrufer mit `allowed_collections`. Bis v1 lief die Abfrage über Team und Person; eine technische Identität hat beides nicht, deshalb fehlten alle nicht öffentlichen Bereiche in der Liste, obwohl `search` darin Treffer lieferte.

**„Nur im Chat“:** Wissensbereiche mit `chat_only` (siehe `contracts/chunk-store.md`, Tabelle `collections`) entfernt Weave-Ingest bei der Introspektion aus `allowed_collections` — auch wenn ein Administrator sie zugewiesen hat oder der Bereich erst nach der Zuweisung markiert wurde. Eine technische Identität ist immer ein externer Aufrufer und erhält solche Inhalte nie. Durch den Cache oben wirkt eine Änderung des Schalters hier nach spätestens `TECHNICAL_IDENTITY_CACHE_SECONDS`.

`scope.kind` dient vor allem Logging/Audit. Die Durchsetzung von `allowed_collections` ist für jede Art dieselbe generische Schnittmenge (`app/services/tools.py`s `list_collections_for_scope`/`search_for_scope`): eine angefragte Collection außerhalb von `allowed_collections` ergibt ein leeres Ergebnis, nie einen Fehler, nie einen Hinweis auf deren Existenz. Wenige dokumentierte Verzweigungen in `app/services/tools.py` lesen `scope.kind`, keine erweitert diese Grenze:

- `kind == 'technical'`: `search_for_scope` sendet `allowed_teams=None` an Weave-Retrieval (kein Team-Filter, weil eine technische Identität keine Team-Dimension hat); einzige Grenze bleibt `allowed_collections`. Das setzt die Invariante voraus, dass `allowed_collections` einer technischen Identität nie den Sentinel `__none__` (Dokumente ohne Collection) enthält: Weave-Ingest vergibt nur Slugs existierender Wissensbereiche (`_validate_collections` in `app/api/technical_identities.py`), sodass Altdokumente ohne Collection — die einzigen, auf die `allowed_teams` wirkt — unerreichbar bleiben.
- `kind == 'technical'`: `list_collections_for_scope` nutzt den Lookup statt der Team-Abfrage (siehe oben).
- `kind == 'delegated'`: `list_collections_for_scope` fragt Weave-Retrieval mit `include_chat_only=true` (ein Chat-Delegations-Token darf „Nur im Chat“-Bereiche tragen); die Liste wird danach trotzdem auf `allowed_collections` geschnitten.

**Die eine dokumentierte Ausnahme von "nie cachen":** dieser Pfad hält einen In-Prozess-Cache mit TTL `TECHNICAL_IDENTITY_CACHE_SECONDS` (Default 45s, Bereich 30–60s), keyed auf `sha256(token)` bzw. — mit Client-Zertifikat — auf das Paar aus Token und Fingerabdruck (nur Zertifikat: `fp:<fingerabdruck>`); ein gecachter Erfolg für (Token, Zertifikat A) beantwortet also nie einen Aufruf nur mit dem Token oder mit Zertifikat B. Der Negativ-Cache ist genauso geschlüsselt. Ein widerrufenes/geändertes technisches Identität kann dadurch bis zu dieser TTL nachwirken — ein bewusster, begründeter Kompromiss (siehe `scope.py`s Modul-Docstring), NICHT auf Personal- oder Delegations-Token übertragen, wo Widerruf weiterhin sofort wirkt.

**Delegations-Token für eine technische Identität:** Chattet eine technische Identität über das Gateway mit einem n8n-Bot, trägt dessen Delegations-Token zusätzlich `kind: "technical"` (`contracts/n8n-flow.md`). Weave-Tools prüft es gegen denselben Lookup statt gegen Team- und Personenfreigaben und erhält ebenfalls `kind='technical'`, mit `bot_id`.

## Metadaten nach Slug (Weave-Retrieval)

`POST /api/v1/collections/lookup`, Aufrufer: API, Runtime und Tools mit ihrem jeweiligen Retrieval-Token.

```json
{"slugs": ["handbuch", "faq"]}
```

Höchstens 1000 Slugs. Antwort: dieselbe Form wie `GET /api/v1/collections`, für genau die genannten Bereiche, die es gibt, unabhängig von `visibility` und Freigaben — die Berechtigung hat der Aufrufer bereits aus der Introspektion. Die Reihenfolge folgt der Anfrage, Doppelte entfallen. Nie enthalten: „Nur im Chat“-Bereiche und Einträge, deren Spiegel älter als `MIRROR_MAX_AGE` ist (dieselbe Fail-closed-Regel wie bei der normalen Liste). `{"slugs": []}` ergibt `[]`, nie „alle öffentlichen“; darum ein Body statt eines Filters in der URL.

## Gateway (Weave-API)

Ein Bearer mit dem Präfix `wti_` wird bei Ingest introspektiert; das Ergebnis ist ein Principal `kind = 'technical'` (Tabelle `users`, `id` = Identitäts-ID). Rate-Limit, Konversationen und Feedback hängen an dieser ID. Er hat kein Passwort, keine Sitzung, kein eigenes API-Token und ist nie Admin.

| Route | Scope | Begrenzung |
|---|---|---|
| `GET /v1/me` | – | `{username, name, kind: "technical", scopes, allowed_collections, allowed_bots}` |
| `GET /v1/collections`, `POST /v1/search` | `search` | nur `allowed_collections`; `collection` außerhalb davon → `results: []` |
| `GET /v1/bots`, `GET /v1/bots/{bot_id}`, `GET /v1/models` | `chat` | nur Bots aus `allowed_bots`, die es in der Runtime gibt |
| `POST /v1/chat`, `POST /v1/chat/stream`, `POST /v1/chat/completions` | `chat` | Bot ∈ `allowed_bots`, sonst `403`, bevor etwas gespeichert wird; Wissen = Bereiche des Bots ∩ `allowed_collections` |
| `GET`/`DELETE /v1/conversations`, `GET`/`DELETE /v1/conversations/{conversation_id}` | `chat` | nur eigene Konversationen; Fortsetzen mit einem entzogenen Bot → `403`, Lesen und Löschen bleiben möglich |
| `PUT`/`DELETE /v1/messages/{message_id}/feedback` | `chat` | nur Antworten in eigenen Konversationen |
| jede andere angemeldete Route, u. a. `/v1/me/tokens`, `/v1/me/locale`, `/v1/sources/passage`, `/v1/portal/releases/*` | – | immer `403` |

Antworten, an denen ein Client den Fall erkennt:

| Status | `detail` | Wann |
|---|---|---|
| `401` | `Not authenticated` | unbekannt, widerrufen, deaktiviert, abgelaufen, falsch geformt oder `auth_mode` ≠ `bearer` — nie unterscheidbar |
| `403` | `scope not granted` | der Identität fehlt der Scope der Route |
| `403` | `not available for technical identities` | die Route gehört nicht zur Tabelle oben |
| `403` | `bot not available` | der Bot steht nicht in `allowed_bots` |
| `429` | `Rate limit exceeded` | Rate-Limit, gezählt je Identität und vor der Scope-Prüfung; außerdem je Client-IP für Tokens, die dieser Prozess noch nicht als gültig kennt |
| `503` | `Identity authority unavailable` | Ingest nicht erreichbar, nicht konfiguriert oder kein freier Introspektions-Platz; nie gecacht |

**Cache:** wie bei Weave-Tools. Positive Ergebnisse `TECHNICAL_IDENTITY_CACHE_SECONDS` (Vorgabe 45 s, 0–60), Schlüssel `sha256(token)`; abgelehnte Tokens 30 s in einem getrennten Cache; beide begrenzt; höchstens 16 gleichzeitige Introspektionen je Prozess, Wartezeit 0,5 s. Bevor ein noch nicht als gültig bekanntes Token bei Ingest geprüft wird, zählt es gegen ein eigenes Budget der Client-IP (`RATE_LIMIT_PER_MINUTE`): erfundene Tokens lösen so keine unbegrenzten Aufrufe aus, und eine laufende Integration bleibt davon unberührt. Ein Widerruf oder eine Rechteänderung wirkt also nach spätestens dieser Zeit, je Dienst und Prozess einzeln. Zu Weave-Tools besteht ein bewusster Unterschied im Fehlerbild: Ist Ingest nicht erreichbar, meldet Tools die eine generische Ablehnung (`401`), das Gateway `503`.

`GET /v1/bots` nennt einer Identität keine Teams (`teams: []`) und unter `collections` nur ihre eigenen Bereiche; eine leere Liste heißt hier also nicht „alle“.

An Weave-Runtime gehen `kind`, `allowed_collections` und `allowed_bots` mit, nie `chat_channel`, `subject` oder Teams (`contracts/internal-chat.md`, `ChatUser`).

## Dokument-APIs (Weave-Ingest)

Weave-Ingest nimmt `Authorization: Bearer wti_…` auf einer festen Liste von Routen an und prüft Token und Rechte bei jedem Aufruf direkt in der Datenbank — hier wirkt ein Widerruf sofort. Es entsteht kein Benutzerkonto. Innerhalb der `allowed_collections` (ohne „Nur im Chat“) verhält sich die Identität wie ein Mitglied, außerhalb sieht sie nichts, auch keine öffentlichen Bereiche.

| Scope | Routen |
|---|---|
| `documents:read` oder `documents:write` | `GET /api/v1/collections`, `GET /api/v1/collections/{collection_id}`, `GET /api/v1/jobs/{job_id}`, `GET /api/v1/portal/indexing-status` |
| `documents:read` | `GET /api/v1/jobs`, `GET /api/v1/jobs/{job_id}/versions`, `…/download`, `…/preview`; `GET /api/v1/portal/documents`, `GET /api/v1/portal/documents/{job_id}`, `GET /api/v1/portal/releases/{release_id}/download`, `GET /api/v1/portal/releases/{release_id}/artifacts/{filename}` |
| `documents:write` | `POST /api/v1/collections/{collection_id}/upload`, `POST /api/v1/portal/documents/{job_id}/reindex`, `POST /api/v1/portal/collections/{collection_id}/reindex` |

Jede andere Route antwortet `403` (`scope not granted`, wenn nur der Scope fehlt, sonst `not available for technical identities`). Freigeben, Bearbeiten, Löschen und der getrennte Start bleiben Menschen vorbehalten: ein Upload läuft durch denselben Prüf- und Freigabe-Workflow wie jeder andere.

- **Upload braucht `profile_id`** (sonst `422` `profile_id is required for technical identities`): ohne Profil bliebe das Dokument liegen, weil die Identität `…/start` nicht aufrufen darf.
- **Urheber** ist die Identität: `jobs.technical_identity_id` statt `owner_id`; als Eigentümer erscheint ihr Name.
- **Keine Personen:** Antworten zu Wissensbereichen enthalten `grants: []`, `created_by: null`, `responsible_team: null` und leere `email`/`department`. Als Eigentümer oder Urheber eines Dokuments erscheint nur die Identität selbst, sonst `null`; ebenso bleiben `released_by`, `edited_by` und `last_reviewed_by` leer. Das Frontmatter im Markdown eines Dokuments ist Teil seines Inhalts und nennt `uploaded_by` weiterhin.
- **Job-Status ohne Inhalt:** `processing_info` ist für technische Identitäten immer `null`, weil dort Zitate aus dem Dokument stehen können. `job_ids` eines Bereichs gibt es nur mit `documents:read`.

## Audit-Log

Getrennte, sich ergänzende Audit-Spuren:

- **Weave-Ingest** (`technical_identity_audit`-Tabelle): eine Zeile pro Verwaltungsaktion (`created`, `rotated`, `revoked`, `updated` — auch für jede Änderung an `scopes` und `allowed_bots`, mit dem neuen Wert; für den Zertifikatsspeicher `certificate_created`/`certificate_deleted` ohne `identity_id`) mit Akteur (Admin-Username) und Details (nie das Token selbst), sowie pro abgelehntem Introspektions-Versuch (`introspected_denied`). Einsehbar im Admin-Tab „Technische Identitäten" pro Identität.
- **Weave-Ingest, Dokument-APIs** (Log-Zeile): eine pro Aufruf, `document api call: kind=technical caller=<Identitäts-ID> route=<METHODE Template> params=… collections=… status=<Code>`, geschrieben nach der Antwort. `collections` sind alle freigegebenen Bereiche, nicht nur der angefragte.
- **Weave-API** (Log-Zeile): eine pro Anfrage einer erkannten technischen Identität, auch bei `403`, `429` und `5xx`, bei Streams nach dem Ende: `gateway call: kind=technical caller=<Identitäts-ID> route=<METHODE Template> bot=… collections=… status=<Code>`. `collections` sind die wirksamen Bereiche (Freigabe ∩ angefragter Filter).
- **Weave-Tools** (strukturierte Log-Zeile, `app/services/tools.py`s `_audit`): eine Zeile pro Werkzeugaufruf (`list_collections`/`search`) mit `kind`, `caller` (identity_id/user_id), angefragter Collection und Trefferzahl oder `denied=True` — nie das Bearer-Token, nie Dokumenttext.

Keine dieser Zeilen enthält ein Token; vom Aufrufer gesetzte Werte stehen maskiert (`%r`) darin, damit sich keine Zeile fälschen lässt.

## Verwendung über MCP und REST

Über das Gateway genügt `Authorization: Bearer wti_…`, zum Beispiel mit jedem OpenAI-kompatiblen Client gegen `POST {API}/v1/chat/completions` (`docs/api-referenz.md`).

Ein externes System spricht Weave-Tools identisch zu jedem anderen Aufrufer an — der einzige Unterschied ist der Token selbst:

```
GET  {TOOLS_BASE_URL}/api/v1/tools/collections
POST {TOOLS_BASE_URL}/api/v1/tools/search
Authorization: Bearer wti_<raw-value>
```

oder über MCP (`streamable-HTTP`, `{TOOLS_BASE_URL}/mcp` bzw. der eigene `weave-tools-mcp`-Dienst):

```python
async with streamablehttp_client(f'{TOOLS_MCP_URL}/mcp', headers={'Authorization': f'Bearer {token}'}) as (r, w, _):
    async with ClientSession(r, w) as session:
        await session.initialize()
        await session.call_tool('search', {'query': 'Urlaubsantrag'})
```

Weave-Tools verlangt für REST zusätzlich `X-Tools-Service-Token` (die grobe „darf dieser Aufrufer Weave-Tools überhaupt erreichen"-Tür, siehe `services/tools/README.md`) — für MCP gibt es diese Tür bewusst nicht, dort entscheidet allein der `Authorization`-Header. Mit `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false` entfällt diese Tür auch für REST; dann genügt dort ebenfalls `Authorization: Bearer wti_<raw-value>`.

## Interne Retrieval-Zugangsdaten werden nie herausgegeben

Weder REST noch MCP geben `RETRIEVAL_API_TOKEN` (Weave-Tools' eigenes Credential gegenüber Weave-Retrieval) jemals an einen Aufrufer weiter — externe Systeme erreichen Wissen ausschließlich über Weave-Tools' eigene, scope-geprüfte Endpunkte, nie direkt gegen Weave-Retrieval.

## Dienst-Token-Matrix

Dienste untereinander authentifizieren sich mit statischen Bearer-Tokens:
**ein Token je Aufrufer × Zieldienst**, gültig nur auf den Routen, die dieser
Aufrufer braucht. Kein Wert dient zwei Vertrauenszwecken —
`weave_config.py render`/`check` lehnen denselben Wert für zwei verschiedene
Geheimnisse ab. Prüfung überall mit `hmac.compare_digest`; ist für eine Route
kein zugelassenes Token gesetzt: `503`, sonst bei fehlendem oder falschem Token
`401`. Ein nicht gesetztes Token passt nie. Alte Header und Token-Mehrfachnutzungen
werden nicht mehr angenommen (harter Schnitt).

| Aufrufer → Ziel | Routen | `weave.yaml` | Env beim Aufrufer | Env beim Ziel |
|---|---|---|---|---|
| Runtime → Ingest | `/api/v1/internal/chat-provider`, `…/chat-provider/endpoints`, `/api/v1/internal/bots`, `/api/v1/internal/glossary`, `/api/v1/internal/llm-access` | `CHAT_CONFIG_SERVICE_TOKEN` | `CHAT_CONFIG_SERVICE_TOKEN` | `CHAT_CONFIG_SERVICE_TOKEN` |
| Knowledge → Ingest | Registry, Release-Download, `POST /quality/contradictions`, `/internal/chat-provider`, `/internal/llm-access`, `/internal/retrieval-provider`, `/internal/knowledge-memory` | `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` | `WEAVE_INGEST_API_TOKEN` | `KNOWLEDGE_INGEST_API_TOKEN` |
| API → Ingest | Release-Artefakte (Bilder), `POST /quality/signals`, `POST /internal/technical-identities/introspect` | `WEAVE_API_INGEST_TOKEN` | `INGEST_SERVICE_TOKEN` | `API_INGEST_TOKEN` |
| Retrieval → Ingest | `/internal/retrieval-provider` | `WEAVE_RETRIEVAL_INGEST_TOKEN` | `INGEST_API_TOKEN` | `RETRIEVAL_INGEST_TOKEN` |
| Ingest → Knowledge | `/api/v1/internal/{reindex, reindex/status, documents, stats, memory/status, memory/rebuild}` | `WEAVE_KNOWLEDGE_ADMIN_TOKEN` | `KNOWLEDGE_ADMIN_TOKEN` | `KNOWLEDGE_ADMIN_TOKEN` |
| API → Runtime | jede `/internal/*`-Route außer `/internal/bot-configs` | `RUNTIME_API_TOKEN` | `RUNTIME_API_TOKEN` | `RUNTIME_API_TOKEN` |
| Ingest → Runtime | `/internal/bot-configs` | `WEAVE_INGEST_RUNTIME_TOKEN` | `INGEST_RUNTIME_TOKEN` | `INGEST_RUNTIME_TOKEN` |
| API → Retrieval | `/collections`, `/collections/lookup`, `/releases/{id}/collection`, `/search`, `/passage` | `RETRIEVAL_API_TOKEN` | `RETRIEVAL_API_TOKEN` | `RETRIEVAL_API_TOKEN` |
| Runtime → Retrieval | `/search`, `/collections`, `/collections/lookup`, `/memory` | `WEAVE_RUNTIME_RETRIEVAL_TOKEN` | `RETRIEVAL_API_TOKEN` | `RUNTIME_RETRIEVAL_TOKEN` |
| Tools → Retrieval | `/collections`, `/collections/lookup`, `/search` | `WEAVE_TOOLS_RETRIEVAL_TOKEN` | `RETRIEVAL_API_TOKEN` | `TOOLS_RETRIEVAL_TOKEN` |

Das Ingest→Knowledge-Event-Geheimnis (`WEAVE_KNOWLEDGE_WEBHOOK_SECRET`,
Ingest `PORTAL_KNOWLEDGE_WEBHOOK_SECRET`, Knowledge
`WEAVE_INGEST_WEBHOOK_SECRET`) ist ausschließlich HMAC-Schlüssel für
`X-Weave-Ingest-Signature` und wird nie als Header oder Bearer gesendet.
Die Ingest-Worker erhalten kein Dienst-Token. Introspektions-Tokens
(`INTROSPECTION_SERVICE_TOKEN`, `TOOLS_INTROSPECTION_TOKEN`) und
`TOOLS_API_TOKEN` sind oben bzw. in `services/tools/README.md` beschrieben.
Kurzlebige signierte S2S-Tokens (ADR-0002) sind nicht umgesetzt.

## Änderungsprotokoll

- **v2 (2026-12-16):** `scopes` und `allowed_bots` an der Identität und in der Introspektions-Antwort; Weave-API als zweiter Aufrufer mit seinem bestehenden Token `API_INGEST_TOKEN`; technische Identitäten am Gateway (`/v1`) und an den Dokument-APIs von Weave-Ingest; Weave-Retrieval `POST /api/v1/collections/lookup`; `list_collections` liefert für technische Identitäten genau die freigegebenen Bereiche. Die Antwort ist rein additiv: ein Konsument von v1 ignoriert die neuen Felder. Er beachtet dann aber auch `scopes` nicht — eine Identität ohne `search` gilt erst mit aktualisiertem Weave-Tools als eingeschränkt. Deshalb Weave-Ingest, Weave-Retrieval und Weave-Tools ausrollen, bevor eine Identität ohne `search` angelegt wird.
- **v1:** Suche über Weave-Tools; mTLS (`auth_mode`, `client_cert_fingerprint`) additiv seit Migration 0075.

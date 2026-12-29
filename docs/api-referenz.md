# Weave API-Referenz

Weave besteht aus mehreren Diensten, die jeweils eine eigene HTTP-API anbieten. Diese Referenz beschreibt die Schnittstellen, die für Fachbereiche und Integratoren gedacht sind: das **Chat-Gateway (Weave-API)**, die **Werkzeug-Oberfläche für Agenten (Weave-Tools)** und die **Verwaltung von Wissensbereichen und Dokumenten (Weave-Ingest)**.

Nicht Teil dieser Referenz sind die Administrationsoberflächen (z. B. `/api/v1/auth/admin/*` in Weave-Ingest) sowie die rein internen, dienst-zu-dienst genutzten Endpunkte (`/internal/*`, `/api/v1/internal/*`). Diese existieren, sind aber für den Betrieb der Plattform reserviert, nicht für Integrationen.

## Basis-URLs

Jede Umgebung (Entwicklung, Staging, Produktion) hat eigene Hostnamen. Die folgenden Platzhalter werden in dieser Referenz durchgängig verwendet:

| Dienst | Platzhalter-Basis-URL | Zweck |
|---|---|---|
| Weave-API (Chat-Gateway) | `https://weave.example.com` | Chat, Konversationen, Bot-Liste, OpenAI-kompatibler Zugang |
| Weave-Ingest | `https://ingest.example.com` | Wissensbereiche anlegen/pflegen, Dokumente hochladen und freigeben, Bots (Fachseite) |
| Weave-Tools | `https://tools.example.com` (REST) bzw. eigener Host/Port für MCP (z. B. `https://tools.example.com:8008`) | Suche und Collection-Liste für Agenten (MCP oder REST) |

In einer lokalen Docker-Compose-Umgebung (`deploy/docker-compose.weave.yml`) laufen die Dienste standardmäßig auf `localhost` mit den Ports `8004` (Weave-API), `8000` (Weave-Ingest) und `8008` (Weave-Tools MCP). Die REST-Oberfläche von Weave-Tools hat dort keinen Host-Port und ist nur innerhalb des Compose-Netzes erreichbar (`http://weave-tools-backend:8000`). In einer echten Bereitstellung fragen Sie Ihren Plattformbetreiber nach den tatsächlichen Hostnamen.

Alle Antworten sind JSON, sofern nicht anders angegeben (Streaming-Endpunkte liefern `text/event-stream`).

## Swagger UI / OpenAPI

Weave-Ingest und Weave-API liefern ihre Schnittstellen interaktiv aus — direkt im Browser ausprobierbar:

| Dienst | Swagger UI | ReDoc | OpenAPI-Schema |
|---|---|---|---|
| Weave-Ingest | `https://ingest.example.com/docs` | `/redoc` | `/openapi.json` |
| Weave-API | `https://weave.example.com/docs` | `/redoc` | `/openapi.json` |

Lokal (Compose): `http://localhost:8000/docs` (Ingest) und `http://localhost:8004/docs` (API). Im Kubernetes-Cluster sind beide Dienste nur erreichbar, wenn `ingress.ingestBackend` bzw. `ingress.api` eingeschaltet ist; zum Ausprobieren genügt `kubectl port-forward svc/<release>-ingest-backend 8000:8000`. Ohne eigene `paths` veröffentlicht der Ingress von Weave-API nur `/v1` und `/health`, der von Weave-Ingest nur die öffentlichen `/api/v1/…`-Pfade; für `/docs` und `/openapi.json` also ebenfalls `port-forward` verwenden.

Die Swagger UI dient vor allem als vollständige, stets aktuelle Routen- und Schema-Übersicht. Ein **Authorize**-Knopf fehlt bisher (die Dienste deklarieren kein Security-Schema im OpenAPI-Dokument); geschützte Endpunkte ruft man daher mit `curl` bzw. einem HTTP-Client und `Authorization: Bearer <Token>` auf (siehe [Authentifizierung](#authentifizierung)). Ein- und ausschalten lässt sich die Dokumentation mit `API_DOCS_ENABLED` in `weave.yaml` (gilt für beide Dienste, Vorgabe `false`, auch in den Werten des Helm-Charts). Bei `false` antworten `/docs`, `/redoc` und `/openapi.json` mit `404`. Das verbirgt nur die Routenliste; die Authentifizierung der Endpunkte selbst bleibt unverändert.

Das Schema von Weave-API beschreibt die Such-API vollständig mit Grenzen und Aufzählungstypen (`classification`, `mode`, `degraded`), es eignet sich also zum Erzeugen typisierter Clients. Eingecheckt ist nur das Schema von Weave-Ingest (`contracts/openapi.json`).

## Was geht per API

| Ich möchte … | Dienst | Endpunkt |
|---|---|---|
| Mit einem Bot chatten (einmalig oder gestreamt) | Weave-API | `POST /v1/chat`, `POST /v1/chat/stream` |
| Über einen OpenAI-kompatiblen Client chatten | Weave-API | `GET /v1/models`, `POST /v1/chat/completions` |
| Verfügbare Bots auflisten / Details ansehen | Weave-API | `GET /v1/bots`, `GET /v1/bots/{bot_id}` |
| Wissensbereiche sehen, die ich lesen darf | Weave-API | `GET /v1/collections` |
| In meinen lesbaren Wissensbereichen suchen (Treffer statt Bot-Antwort) | Weave-API | `POST /v1/search` |
| Treffer einer eigenen Suche bewerten | Weave-API | `PUT /v1/search/{request_id}/feedback` |
| Sehen, wie gut die Suche in meinen Wissensbereichen funktioniert | Weave-API | `GET /v1/search/statistics` |
| Prüfen, ob die Suche bereit ist (ohne Anmeldung) | Weave-API | `GET /health?deep=1` |
| Eigene Konversationen einsehen/löschen | Weave-API | `GET /v1/conversations`, `DELETE /v1/conversations/{id}` |
| Eine Bot-Antwort bewerten | Weave-API | `PUT`/`DELETE /v1/messages/{message_id}/feedback` |
| Eigenes Profil / UI-Sprache lesen und setzen | Weave-API | `GET /v1/me`, `PUT /v1/me/locale` |
| Eigene API-Tokens erstellen, auflisten, widerrufen | Weave-API | `GET/POST /v1/me/tokens`, `DELETE /v1/me/tokens/{id}` |
| Farben, Logo und Lade-Animation der Instanz lesen (ohne Anmeldung) | Weave-API | `GET /v1/branding`, `GET /v1/branding/assets/{kind}` |
| Als Agent/Skript in meinem eigenen Scope suchen | Weave-Tools | MCP `search`, `POST /api/v1/tools/search` |
| Als Agent/Skript meine lesbaren Collections auflisten | Weave-Tools | MCP `list_collections`, `GET /api/v1/tools/collections` |
| Einen Wissensbereich anlegen, pflegen, freigeben, löschen | Weave-Ingest | `POST/GET/PATCH/DELETE /api/v1/collections` |
| Festlegen, ob ein Dokument Kunden gesagt werden darf | Weave-Ingest | `PUT /api/v1/portal/documents/{job_id}/classification` |
| Die Tags eines Dokuments setzen / die Tags eines Bereichs auflisten | Weave-Ingest | `PUT /api/v1/portal/documents/{job_id}/tags`, `GET /api/v1/portal/collections/{id}/tags` |
| Dokumente in einen Wissensbereich hochladen und verarbeiten | Weave-Ingest | `POST /api/v1/collections/{id}/upload`, `POST /api/v1/collections/{id}/start` |
| Den Status eines hochgeladenen Dokuments prüfen | Weave-Ingest | `GET /api/v1/jobs/{id}` |
| Dokumente auflisten, z. B. nach Tag | Weave-Ingest | `GET /api/v1/jobs?tag=…` |
| Prüfen, ob ein freigegebenes Dokument im Wissensindex ist | Weave-Ingest | `GET /api/v1/portal/indexing-status?job_id=…` |
| Ein geprüftes Dokument in den Wissensindex freigeben | Weave-Ingest | `POST /api/v1/portal/documents/{id}/release` |
| Ein Dokument (ggf. inkl. Rückzug aus dem Index) löschen | Weave-Ingest | `DELETE /api/v1/jobs/{id}?withdraw=true` |
| Eigene Bots pflegen (Inhalt, Freigaben) | Weave-Ingest | `GET /api/v1/bots`, `PATCH /api/v1/bots/{id}` |
| Ein persönliches API-Token verwalten | Weave-Ingest | `GET/POST /api/v1/auth/tokens`, `DELETE /api/v1/auth/tokens/{id}` |

> **Hinweis:** Ein Bot beantwortet eine Frage immer nur aus den Wissensbereichen, die **sowohl** dem Bot zugeordnet **als auch** von der fragenden Person selbst lesbar sind. Eine Bot-Freigabe verleiht kein Leserecht auf einen Wissensbereich — sie schränkt nur ein, nie umgekehrt (siehe `docs/adr/0008-besitz-freigaben-metadaten.md` und `contracts/internal-chat.md`).

---

## Authentifizierung

### Technische Identitäten: ein Token für alle drei Dienste

Eine **technische Identität** (`wti_…`) ist das Zugangsrecht einer Integration (Dialogsystem, n8n, Fachanwendung), unabhängig von einer Person. Eine Administration legt sie in Weave-Ingest an und gibt ihr Scopes, Wissensbereiche und Bots; das Token wird nur einmal angezeigt. Es gibt keine Selbstbedienung, Integratoren bekommen es von ihrem Weave-Betreiber. Überall genügt derselbe Header:

```
Authorization: Bearer wti_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

| Scope | Dienst | Endpunkte |
|---|---|---|
| `search` (Vorgabe) | Weave-Tools | MCP `search`, `list_collections`; REST `/api/v1/tools/*` |
| | Weave-API | `GET /v1/collections`, `POST /v1/search`, `PUT /v1/search/{request_id}/feedback` |
| `chat` | Weave-API | `GET /v1/bots`, `GET /v1/bots/{bot_id}`, `GET /v1/models`; `POST /v1/chat`, `/v1/chat/stream`, `/v1/chat/completions`; `GET`/`DELETE /v1/conversations` und `/v1/conversations/{id}`; `PUT`/`DELETE /v1/messages/{id}/feedback` |
| `documents:read` oder `documents:write` | Weave-Ingest | `GET /api/v1/collections`, `/api/v1/collections/{id}`, `/api/v1/jobs/{id}`, `/api/v1/portal/indexing-status` |
| `documents:read` | Weave-Ingest | `GET /api/v1/jobs`, `/api/v1/jobs/{id}/versions`, `…/download`, `…/preview`; `GET /api/v1/portal/documents`, `/api/v1/portal/documents/{job_id}`; `GET /api/v1/portal/releases/{release_id}/download` und `…/artifacts/{filename}` |
| `documents:write` | Weave-Ingest | `POST /api/v1/collections/{id}/upload`; `POST /api/v1/portal/documents/{job_id}/reindex`, `/api/v1/portal/collections/{id}/reindex` |

`GET /v1/me` geht ohne Scope und zeigt die eigenen Rechte und Einstellungen. Alles andere antwortet `403`, insbesondere Token- und Benutzerverwaltung, das Freigeben, Ändern, Einstufen, Taggen und Löschen von Dokumenten, die Tag-Liste eines Bereichs, `/v1/search/statistics` und `/v1/sources/passage`.

- **Wissensbereiche:** nur die zugeordneten, sonst nichts — auch keine öffentlichen. Bereiche „Nur im Chat“ bleiben immer gesperrt, Dokumente ohne Wissensbereich ebenso.
- **Bots:** nur die zugeordneten, auch wenn ein anderer Bot für alle Personen freigegeben ist.
- **Widerruf:** wirkt in Weave-Ingest sofort, in Weave-API und Weave-Tools nach spätestens `TECHNICAL_IDENTITY_CACHE_SECONDS` (Vorgabe 45 Sekunden).
- **Client-Zertifikate:** Anbindungen mit mTLS gelten nur am MCP-Server; Weave-API, Weave-Ingest und die REST-Oberfläche von Weave-Tools antworten ihnen `401`.

### Weave-API (Chat-Gateway)

Drei Zugangswege, die alle zur selben Prüfung führen — neben den beiden folgenden die [technische Identität](#technische-identitäten-ein-token-für-alle-drei-dienste), empfohlen für Integrationen ohne Person:

1. **Personal-API-Token (für Skripte und Werkzeuge einer Person).** Jede angemeldete Person erstellt ihre Tokens selbst: in Weave-Chat über **API-Zugang** im Menü unten links, oder per API mit `POST /v1/me/tokens` (siehe unten) — sofern der Betreiber das mit `api.SELF_SERVICE_API_TOKENS_ENABLED: true` freigeschaltet hat (Default: aus). Ein Token hat genau die Rechte seiner Person. Betreiber können zusätzlich per Verwaltungs-CLI Tokens ausstellen (`python -m app.cli create-token --username alice [--expires-days 30]`).

   Das rohe Token wird genau einmal angezeigt (nur `sha256(token)` wird gespeichert) und muss danach in jedem Request im Header mitgeschickt werden:

   ```
   Authorization: Bearer <token>
   ```

2. **Browser-Session (für Menschen in einer eigenen Chat-Oberfläche).** Nur nutzbar, wenn der Betreiber eine Browser-Anmeldung konfiguriert hat: OIDC (`GET /v1/auth/oidc/login` → Provider-Login → `GET /v1/auth/oidc/callback`) oder die Anmeldung über Weave-Ingest (`GET /v1/auth/ingest/login` → `GET /v1/auth/ingest/callback`). Beide setzen ein httpOnly-Session-Cookie `weave_api_session` (unter HTTPS `__Host-weave_api_session`); ohne konfigurierte Anmeldung antworten alle Routen unter `/v1/auth` mit `404`. Für eine eigene, auf einer anderen Domain laufende UI gibt es einen Cross-Origin-Übergabemechanismus (`return_to` + `POST /v1/auth/session/exchange`). Für serverseitige Integrationen ist ein Bearer-Token der richtige Weg.

> **Zugriff nur mit Freigabe:** Personen ohne Admin-Rolle brauchen mindestens eine **explizite** Freigabe (persönlich oder über eine Gruppe, beliebige Rolle) auf einen Wissensbereich. Ein öffentlicher Wissensbereich allein reicht nicht. Ohne Freigabe antwortet jede angemeldete Route mit `403` und `{"detail": "No knowledge space access"}` — für die Browser-Session ebenso wie für ein Personal-API-Token. Auch Weave-Tools/MCP behandelt ein solches Token als ungültig. Die Prüfung läuft bei jeder Anfrage: Eine neu erteilte Freigabe wirkt, sobald Weave-Retrieval sie übernommen hat. Im Portal (Weave-Ingest) gilt dieselbe Regel für die Browser-Session und für persönliche `pd_`-Tokens; ohne Freigabe lässt sich dort auch kein `pd_`-Token erzeugen und kein eigener Wissensbereich anlegen.

> **Wichtig:** Ein Bearer-Token hat auf jeder Route Vorrang vor einem Session-Cookie. Fehlt der `Authorization`-Header oder ist er nicht `Bearer …`-förmig, wird stattdessen das Session-Cookie geprüft.

> **Technische Identitäten** fallen nicht unter diese Regel: ihre Rechte sind allein die zugeordneten Scopes, Wissensbereiche und Bots. Ohne Wissensbereich antworten Suche und Liste leer statt mit `403`.

### Weave-Ingest

Auch hier zwei Zugangswege für Personen, beide über denselben `Authorization`-Header bzw. ein Session-Cookie (`weave_ingest_session`, unter HTTPS `__Host-weave_ingest_session`) geprüft; für Integrationen zusätzlich die [technische Identität](#technische-identitäten-ein-token-für-alle-drei-dienste) mit den Scopes `documents:*`:

1. **Anmelden:** `POST /api/v1/auth/login` mit `{ "identifier": "<Benutzername oder E-Mail>", "password": "…" }` (oder ein konfigurierter SSO/OIDC-Anbieter, `GET /api/v1/auth/oidc/{slug}/authorize`). Erfolgreiche Anmeldung setzt das Session-Cookie.
2. **Persönliches API-Token erzeugen** (nur mit einer Browser-Session möglich, siehe unten): `POST /api/v1/auth/tokens`. Das Token beginnt mit `pd_` und wird ebenfalls nur einmal in der Antwort ausgegeben. Für alle weiteren Aufrufe:

   ```
   Authorization: Bearer pd_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

> **Wichtig:** `POST /api/v1/auth/tokens`, `GET /api/v1/auth/tokens` und `DELETE /api/v1/auth/tokens/{token_id}` lehnen einen Aufruf mit `Authorization: Bearer …` ab (`403`, „API tokens cannot manage tokens; use a browser session“). Ein gestohlenes Token darf sich nicht selbst verlängern oder andere Tokens löschen — die Token-Verwaltung braucht also immer eine eingeloggte Browser-Session (Cookie), niemals ein bestehendes Bearer-Token.

Ein Bearer-Request braucht keinen `Origin`-Header (die CSRF-Prüfung greift nur bei einem Session-Cookie).

### Weave-Tools

Die REST-Oberfläche verlangt **zwei** unabhängige Header gleichzeitig:

| Header | Bedeutung |
|---|---|
| `X-Tools-Service-Token: <TOOLS_API_TOKEN>` | Deployment-weites Secret: „darf dieser Aufrufer Weave-Tools überhaupt erreichen“ (z. B. ein n8n-HTTP-Node-Credential) |
| `Authorization: Bearer <token>` | Wessen Leserechte gelten für diesen Aufruf |

Der MCP-Server (`/mcp`) verlangt **nur** den `Authorization`-Header — es gibt dort kein `X-Tools-Service-Token`. Hat der Betreiber `tools.TOOLS_REST_REQUIRE_SERVICE_TOKEN: false` gesetzt (Vorgabe `true`), entfällt das `X-Tools-Service-Token` auch an der REST-Oberfläche; dann genügt dort ebenfalls `Authorization: Bearer …`.

Für `Authorization` akzeptiert Weave-Tools drei Arten von Tokens, rein an ihrer Form unterschieden:

| Token-Form | Herkunft | Beispiel |
|---|---|---|
| Persönliches Weave-API-Token | selbst erstellt (`POST /v1/me/tokens` bzw. **API-Zugang** im Weave-Chat) oder per Weave-API-CLI (`app.cli create-token`) | ein undurchsichtiger String ohne Punkt |
| Delegations-Token | von Weave-Runtime kurzlebig ausgestellt, wenn ein Bot/Agentenfluss im Auftrag einer Person handelt | enthält genau einen Punkt (`payload.signatur`) |
| Technische Identität | von einer Administration in Weave-Ingest angelegt (`/api/v1/auth/admin/technical-identities`, nicht Teil dieser Integrator-Referenz), Scope `search` nötig | beginnt mit `wti_` |

Zusätzlich nimmt Weave-Tools ein OAuth-Zugriffstoken des Identitätsanbieters an (JWT, genau zwei Punkte), wenn der Betreiber MCP-OAuth eingerichtet hat (`tools.MCP_OAUTH_ISSUER`); es gilt mit den Rechten der zugehörigen Weave-Person. Einrichtung siehe [`integrations/vscode-mcp-sso.md`](integrations/vscode-mcp-sso.md).

> **Wichtig:** Egal welche Token-Art: Ein `collection`-Parameter bei `search` engt die Suche nur **innerhalb** der bereits zustehenden Rechte ein. Eine Collection außerhalb der eigenen Rechte liefert ein leeres Ergebnis — nie einen Fehler und nie einen Hinweis darauf, dass sie existiert.

---

## Weave-API — Chat-Gateway

Alle folgenden Endpunkte liegen unter der Basis-URL von Weave-API und verlangen einen gültigen Bearer-Token bzw. eine Session (siehe oben). Jeder Endpunkt ist zusätzlich pro Nutzer rate-limitiert (siehe „Fehlercodes & Rate-Limits“). Ausnahmen sind das öffentliche Erscheinungsbild und `GET /health` (siehe „Erscheinungsbild (öffentlich)“ und „Zustand (öffentlich)“ am Ende dieses Abschnitts).

### Eigenes Profil

#### `GET /v1/me`

Liefert Benutzername, UI-Sprachpräferenz, die Adresse des Web-Chats (`chat_url`, aus `api.CHAT_PUBLIC_URL`; `null`, wenn nicht konfiguriert) und `api_tokens_enabled` (ob `/v1/me/tokens` freigeschaltet ist). Eine Unterhaltung öffnet sich im Web-Chat unter `<chat_url>/?conversation=<id>`.

**curl**

```bash
curl -s https://weave.example.com/v1/me \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

**Python**

```python
import requests

resp = requests.get(
    "https://weave.example.com/v1/me",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
)
resp.raise_for_status()
print(resp.json())
```

**Antwort (Beispiel)**

```json
{ "username": "alice", "locale": "de", "chat_url": "https://chat.example.com", "api_tokens_enabled": false }
```

Mit einer technischen Identität liefert derselbe Endpunkt stattdessen deren Rechte und Einstellungen — der schnellste Test, ob ein `wti_`-Token richtig eingerichtet ist:

```json
{
  "username": "cognigy-prod",
  "name": "cognigy-prod",
  "kind": "technical",
  "scopes": ["search", "chat"],
  "allowed_collections": ["vertragsvorlagen"],
  "allowed_bots": ["legal-support"],
  "search_defaults": { "final_k": 3, "rerank": false, "timeout_ms": 800, "filters": { "max_classification": "public" } },
  "rate_limit_per_minute": 600,
  "log_search_questions": false
}
```

| Feld | Bedeutung |
|---|---|
| `search_defaults` | Voreinstellungen für `POST /v1/search` in der Form der Anfrage, `{}` ohne; siehe [Voreinstellungen je technischer Identität](#voreinstellungen-je-technischer-identität) |
| `rate_limit_per_minute` | das Limit, das gilt: das eigene oder das allgemeine |
| `log_search_questions` | ob Fragen ohne Treffer maskiert für 30 Tage gespeichert werden |

#### `PUT /v1/me/locale`

Setzt (oder löscht mit `null`) die eigene UI-Sprache.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `locale` | `"de"` \| `"en"` \| `null` | ja | neue Präferenz, `null` löscht sie |

```bash
curl -s -X PUT https://weave.example.com/v1/me/locale \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"locale": "en"}'
```

> **Hinweis:** Ist der Aufrufer über Weave-Ingest föderiert angemeldet, wird der Wert zuerst dort geschrieben; ist Weave-Ingest nicht erreichbar, antwortet dieser Endpunkt mit `503` und ändert nichts lokal (kein Auseinanderlaufen der beiden Systeme).

### Eigene API-Tokens

#### `GET /v1/me/tokens` / `POST /v1/me/tokens` / `DELETE /v1/me/tokens/{id}`

Persönliche API-Tokens selbst verwalten. Nur mit `api.SELF_SERVICE_API_TOKENS_ENABLED: true` (Default: aus, dann `403` und kein **API-Zugang**-Knopf im Chat; bereits ausgestellte Tokens bleiben gültig). Die Antwort auf `POST` (`201`) enthält das Token im Feld `token` — nur dieses eine Mal; `GET` listet danach unter `items` nur Bezeichnung und Daten. `DELETE` antwortet `204`, ein fremdes oder unbekanntes Token `404`.

| Feld (`POST`) | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `label` | `string`, 1–100 Zeichen | ja | Bezeichnung, z. B. „n8n Vertrieb“ |
| `expires_in_days` | `int` (1–3650) \| `null` | nein | Laufzeit, Default 90 Tage; `null` = unbegrenzt |

**Antwort (`POST`, Beispiel)**

```json
{ "id": "5d1c…", "label": "n8n Vertrieb", "created_at": "2026-09-27T08:00:00Z", "expires_at": "2026-12-26T08:00:00Z", "last_used_at": null, "token": "<nur jetzt sichtbar>" }
```

> **Wichtig:** Diese drei Endpunkte verlangen eine angemeldete Sitzung (Session-Cookie). Mit `Authorization: Bearer …` antworten sie mit `403` — ein gestohlenes Token kann sich so weder selbst ersetzen noch andere Tokens widerrufen. Höchstens 20 Tokens pro Person (`409` darüber).

### Bots

#### `GET /v1/bots`

Listet die Bots, die der Aufrufer nutzen darf: öffentliche Bots, Bots, die für eines seiner Teams oder für ihn persönlich freigegeben sind, und für Administratoren alle. Die Prüfung ist dieselbe wie beim Chat — ein hier gelisteter Bot antwortet nie mit `403`.

```bash
curl -s https://weave.example.com/v1/bots \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

```python
resp = requests.get(
    "https://weave.example.com/v1/bots",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
)
print(resp.json())
```

**Antwort (Beispiel, gekürzt)**

```json
[
  {
    "id": "legal-support",
    "name": "Rechtsberatung intern",
    "description": "Beantwortet Fragen zu internen Richtlinien.",
    "retrieval": { "enabled": true },
    "kind": "llm",
    "teams": ["9b2d6c1e-4f7a-4c33-9e21-0a5b7d8c1f42"],
    "public": false,
    "collections": ["vertragsvorlagen"]
  }
]
```

`teams` enthält Weave-Ingest-Team-IDs, keine Teamnamen.

#### `GET /v1/bots/{bot_id}`

Liefert einen Bot, den der Aufrufer nutzen darf. Admins bekommen die vollständige Konfiguration, alle anderen dieselbe Kurzform wie in der Liste oben.

```bash
curl -s https://weave.example.com/v1/bots/legal-support \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

> **Hinweis:** Nur für Admins enthält die Antwort auch `system_prompt`, die Modelleinstellungen, die n8n-Anbindung und die Freigaben; Bot-Nutzer sehen davon nichts. Ein Bot, den der Aufrufer nicht nutzen darf, liefert `404` — nicht unterscheidbar von einem Bot, den es nicht gibt. Ein hinterlegtes Webhook-Secret (bei n8n-Bots) wird nie im Klartext ausgeliefert.

### Wissensbereiche

#### `GET /v1/collections`

Mit einer technischen Identität: genau die ihr zugeordneten Wissensbereiche, soweit es sie gibt.

Die Wissensbereiche, die der Aufrufer über seine Team-Zugehörigkeit und ggf. persönliche Freigaben lesen darf. Kein Body, keine Parameter — die Team-Zugehörigkeit kommt ausschließlich aus dem eigenen Zugangsdaten des Aufrufers, nie aus einem Query-Parameter.

```bash
curl -s https://weave.example.com/v1/collections \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

**Antwort (Beispiel)**

```json
[
  { "slug": "vertragsvorlagen", "name": "Vertragsvorlagen", "description": "…", "public": false }
]
```

#### `POST /v1/search`

Hybride Suche über die Wissensbereiche, die der Aufrufer lesen darf — für Clients, die Treffer statt einer Bot-Antwort wollen. Die Antwort hat mehr Felder als die von `POST /api/v1/tools/search` (Weave-Tools); gemeinsame Felder heißen gleich. Die Rechte kommen ausschließlich aus den eigenen Zugangsdaten: Kein Parameter erweitert sie, und ein Wissensbereich außerhalb davon bringt keine Treffer und keinen Fehler.

> **Geändert für bestehende Aufrufer:** Ohne `filters.valid_at` durchsucht Weave nur Dokumente, die heute gültig sind. Abgelaufene und noch nicht gültige Dokumente sind keine Treffer mehr. Das ist die einzige Änderung für Anfragen ohne die neuen Felder; `"filters": {"valid_at": null}` schaltet die Prüfung ab. Dokumente ohne Gültigkeitszeitraum sind immer gültig. Chat, Agenten und Weave-Tools prüfen die Gültigkeit nicht.

**Anfrage.** Nur `query` ist Pflicht.

| Feld | Typ und Grenzen | Default | Bedeutung | Beispiel |
|---|---|---|---|---|
| `query` | `string`, 1–2000 Zeichen | — | Suchtext | `"query": "Kündigungsfrist"` |
| `collection` | `string` | alle lesbaren | genau ein Wissensbereich | `"collection": "hr"` |
| `collections` | `list[string]`, höchstens 100 | alle lesbaren | mehrere Wissensbereiche; nicht zusammen mit `collection`. Eine leere Liste bringt keine Treffer | `"collections": ["hr", "vertragsvorlagen"]` |
| `filters` | Objekt | `valid_at` = heute | fachliche Eingrenzung, siehe unten | `"filters": {"tags": ["hr"]}` |
| `top_k` | `int`, 1–50 | Dienst-Default (ab Werk 20) | Kandidaten je Suchweg, vor dem Reranking | `"top_k": 10` |
| `final_k` | `int`, 1–50 | Dienst-Default (ab Werk 5), höchstens `top_k` | Zahl der Treffer; nicht größer als ein mitgeschicktes `top_k`. Ohne `top_k` steigt die Kandidatenzahl auf mindestens `final_k` | `"final_k": 3` |
| `rerank` | `bool` | `true` | `false` überspringt das Reranking: schneller, Treffer in RRF-Reihenfolge, `scores.rerank` ist `null` | `"rerank": false` |
| `min_score` | `float`, 0–1 | keine Schwelle | nur Treffer, deren Score mindestens so hoch ist. Ein Treffer ohne diesen Score fällt weg | `"min_score": 0.3` |
| `score_basis` | `"rerank"`, `"rrf"` | `"rerank"` | der Score, auf den sich `min_score` bezieht | `"score_basis": "rrf"` |
| `mode` | `"hybrid"`, `"semantic"`, `"lexical"` | `"hybrid"` | nach Bedeutung und Wörtern, nur nach Bedeutung oder nur nach Wörtern suchen | `"mode": "lexical"` |
| `semantic_weight` | `float`, 0–1 | zentrale Gewichte | Anteil der Bedeutung, der Rest entfällt auf die Wörter; nur mit `mode: "hybrid"` | `"semantic_weight": 0.7` |
| `language` | `"de"`, `"en"` | keine | Sprache der Frage, nicht der Dokumente: Der Volltext findet dann auch andere Wortformen und übergeht Stoppwörter | `"language": "de"` |
| `query_rewrite` | `bool` | `false` | umgangssprachliche oder per Spracherkennung erfasste Frage vor der Suche von einem LLM umformulieren lassen | `"query_rewrite": true` |
| `dedupe` | `"document"`, `"none"` | `"none"` | `"document"`: höchstens ein Treffer je Dokument, der beste | `"dedupe": "document"` |
| `max_chars_per_hit` | `int`, 50–10000 | ungekürzt | kürzt `text` zwischen zwei Wörtern | `"max_chars_per_hit": 400` |
| `snippet` | `bool` | `false` | statt des Textanfangs die Stelle, die am besten zur Frage passt; ohne `max_chars_per_hit` höchstens 300 Zeichen | `"snippet": true` |
| `timeout_ms` | `int`, 100–10000 | kein Limit | Zeitbudget: Danach kommt, was bis dahin gefunden ist | `"timeout_ms": 800` |

**`filters`.** Alle Felder sind optional, mehrere gelten gemeinsam.

| Feld | Typ und Grenzen | Bedeutung | Beispiel |
|---|---|---|---|
| `tags` | `list[string]`, höchstens 100 | mindestens einer der Tags, genau wie in `source.tags` (Groß- und Kleinschreibung zählen; Tags aus Upload, Portal und Editor speichert Weave klein, Tags aus dem Tag-Pfad einer API-Quelle in ihrer Schreibweise). Leere Liste = kein Filter | `"tags": ["hr", "vertrieb"]` |
| `document_type` | `string`, höchstens 255 Zeichen | genau dieser Wert, wie ihn `source.document_type` zeigt. Dokumente ohne Angabe fallen weg | `"document_type": "vorlage"` |
| `language` | `string`, höchstens 255 Zeichen | Sprache des Dokuments, genau wie in `source.language`. Dokumente ohne Angabe fallen weg | `"language": "de"` |
| `source` | `string`, höchstens 2000 Zeichen | genauer Dateiname, wie ihn `source.document` zeigt, oder die Adresse im Frontmatter-Schlüssel `source`. Groß- und Kleinschreibung zählen | `"source": "Vertragsvorlage.pdf"` |
| `document_ids` | `list[string]`, höchstens 100 | `source.document_id` früherer Treffer. Leere Liste = keine Treffer | `"document_ids": ["b4b997e4-f2e6-4944-9943-78de9dce77ae"]` |
| `max_classification` | `"public"`, `"internal"`, `"confidential"` | nur Treffer bis zu dieser Einstufung | `"max_classification": "public"` |
| `valid_at` | Datum `JJJJ-MM-TT` \| `null`, Default heute (UTC) | nur Dokumente, die irgendwann an diesem Tag gültig sind; `null` = keine Prüfung (`"filters": null` schaltet sie nicht ab). Eine Uhrzeit ergibt `422` | `"valid_at": "2027-01-01"` |

> **`public` heißt „darf Kunden gesagt werden“.** Das hat nichts mit der Sichtbarkeit `public` eines Wissensbereichs zu tun, die allen Beschäftigten das Lesen erlaubt. **Jeder bestehende Wissensbereich beginnt als `internal`.** Eine Suche mit `max_classification: "public"` findet deshalb nichts, bis Besitzer Bereiche oder Dokumente freigeben (siehe [Einstufung eines Dokuments](#put-apiv1portaldocumentsjob_idclassification)).

**Was zusammenwirkt**

- **Reihenfolge:** Suchwege zusammenführen, Reranking, `min_score`, `dedupe`, `final_k`, Text kürzen. Mit `dedupe` oder `min_score` können weniger als `final_k` Treffer übrig bleiben; dann `top_k` erhöhen.
- **`min_score`** mit `score_basis: "rerank"` (Vorgabe) braucht einen Reranker. Fällt er aus, fehlt er oder reicht die Zeit nicht für ihn, kommen keine Treffer statt unbewerteter; `trace.degraded` nennt den Grund. RRF-Werte ergeben sich aus dem Rang und sind klein (höchstens etwa 0,033). Eine Schwelle wie 0,3 passt nur zu `"rerank"`, und RRF-Werte lassen sich zwischen verschiedenen `mode` und Gewichten nicht vergleichen.
- **`mode: "lexical"`** verlangt jedes Wort der Frage im selben Abschnitt. Das passt zu Kennungen, Tarifnamen und Paragrafen, nicht zu ganzen Sätzen. `mode: "semantic"` antwortet aus dem Volltext, wenn die Bedeutungssuche ausfällt; `trace.degraded` zeigt es an.
- **`language`**: Auch damit muss jedes Wort vorkommen, das kein Stoppwort ist. Passen mehr als 1000 Abschnitte, bewertet der Volltext nur 1000 davon; unter denen, die kein Wort genau so enthalten, entscheidet dann das Alter. Sehr häufige Wörter kosten Zeit: Mit einem knappen `timeout_ms` fehlt dann der Volltext (`semantic_only`).
- **`query_rewrite`** schickt die Frage samt Personendaten darin an das zentrale LLM, und nur, wenn jeder durchsuchte Wissensbereich es nutzen darf. Es dauert bis zu 5 Sekunden, mit `timeout_ms` höchstens die Hälfte der restlichen Zeit; bleiben weniger als etwa 900 ms, unterbleibt es. Ist es nicht erlaubt oder scheitert es, sucht Weave mit der Frage selbst. `trace.query_rewritten` sagt, was geschehen ist, nennt aber keinen Grund.
- **`timeout_ms`** zählt ab Eingang der Anfrage. Davon sind rund 50 ms für Transport und Antwort reserviert, und der Reranker wird nur gefragt, wenn noch mindestens 100 ms übrig sind. Rechnen Sie mit bis zu 50 ms mehr und der Netzlaufzeit. Die Prüfung der Zugangsdaten kommt zuerst und lässt sich nicht abkürzen: Sie dauert normalerweise Millisekunden, bei langsamem Weave-Ingest für eine technische Identität bis zu 2 Sekunden, für Personen bis zu 10.
- **Dieselbe Suche innerhalb von 5 Sekunden** kann Weave aus dem Speicher beantworten (`trace.cached`). Ein neues, ersetztes oder zurückgezogenes Dokument, ein geändertes Recht oder eine geänderte Einstellung beendet das sofort. Nur ein Dokument, das gerade erst einen Filter erfüllt, etwa nach einer neuen Einstufung, kann bis zu 5 Sekunden fehlen. Der Aufruf zählt trotzdem zum Rate-Limit.

```bash
curl -s -X POST https://weave.example.com/v1/search \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "Kündigungsfrist", "top_k": 20, "final_k": 5}'

# Nur Vorlagen aus zwei Bereichen, die am 1. Januar 2027 gelten
curl -s -X POST https://weave.example.com/v1/search \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "Kündigungsfrist", "collections": ["vertragsvorlagen", "hr"], "min_score": 0.3,
       "filters": {"document_type": "vorlage", "valid_at": "2027-01-01"}}'
```

**Antwort (Beispiel)**

```json
{
  "api_version": 2,
  "query": "Kündigungsfrist",
  "results": [
    {
      "rank": 1,
      "text": "Die ordentliche Kündigungsfrist beträgt …",
      "text_truncated": false,
      "scores": { "vector": 0.71, "fulltext": 0.12, "rrf": 0.031, "rerank": 0.92 },
      "source": {
        "document": "Arbeitsvertrag", "document_id": "b4b997e4-f2e6-4944-9943-78de9dce77ae", "chunk_id": 4711,
        "citation_id": "0b6f3f0e-6a1d-4c51-9d3e-2f1f5a7c9e11:9f2c1d7ab0e4563c", "page": "3", "collection": "vertragsvorlagen",
        "source_url": "https://wiki.example.com/x/Arbeitsvertrag",
        "section_url": "https://wiki.example.com/x/Arbeitsvertrag#:~:text=Die%20ordentliche%20K%C3%BCndigungsfrist%20betr%C3%A4gt",
        "heading_path": ["Arbeitsvertrag", "§ 8 Kündigung"], "document_version": 2, "page_start": 3, "page_end": 3,
        "chunk_index": 17, "title": "Vorlage Arbeitsvertrag", "language": "de", "document_type": "vorlage",
        "tags": ["hr"], "source_kind": "confluence", "uploaded_at": "2026-03-02T09:14:00Z", "fetched_at": null,
        "legal_status": null, "quality_grade": "A", "space": "HR", "confluence_path": ["Personal", "Vorlagen"],
        "classification": "internal", "review_state": "approved", "last_reviewed_at": "2026-12-01T08:30:00Z",
        "review_due_at": "2027-06-01T00:00:00Z", "valid_from": "2026-01-01T00:00:00Z", "valid_until": null,
        "document_status": "freigegeben", "answer_hint": "Die Frist beträgt vier Wochen zum Monatsende."
      }
    }
  ],
  "trace": {
    "request_id": "5f0c6a5e0d5c4b0f9a53c1f0e7b1d2a4", "top_k": 20, "final_k": 5,
    "vector_candidates": 20, "fulltext_candidates": 8, "fused": 24, "reranked": 20, "returned": 1,
    "rerank_error": false, "embedding_error": false, "degraded": null, "query_rewritten": null,
    "filtered_below_min_score": null, "deduplicated": null,
    "indexed_at": "2026-12-16T21:05:12Z", "index_version": "3c9d0f7a1be24586", "cached": false,
    "timings_ms": { "embed": 12.3, "vector_search": 8.1, "fulltext_search": 3.4, "fuse": 0.2, "rerank": 95.0, "total": 141.7 }
  }
}
```

`api_version` ist immer `2`. `query` ist die eigene Frage, auch nach `query_rewrite`. Neue Felder können hinzukommen; unbekannte bitte ignorieren.

**Felder eines Treffers**

| Feld | Bedeutung |
|---|---|
| `rank` | Platz, beginnend bei 1 |
| `text`, `text_truncated` | Text des Abschnitts; `true`, wenn `max_chars_per_hit` oder `snippet` ihn gekürzt hat |
| `scores.vector`, `.fulltext`, `.rrf`, `.rerank` | Werte der Suchstufen; `null`, wenn die Stufe den Treffer nicht bewertet hat |
| `source.document`, `.title` | Dateiname (ersatzweise die Dokument-ID) und Titel |
| `source.document_id`, `.chunk_id`, `.chunk_index` | Dokument in dieser Version, Abschnitt und dessen Position. `chunk_id` ändert sich, wenn das Dokument neu indiziert wird |
| `source.citation_id` | dauerhafte Kennung der Textstelle: gleich nach einer Neu-Indizierung und auch bei gekürztem Text. Eine neue Version oder geänderter Text ergibt eine andere, gleiche Abschnitte eines Dokuments haben dieselbe |
| `source.collection` | Wissensbereich |
| `source.source_url`, `.section_url` | Web-Adresse und dieselbe Adresse mit Sprung zur Textstelle (`#:~:text=…`); nur `http(s)`, sonst `null`. Browser, die das nicht können, öffnen einfach die Seite |
| `source.page`, `.page_start`, `.page_end`, `.heading_path` | Seiten und Überschriftenpfad |
| `source.document_version`, `.source_kind`, `.uploaded_at`, `.fetched_at` | Version, Herkunft (`upload`, `confluence`, `website`, `api`, `mail`), Zeitpunkt des Hochladens bzw. des Abrufs |
| `source.language`, `.document_type`, `.tags`, `.quality_grade`, `.legal_status` | Sprache, Dokumenttyp, Tags, Qualitätsnote (`A`, `B`, `C`), Rechtsstand |
| `source.space`, `.confluence_path` | nur bei Confluence: Bereich und Seitenpfad |
| `source.classification` | immer gesetzt. `public`: darf Kunden gesagt werden. `internal`: nur für Beschäftigte. `confidential`: noch enger begrenzt. Es gilt der Wert des Dokuments, sonst der des Wissensbereichs, sonst `internal` |
| `source.review_state` | `approved`: freigegeben und keine Prüfung überfällig — mehr nicht. `review_due`: der Prüftermin ist vorbei. `null`: nicht bekannt |
| `source.last_reviewed_at`, `.review_due_at` | letzte inhaltliche Prüfung und nächster Prüftermin |
| `source.valid_from`, `.valid_until` | Gültigkeitszeitraum, beide Grenzen eingeschlossen; `null` = auf dieser Seite offen |
| `source.document_status`, `.answer_hint` | redaktioneller Stand und kurze Kernaussage, beides freier Text aus dem Frontmatter. Weave leitet nichts ab |

Listen sind leer und übrige Felder `null`, wenn die Angabe fehlt. Zeitpunkte sind ISO 8601 in UTC.

`valid_from`, `valid_until`, `document_status`, `answer_hint`, `document_type` und `language` stammen aus Frontmatter-Schlüsseln mit genau diesem Namen (statt `valid_until` auch `valid_to`). Sie lassen sich im Frontmatter einer hochgeladenen `.md`-Datei, im Markdown-Editor des Portals oder in der Feldzuordnung einer API-Quelle setzen und gelten ab der nächsten Freigabe. Andere Schlüssel einer hochgeladenen Datei, auch `title` und `tags`, verwirft Weave. `source.tags` sind die Tags des Dokuments in Weave-Ingest (`GET /api/v1/jobs?tag=…`): aus dem Formularfeld `tags` des [Uploads](#post-apiv1collectionsidupload), aus einem Import (Tags des Laufs, bei Confluence die Seitenpfad-Tags, bei API-Quellen die Tags des Datensatzes) und von Hand gesetzt mit [`PUT …/tags`](#put-apiv1portaldocumentsjob_idtags) oder im Markdown-Editor des Portals (Frontmatter-Schlüssel `tags`). Sie gelten auch für importierte Seiten in der Suche. Eine Änderung erreicht die Suche ohne neue Indizierung, meist innerhalb einer Minute. Die übrigen Schlüssel übernimmt eine neue Version aus Upload oder Synchronisierung nur, wenn sie in ihr selbst stehen: Werte aus dem Editor dann erneut setzen. Tags dagegen übernimmt jede neue Version von ihrer Vorgängerin. Gültigkeiten sind ISO-Daten oder -Zeitpunkte; ein Datum ohne Uhrzeit umfasst den ganzen UTC-Tag. Andere Schreibweisen wie `31.12.2026` gelten als nicht gesetzt.

**Felder von `trace`**

| Feld | Bedeutung |
|---|---|
| `request_id` | dieselbe ID wie im Header `X-Request-Id` |
| `top_k`, `final_k` | die Werte, mit denen gesucht wurde |
| `vector_candidates`, `fulltext_candidates`, `fused`, `reranked`, `returned` | Kandidaten je Suchweg, nach dem Zusammenführen, für das Reranking, zurückgegebene Treffer |
| `rerank_error`, `embedding_error` | Reranker bzw. Einbettung der Frage ist ausgefallen |
| `degraded` | was dieser Suche fehlte, sonst `null`; siehe unten |
| `query_rewritten` | ob ein umformulierter Text gesucht wurde; `null` ohne `query_rewrite` |
| `filtered_below_min_score` | Kandidaten, die `min_score` aussortiert hat; `null` ohne `min_score` |
| `deduplicated` | weitere Treffer desselben Dokuments, die `dedupe` aussortiert hat; `null` ohne `dedupe` |
| `indexed_at`, `index_version` | wann zuletzt ein Dokument der durchsuchten Bereiche indiziert wurde, und ein Wert, der sich mit jedem indizierten, ersetzten oder zurückgezogenen Dokument dort ändert. Eine geänderte Einstufung oder Prüfung ändert ihn nicht. `null`, wenn nicht bekannt, z. B. weil `timeout_ms` aufgebraucht war |
| `cached` | `true`: Antwort aus dem Speicher, siehe oben |
| `timings_ms` | Dauer je Stufe in ms (`embed`, `vector_search`, `fulltext_search`, `fuse`, `rerank`), mit `query_rewrite` auch `rewrite`; `total` ist die Gesamtdauer in Weave-API samt Anmeldung. Übersprungene Stufen und Antworten aus dem Speicher stehen auf 0 |

Bleibt kein lesbarer Wissensbereich übrig, ist `results` leer, und `trace` enthält nur `request_id`, `timings_ms.total` und ggf. `query_rewritten`. `trace` selbst ist nur `null`, wenn ein älteres Weave-Retrieval keinen liefert.

**Werte von `trace.degraded`.** Treffen mehrere zu, steht der erste dieser Reihenfolge da.

| Wert | Was fehlte | Was in `results` steht |
|---|---|---|
| `timeout` | in der Zeit wurde kein Suchweg fertig | nichts. Das heißt **nicht** „nichts gefunden“ |
| `embedding_error` | die Einbettung der Frage ist ausgefallen | nur Volltext-Treffer |
| `fulltext_only` | die Bedeutungssuche kam zu spät oder ist ausgefallen | nur Volltext-Treffer |
| `semantic_only` | der Volltext kam zu spät | nur Treffer nach Bedeutung |
| `rerank_error` | der Reranker ist ausgefallen oder überlastet | RRF-Reihenfolge; mit `min_score` auf `"rerank"` nichts |
| `rerank_skipped_timeout` | keine Zeit für den Reranker | RRF-Reihenfolge; mit `min_score` auf `"rerank"` nichts |
| `rerank_unavailable` | `min_score` braucht einen Reranker, es ist keiner eingerichtet | nichts |
| `metadata_unavailable` | die Einstufung mindestens eines Treffers war nicht lesbar | alle Treffer; die betroffenen tragen die strengste mögliche Einstufung (den Wert von `max_classification`, sonst `confidential`) und keine Prüf- und Gültigkeitsdaten |

**Fehler**

| Status | `detail` | Ursache |
|---|---|---|
| `401` | `Not authenticated` | Token fehlt, ist unbekannt, abgelaufen oder widerrufen |
| `403` | `scope not granted` | der technischen Identität fehlt der Scope `search` |
| `403` | `No knowledge space access` | Person ohne Freigabe auf einen Wissensbereich |
| `413` | `Request body too large` | Anfrage größer als 1 MiB (Vorgabe) |
| `422` | Liste der Feldfehler | Wert außerhalb der Grenzen oder unzulässige Kombination: `collection` mit `collections`, `final_k` über `top_k`, `min_score` auf `"rerank"` mit `rerank: false`, `semantic_weight` mit anderem `mode`. Auch ein unbekanntes Feld in `filters`, `max_classification` oder `valid_at` außerhalb von `filters` sowie NUL-Zeichen im Text. Andere unbekannte Felder werden ignoriert |
| `429` | `Rate limit exceeded` | siehe [Rate-Limits](#rate-limits) |
| `502` | Beschreibung | Weave-Retrieval nicht erreichbar oder fehlerhaft |
| `503` | `Identity authority unavailable`, `Access authority unavailable` | Zugangsdaten oder Rechte sind gerade nicht prüfbar; später erneut versuchen |

#### Voreinstellungen je technischer Identität

Eine Administration kann für eine Identität Such-Werte, Filter und ein eigenes Rate-Limit festlegen (Weave-Ingest: Administration → Betrieb → Technische Identitäten → **Such-API**). Was gilt, zeigt [`GET /v1/me`](#get-v1me). Änderungen wirken nach spätestens `TECHNICAL_IDENTITY_CACHE_SECONDS` (Vorgabe 45 Sekunden). Sie gelten nur an Weave-API, nicht an Weave-Tools (MCP und REST).

Voreinstellbar sind `top_k`, `final_k`, `rerank`, `min_score` (immer auf den Rerank-Wert bezogen), `mode`, `semantic_weight`, `dedupe`, `max_chars_per_hit`, `snippet`, `timeout_ms` sowie die Filter `tags`, `document_type`, `language`, `source` und `max_classification`. Alles andere gehört in die Anfrage.

| Fall | Was gilt |
|---|---|
| Feld nicht mitgeschickt | die Voreinstellung, sonst der Default der Tabelle oben |
| Feld mitgeschickt, auch als `null` oder mit dem Default-Wert | der Wert der Anfrage |
| einzelner Filter mitgeschickt, auch als `null` | der Wert der Anfrage nur für diesen Filter; die übrigen Voreinstellungen bleiben |
| `filters` fehlt oder ist `{}` | alle voreingestellten Filter |
| `filters: null` | keine voreingestellten Filter, aber weiter `max_classification` |
| `max_classification` | **immer der strengere Wert.** Eine Anfrage kann die Grenze nur verschärfen |
| Voreinstellung passt nicht zu einem mitgeschickten Wert | die Voreinstellung entfällt, nie ein `422`. Beispiel: voreingestellt `mode: "lexical"`, mitgeschickt `semantic_weight: 0.7` — gesucht wird hybrid |

Nur `max_classification` ist eine Grenze, und nur für `POST /v1/search`. Mit demselben Token liefern Weave-Tools, Chat und Dokument-APIs weiterhin alles aus den zugeordneten Bereichen. Die anderen Voreinstellungen sind Bequemlichkeit: Jede Anfrage kann sie ersetzen.

#### Sprachbot: empfohlene Anfrage

Eine Verbindung für alle Anfragen verwenden (Keep-Alive): Das spart den TLS-Aufbau je Frage. Weave-API hält ungenutzte Verbindungen 75 Sekunden offen. Es spricht HTTP/1.1; HTTP/2 gibt es nur, wenn der Ingress davor es anbietet.

```python
import requests

http = requests.Session()                      # eine Sitzung für alle Anfragen: Keep-Alive
http.headers["Authorization"] = f"Bearer {WEAVE_TOKEN}"

SEARCH = {
    "top_k": 10, "final_k": 3,
    "rerank": False,                           # siehe unten
    "dedupe": "document",
    "timeout_ms": 800,
    "snippet": True, "max_chars_per_hit": 400,
    "filters": {"max_classification": "public"},
}

def search(question: str) -> tuple[list[dict], str | None]:
    """Vorlesbare Treffer und, wenn es keine gibt, der Grund."""
    resp = http.post("https://weave.example.com/v1/search", json={**SEARCH, "query": question[:2000]}, timeout=2)
    if resp.status_code == 429:
        return [], f"Limit erreicht, weiter in {resp.headers['Retry-After']} s"
    resp.raise_for_status()
    data = resp.json()
    degraded = (data["trace"] or {}).get("degraded")
    if not data["results"]:
        return [], f"Suche unvollständig: {degraded}" if degraded else "nichts gefunden"
    speakable = [
        hit for hit in data["results"]
        if hit["source"]["classification"] == "public" and hit["source"]["review_state"] == "approved"
    ]
    return speakable, None if speakable else "nur Treffer, die niemand vorlesen darf"
```

Was der Bot prüfen muss:

1. **`trace.degraded`.** Ein leeres Ergebnis heißt nur dann „nichts gefunden“, wenn der Wert `null` ist. Sonst ist die Antwort unvollständig, und der Bot sollte das sagen oder die Frage wiederholen.
2. **`source.classification`.** Vorlesen nur bei `public`, auch wenn der Filter gesetzt ist. `internal` und `confidential` sind für Beschäftigte.
3. **`source.review_state`.** `review_due` und `null` nicht als gesicherte Auskunft ausgeben. `document_status` ist freier Text: Nur auswerten, wenn die Redaktion feste Werte vereinbart hat.
4. **`X-RateLimit-Remaining`.** Geht der Wert gegen 0, langsamer werden; nach `429` so lange warten, wie `Retry-After` sagt.

Damit `public` etwas findet, müssen Besitzer ihre Bereiche oder Dokumente zuerst freigeben. Am sichersten steht `max_classification: "public"` zusätzlich als Voreinstellung an der Identität: Dann vergisst sie keine Anfrage.

**Mit oder ohne Reranking?** Ohne ist die Suche schneller, aber es gibt keine brauchbare Schwelle: Die Bedeutungssuche liefert immer die nächstliegenden Abschnitte, auch unpassende. Mit `"rerank": true` und `"min_score": 0.3` kommt lieber nichts als etwas Falsches. Das setzt einen schnellen Reranker voraus: Der mitgelieferte braucht auf der CPU etwa 43 ms je Kandidat, für `top_k: 10` also rund 430 ms, und bewertet eine Suche nach der anderen. `min_score` und `timeout_ms` an echten Fragen einstellen; die [Such-Statistik](#get-v1searchstatistics) zeigt die Verteilung der Werte.

Vor dem Telefonat sagt [`GET /health?deep=1`](#get-health), ob die Suche bereit ist.

#### `GET /v1/search/statistics`

Wie die Suchen über `POST /v1/search` gelaufen sind, für höchstens 30 Tage. Administratoren sehen alle Wissensbereiche, andere Personen nur die, deren Besitzer sie sind. Technische Identitäten erhalten `403`. Was gespeichert wird, erklärt [ADR 0013](adr/0013-such-statistik.md).

| Parameter | Typ und Grenzen | Default | Bedeutung |
|---|---|---|---|
| `collection` | `string`, 1–255 Zeichen | alle sichtbaren | nur dieser Wissensbereich; nennt auch die Dokumente, die keine Suche gefunden hat |
| `identity_id` | `uuid` | alle | nur diese technische Identität |
| `days` | `int`, 1–30 | `30` | Kalendertage (UTC), heute eingeschlossen |

```bash
curl -s "https://weave.example.com/v1/search/statistics?collection=vertragsvorlagen&days=30" \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

**Antwort (Beispiel)**

```json
{
  "first_day": "2026-11-18", "last_day": "2026-12-17",
  "total": {
    "searches": 412, "errors": 2, "rejected": 1, "error_rate": 0.0049, "degraded": 9,
    "without_hits": 31, "without_hits_rate": 0.0775, "median_ms": 148, "p95_ms": 412, "useful": 12, "not_useful": 3
  },
  "spaces": [
    {
      "searches": 412, "errors": 2, "rejected": 1, "error_rate": 0.0049, "degraded": 9,
      "without_hits": 31, "without_hits_rate": 0.0775, "median_ms": 148, "p95_ms": 412, "useful": 12, "not_useful": 3,
      "collection": "vertragsvorlagen"
    }
  ],
  "identities": [
    {
      "searches": 412, "errors": 2, "rejected": 1, "error_rate": 0.0049, "degraded": 9,
      "without_hits": 31, "without_hits_rate": 0.0775, "median_ms": 148, "p95_ms": 412, "useful": 12, "not_useful": 3,
      "identity_id": "7c1b7a52-2f0e-4c8e-9a53-0d6d1f1f4b11", "name": "cognigy-prod"
    }
  ],
  "people": null,
  "questions_without_hits": [{ "question": "aussteuerungsgründe", "searches": 4 }],
  "found_documents": [
    {
      "collection": "vertragsvorlagen", "lineage_id": "0b6f3f0e-6a1d-4c51-9d3e-2f1f5a7c9e11",
      "document_id": "b4b997e4-f2e6-4944-9943-78de9dce77ae", "title": "Vorlage Arbeitsvertrag", "searches": 87
    }
  ],
  "unfound_documents": {
    "count": 1,
    "documents": [
      {
        "lineage_id": "51c0a1de-8f3b-4f0e-8d27-6b1f0c9a2e44", "document_id": "e2d9b6a0-1c3f-4b6a-9f58-7a4d2c1b0e93",
        "title": "Vorlage Werkvertrag", "indexed_at": "2026-10-02T07:40:00Z"
      }
    ]
  },
  "scores": [{ "day": "2026-12-17", "score_basis": "rerank", "bucket_size": 0.1, "counts": [0, 1, 4, 6, 3, 2, 5, 9, 11, 4] }]
}
```

| Feld | Bedeutung |
|---|---|
| `searches` | angenommene Suchen. `401`, `403`, `429` und eine ungültige Anfrage (`422`) zählen nicht |
| `errors`, `error_rate` | Suchen mit `5xx` und ihr Anteil (0–1) |
| `rejected` | Suchen, deren Werte Weave-Retrieval abgelehnt hat (`422`) |
| `degraded` | beantwortete Suchen mit gesetztem `trace.degraded` |
| `without_hits`, `without_hits_rate` | vollständige Suchen ohne Treffer in **allen** durchsuchten Bereichen und ihr Anteil an allen vollständigen |
| `median_ms`, `p95_ms` | Gesamtdauer der beantworteten Suchen |
| `useful`, `not_useful` | Bewertungen der Treffer (nächster Abschnitt) |
| `total`, `spaces`, `identities` | dieselben Zahlen insgesamt, je Bereich und je technischer Identität. Eine Suche über mehrere Bereiche zählt in `spaces` je Bereich, in `total` einmal. `collection: null` steht für Suchen ohne lesbaren Bereich |
| `people` | alle Personen zusammen, nie einzeln. Nur bei `days=30` und nur in Bereichen, in denen innerhalb von 30 Tagen mindestens 5 verschiedene Personen gesucht haben; sonst fehlen ihre Suchen in allen Zahlen |
| `questions_without_hits` | die 50 häufigsten Fragen ohne Treffer, maskiert und in Kleinbuchstaben. Nur von Identitäten, für die das Speichern eingeschaltet ist (Vorgabe: aus) |
| `found_documents` | die 50 am häufigsten gefundenen Dokumente, Versionen zusammengezählt. `document_id` und `title` sind `null`, wenn das Dokument dort nicht mehr indiziert ist |
| `unfound_documents` | nur mit `collection`: Zahl der Dokumente, die keine gezählte Suche gefunden hat, und die 100 am längsten indizierten davon. Chat und MCP zählen nicht mit. `count` ist `null` bei mehr als 10000 Dokumenten |
| `scores` | je Tag zehn Stufen mit der Breite `bucket_size`: `counts[0]` zählt Werte von 0 bis unter `bucket_size`, die letzte Stufe auch alles darüber. Nur zurückgegebene Treffer technischer Identitäten; wer damit `min_score` einstellen will, lässt die Schwelle vorher weg |

**Fehler:** `404` `Collection not found` für einen Bereich, der fremd ist oder nicht existiert; `503` `Access authority unavailable`, wenn Weave-Ingest nicht sagen kann, welche Bereiche der Person gehören. Sonst wie bei der Suche.

#### `PUT /v1/search/{request_id}/feedback`

Treffer einer eigenen Suche der letzten 30 Tage bewerten. `request_id` steht in `trace.request_id` und im Header `X-Request-Id`.

| Feld | Typ und Grenzen | Pflicht | Bedeutung |
|---|---|---|---|
| `hits` | Liste, 1–50 Einträge, jeder `rank` höchstens einmal | ja | die bewerteten Treffer |
| `hits[].rank` | `int`, 1–1000 | ja | `rank` des Treffers in der Antwort |
| `hits[].rating` | `"useful"`, `"not_useful"` | ja | Bewertung; eine neue ersetzt die alte |

```bash
curl -s -X PUT https://weave.example.com/v1/search/5f0c6a5e0d5c4b0f9a53c1f0e7b1d2a4/feedback \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"hits": [{"rank": 1, "rating": "useful"}, {"rank": 2, "rating": "not_useful"}]}'
```

Antwort: `204` ohne Inhalt. `404` `Search not found` heißt immer dasselbe: Suche unbekannt, abgelaufen oder von jemand anderem, oder ein `rank`, den es dort nicht gab; gespeichert wird dann nichts. Die Suche wird erst kurz nach ihrer Antwort gespeichert, eine sofortige Bewertung kann deshalb einmal `404` erhalten. Der Aufruf zählt zum Rate-Limit.

### Chat

#### `POST /v1/chat`

Ein einzelner Chat-Turn: Nachricht rein, Antwort inkl. Quellen und Debug-Trace raus. Persistiert automatisch in einer Konversation.

Schlägt ein Turn fehl (z. B. `502`), bleibt die Frage gespeichert. Wird sie mit derselben `conversation_id` und demselben Text wiederholt, solange sie die neueste, unbeantwortete Nachricht ist, wird sie wiederverwendet statt doppelt gespeichert. Das gilt für `POST /v1/chat` und `POST /v1/chat/stream` gleichermaßen. Ein Retry ohne `conversation_id` (etwa nach einem fehlgeschlagenen ersten Turn, dessen `502` keine ID nennt) startet weiterhin eine neue Konversation.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `bot_id` | `string` | ja | ID des Bots (aus `GET /v1/bots`) |
| `message` | `string`, 1–8000 Zeichen | ja | die aktuelle Nachricht |
| `conversation_id` | `uuid \| null` | nein | fehlt/`null` startet eine neue Konversation; sonst muss sie zum selben `bot_id` gehören |
| `collections` | `list[string] \| null` | nein | zusätzlicher Filter *innerhalb* der ohnehin lesbaren Wissensbereiche des Bots — engt nur ein, vergibt nie neue Rechte |

```bash
curl -s -X POST https://weave.example.com/v1/chat \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "bot_id": "legal-support",
        "message": "Wie lange ist die Kündigungsfrist?"
      }'
```

```python
resp = requests.post(
    "https://weave.example.com/v1/chat",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
    json={"bot_id": "legal-support", "message": "Wie lange ist die Kündigungsfrist?"},
)
resp.raise_for_status()
data = resp.json()
print(data["answer"])
```

**Antwort (Beispiel, gekürzt)**

```json
{
  "conversation_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "message_id": 812,
  "answer": "Die ordentliche Kündigungsfrist beträgt laut Vorlage …",
  "sources": [
    { "source": "Vertragsvorlage.pdf", "original_filename": "Vertragsvorlage.pdf", "document_id": "doc-123", "chunk_id": 4, "score": 0.82 }
  ],
  "trace": { "intent": "knowledge", "confidence": 0.83, "needs_retrieval": true, "model": "gpt-4o", "router_mode": "rules" }
}
```

`message_id` ist die ID der gespeicherten Antwort (für die [Bewertung einer Antwort](#put-v1messagesmessage_idfeedback--delete-v1messagesmessage_idfeedback)). Außerdem enthält die Antwort `notices` (Hinweise der Wissensbereiche ihrer Quellen, z. B. „Nur intern“; sonst `[]`) und `knowledge_spaces` (die Wissensbereiche der Quellen in der Reihenfolge ihres ersten Auftretens).

> **Hinweis:** Ohne `conversation_id` wird eine neue Konversation angelegt; deren ID steht in der Antwort und muss für den nächsten Turn mitgeschickt werden, sonst startet jede Anfrage eine neue Konversation.

#### `POST /v1/chat/stream`

Derselbe Turn wie oben, aber als `text/event-stream` statt einer einzelnen JSON-Antwort. Response-Header `X-Conversation-Id` trägt die (ggf. neu angelegte) Konversations-ID, auch bei einem Fehler von Weave-Runtime (`502` oder ein durchgereichtes `4xx`): Die Konversation und die Frage sind dann schon gespeichert, ein erneuter Versuch mit dieser ID verwendet die unbeantwortete Frage wieder. Dasselbe gilt für `POST /v1/chat`.

**curl**

```bash
curl -N -X POST https://weave.example.com/v1/chat/stream \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"bot_id": "legal-support", "message": "Wie lange ist die Kündigungsfrist?"}'
```

**Python**

```python
import json
import requests

with requests.post(
    "https://weave.example.com/v1/chat/stream",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
    json={"bot_id": "legal-support", "message": "Wie lange ist die Kündigungsfrist?"},
    stream=True,
) as resp:
    resp.raise_for_status()
    for raw_line in resp.iter_lines(decode_unicode=True):
        if not raw_line or raw_line.startswith(":"):
            continue  # SSE-Kommentarzeile, z. B. ": keepalive"
        if raw_line.startswith("data: "):
            event = json.loads(raw_line[len("data: "):])
            print(event["type"], event)
```

**SSE-Ereignistypen** (`data: <json>\n\n`, ein Ereignis pro Zeile):

| `type` | Wann | Payload |
|---|---|---|
| `trace` | zweimal: als erstes Ereignis und erneut unmittelbar vor `sources` (nicht vor `error`) | `{ "trace": { … } }` — das erste ist vorläufig (ohne Trefferliste und Gesamtzeiten), das zweite vollständig; maßgeblich ist das zuletzt empfangene |
| `delta` | 0..n mal | `{ "text": "…" }` — ein Textfragment der Antwort |
| `status` | nur bei Bots mit Agentenmodus, 0..n mal | `{ "stage": "researching", "agent_id": "...", "message": "…" }` |
| `sources` | genau einmal, nach dem letzten `delta` | `{ "sources": [ … ] }` |
| `done` | genau einmal, Abschluss ohne Fehler | `{ "message_id": "…" }` — ID der gespeicherten Antwort |
| `title` | höchstens einmal, nur nach der ersten Antwort einer Konversation, **nach** `done` | `{ "title": "…" }` — der erzeugte Konversationstitel |
| `error` | höchstens einmal, **statt** `sources`+`done` | `{ "detail": "…" }` |

Zusätzlich sendet der Stream `: keepalive` als reine SSE-Kommentarzeile (kein `data:`, kein `type`), wenn ein Bot lange auf eine externe Verarbeitung wartet — diese Zeilen sind kein Ereignis und müssen ignoriert werden.

> **Wichtig:** Ein `200 OK` allein beweist nicht, dass der Turn vollständig gelungen ist. Werten Sie den Stream bis `done` (Erfolg) oder `error` (Abbruch mitten im Turn) aus. Nach `error` folgt garantiert kein weiteres Ereignis mehr, nach `done` höchstens noch `title`. Gespeichert wird die Antwort erst mit `done`; endet der Stream mit `error` oder bricht er ab, enthält die Konversation für diesen Turn nur die Nutzernachricht.

### Konversationen

> **Chat-Verläufe bleiben im Chat:** Eine Konversation, in der mindestens ein Turn im Weave-Chat nach Anmeldung im Browser stattfand, ist mit einem API-Token nicht sichtbar — weder in der Liste noch einzeln, nicht fortsetzbar, nicht bewertbar und nicht löschbar (`404`). Ihre Antworten, ihr Titel und ihr Verlauf können Inhalte aus „Nur im Chat“-Wissensbereichen tragen. Alle vor diesem Stand angelegten Konversationen gelten als solche Chat-Verläufe. Mit einem API-Token begonnene Konversationen bleiben für das Token sichtbar, bis sie im Browser-Chat fortgesetzt werden. Die Grenze hängt an der Art der Anmeldung: Browser-Session = Weave-Chat, Bearer-Token = Integration.

#### `GET /v1/conversations`

Die eigene Chat-Historie, neueste zuerst, ohne Nachrichteninhalte.

```bash
curl -s https://weave.example.com/v1/conversations \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

**Antwort (Beispiel)**

```json
{
  "items": [
    { "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "bot_id": "legal-support", "title": "Kündigungsfrist", "created_at": "2026-09-20T10:00:00Z", "updated_at": "2026-09-20T10:05:00Z" }
  ]
}
```

#### `GET /v1/conversations/{id}`

Eine einzelne Konversation inklusive aller Nachrichten (Quellen/Trace je Nachricht).

```bash
curl -s https://weave.example.com/v1/conversations/3fa85f64-5717-4562-b3fc-2c963f66afa6 \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

#### `DELETE /v1/conversations/{id}` und `DELETE /v1/conversations`

Löscht eine einzelne bzw. alle eigenen Konversationen (inkl. Nachrichten), Antwort `204 No Content`.

```bash
curl -s -X DELETE https://weave.example.com/v1/conversations/3fa85f64-5717-4562-b3fc-2c963f66afa6 \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

> **Technische Identitäten** sehen nur ihre eigenen Konversationen. Wird ihnen der Bot einer Konversation entzogen, lässt sie sich nicht fortsetzen (`403`), aber weiter lesen und löschen. Weave löscht Konversationen nicht von selbst, auch nicht nach einer Frist: eine Integration, die keine Verläufe aufbewahren soll, nutzt das zustandslose `POST /v1/chat/completions` oder löscht sie selbst.

> **Hinweis:** Eine fremde `conversation_id` liefert immer `404`, nie `403` — so lässt sich nicht per Statuscode unterscheiden, ob eine ID gar nicht existiert oder nur einer anderen Person gehört.

#### `PUT /v1/messages/{message_id}/feedback` / `DELETE /v1/messages/{message_id}/feedback`

Eine Antwort des Bots bewerten bzw. die eigene Bewertung zurücknehmen. `message_id` steht in `message_id` der Antwort von `POST /v1/chat`, im `done`-Ereignis des Streams und in `GET /v1/conversations/{id}`; dort trägt jede Nachricht auch die eigene Bewertung (`feedback`).

| Feld (`PUT`) | Typ und Grenzen | Pflicht | Bedeutung |
|---|---|---|---|
| `rating` | `"helpful"`, `"wrong"`, `"outdated"` | ja | Bewertung; eine neue ersetzt die alte |
| `comment` | `string`, höchstens 2000 Zeichen \| `null` | nein | Freitext; leer zählt als `null` |

```bash
curl -s -X PUT https://weave.example.com/v1/messages/812/feedback \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"rating": "outdated", "comment": "Frist gilt seit 2026 nicht mehr"}'
```

`PUT` antwortet mit `{message_id, rating, comment, updated_at}`, `DELETE` mit `204`, auch wenn keine Bewertung bestand. Eine fremde Nachricht, eine Nachricht der Person statt des Bots oder eine unbekannte ID ergibt `404` `Message not found`.

### OpenAI-kompatibler Zugang

Für Werkzeuge, die bereits „OpenAI Chat Completions“ sprechen (z. B. Open WebUI, LangChain-OpenAI-Client). `model` entspricht dabei `bot_id`.

#### `GET /v1/models`

Die Bots, die der Aufrufer nutzen darf, im Format der OpenAI-Modellliste (gleiche Auswahl wie `GET /v1/bots`).

```bash
curl -s https://weave.example.com/v1/models \
  -H "Authorization: Bearer $WEAVE_TOKEN"
```

**Antwort (Beispiel)**

```json
{
  "object": "list",
  "data": [
    { "id": "legal-support", "object": "model", "created": 1758700000, "owned_by": "weave" }
  ]
}
```

#### `POST /v1/chat/completions`

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `model` | `string` | ja | Bot-ID |
| `messages` | `list[{role, content}]`, 1–200 Einträge, `content` höchstens 32000 Zeichen | ja | `role` ∈ `system`/`user`/`assistant`; `system` wird verworfen (Systemprompt gehört dem Bot) |
| `stream` | `bool` | nein, Default `false` | `true` liefert `text/event-stream` |

```bash
curl -s -X POST https://weave.example.com/v1/chat/completions \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "model": "legal-support",
        "messages": [{"role": "user", "content": "Wie lange ist die Kündigungsfrist?"}]
      }'
```

```python
resp = requests.post(
    "https://weave.example.com/v1/chat/completions",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
    json={
        "model": "legal-support",
        "messages": [{"role": "user", "content": "Wie lange ist die Kündigungsfrist?"}],
    },
)
print(resp.json()["choices"][0]["message"]["content"])
```

**Antwort (Beispiel, gekürzt)**

```json
{
  "id": "chatcmpl-9f2c…",
  "object": "chat.completion",
  "created": 1758700000,
  "model": "legal-support",
  "choices": [
    { "index": 0, "message": { "role": "assistant", "content": "Die ordentliche Kündigungsfrist …" }, "finish_reason": "stop" }
  ]
}
```

Mit `"stream": true` liefert derselbe Endpunkt `chat.completion.chunk`-SSE-Ereignisse, terminiert durch die Zeile `data: [DONE]`:

```python
with requests.post(
    "https://weave.example.com/v1/chat/completions",
    headers={"Authorization": f"Bearer {WEAVE_TOKEN}"},
    json={
        "model": "legal-support",
        "messages": [{"role": "user", "content": "Wie lange ist die Kündigungsfrist?"}],
        "stream": True,
    },
    stream=True,
) as resp:
    for raw_line in resp.iter_lines(decode_unicode=True):
        if raw_line and raw_line.startswith("data: ") and raw_line != "data: [DONE]":
            print(json.loads(raw_line[len("data: "):]))
```

**Mit einer technischen Identität.** Voraussetzung: Scope `chat`, der Bot in `allowed_bots` und mindestens ein Wissensbereich, den auch der Bot nutzt. Jeder OpenAI-kompatible Client funktioniert mit `wti_…` als API-Schlüssel und `https://weave.example.com/v1` als Basis-URL:

```bash
curl -s -X POST https://weave.example.com/v1/chat/completions \
  -H "Authorization: Bearer $WEAVE_WTI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "model": "legal-support",
        "messages": [{"role": "user", "content": "Wie lange ist die Kündigungsfrist?"}]
      }'
```

Die Antwort stützt sich nur auf Wissensbereiche, die der Bot **und** die Identität nutzen dürfen. Ein anderer Bot ergibt `403 {"detail": "bot not available"}`, ein fehlender Scope `403 {"detail": "scope not granted"}`. Wer die Quellen als JSON braucht, nimmt `POST /v1/chat`.

> **Hinweis:** Dieser Endpunkt ist bewusst zustandslos — anders als `POST /v1/chat` gibt es kein `conversation_id`-Feld und nichts wird serverseitig gespeichert. Der Client muss bei jedem Aufruf die komplette bisherige `messages`-Liste erneut mitschicken. Ein `collections`-Filter wie bei `POST /v1/chat` steht hier nicht zur Verfügung (kein Feld in der OpenAI-Anfrageform); wer das braucht, nutzt `POST /v1/chat`.

### Erscheinungsbild (öffentlich)

Farben, Logo und Lade-Animation, die eine Administration in Weave-Ingest unter **Administration › Betrieb › Erscheinungsbild** festlegt. Weave-API reicht sie nur lesend durch, damit Chat und Desktop-App sie schon vor der Anmeldung anzeigen können. Beide Endpunkte brauchen **keine** Anmeldung (ein mitgeschickter Token wird ignoriert) und sind nicht rate-limitiert; Weave-API hält die Antworten stattdessen im Prozess vor.

#### `GET /v1/branding`

Kein Body, keine Parameter. Antwortet immer mit `200` und `Cache-Control: public, max-age=30`. Weave-API fragt Weave-Ingest höchstens alle 30 Sekunden. Ist Weave-Ingest nicht erreichbar, kommt der zuletzt gültige Stand; gab es noch keinen, kommen alle Felder als `null`. Alle Felder `null` heißt: nichts eingestellt, der Client zeigt sein eingebautes Aussehen.

```bash
curl -s https://weave.example.com/v1/branding
```

**Antwort (Beispiel)**

```json
{
  "primary_color": "#1d6a53",
  "accent_color": null,
  "palette": {
    "light": { "accent": "#1d6a53", "accent_hover": "#195a47", "accent_ink": "#1d6a53", "accent_soft": "#e4eeeb", "on_accent": "#ffffff" },
    "dark":  { "accent": "#5fa08b", "accent_hover": "#77ae9c", "accent_ink": "#8fc0b0", "accent_soft": "#1f3a32", "on_accent": "#0c1511" }
  },
  "logo": { "content_type": "image/svg+xml", "sha256": "3f2a…", "size_bytes": 1830, "url": "/v1/branding/assets/logo?v=3f2a9c0d41b7e865" },
  "busy": null,
  "updated_at": "2026-11-16T10:00:00+00:00"
}
```

| Feld | Bedeutung |
|---|---|
| `primary_color`, `accent_color` | eingestellte Primär- und Akzentfarbe als `#rrggbb` oder `null` |
| `palette` | daraus abgeleitete Farben für helles (`light`) und dunkles (`dark`) Design, jeweils `accent`, `accent_hover`, `accent_ink`, `accent_soft`, `on_accent`; `null`, wenn keine Farbe eingestellt ist |
| `logo`, `busy` | Logo bzw. Lade-Animation (`content_type` `image/svg+xml`, `image/gif` oder `image/png`) oder `null`; `url` ist relativ zur Basis-URL von Weave-API und ändert sich mit jeder neuen Datei |
| `updated_at` | Zeitpunkt der letzten Änderung (ISO 8601) oder `null` |

Weave-API prüft jeden Wert erneut: Eine Palette mit einem Wert, der nicht `#rrggbb` (Kleinbuchstaben) ist, wird ganz weggelassen (`null`), ebenso eine Datei mit unbekanntem Typ oder ungültiger Prüfsumme.

#### `GET /v1/branding/assets/{kind}`

Liefert die Datei selbst; `kind` ist `logo` oder `busy`, alles andere ergibt `404`. Der Parameter `?v=` aus der `url` (16 Hex-Zeichen des SHA-256) umgeht den Browser-Cache bei einer neuen Datei. Hält Weave-API für ein passendes `?v=` noch eine ältere Datei vor, fragt es Weave-Ingest erneut (je Art höchstens alle 5 Sekunden); passt die gelieferte Datei trotzdem nicht zur angefragten Version, antwortet es mit `Cache-Control: no-cache`, damit der Browser sie nicht unter der neuen URL festhält.

| Status | Bedeutung |
|---|---|
| `200` | die Datei, mit `Content-Type` (`image/svg+xml`, `image/gif` oder `image/png`), `ETag`, `Cache-Control: public, max-age=300`, `Content-Disposition: inline; filename="branding-<kind>.<svg\|gif\|png>"`, `X-Content-Type-Options: nosniff` und `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox` |
| `304` | `If-None-Match` passt zum aktuellen `ETag`; ohne Body |
| `404` | unbekanntes `kind` oder keine Datei eingestellt |
| `502` | Weave-Ingest nicht erreichbar, liefert einen anderen Dateityp oder eine Datei über 1 MiB |

> **Wichtig:** Binden Sie die Datei nur als Bild ein (`<img src="…">`), nie als SVG-Markup im eigenen Dokument.

### Zustand (öffentlich)

#### `GET /health`

Ohne Anmeldung, nicht rate-limitiert. Ohne Parameter prüft der Endpunkt nur Weave-API und seine Datenbank.

Mit `deep=1` sagt er auch, ob eine Suche möglich ist und ob Einbettungen und Reranker antworten — etwa damit ein Sprachbot vor dem Telefonat entscheidet, ob er Weave nutzt.

```bash
curl -s "https://weave.example.com/health?deep=1"
```

**Antwort (Beispiel)**

```json
{ "status": "degraded", "version": "0.7.42", "search": "ok", "embeddings": "ok", "reranker": "error" }
```

| Feld | Werte |
|---|---|
| `status` | `healthy`: alles antwortet. `degraded`: die Suche antwortet, aber ohne Bedeutungssuche oder Reranking, oder deren Zustand ist unbekannt. `unavailable`: keine Suche möglich; nur dann ist der HTTP-Status `503`, sonst `200` |
| `version` | Release von Weave-API oder `null` |
| `search` | `ok`, `unavailable` |
| `embeddings` | `ok`, `error`, `unknown` |
| `reranker` | `ok`, `error`, `disabled` (keiner eingerichtet, kein Fehler), `unknown` |

Der Zustand kann bis zu etwa einer Minute alt sein. Liegt keine frische Antwort vor, dauert der Aufruf bis zu etwa 3 Sekunden. Ob Weave-Ingest erreichbar ist, prüft er nicht: Ohne Weave-Ingest werden Zugangsdaten nach Ablauf des Zwischenspeichers mit `503` abgewiesen, auch wenn hier `healthy` steht.

---

## Weave-Tools — Werkzeug-Oberfläche für Agenten

Weave-Tools hat keine eigene Datenbank: Jede Antwort wird live bei Weave-API/Weave-Retrieval erfragt, entlang der Leserechte, die im `Authorization`-Header stecken (siehe Authentifizierung oben). Es gibt genau zwei Werkzeuge, sowohl als MCP-Tools als auch als REST-Spiegel.

### MCP-Server

Endpunkt: `POST {MCP-Basis-URL}/mcp` (Streamable-HTTP-Transport). Tools: `list_collections()` und `search(query, collection=None, top_k=None, final_k=None)` (Antwortformat wie beim REST-Spiegel `POST /api/v1/tools/search`). Beide lesen die Rechte ausschließlich aus dem `Authorization`-Header des jeweiligen Aufrufs — es gibt keinen `team`/`user_id`-Parameter, den ein Aufrufer setzen könnte.

Beispiel mit einem MCP-Python-Client:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client(
    "https://tools.example.com:8008/mcp",
    headers={"Authorization": f"Bearer {WEAVE_TOOLS_TOKEN}"},
) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("search", {"query": "Kündigungsfrist", "top_k": 5})
        print(result)
```

### REST-Spiegel

#### `GET /api/v1/tools/collections`

Die Collections, die dieser Aufrufer lesen darf.

```bash
curl -s https://tools.example.com/api/v1/tools/collections \
  -H "X-Tools-Service-Token: $TOOLS_SERVICE_TOKEN" \
  -H "Authorization: Bearer $WEAVE_TOOLS_TOKEN"
```

```python
resp = requests.get(
    "https://tools.example.com/api/v1/tools/collections",
    headers={
        "X-Tools-Service-Token": TOOLS_SERVICE_TOKEN,
        "Authorization": f"Bearer {WEAVE_TOOLS_TOKEN}",
    },
)
print(resp.json())
```

**Antwort (Beispiel)**

```json
[
  { "slug": "vertragsvorlagen", "name": "Vertragsvorlagen", "description": "…" }
]
```

#### `POST /api/v1/tools/search`

Hybride Suche über die eigenen lesbaren Collections.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `query` | `string`, 1–2000 Zeichen | ja | Suchtext |
| `collection` | `string \| null` | nein | grenzt auf eine Collection ein — nur wirksam innerhalb der eigenen Rechte |
| `top_k` | `int`, 1–200 | nein | Kandidatenzahl pro Suchweg, Default dienstseitig |
| `final_k` | `int`, 1–200 | nein | Trefferzahl nach dem Reranking; darf ein gesetztes `top_k` nicht übersteigen (sonst `422`). Ohne `top_k` hebt der Dienst die Kandidatenzahl auf mindestens `final_k` an. Fehlt es, gilt der Dienst-Default, höchstens aber `top_k` |

```bash
curl -s -X POST https://tools.example.com/api/v1/tools/search \
  -H "X-Tools-Service-Token: $TOOLS_SERVICE_TOKEN" \
  -H "Authorization: Bearer $WEAVE_TOOLS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "Kündigungsfrist", "top_k": 20, "final_k": 5}'
```

```python
resp = requests.post(
    "https://tools.example.com/api/v1/tools/search",
    headers={
        "X-Tools-Service-Token": TOOLS_SERVICE_TOKEN,
        "Authorization": f"Bearer {WEAVE_TOOLS_TOKEN}",
        "Content-Type": "application/json",
    },
    json={"query": "Kündigungsfrist", "top_k": 20, "final_k": 5},
)
print(resp.json())
```

**Antwort (Beispiel)**

```json
{
  "query": "Kündigungsfrist",
  "results": [
    {
      "rank": 1,
      "text": "Die ordentliche Kündigungsfrist beträgt …",
      "scores": { "vector": 0.71, "fulltext": 0.12, "rrf": 0.031, "rerank": 0.92 },
      "source": {
        "document": "Vertragsvorlage.pdf", "document_id": "doc-123", "chunk_id": 4, "page": "3", "collection": "vertragsvorlagen",
        "heading_path": ["Arbeitsvertrag", "§ 8 Kündigung"], "document_version": 2, "page_start": 3, "page_end": 3,
        "chunk_index": 17, "title": "Vertragsvorlage Arbeitsvertrag", "language": "de", "document_type": "vorlage",
        "tags": ["hr"], "source_kind": "upload", "source_url": null, "uploaded_at": "2026-03-02T09:14:00Z",
        "fetched_at": null, "legal_status": null
      }
    }
  ],
  "trace": {
    "top_k": 20, "final_k": 5, "vector_candidates": 20, "fulltext_candidates": 8, "fused": 24, "reranked": 24,
    "returned": 5, "rerank_error": false, "timings_ms": { "embed": 12.3, "vector_search": 8.1, "fulltext_search": 3.4, "fuse": 0.2, "rerank": 95.0 }
  }
}
```

Jeder Treffer enthält neben `text` seinen `rank` (1-basierte Position nach Reranking), die `scores` der einzelnen Suchstufen (`vector`, `fulltext`, `rrf`, `rerank` — jeweils `null`, wenn die Stufe den Treffer nicht bewertet hat, z. B. kein Volltext-Treffer oder Reranking übersprungen) und in `source` weitere Metadaten: `heading_path` (Überschriftenpfad), `document_version`, `page_start`/`page_end`, `chunk_index`, `title`, `language`, `document_type`, `tags`, `source_kind`, `source_url`, `uploaded_at`, `fetched_at`, `legal_status` — alle optional, `null`/leer, wenn nicht vorhanden; `source_url` nur als `http(s)`-Link. `trace` fasst die Suche zusammen (effektive `top_k`/`final_k`, Kandidaten pro Suchweg, Anzahl nach Fusion/Reranking, `rerank_error`, Laufzeiten in ms) und ist `null`, wenn Weave-Retrieval keinen Trace liefert. `embedding_error` und `degraded` wie bei `POST /v1/search` enthält dieser `trace` nicht. Einstufung, Prüf- und Gültigkeitsdaten, `citation_id`, `section_url`, `quality_grade`, `space` und `confluence_path` liefert nur `POST /v1/search`.

> **Tipp:** `document_id`/`chunk_id` eignen sich, um Treffer aus mehreren Suchen zu deduplizieren. `chunk_id` ändert sich, wenn das Dokument neu indiziert wird; eine dauerhafte Kennung (`citation_id`) liefert nur `POST /v1/search` von Weave-API.

---

## Weave-Ingest — Wissensbereiche verwalten & Dokumente einspielen

Alle Endpunkte hier verlangen entweder eine Browser-Session (Cookie) oder ein persönliches API-Token (`Authorization: Bearer pd_…`), siehe „Authentifizierung“ oben. Eine technische Identität (`wti_…`) erreicht nur die Routen aus der Scope-Tabelle dort, jeweils innerhalb ihrer Wissensbereiche; Antworten zu Wissensbereichen nennen ihr keine Personen oder Gruppen.

### Persönliche API-Tokens

#### `POST /api/v1/auth/tokens`

Erzeugt ein neues Token für den eingeloggten Benutzer (**nur mit Session-Cookie**, siehe Hinweis oben). Maximal 50 Tokens pro Benutzer (`409` darüber); ohne Freigabe auf einen Wissensbereich `403`. Antwort `201`.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `name` | `string`, 1–100 Zeichen | ja | Bezeichnung, z. B. „CI-Pipeline“ |
| `expires_in_days` | `int`, 1–3650 \| `null` | nein | Ablauf; `null`/fehlend = kein Ablauf |

```bash
curl -s -X POST https://ingest.example.com/api/v1/auth/tokens \
  -b cookies.txt \
  -H "Content-Type: application/json" \
  -d '{"name": "CI-Pipeline", "expires_in_days": 90}'
```

**Antwort (Beispiel)**

```json
{
  "id": "tok_8f2a…",
  "name": "CI-Pipeline",
  "token": "pd_9sQ3…",
  "token_prefix": "pd_9sQ3x",
  "created_at": "2026-09-27T09:00:00Z",
  "expires_at": "2026-12-26T09:00:00Z"
}
```

> **Wichtig:** Das Feld `token` erscheint nur in dieser einen Antwort. `GET /api/v1/auth/tokens` zeigt danach nur noch `token_prefix` — ein verlorenes Token muss durch ein neues ersetzt werden.

#### `GET /api/v1/auth/tokens` / `DELETE /api/v1/auth/tokens/{token_id}`

Auflisten bzw. Löschen eigener Tokens (ebenfalls nur mit Session-Cookie).

```bash
curl -s -X DELETE https://ingest.example.com/api/v1/auth/tokens/tok_8f2a... \
  -b cookies.txt
```

### Wissensbereiche (Collections)

Rollen an einem Wissensbereich: **owner** (Metadaten ändern, Freigaben verwalten, löschen), **member** (Dokumente hochladen/pflegen/zurückziehen) und **reader** (im Chat/Suche verwenden) — siehe ADR 0008.

#### `GET /api/v1/collections`

Alle Wissensbereiche, die der Aufrufer lesen darf (öffentliche, eigene Freigaben, als Admin: alle).

```bash
curl -s https://ingest.example.com/api/v1/collections \
  -H "Authorization: Bearer $INGEST_TOKEN"
```

#### `POST /api/v1/collections`

Legt einen neuen Wissensbereich an. Der Ersteller wird automatisch Owner.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `description` | `string` | **ja** (Zweck) | Kurzbeschreibung des Zwecks — leer/fehlend → `422 "description (purpose) is required"` |
| `name` | `string` | nein | Anzeigename; leer → fällt auf den Slug zurück |
| `slug` | `string` \| `null` | nein | eigener Kurzname (`a-z0-9-`); fehlt → wird generiert |
| `visibility` | `"public"` \| `"restricted"` \| `null` | nein | Default: `restricted`; `public` nur, wenn ausdrücklich gesendet |
| `responsible_team_id` | `string` \| `null` | nein | rein informativ, kein Recht |
| `classification` | `"public"` \| `"internal"` \| `"confidential"` | nein | Einstufung der Inhalte für die Such-API, Default `internal`. `public` heißt „darf Kunden gesagt werden“ und hat nichts mit `visibility` zu tun |
| `grants` | `list[{user_id? , team_id?, role}]` | nein | zusätzliche Freigaben; `role` ∈ `owner`/`member`/`reader` (Teams nie `owner`) |
| `chat_only` | `bool`, Default `false` | nein | „Nur im Chat“: Der Bereich ist für Such-API, OpenAI-kompatiblen Zugang, MCP und Weave-Tools-REST gesperrt |
| `review_interval_days` | `int`, 1–3650 \| `null` | nein | Intervall der regelmäßigen inhaltlichen Prüfung; `null` = keine |
| `memory_cards_enabled` | `bool`, Default `false` | nein | Frage-Antwort-Karten des Wissensgedächtnisses für diesen Bereich |
| `department`, `email`, `folder`, `subfolder`, `password` | `string` | nein | Verarbeitungsvorgaben bzw. optionaler Dokumentenschutz |

```bash
curl -s -X POST https://ingest.example.com/api/v1/collections \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "name": "Vertragsvorlagen",
        "description": "Vorlagen und Musterverträge für den Vertrieb",
        "responsible_team_id": "team_vertrieb",
        "grants": [{"team_id": "team_vertrieb", "role": "member"}]
      }'
```

```python
resp = requests.post(
    "https://ingest.example.com/api/v1/collections",
    headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    json={
        "name": "Vertragsvorlagen",
        "description": "Vorlagen und Musterverträge für den Vertrieb",
        "responsible_team_id": "team_vertrieb",
        "grants": [{"team_id": "team_vertrieb", "role": "member"}],
    },
)
resp.raise_for_status()
collection = resp.json()
print(collection["collection_id"], collection["slug"])
```

**Antwort (Beispiel, gekürzt)**

```json
{
  "collection_id": "coll_7a1c…",
  "slug": "vertragsvorlagen",
  "name": "Vertragsvorlagen",
  "description": "Vorlagen und Musterverträge für den Vertrieb",
  "visibility": "restricted",
  "classification": "internal",
  "role": "owner",
  "can_manage": true,
  "can_upload": true,
  "grants": [
    { "user_id": "usr_1", "name": "alice", "role": "owner", "team": "Vertrieb" },
    { "team_id": "team_vertrieb", "name": "Vertrieb", "role": "member" }
  ],
  "job_ids": []
}
```

> **Hinweis:** `description` ist fachlich der „Zweck“ des Wissensbereichs (siehe ADR 0008) — technisch heißt das Feld weiterhin `description`, nicht `purpose`.

#### `GET /api/v1/collections/{id}` / `PATCH /api/v1/collections/{id}`

`PATCH` ändert nur die mitgeschickten Felder (Rest bleibt unverändert); `grants` ersetzt die komplette Freigabeliste und muss mindestens einen Owner enthalten. Änderbar sind `name`, `description`, `visibility`, `responsible_team_id` (leerer String entfernt es), `grants`, `review_interval_days` (ausdrücklich `null` schaltet die Prüfung ab), `memory_cards_enabled`, `chat_only` und `classification`; der `slug` ist unveränderlich.

```bash
curl -s -X PATCH https://ingest.example.com/api/v1/collections/coll_7a1c... \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"description": "Aktualisierte Vertragsvorlagen 2026"}'
```

Den ganzen Bereich für Kunden freigeben (nur Besitzer und Administratoren; gilt für alle Dokumente ohne eigene Ausnahme und wirkt in der Suche normalerweise nach wenigen Sekunden, spätestens mit dem nächsten Abgleich):

```bash
curl -s -X PATCH https://ingest.example.com/api/v1/collections/coll_7a1c... \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"classification": "public"}'
```

#### `DELETE /api/v1/collections/{id}`

| Parameter | Typ | Bedeutung |
|---|---|---|
| `with_content` | `bool`, Default `false` | ohne dieses Flag nur leere Wissensbereiche löschbar |
| `confirm_name` | `string` \| `null` | muss bei `with_content=true` exakt dem Namen entsprechen |

```bash
curl -s -X DELETE "https://ingest.example.com/api/v1/collections/coll_7a1c...?with_content=true&confirm_name=Vertragsvorlagen" \
  -H "Authorization: Bearer $INGEST_TOKEN"
```

> **Wichtig:** Bereits freigegebene (released) Dokumente werden beim Löschen mit `with_content=true` automatisch aus dem Wissensindex zurückgezogen. Laufende Confluence-Importe, passwortgeschützte Dokumente sowie ein Bot oder eine aktive technische Identität, die diesen Slug noch nutzen, verhindern das Löschen — sonst würde ein späterer, gleichnamiger Wissensbereich deren Zugriff erben. Der Slug eines gelöschten Bereichs wird nie wieder vergeben.

### Glossar (Quellenkatalog)

Installationsweites Glossar interner Abkürzungen. Alle Routen setzen Portalzugang voraus (wie die übrigen Portal-Routen).

| Route | Wer | Wirkung |
|---|---|---|
| `GET /api/v1/glossary?q=&status=` | alle | freigegebene Einträge plus eigene Vorschläge; Admins sehen alle (`status=proposed` = Prüfliste). Antwort `{items, can_review}` |
| `POST /api/v1/glossary` | alle mit Browser-Sitzung (kein API-Token) | Vorschlag `{term, meaning, note}` → `status=proposed`; Admins dürfen `approve: true` senden. `409` bei gleicher Abkürzung (ohne Groß-/Kleinschreibung) mit gleicher Bedeutung |
| `PATCH /api/v1/glossary/{id}` | Admins | `term`, `meaning`, `note` ändern |
| `POST /api/v1/glossary/{id}/approve` / `…/reject` | Admins | freigeben bzw. ablehnen; Ablehnen entfernt den Eintrag aus allen Wissensbereichen |
| `DELETE /api/v1/glossary/{id}` | Admins | löschen, ebenfalls aus allen Wissensbereichen |
| `GET /api/v1/collections/{id}/glossary` | alle, die den Wissensbereich sehen | `{items: [{entry_id, term, meaning, note, override_meaning, effective_meaning}], can_edit}` |
| `PUT /api/v1/collections/{id}/glossary` | Eigentümer, Admins | ersetzt die Auswahl: `{items: [{entry_id, override_meaning}]}`; nur freigegebene Einträge (`422` sonst), leere `override_meaning` = kundenweite Bedeutung |

```bash
curl -s -X PUT https://ingest.example.com/api/v1/collections/coll_7a1c.../glossary \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items": [{"entry_id": "3f2c...", "override_meaning": "Krankenversicherung"}]}'
```

### Dokumente hochladen und verarbeiten

#### `POST /api/v1/collections/{id}/upload`

`multipart/form-data`-Upload einer einzelnen Datei in einen Wissensbereich. Erfordert mindestens die Rolle `member` oder eine technische Identität mit Scope `documents:write` für diesen Bereich.

| Formularfeld | Pflicht | Bedeutung |
|---|---|---|
| `file` | ja | die Datei |
| `tags` | nein | Tags, durch Komma oder Zeilenumbruch getrennt. Weave entfernt Leerzeichen, schreibt alles klein, kürzt jeden Tag auf 64 Zeichen (statt eines Fehlers) und entfernt danach Doppelte. Sie erscheinen in `GET /api/v1/jobs/{id}` und nach der Freigabe in `source.tags` der Suche. Das Upload-Formular des Portals hat dasselbe Feld |
| `profile_id` | nein | Verarbeitungsprofil; gesetzt, startet die Verarbeitung sofort (siehe unten) |
| `interactive` | nein, Default `false` | `true`: Jemand wartet auf das Dokument, es wird bevorzugt verarbeitet |
| `folder`, `subfolder` | nein | Ablageordner; leer = Vorgabe des Wissensbereichs |
| `transcript_instructions` | nein | Anweisungen zum Bereinigen eines `.vtt`-Besprechungsprotokolls durch das LLM des Wissensbereichs; bei anderen Dateitypen ohne Wirkung |

Mit dem optionalen Feld `profile_id` startet die Verarbeitung sofort mit diesem Profil; ohne das Feld wird nur hochgeladen und später über `…/start` gestartet. Eine technische Identität muss `profile_id` mitschicken (sonst `422 "profile_id is required for technical identities"`), weil sie `…/start` nicht aufrufen darf:

```bash
curl -s -X POST https://ingest.example.com/api/v1/collections/coll_7a1c.../upload \
  -H "Authorization: Bearer $WEAVE_WTI_TOKEN" \
  -F "file=@Vertragsvorlage.pdf" \
  -F "profile_id=ppocrv6_tiny"
```

Welche Profile eine Installation anbietet, nennt `GET /api/v1/paddle/capabilities` (mit Browser-Session oder `pd_`-Token, nicht mit `wti_`); die Administration gibt der Integration die passende ID mit. Ein unbekanntes Profil ergibt `422`.

Als Urheber erscheint dann die Identität. Das Dokument durchläuft denselben Prüf- und Freigabe-Workflow wie jedes andere; freigeben kann es nur eine Person.

```bash
curl -s -X POST https://ingest.example.com/api/v1/collections/coll_7a1c.../upload \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -F "file=@Vertragsvorlage.pdf" \
  -F "tags=vertrieb,vorlage"
```

```python
with open("Vertragsvorlage.pdf", "rb") as f:
    resp = requests.post(
        "https://ingest.example.com/api/v1/collections/coll_7a1c.../upload",
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        files={"file": f},
        data={"tags": "vertrieb,vorlage"},
    )
resp.raise_for_status()
print(resp.json())
```

**Antwort**

```json
{ "job_id": "job_4f9b…", "status": "PENDING" }
```

Mit `profile_id` kann zusätzlich `start_error` stehen: Die Datei ist gespeichert, aber die Verarbeitung ließ sich nicht einreihen; der Job bleibt `PENDING`.

Eine Datei mit demselben Namen wie ein vorhandenes Dokument im selben Wissensbereich wird dessen neue Version (`document_version` + 1, `previous_job_id`). Sie übernimmt die Tags der Vorgängerin, und die Tags des Uploads kommen hinzu; entfernen lassen sich Tags nur von Hand ([`PUT …/tags`](#put-apiv1portaldocumentsjob_idtags)). Ist der Inhalt identisch mit der neuesten Version, antwortet der Endpunkt mit `409` und `{"detail": "…", "duplicate_of": "<job_id>", "existing_version": <n>}`, ohne etwas zu speichern.

#### `POST /api/v1/collections/{id}/start`

Startet die Verarbeitung aller hochgeladenen, noch nicht gestarteten Dokumente eines Wissensbereichs mit einem gewählten Verarbeitungsprofil.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `profile_id` | `string`, min. 1 Zeichen | ja | Verarbeitungsprofil |
| `webhook_connection_id` | `string` \| `null` | nein | optionale Benachrichtigung bei Abschluss |

```bash
curl -s -X POST https://ingest.example.com/api/v1/collections/coll_7a1c.../start \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"profile_id": "ppocrv6_tiny"}'
```

**Antwort**

```json
{ "collection_id": "coll_7a1c…", "profile_id": "ppocrv6_tiny", "started_jobs": 3, "skipped_import_jobs": 0, "skipped_released_jobs": 1 }
```

Importierte Seiten und bereits freigegebene Dokumente startet der Endpunkt nicht erneut; er zählt sie in `skipped_import_jobs` bzw. `skipped_released_jobs`.

> **Hinweis:** Ohne mindestens ein hochgeladenes Dokument antwortet dieser Endpunkt mit `409 "No files uploaded to collection"`.

### Job- und Dokumentstatus

#### `GET /api/v1/jobs/{id}`

Status eines einzelnen Verarbeitungsjobs/Dokuments.

```bash
curl -s https://ingest.example.com/api/v1/jobs/job_4f9b... \
  -H "Authorization: Bearer $INGEST_TOKEN"
```

**Antwort (Beispiel, gekürzt)**

```json
{
  "id": "job_4f9b…",
  "original_filename": "Vertragsvorlage.pdf",
  "status": "FINISHED",
  "document_version": 1,
  "created_at": "2026-09-27T09:05:00Z",
  "updated_at": "2026-09-27T09:06:30Z",
  "owner": { "id": "usr_1", "username": "alice" },
  "tags": ["vertrieb", "vorlage"]
}
```

`status` ist eines von `PENDING`, `RUNNING`, `FINISHED`, `FAILED`.

> **Tipp:** Für Integrationen, die auf Fertigstellung warten, empfiehlt sich Polling auf diesen Endpunkt (kein Webhook-Push ist Teil dieser Integrator-Referenz, mit Ausnahme des optionalen `webhook_connection_id` bei `/start`).

### Weitere Dokument-Endpunkte

Alle sehen nur Dokumente, die der Aufrufer sehen darf; die nötigen Scopes einer technischen Identität nennt die [Scope-Tabelle](#technische-identitäten-ein-token-für-alle-drei-dienste).

| Route | Wirkung |
|---|---|
| `GET /api/v1/jobs` | Dokumente als `{items: [...]}` wie bei `GET /api/v1/jobs/{id}`. Parameter: `tag` (genau ein Tag, ohne Groß-/Kleinschreibung), `q` (Teil des Dateinamens), `status`, `from_date`, `to_date` (Datum des Uploads), `limit` (0–500), `offset` |
| `GET /api/v1/jobs/{id}/versions` | alle sichtbaren Versionen des Dokuments, neueste zuerst, mit `is_current` |
| `GET /api/v1/jobs/{id}/download`, `…/preview` | das erzeugte Markdown samt Frontmatter als Datei bzw. als Text; `download` antwortet `409`, solange der Job nicht `FINISHED` ist |
| `GET /api/v1/portal/documents` | Prüfliste mit Qualitätsnote und Freigabestatus; u. a. `collection_id`, `q`, `limit` (1–500, Default 50), `offset` |
| `GET /api/v1/portal/documents/{job_id}` | ein Dokument mit `markdown`, `markdown_sha256` (für die Freigabe), `classification`, `tags` (`{tags, can_edit}`, siehe [Tags eines Dokuments](#tags-eines-dokuments)) und Prüfdaten |
| `GET /api/v1/portal/collections/{id}/tags` | die Tags, die im Bereich schon verwendet werden, als `{items: [{name, count}]}`: je Tag die Zahl der Dokumente, gezählt wird nur die neueste Version jedes für den Aufrufer sichtbaren, nicht zurückgezogenen Dokuments. Häufigste zuerst, dann nach Name, höchstens 500. Wer den Bereich nicht lesen darf, bekommt `404` |
| `GET /api/v1/portal/indexing-status?job_id=…` | für 1–50 Dokumente (Parameter wiederholen) die Freigabe (`release`) und den Stand im Wissensindex (`indexing.state`, z. B. `pending`, `indexed`, `failed`, und `chunk_count`); unsichtbare und passwortgeschützte Dokumente fehlen |
| `POST /api/v1/portal/documents/{job_id}/reindex`, `POST /api/v1/portal/collections/{id}/reindex` | ein freigegebenes Dokument bzw. alle freigegebenen Dokumente eines Bereichs erneut an den Wissensindex übergeben; `409`, wenn das Dokument nicht freigegeben ist |

### Dokument freigeben (in den Wissensindex)

#### `POST /api/v1/portal/documents/{job_id}/release`

Gibt ein fertig verarbeitetes, geprüftes Dokument für die Wissenssuche/Chat frei.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `markdown_sha256` | `string` (64 Hex-Zeichen) | ja | Prüfsumme des zuletzt angesehenen Markdown-Stands, wie sie `GET /api/v1/portal/documents/{job_id}` im Feld `markdown_sha256` liefert (verhindert Freigabe eines veralteten Stands) |
| `accept_quality_warning` | `bool`, Default `false` | nein | muss `true` sein, wenn die Qualitätsprüfung „C“ ergeben hat |

```bash
curl -s -X POST https://ingest.example.com/api/v1/portal/documents/job_4f9b.../release \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"markdown_sha256": "3b1f2a...(64 Hex-Zeichen)"}'
```

**Antwort**

```json
{ "id": "rel_1a2b…", "created_at": "2026-09-27T09:10:00Z", "status": "pending", "released_by": "alice" }
```

Antwort `202 Accepted`; `status` läuft asynchron über `pending` → `sent`/`failed`. Ob das Dokument danach indiziert ist, zeigt `GET /api/v1/portal/indexing-status` (siehe [Weitere Dokument-Endpunkte](#weitere-dokument-endpunkte)). Eine wiederholte Freigabe desselben Stands liefert die bestehende Freigabe zurück.

> **Wichtig:** Der Job muss `FINISHED` sein, ein zugehöriger Wissensbereich muss bekannt sein, und der Aufrufer braucht mindestens die Rolle `member` auf diesem Wissensbereich (oder hat das Dokument selbst hochgeladen). Weicht `markdown_sha256` vom aktuellen Stand ab, antwortet der Endpunkt mit `409` — vorher also den aktuellen Markdown-Stand erneut abrufen. Ebenfalls `409`: eine neuere Version existiert, die Qualitätsprüfung blockiert, oder ein Import läuft noch. `503`: Die Übergabe an den Wissensindex ist nicht eingerichtet.

### Einstufung eines Dokuments

#### `PUT /api/v1/portal/documents/{job_id}/classification`

Legt für ein Dokument eine Ausnahme von der Einstufung seines Wissensbereichs fest. Sie darf strenger oder lockerer sein, gilt für alle Versionen und lässt sich schon vor der Freigabe setzen. Eine Synchronisierung behält sie, auch für Anhänge mit demselben Dateinamen. Geänderte Anhänge sind aber nach jeder Synchronisierung eigene Dokumente: Wartet schon eine neuere Fassung des Anhangs auf Freigabe, muss die Ausnahme auch dort gesetzt werden. Ein neu gestarteter Import legt eigene Dokumente ohne Ausnahme an. Nur Besitzer des Wissensbereichs und Administratoren; im Portal steht sie am Dokument unter „Weitergabe an Kunden“.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `classification` | `"public"` \| `"internal"` \| `"confidential"` \| `null` | ja | `public`: darf Kunden gesagt werden. `internal`: nur intern. `confidential`: vertraulich. `null` hebt die Ausnahme auf, dann gilt der Wert des Wissensbereichs |

```bash
curl -s -X PUT https://ingest.example.com/api/v1/portal/documents/job_4f9b.../classification \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"classification": "public"}'
```

**Antwort**

```json
{ "classification": "public", "space_classification": "internal", "can_edit": true }
```

Bei freigegebenen Dokumenten wirkt die Änderung meist innerhalb einer Minute in der Suche, ohne neue Indizierung. `403`: nicht Besitzer. `404`: Dokument nicht sichtbar. `409`: Eine neuere Version ist freigegeben; die Einstufung an dieser setzen. Den aktuellen Stand zeigt `GET /api/v1/portal/documents/{job_id}` im Feld `classification`.

### Tags eines Dokuments

#### `PUT /api/v1/portal/documents/{job_id}/tags`

Ersetzt die Tags eines Dokuments, für alle seine Versionen; das geht auch vor der Freigabe. Erlaubt ist das Administratoren, der Person, die das Dokument hochgeladen hat, sowie Mitgliedern und Besitzern des Wissensbereichs. Im Portal steht es am Dokument unter „Tags“.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `tags` | `list[string]`, höchstens 200 Einträge, je höchstens 200 Zeichen | ja | die neuen Tags. Weave entfernt Leerzeichen, schreibt alles klein, kürzt jeden Tag auf 64 Zeichen und entfernt leere und doppelte. `[]` entfernt alle Tags |

```bash
curl -s -X PUT https://ingest.example.com/api/v1/portal/documents/job_4f9b.../tags \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"tags": ["Vertrag", "preise"]}'
```

**Antwort**

```json
{ "tags": ["preise", "vertrag"], "can_edit": true }
```

`tags` ist die gespeicherte, sortierte Liste. Bei freigegebenen Dokumenten wirkt die Änderung meist innerhalb einer Minute in der Suche, ohne neue Indizierung. Weil die Tags der Linie gehören, schreibt der Endpunkt auch Tags aus einem Import in anderer Schreibweise klein, sobald sie mitgeschickt werden. `403`: keine Berechtigung. `404`: Dokument nicht sichtbar. `409`: Eine neuere Version ist freigegeben; die Tags an dieser setzen. `422`: mehr als 200 Einträge oder ein Eintrag über 200 Zeichen. Den aktuellen Stand zeigt `GET /api/v1/portal/documents/{job_id}` im Feld `tags`; `can_edit` sagt dort, ob der Aufrufer sie ändern darf.

Im Markdown-Editor des Portals ändert der Frontmatter-Schlüssel `tags` die Tags ebenso für alle Versionen, und zwar um das, was gegenüber dem geöffneten Text dazukam oder wegfiel. Erlaubt sind eine Liste von Texten oder ein Text mit Kommas, beides wird wie oben bereinigt; Zahlen und `true`/`false` in der Liste (YAML liest `[2024]` als Zahl) gelten als Text. `[]` oder `""` entfernt alle gezeigten. Jeder andere Wert, auch ein leerer Schlüssel (`tags:` ohne Wert), ergibt `422`. Fehlt der Schlüssel oder bleiben die Tags so, wie der Editor sie geöffnet hat, bleiben die Tags unverändert, auch in ihrer Schreibweise. Die Vorschau eines noch nicht freigegebenen Dokuments zeigt die gespeicherten Tags, die eines freigegebenen die Tags seiner Freigabe (die aktuellen stehen in `tags` der Detailansicht). Ändern sich die Tags eines noch nicht freigegebenen Dokuments, ändert sich auch sein `markdown_sha256`: eine vorher geöffnete Vorschau antwortet beim Freigeben oder Speichern mit `409` und muss neu geladen werden.

### Dokument löschen (inkl. Rückzug aus dem Index)

#### `DELETE /api/v1/jobs/{id}`

| Parameter | Typ | Bedeutung |
|---|---|---|
| `withdraw` | `bool`, Default `false` | **muss `true` sein**, wenn das Dokument bereits per `release` freigegeben wurde |
| `password` | `string` \| `null` | für passwortgeschützte Dokumente; besser als Header `X-Document-Password` (URL-kodiert) senden, der Vorrang hat und nicht in Zugriffsprotokollen landet |

```bash
curl -s -X DELETE "https://ingest.example.com/api/v1/jobs/job_4f9b...?withdraw=true" \
  -H "Authorization: Bearer $INGEST_TOKEN"
```

> **Wichtig:** Ohne `withdraw=true` schlägt das Löschen eines bereits freigegebenen Dokuments mit `409 "Job has an issued portal release and cannot be deleted"` fehl. Mit `withdraw=true` wird der Rückzug aus dem Wissensindex angestoßen — eine spätere erneute Freigabe desselben Jobs wird ignoriert (Tombstone), es muss ein neues Dokument hochgeladen werden.

### Bots (Fachseite/Owner)

#### `GET /api/v1/bots`

Die verwalteten Bots, deren Owner der Aufrufer ist (auch für Admins nur die eigenen).

```bash
curl -s https://ingest.example.com/api/v1/bots \
  -H "Authorization: Bearer $INGEST_TOKEN"
```

**Antwort (Beispiel, gekürzt)**

```json
{
  "items": [
    {
      "id": "rechtsberatung",
      "kind": "llm",
      "name": "Rechtsberatung intern",
      "description": "Beantwortet Fragen zu internen Richtlinien.",
      "enabled": true,
      "collections": ["vertragsvorlagen"],
      "require_sources": true,
      "no_context_reply": "Dazu finde ich leider keine Informationen.",
      "public": false,
      "grants": [{ "user_id": "usr_1", "name": "alice", "role": "owner" }],
      "updated_at": "2026-09-20T08:00:00Z"
    }
  ]
}
```

#### `PATCH /api/v1/bots/{bot_id}`

Owner pflegen Inhalt und Nutzerfreigaben ihres Bots — die technische Anbindung (Webhook, Geheimnis, Zeitlimit) bleibt Admins vorbehalten.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `description` | `string`, ≤ 4000 Zeichen \| `null` | nein | |
| `system_prompt` | `string`, ≤ 12000 Zeichen \| `null` | nein | |
| `collections` | `list[string]`, ≤ 500 \| `null` | nein | nur Wissensbereiche, die der Owner selbst lesen darf; eine leere Liste hebt die Einschränkung auf und ist Admins vorbehalten (`403` sonst) |
| `require_sources` | `bool` \| `null` | nein | |
| `no_context_reply` | `string`, 1–2000 Zeichen \| `null` | nein | |
| `min_score`, `clarify_below`, `weak_context_below` | `float`, 0–1 \| `null` | nein | Schwellen der Wissenssuche; ausdrücklich `null` setzt sie auf die Vorgabe von Weave-Runtime zurück |
| `query_rewrite` | `bool` \| `null` | nein | Frage vor der Suche umformulieren; ausdrücklich `null` = Vorgabe von Weave-Runtime |
| `uncertainty_hint` | `bool` \| `null` | nein | Unsicherheitshinweis in der Antwort |
| `public` | `bool` \| `null` | nein | `true` = für alle freigegeben |
| `grants` | `list[{user_id?, team_id?, role}]`, ≤ 500 \| `null` | nein | ersetzt die Nutzerfreigaben komplett; `role` hier ist die Bot-Rolle (`user`). Die Owner bleiben, wie die Administration sie gesetzt hat |

Unbekannte Felder ergeben `422`. Ein Bot, dessen Owner der Aufrufer nicht ist, liefert `404` (außer für Administratoren).

```bash
curl -s -X PATCH https://ingest.example.com/api/v1/bots/rechtsberatung \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"require_sources": true, "collections": ["vertragsvorlagen", "arbeitsrecht"]}'
```

> **Hinweis:** Ein Owner kann einem Bot nur Wissensbereiche zuordnen, die er selbst lesen darf (siehe „Bots antworten nur aus lesbaren Bereichen“ ganz oben) — Anlegen, Löschen und die technische Anbindung eines Bots bleiben in jedem Fall der Administration vorbehalten.

---

## Fehlercodes / Rate-Limits

Alle drei Dienste folgen demselben Grundmuster: Standard-HTTP-Statuscodes, Fehlermeldungen als `{"detail": "…"}` (FastAPI-Standard; bei `422` eine strukturierte Liste einzelner Feldfehler).

| Status | Bedeutung | Kommentar |
|---|---|---|
| `400` | Ungültige Anfrage | z. B. abgelaufener/bereits verwendeter Übergabe-Code bei der Weave-API-Anmeldung |
| `401` | Nicht authentifiziert | fehlender/ungültiger/abgelaufener Token oder Session; die genaue Ursache wird nie verraten |
| `403` | Kein Zugriff | z. B. Bot nicht freigegeben, oder Token-Verwaltung per Bearer-Token versucht (Weave-Ingest). Technische Identität: `scope not granted` (Scope fehlt), `not available for technical identities` (Endpunkt gesperrt), `bot not available` (Bot nicht zugeordnet) |
| `404` | Nicht gefunden | gilt auch für „gehört jemand anderem“ — bewusst ununterscheidbar von „existiert nicht“ |
| `409` | Konflikt | z. B. Slug bereits vergeben, Wissensbereich nicht leer, Dokument bereits freigegeben |
| `422` | Validierungsfehler | fehlendes Pflichtfeld, falsches Format (z. B. `description` leer, `slug` mit Großbuchstaben) |
| `429` | Rate-Limit erreicht | siehe unten |
| `502` | Vorgelagerter Dienst nicht erreichbar/fehlerhaft | Weave-API, wenn Weave-Runtime (Chat) oder Weave-Retrieval (Suche) nicht antwortet |
| `503` | Dienst (bewusst) nicht verfügbar | z. B. fehlend konfiguriertes Service-Secret, oder Weave-Ingest als Identitätsquelle nicht erreichbar (`wti_`-Token an Weave-API: `Identity authority unavailable`, später erneut versuchen) |

### Antwort-Header von Weave-API

| Header | Wann | Bedeutung |
|---|---|---|
| `X-Request-Id` | jede Antwort, auch `4xx` und `5xx` | eindeutige ID dieser Anfrage (32 Hex-Zeichen). Einen mitgeschickten Wert übernimmt Weave nicht. Dieselbe ID steht im Log von Weave-API; so lässt sich ein Telefonat abgleichen, ohne die Frage zu kennen |
| `X-RateLimit-Limit` | jede Antwort, die zum Limit zählt: auch `403`, `404`, `422`, `5xx` und Streams | Anfragen pro Minute für diesen Aufrufer |
| `X-RateLimit-Remaining` | ebenso | was in dieser Minute noch übrig ist |
| `X-RateLimit-Reset` | ebenso | ganze Sekunden bis zum Ende des Fensters, kein Zeitstempel. Aufgerundet, kann also 61 sein |
| `Retry-After` | `429` | Sekunden bis zum nächsten Versuch, derselbe Wert wie `X-RateLimit-Reset` |

Nicht gezählt und deshalb ohne `X-RateLimit-*`: `401`, `413`, Anfragen mit ungültigem JSON, `GET /health` und das Erscheinungsbild.

```
HTTP/1.1 429 Too Many Requests
X-Request-Id: 5f0c6a5e0d5c4b0f9a53c1f0e7b1d2a4
X-RateLimit-Limit: 600
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 17
Retry-After: 17

{"detail": "Rate limit exceeded"}
```

### Rate-Limits

| Dienst | Limit (Default) | Fenster | Schlüssel | Antwort bei Überschreitung |
|---|---|---|---|---|
| Weave-API | 30 Anfragen/Minute (`RATE_LIMIT_PER_MINUTE`); eine technische Identität kann ein eigenes Limit von 1 bis 6000 haben, ohne dass es für Personen steigt | festes 60-s-Fenster (an der Uhrzeit ausgerichtet), gezählt in der Datenbank von Weave-API (alle Instanzen teilen sich das Limit, ebenso alle `/v1/*`-Routen) | pro angemeldetem Nutzer bzw. pro technischer Identität | `429` mit `Retry-After` und `X-RateLimit-*` |
| Weave-Ingest | 60 Anfragen/Minute (`RATE_LIMIT_PER_MINUTE`) | festes 60-s-Fenster, über Redis (mehrere Instanzen teilen sich das Limit) | pro Client (i. d. R. IP) | `429 "Rate limit exceeded"` |
| Weave-Tools | kein eigenes Rate-Limit | — | — | — (Begrenzung liegt beim `X-Tools-Service-Token`-Ausgeber bzw. den vorgelagerten Diensten) |

> **Hinweis:** Ein festes Fenster erlaubt an der Fenstergrenze kurzzeitig bis zum Doppelten des Limits (Ende des einen, Anfang des nächsten Fensters).

> **Hinweis:** Ein hohes Limit macht die Suche nicht schneller. Der Reranker schafft nur wenige Suchen pro Sekunde, und zwar für alle Aufrufer zusammen; mehrere Hundert Suchen pro Minute brauchen deshalb `rerank: false` oder einen leistungsfähigeren Reranker.

> **Hinweis:** Bis Weave-API ein `wti_`-Token zum ersten Mal geprüft hat, zählt die Anfrage zusätzlich gegen ein Budget der Client-IP (`RATE_LIMIT_PER_MINUTE`). Gleichzeitige erste Anfragen mit demselben Token zählen dort einmal, solange Weave-Ingest zügig antwortet. Kurz nach einem Neustart von Weave-API kann eine Integration trotzdem einzelne `429` erhalten.

> **Hinweis:** Der Datei-Upload (`POST /api/v1/collections/{id}/upload`) ist in Weave-Ingest bewusst von der Rate-Begrenzung ausgenommen, damit ein Batch mit vielen Dateien nicht mittendrin blockiert wird.

> **Hinweis:** Das öffentliche Erscheinungsbild von Weave-API (`GET /v1/branding`, `GET /v1/branding/assets/{kind}`) hat keinen Nutzer, dem ein Limit zugerechnet werden könnte. Es ist nicht rate-limitiert; Weave-API hält die Antworten im Prozess vor (30 bzw. 300 Sekunden, ein `404` 30 Sekunden, andere Fehler 5 Sekunden) und fragt Weave-Ingest je Ressource höchstens einmal gleichzeitig.

---

## Nicht Teil dieser Referenz

Neben den oben beschriebenen Endpunkten bieten Weave-Ingest und Weave-API weitere, ausschließlich für den Betrieb gedachte Schnittstellen: Administrationsendpunkte (`/api/v1/auth/admin/*` in Weave-Ingest, u. a. Nutzer-, Team-, Provider- und technische-Identitäten-Verwaltung) sowie rein interne, dienst-zu-dienst genutzte Endpunkte (`/internal/*` bzw. `/api/v1/internal/*`, z. B. Token-Introspektion oder die Bot-Registry-Abfrage von Weave-Runtime). Diese sind absichtlich nicht Teil dieser Integrator-Referenz.

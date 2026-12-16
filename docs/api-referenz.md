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

In einer lokalen Docker-Compose-Umgebung (`deploy/docker-compose.weave.yml`) laufen die Dienste standardmäßig auf `localhost` mit den Ports `8004` (Weave-API), `8000` (Weave-Ingest), `8005` (Weave-Tools REST) und `8008` (Weave-Tools MCP). In einer echten Bereitstellung fragen Sie Ihren Plattformbetreiber nach den tatsächlichen Hostnamen.

Alle Antworten sind JSON, sofern nicht anders angegeben (Streaming-Endpunkte liefern `text/event-stream`).

## Swagger UI / OpenAPI

Weave-Ingest und Weave-API liefern ihre Schnittstellen interaktiv aus — direkt im Browser ausprobierbar:

| Dienst | Swagger UI | ReDoc | OpenAPI-Schema |
|---|---|---|---|
| Weave-Ingest | `https://ingest.example.com/docs` | `/redoc` | `/openapi.json` |
| Weave-API | `https://weave.example.com/docs` | `/redoc` | `/openapi.json` |

Lokal (Compose): `http://localhost:8000/docs` (Ingest) und `http://localhost:8004/docs` (API). Im Kubernetes-Cluster sind beide Dienste nur erreichbar, wenn `ingress.ingestBackend` bzw. `ingress.api` eingeschaltet ist; zum Ausprobieren genügt `kubectl port-forward svc/<release>-ingest-backend 8000:8000`.

Die Swagger UI dient vor allem als vollständige, stets aktuelle Routen- und Schema-Übersicht. Ein **Authorize**-Knopf fehlt bisher (die Dienste deklarieren kein Security-Schema im OpenAPI-Dokument); geschützte Endpunkte ruft man daher mit `curl` bzw. einem HTTP-Client und `Authorization: Bearer <Token>` auf (siehe [Authentifizierung](#authentifizierung)). Abschalten lässt sich die Dokumentation mit `API_DOCS_ENABLED=false` in `weave.yaml` (gilt für beide Dienste) — dann antworten `/docs`, `/redoc` und `/openapi.json` mit `404`. Das verbirgt nur die Routenliste; die Authentifizierung der Endpunkte selbst bleibt unverändert.

## Was geht per API

| Ich möchte … | Dienst | Endpunkt |
|---|---|---|
| Mit einem Bot chatten (einmalig oder gestreamt) | Weave-API | `POST /v1/chat`, `POST /v1/chat/stream` |
| Über einen OpenAI-kompatiblen Client chatten | Weave-API | `GET /v1/models`, `POST /v1/chat/completions` |
| Verfügbare Bots auflisten / Details ansehen | Weave-API | `GET /v1/bots`, `GET /v1/bots/{bot_id}` |
| Wissensbereiche sehen, die ich lesen darf | Weave-API | `GET /v1/collections` |
| In meinen lesbaren Wissensbereichen suchen (Treffer statt Bot-Antwort) | Weave-API | `POST /v1/search` |
| Eigene Konversationen einsehen/löschen | Weave-API | `GET /v1/conversations`, `DELETE /v1/conversations/{id}` |
| Eigenes Profil / UI-Sprache lesen und setzen | Weave-API | `GET /v1/me`, `PUT /v1/me/locale` |
| Eigene API-Tokens erstellen, auflisten, widerrufen | Weave-API | `GET/POST /v1/me/tokens`, `DELETE /v1/me/tokens/{id}` |
| Farben, Logo und Lade-Animation der Instanz lesen (ohne Anmeldung) | Weave-API | `GET /v1/branding`, `GET /v1/branding/assets/{kind}` |
| Als Agent/Skript in meinem eigenen Scope suchen | Weave-Tools | MCP `search`, `POST /api/v1/tools/search` |
| Als Agent/Skript meine lesbaren Collections auflisten | Weave-Tools | MCP `list_collections`, `GET /api/v1/tools/collections` |
| Einen Wissensbereich anlegen, pflegen, freigeben, löschen | Weave-Ingest | `POST/GET/PATCH/DELETE /api/v1/collections` |
| Dokumente in einen Wissensbereich hochladen und verarbeiten | Weave-Ingest | `POST /api/v1/collections/{id}/upload`, `POST /api/v1/collections/{id}/start` |
| Den Status eines hochgeladenen Dokuments prüfen | Weave-Ingest | `GET /api/v1/jobs/{id}` |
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
| | Weave-API | `GET /v1/collections`, `POST /v1/search` |
| `chat` | Weave-API | `GET /v1/bots`, `GET /v1/bots/{bot_id}`, `GET /v1/models`; `POST /v1/chat`, `/v1/chat/stream`, `/v1/chat/completions`; `GET`/`DELETE /v1/conversations` und `/v1/conversations/{id}`; `PUT`/`DELETE /v1/messages/{id}/feedback` |
| `documents:read` oder `documents:write` | Weave-Ingest | `GET /api/v1/collections`, `/api/v1/collections/{id}`, `/api/v1/jobs/{id}`, `/api/v1/portal/indexing-status` |
| `documents:read` | Weave-Ingest | `GET /api/v1/jobs`, `/api/v1/jobs/{id}/versions`, `…/download`, `…/preview`; `GET /api/v1/portal/documents`, `/api/v1/portal/documents/{job_id}`; `GET /api/v1/portal/releases/{release_id}/download` und `…/artifacts/{filename}` |
| `documents:write` | Weave-Ingest | `POST /api/v1/collections/{id}/upload`; `POST /api/v1/portal/documents/{job_id}/reindex`, `/api/v1/portal/collections/{id}/reindex` |

`GET /v1/me` geht ohne Scope und zeigt die eigenen Rechte. Alles andere antwortet `403`, insbesondere Token- und Benutzerverwaltung, das Freigeben, Ändern und Löschen von Dokumenten und `/v1/sources/passage`.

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

2. **Browser-Session (für Menschen in einer eigenen Chat-Oberfläche).** Nur nutzbar, wenn der Betreiber OIDC konfiguriert hat (`GET /v1/auth/oidc/login` → Provider-Login → `GET /v1/auth/oidc/callback` setzt ein httpOnly-Session-Cookie `weave_api_session`). Für eine eigene, auf einer anderen Domain laufende UI gibt es einen Cross-Origin-Übergabemechanismus (`return_to` + `POST /v1/auth/session/exchange`). Für serverseitige Integrationen ist ein Bearer-Token der richtige Weg.

> **Zugriff nur mit Freigabe:** Personen ohne Admin-Rolle brauchen mindestens eine **explizite** Freigabe (persönlich oder über eine Gruppe, beliebige Rolle) auf einen Wissensbereich. Ein öffentlicher Wissensbereich allein reicht nicht. Ohne Freigabe antwortet jede angemeldete Route mit `403` und `{"detail": "No knowledge space access"}` — für die Browser-Session ebenso wie für ein Personal-API-Token. Auch Weave-Tools/MCP behandelt ein solches Token als ungültig. Die Prüfung läuft bei jeder Anfrage: Eine neu erteilte Freigabe wirkt, sobald Weave-Retrieval sie übernommen hat. Im Portal (Weave-Ingest) gilt dieselbe Regel für die Browser-Session und für persönliche `pd_`-Tokens; ohne Freigabe lässt sich dort auch kein `pd_`-Token erzeugen und kein eigener Wissensbereich anlegen.

> **Wichtig:** Ein Bearer-Token hat auf jeder Route Vorrang vor einem Session-Cookie. Fehlt der `Authorization`-Header oder ist er nicht `Bearer …`-förmig, wird stattdessen das Session-Cookie geprüft.

> **Technische Identitäten** fallen nicht unter diese Regel: ihre Rechte sind allein die zugeordneten Scopes, Wissensbereiche und Bots. Ohne Wissensbereich antworten Suche und Liste leer statt mit `403`.

### Weave-Ingest

Auch hier zwei Zugangswege für Personen, beide über denselben `Authorization`-Header bzw. ein Session-Cookie (`weave_ingest_session`) geprüft; für Integrationen zusätzlich die [technische Identität](#technische-identitäten-ein-token-für-alle-drei-dienste) mit den Scopes `documents:*`:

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

Der MCP-Server (`/mcp`) verlangt **nur** den `Authorization`-Header — es gibt dort kein `X-Tools-Service-Token`.

Für `Authorization` akzeptiert Weave-Tools drei Arten von Tokens, rein an ihrer Form unterschieden:

| Token-Form | Herkunft | Beispiel |
|---|---|---|
| Persönliches Weave-API-Token | Weave-API-CLI (`app.cli create-token`) | ein undurchsichtiger String ohne Punkt |
| Delegations-Token | von Weave-Runtime kurzlebig ausgestellt, wenn ein Bot/Agentenfluss im Auftrag einer Person handelt | enthält genau einen Punkt (`payload.signatur`) |
| Technische Identität | von einer Administration in Weave-Ingest angelegt (`/api/v1/auth/admin/technical-identities`, nicht Teil dieser Integrator-Referenz), Scope `search` nötig | beginnt mit `wti_` |

> **Wichtig:** Egal welche Token-Art: Ein `collection`-Parameter bei `search` engt die Suche nur **innerhalb** der bereits zustehenden Rechte ein. Eine Collection außerhalb der eigenen Rechte liefert ein leeres Ergebnis — nie einen Fehler und nie einen Hinweis darauf, dass sie existiert.

---

## Weave-API — Chat-Gateway

Alle folgenden Endpunkte liegen unter der Basis-URL von Weave-API und verlangen einen gültigen Bearer-Token bzw. eine Session (siehe oben). Jeder Endpunkt ist zusätzlich pro Nutzer rate-limitiert (siehe „Fehlercodes & Rate-Limits“). Einzige Ausnahme ist das öffentliche Erscheinungsbild (siehe „Erscheinungsbild (öffentlich)“ am Ende dieses Abschnitts).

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

Mit einer technischen Identität liefert derselbe Endpunkt stattdessen deren Rechte — der schnellste Test, ob ein `wti_`-Token richtig eingerichtet ist:

```json
{
  "username": "cognigy-prod",
  "name": "cognigy-prod",
  "kind": "technical",
  "scopes": ["search", "chat"],
  "allowed_collections": ["vertragsvorlagen"],
  "allowed_bots": ["legal-support"]
}
```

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

Persönliche API-Tokens selbst verwalten. Nur mit `api.SELF_SERVICE_API_TOKENS_ENABLED: true` (Default: aus, dann `403` und kein **API-Zugang**-Knopf im Chat; bereits ausgestellte Tokens bleiben gültig). Die Antwort auf `POST` enthält das Token im Feld `token` — nur dieses eine Mal; `GET` listet danach nur Bezeichnung und Daten.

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

Hybride Suche über die Wissensbereiche, die der Aufrufer lesen darf — für Clients, die Treffer statt einer Bot-Antwort wollen. Gleiches Antwortformat wie `POST /api/v1/tools/search` (Weave-Tools). Die Rechte kommen ausschließlich aus den eigenen Zugangsdaten; eine `collection` außerhalb davon liefert ein leeres Ergebnis.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `query` | `string`, 1–2000 Zeichen | ja | Suchtext |
| `collection` | `string \| null` | nein | grenzt auf einen Wissensbereich ein — nur wirksam innerhalb der eigenen Rechte |
| `top_k` | `int`, 1–50 | nein | Kandidatenzahl pro Suchweg, Default dienstseitig |
| `final_k` | `int`, 1–50 | nein | Trefferzahl nach dem Reranking; darf ein gesetztes `top_k` nicht übersteigen (sonst `422`). Ohne `top_k` hebt der Dienst die Kandidatenzahl auf mindestens `final_k` an. Fehlt es, gilt der Dienst-Default, höchstens aber `top_k` |

```bash
curl -s -X POST https://weave.example.com/v1/search \
  -H "Authorization: Bearer $WEAVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "Kündigungsfrist", "top_k": 20, "final_k": 5}'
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
    "returned": 5, "rerank_error": false, "embedding_error": false, "timings_ms": { "embed": 12.3, "vector_search": 8.1, "fulltext_search": 3.4, "fuse": 0.2, "rerank": 95.0 }
  }
}
```

Jeder Treffer enthält neben `text` seinen `rank` (1-basierte Position nach Reranking), die `scores` der einzelnen Suchstufen (`vector`, `fulltext`, `rrf`, `rerank` — jeweils `null`, wenn die Stufe den Treffer nicht bewertet hat, z. B. kein Volltext-Treffer oder Reranking übersprungen) und in `source` weitere Metadaten: `heading_path` (Überschriftenpfad), `document_version`, `page_start`/`page_end`, `chunk_index`, `title`, `language`, `document_type`, `tags`, `source_kind`, `source_url`, `uploaded_at`, `fetched_at`, `legal_status` — alle optional, `null`/leer, wenn nicht vorhanden; `source_url` nur als `http(s)`-Link. `trace` fasst die Suche zusammen (effektive `top_k`/`final_k`, Kandidaten pro Suchweg, Anzahl nach Fusion/Reranking, `rerank_error`, `embedding_error` — `true`, wenn die Anfrage-Einbettung scheiterte und die Treffer nur aus der Volltextsuche stammen —, Laufzeiten in ms) und ist `null`, wenn Weave-Retrieval keinen Trace liefert.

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
  "answer": "Die ordentliche Kündigungsfrist beträgt laut Vorlage …",
  "sources": [
    { "source": "confluence", "original_filename": "Vertragsvorlage.pdf", "document_id": "doc-123", "chunk_id": 4, "score": 0.82 }
  ],
  "trace": { "intent": "knowledge", "confidence": 0.83, "needs_retrieval": true, "model": "gpt-4o", "router_mode": "rules" }
}
```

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
| `messages` | `list[{role, content}]` | ja, min. 1 Eintrag | `role` ∈ `system`/`user`/`assistant`; `system` wird verworfen (Systemprompt gehört dem Bot) |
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
| `query` | `string`, min. 1 Zeichen | ja | Suchtext |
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
    "returned": 5, "rerank_error": false, "embedding_error": false, "timings_ms": { "embed": 12.3, "vector_search": 8.1, "fulltext_search": 3.4, "fuse": 0.2, "rerank": 95.0 }
  }
}
```

Jeder Treffer enthält neben `text` seinen `rank` (1-basierte Position nach Reranking), die `scores` der einzelnen Suchstufen (`vector`, `fulltext`, `rrf`, `rerank` — jeweils `null`, wenn die Stufe den Treffer nicht bewertet hat, z. B. kein Volltext-Treffer oder Reranking übersprungen) und in `source` weitere Metadaten: `heading_path` (Überschriftenpfad), `document_version`, `page_start`/`page_end`, `chunk_index`, `title`, `language`, `document_type`, `tags`, `source_kind`, `source_url`, `uploaded_at`, `fetched_at`, `legal_status` — alle optional, `null`/leer, wenn nicht vorhanden; `source_url` nur als `http(s)`-Link. `trace` fasst die Suche zusammen (effektive `top_k`/`final_k`, Kandidaten pro Suchweg, Anzahl nach Fusion/Reranking, `rerank_error`, `embedding_error` — `true`, wenn die Anfrage-Einbettung scheiterte und die Treffer nur aus der Volltextsuche stammen —, Laufzeiten in ms) und ist `null`, wenn Weave-Retrieval keinen Trace liefert.

> **Tipp:** `document_id`/`chunk_id` sind stabile Kennungen — nützlich, um Treffer aus mehreren Suchen zu deduplizieren oder zu referenzieren.

---

## Weave-Ingest — Wissensbereiche verwalten & Dokumente einspielen

Alle Endpunkte hier verlangen entweder eine Browser-Session (Cookie) oder ein persönliches API-Token (`Authorization: Bearer pd_…`), siehe „Authentifizierung“ oben. Eine technische Identität (`wti_…`) erreicht nur die Routen aus der Scope-Tabelle dort, jeweils innerhalb ihrer Wissensbereiche; Antworten zu Wissensbereichen nennen ihr keine Personen oder Gruppen.

### Persönliche API-Tokens

#### `POST /api/v1/auth/tokens`

Erzeugt ein neues Token für den eingeloggten Benutzer (**nur mit Session-Cookie**, siehe Hinweis oben). Maximal 50 Tokens pro Benutzer.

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
  "token_prefix": "pd_9sQ3xy",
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
| `grants` | `list[{user_id? , team_id?, role}]` | nein | zusätzliche Freigaben; `role` ∈ `owner`/`member`/`reader` (Teams nie `owner`) |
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

`PATCH` ändert nur die mitgeschickten Felder (Rest bleibt unverändert); `grants` ersetzt die komplette Freigabeliste und muss mindestens einen Owner enthalten.

```bash
curl -s -X PATCH https://ingest.example.com/api/v1/collections/coll_7a1c... \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"description": "Aktualisierte Vertragsvorlagen 2026"}'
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

> **Wichtig:** Bereits freigegebene (released) Dokumente werden beim Löschen mit `with_content=true` automatisch aus dem Wissensindex zurückgezogen. Laufende Confluence-Importe, passwortgeschützte Dokumente sowie ein Bot oder eine aktive technische Identität, die diesen Slug noch nutzen, verhindern das Löschen — sonst würde ein späterer, gleichnamiger Wissensbereich deren Zugriff erben.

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
{ "collection_id": "coll_7a1c…", "profile_id": "ppocrv6_tiny", "started_jobs": 3 }
```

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

### Dokument freigeben (in den Wissensindex)

#### `POST /api/v1/portal/documents/{job_id}/release`

Gibt ein fertig verarbeitetes, geprüftes Dokument für die Wissenssuche/Chat frei.

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `markdown_sha256` | `string` (64 Hex-Zeichen) | ja | Prüfsumme des zuletzt angesehenen Markdown-Stands (verhindert Freigabe eines veralteten Stands) |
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

`status` läuft asynchron über `pending` → `sent`/`failed`.

> **Wichtig:** Der Job muss `FINISHED` sein, ein zugehöriger Wissensbereich muss bekannt sein, und der Aufrufer braucht mindestens die Rolle `member` auf diesem Wissensbereich. Weicht `markdown_sha256` vom aktuellen Stand ab, antwortet der Endpunkt mit `409` — vorher also den aktuellen Markdown-Stand erneut abrufen.

### Dokument löschen (inkl. Rückzug aus dem Index)

#### `DELETE /api/v1/jobs/{id}`

| Parameter | Typ | Bedeutung |
|---|---|---|
| `withdraw` | `bool`, Default `false` | **muss `true` sein**, wenn das Dokument bereits per `release` freigegeben wurde |
| `password` | `string` \| `null` | für passwortgeschützte Dokumente |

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
| `collections` | `list[string]`, ≤ 500 \| `null` | nein | nur Wissensbereiche, die der Owner selbst lesen darf |
| `require_sources` | `bool` \| `null` | nein | |
| `no_context_reply` | `string`, 1–2000 Zeichen \| `null` | nein | |
| `public` | `bool` \| `null` | nein | `true` = für alle freigegeben |
| `grants` | `list[{user_id?, team_id?, role}]`, ≤ 500 \| `null` | nein | ersetzt die Nutzerfreigaben komplett; `role` hier ist die Bot-Rolle (`user`) |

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
| `502` | Vorgelagerter Dienst nicht erreichbar/fehlerhaft | Weave-API, wenn Weave-Runtime nicht antwortet |
| `503` | Dienst (bewusst) nicht verfügbar | z. B. fehlend konfiguriertes Service-Secret, oder Weave-Ingest als Identitätsquelle nicht erreichbar (`wti_`-Token an Weave-API: `Identity authority unavailable`, später erneut versuchen) |

### Rate-Limits

| Dienst | Limit (Default) | Fenster | Schlüssel | Antwort bei Überschreitung |
|---|---|---|---|---|
| Weave-API | 30 Anfragen/Minute (`RATE_LIMIT_PER_MINUTE`) | festes 60-s-Fenster (an der Uhrzeit ausgerichtet), gezählt in der Datenbank von Weave-API (alle Instanzen teilen sich das Limit, ebenso alle `/v1/*`-Routen) | pro angemeldetem Nutzer bzw. pro technischer Identität | `429` mit Header `Retry-After: <Sekunden>` |
| Weave-Ingest | 60 Anfragen/Minute (`RATE_LIMIT_PER_MINUTE`) | festes 60-s-Fenster, über Redis (mehrere Instanzen teilen sich das Limit) | pro Client (i. d. R. IP) | `429 "Rate limit exceeded"` |
| Weave-Tools | kein eigenes Rate-Limit | — | — | — (Begrenzung liegt beim `X-Tools-Service-Token`-Ausgeber bzw. den vorgelagerten Diensten) |

> **Hinweis:** Ein festes Fenster erlaubt an der Fenstergrenze kurzzeitig bis zum Doppelten des Limits (Ende des einen, Anfang des nächsten Fensters).

> **Hinweis:** Der Datei-Upload (`POST /api/v1/collections/{id}/upload`) ist in Weave-Ingest bewusst von der Rate-Begrenzung ausgenommen, damit ein Batch mit vielen Dateien nicht mittendrin blockiert wird.

> **Hinweis:** Das öffentliche Erscheinungsbild von Weave-API (`GET /v1/branding`, `GET /v1/branding/assets/{kind}`) hat keinen Nutzer, dem ein Limit zugerechnet werden könnte. Es ist nicht rate-limitiert; Weave-API hält die Antworten im Prozess vor (30 bzw. 300 Sekunden, ein `404` 30 Sekunden, andere Fehler 5 Sekunden) und fragt Weave-Ingest je Ressource höchstens einmal gleichzeitig.

---

## Nicht Teil dieser Referenz

Neben den oben beschriebenen Endpunkten bieten Weave-Ingest und Weave-API weitere, ausschließlich für den Betrieb gedachte Schnittstellen: Administrationsendpunkte (`/api/v1/auth/admin/*` in Weave-Ingest, u. a. Nutzer-, Team-, Provider- und technische-Identitäten-Verwaltung) sowie rein interne, dienst-zu-dienst genutzte Endpunkte (`/internal/*` bzw. `/api/v1/internal/*`, z. B. Token-Introspektion oder die Bot-Registry-Abfrage von Weave-Runtime). Diese sind absichtlich nicht Teil dieser Integrator-Referenz.

# Vertrag: Technische Identitäten (Schritt 5)

**Vertrag-Version:** 1
**Status:** angenommen (Weave-Ingest und Weave-Tools sind in diesem Monorepo implementiert)
**Anbieter (Owner):** Weave-Ingest — verwaltet technische Identitäten (`services/ingest/backend/app/api/technical_identities.py`: Admin-CRUD, Token-Ausgabe/-Rotation/-Widerruf, Audit-Log) und beantwortet die Introspektion.
**Konsument (Caller dieses Vertrags):** Weave-Tools (`services/tools/app/services/scope.py`s `_resolve_technical_scope`), als dritter Zweig neben Personal- und Delegations-Token-Auflösung.

## Zweck

Schritt 5 unterscheidet drei Zugriffsmodelle auf Weave-Tools' Wissenssuche:

1. **Anwendung im Auftrag eines Menschen** → kurzlebiges Delegations-Token mit dem eingeschränkten Scope des Nutzers (existiert bereits, siehe `contracts/n8n-flow.md`).
2. **Eigenständige Integration** → **technische Identität** mit explizit gewährten Collections (dieser Vertrag).
3. **Externer KI-Agent** → dieselben Rechte über MCP, mit demselben Token-Format und derselben Prüfung wie 2.

Eine technische Identität ist kein Nutzerkonto und kein Bot: sie ist ein eigenständiger, administrierter Berechtigungsnachweis für ein System AUSSERHALB von Weave — z. B. ein externer MCP-Client oder eine standalone Integration, die per REST auf Weave-Tools zugreift. Eine neu angelegte Identität hat **keinen** Wissenszugriff, bis ein Administrator explizit Collections zuweist (`allowed_collections: []` per Default). Collection-Parameter in einer Anfrage dürfen diesen Umfang nur EINSCHRÄNKEN, nie erweitern — dieselbe Regel wie bei Personal- und Delegations-Token (siehe `contracts/n8n-flow.md`s "Grundregel Rechte").

Beide Oberflächen von Weave-Tools (MCP und REST) nutzen exakt dieselbe Rechteprüfung (`resolve_scope()`), also gilt dieser Vertrag für beide gleichermaßen — es gibt keinen separaten Code-Pfad für "MCP-Aufrufer" gegenüber "REST-Aufrufer".

## Token-Format

Ausgestellt von Weave-Ingest, nie von Weave-Tools selbst:

```
wti_<32+ Bytes urlsicherer Zufall>
```

Das Präfix `wti_` ("Weave Technical Identity") ist bewusst anders als Ingests eigene Personal-API-Tokens (`pd_...`, `services/ingest/backend/app/api/auth.py`) — Weave-Tools' `resolve_scope()` erkennt eine technische Identität AUSSCHLIESSLICH an diesem Präfix, rein strukturell (nach dem Delegations-Token-Test auf genau einen `.`, vor dem Fallback auf die Personal-Token-Introspektion bei Weave-API), nie an einem client-deklarierten "Typ"-Feld.

Wie ApiToken/Session wird NIE der Rohwert gespeichert — nur `sha256(token)` in `technical_identities.token_hash`. Der Rohwert wird genau einmal angezeigt: bei Erstellung (`POST /api/v1/auth/admin/technical-identities`) oder Rotation (`POST .../{id}/rotate`).

## Introspektions-Vertrag

`POST {INGEST_BASE_URL}/api/v1/internal/technical-identities/introspect`

**Auth:** `Authorization: Bearer <TOOLS_INTROSPECTION_TOKEN>` — ein statisches, geteiltes Service-Secret zwischen Weave-Tools (Caller) und Weave-Ingest (Verifier), analog zu `INTROSPECTION_SERVICE_TOKEN` zwischen Weave-Tools und Weave-API, aber ein eigenständiges Secret (andere Upstream-Instanz, anderer Identitäts-Speicher). Fehlt es oder ist es falsch: `503`/`401`.

**Request:**

```json
{"token": "wti_<raw-value-vom-aufrufer>"}
```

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
  "expires_at": null
}
```

`last_used_at` wird dabei höchstens einmal pro Minute aktualisiert (dieselbe Schranke wie bei Personal-API-Tokens). Ein abgelehnter Versuch (gefunden, aber widerrufen/deaktiviert/abgelaufen) erzeugt eine Audit-Zeile (`event: introspected_denied`); eine unbekannte Token-Zeichenkette nicht (es gibt keine `identity_id`, an die sich diese Zeile hängen ließe).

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

Eine technische Identität hat kein Team (`team`/`teams` bleiben `None`). Bei
Personal- und Delegations-Token tragen `team`/`teams` Weave-Ingest-Team-IDs
(`teams.id`), keine Teamnamen.

**„Nur im Chat“:** Wissensbereiche mit `chat_only` (siehe `contracts/chunk-store.md`, Tabelle `collections`) entfernt Weave-Ingest bei der Introspektion aus `allowed_collections` — auch wenn ein Administrator sie zugewiesen hat oder der Bereich erst nach der Zuweisung markiert wurde. Eine technische Identität ist immer ein externer Aufrufer und erhält solche Inhalte nie. Durch den Cache oben wirkt eine Änderung des Schalters hier nach spätestens `TECHNICAL_IDENTITY_CACHE_SECONDS`.

`scope.kind` dient vor allem Logging/Audit. Die Durchsetzung von `allowed_collections` ist für jede Art dieselbe generische Schnittmenge (`app/services/tools.py`s `list_collections_for_scope`/`search_for_scope`): eine angefragte Collection außerhalb von `allowed_collections` ergibt ein leeres Ergebnis, nie einen Fehler, nie einen Hinweis auf deren Existenz. Genau zwei dokumentierte Verzweigungen in `app/services/tools.py` lesen `scope.kind`, keine erweitert diese Grenze:

- `kind == 'technical'`: `search_for_scope` sendet `allowed_teams=None` an Weave-Retrieval (kein Team-Filter, weil eine technische Identität keine Team-Dimension hat); einzige Grenze bleibt `allowed_collections`. Das setzt die Invariante voraus, dass `allowed_collections` einer technischen Identität nie den Sentinel `__none__` (Dokumente ohne Collection) enthält: Weave-Ingest vergibt nur Slugs existierender Wissensbereiche (`_validate_collections` in `app/api/technical_identities.py`), sodass Altdokumente ohne Collection — die einzigen, auf die `allowed_teams` wirkt — unerreichbar bleiben.
- `kind == 'delegated'`: `list_collections_for_scope` fragt Weave-Retrieval mit `include_chat_only=true` (ein Chat-Delegations-Token darf „Nur im Chat“-Bereiche tragen); die Liste wird danach trotzdem auf `allowed_collections` geschnitten.

**Die eine dokumentierte Ausnahme von "nie cachen":** dieser Pfad hält einen In-Prozess-Cache mit TTL `TECHNICAL_IDENTITY_CACHE_SECONDS` (Default 45s, Bereich 30–60s), keyed auf `sha256(token)`. Ein widerrufenes/geändertes technisches Identität kann dadurch bis zu dieser TTL nachwirken — ein bewusster, begründeter Kompromiss (siehe `scope.py`s Modul-Docstring), NICHT auf Personal- oder Delegations-Token übertragen, wo Widerruf weiterhin sofort wirkt.

## Audit-Log

Zwei getrennte, sich ergänzende Audit-Spuren:

- **Weave-Ingest** (`technical_identity_audit`-Tabelle): eine Zeile pro Verwaltungsaktion (`created`, `rotated`, `revoked`, `updated`) mit Akteur (Admin-Username) und Details (nie das Token selbst), sowie pro abgelehntem Introspektions-Versuch (`introspected_denied`). Einsehbar im Admin-Tab „Technische Identitäten" pro Identität.
- **Weave-Tools** (strukturierte Log-Zeile, `app/services/tools.py`s `_audit`): eine Zeile pro Werkzeugaufruf (`list_collections`/`search`) mit `kind`, `caller` (identity_id/user_id), angefragter Collection und Trefferzahl oder `denied=True` — nie das Bearer-Token, nie Dokumenttext.

## Verwendung über MCP und REST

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
| Runtime → Ingest | `/api/v1/internal/chat-provider`, `…/chat-provider/endpoints`, `/api/v1/internal/bots` | `CHAT_CONFIG_SERVICE_TOKEN` | `CHAT_CONFIG_SERVICE_TOKEN` | `CHAT_CONFIG_SERVICE_TOKEN` |
| Knowledge → Ingest | Registry, Release-Download, `POST /quality/contradictions`, `/internal/chat-provider`, `/internal/retrieval-provider`, `/internal/knowledge-memory` | `WEAVE_KNOWLEDGE_INGEST_API_TOKEN` | `WEAVE_INGEST_API_TOKEN` | `KNOWLEDGE_INGEST_API_TOKEN` |
| API → Ingest | Release-Artefakte (Bilder), `POST /quality/signals` | `WEAVE_API_INGEST_TOKEN` | `INGEST_SERVICE_TOKEN` | `API_INGEST_TOKEN` |
| Retrieval → Ingest | `/internal/retrieval-provider` | `WEAVE_RETRIEVAL_INGEST_TOKEN` | `INGEST_API_TOKEN` | `RETRIEVAL_INGEST_TOKEN` |
| Ingest → Knowledge | `/api/v1/internal/{reindex, reindex/status, documents, stats, memory/status, memory/rebuild}` | `WEAVE_KNOWLEDGE_ADMIN_TOKEN` | `KNOWLEDGE_ADMIN_TOKEN` | `KNOWLEDGE_ADMIN_TOKEN` |
| API → Runtime | jede `/internal/*`-Route außer `/internal/bot-configs` | `RUNTIME_API_TOKEN` | `RUNTIME_API_TOKEN` | `RUNTIME_API_TOKEN` |
| Ingest → Runtime | `/internal/bot-configs` | `WEAVE_INGEST_RUNTIME_TOKEN` | `INGEST_RUNTIME_TOKEN` | `INGEST_RUNTIME_TOKEN` |
| API → Retrieval | `/collections`, `/releases/{id}/collection`, `/search`, `/passage` | `RETRIEVAL_API_TOKEN` | `RETRIEVAL_API_TOKEN` | `RETRIEVAL_API_TOKEN` |
| Runtime → Retrieval | `/search`, `/collections`, `/memory` | `WEAVE_RUNTIME_RETRIEVAL_TOKEN` | `RETRIEVAL_API_TOKEN` | `RUNTIME_RETRIEVAL_TOKEN` |
| Tools → Retrieval | `/collections`, `/search` | `WEAVE_TOOLS_RETRIEVAL_TOKEN` | `RETRIEVAL_API_TOKEN` | `TOOLS_RETRIEVAL_TOKEN` |

Das Ingest→Knowledge-Event-Geheimnis (`WEAVE_KNOWLEDGE_WEBHOOK_SECRET`,
Ingest `PORTAL_KNOWLEDGE_WEBHOOK_SECRET`, Knowledge
`WEAVE_INGEST_WEBHOOK_SECRET`) ist ausschließlich HMAC-Schlüssel für
`X-Weave-Ingest-Signature` und wird nie als Header oder Bearer gesendet.
Die Ingest-Worker erhalten kein Dienst-Token. Introspektions-Tokens
(`INTROSPECTION_SERVICE_TOKEN`, `TOOLS_INTROSPECTION_TOKEN`) und
`TOOLS_API_TOKEN` sind oben bzw. in `services/tools/README.md` beschrieben.
Kurzlebige signierte S2S-Tokens (ADR-0002) sind nicht umgesetzt.

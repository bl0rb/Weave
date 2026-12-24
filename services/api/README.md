# Weave-API

## Einordnung

Weave-API ist das **Bot-Gateway** und der zentrale Einstiegspunkt des Weave-Systems. Sie verwaltet Authentifizierung, Konversations-State und nutzt Weave-Runtime als Backend für Message-Processing. Die Produktoberfläche liegt in `services/chat`; optionale Integrationen können das OpenAI-kompatible Protokoll verwenden. Weave-API ist außerdem die **Identitäts-Autorität** des Gesamtsystems: sie besitzt `users`/`api_tokens` und bietet anderen Services eine Token-Introspection an, ohne diese Tabellen zu teilen.

## Zweck

- POST `/v1/chat`: Unified Chat-Endpunkt (bot_id, conversation_id, message) → answer + sources + trace
- POST `/v1/chat/stream`: dieselbe Konversation, gestreamt (`text/event-stream`) statt einer einzelnen JSON-Antwort — für eine eigene UI
- POST `/v1/chat/completions`: optionaler OpenAI-kompatibler, zustandsloser Shim (Modell = bot_id), inkl. `"stream": true`
- GET `/v1/models`: OpenAI-kompatible Modell-Liste, gespeist aus der Bot-Registry
- GET `/v1/collections`: die Collections, die der aufrufende Nutzer (über sein Team) lesen darf — proxied zu Weave-Retrievals Collections-Lese-Autorität
- POST `/v1/search`: Hybridsuche nur über die Collections, die der Aufrufer lesen darf (Treffer statt Bot-Antwort, z. B. für die Desktop-App oder einen Sprachbot)
- GET `/v1/search/statistics`: wie die Suchen gelaufen sind, für Admins und die Besitzer eines Wissensbereichs; PUT `/v1/search/{request_id}/feedback`: Treffer einer eigenen Suche bewerten ([ADR-0013](../../docs/adr/0013-such-statistik.md))
- GET `/health?deep=1`: ob eine Suche möglich ist und ob Einbettungen und Reranker antworten, öffentlich
- GET `/v1/sources/passage`: die zitierte Textstelle einer Quelle samt Nachbarabschnitten („Textstelle öffnen“), proxied zu Weave-Retrieval mit denselben Leserechten wie die Suche
- PUT/DELETE `/v1/messages/{message_id}/feedback`: Rückmeldung zu einer Antwort (Hilfreich/Falsch/Veraltet); wird anonym als Qualitätssignal an Weave-Ingest weitergereicht (Prüfaufgaben für Wissensverantwortliche, `QUALITY_SIGNALS_ENABLED`, Default `true`)
- GET `/v1/branding`, GET `/v1/branding/assets/{kind}`: das Erscheinungsbild der Instanz (Farben, Logo, Lade-Animation) aus Weave-Ingest, öffentlich und nur lesend, für den Chat und die Desktop-App
- GET/DELETE `/v1/conversations`, GET/DELETE `/v1/conversations/{id}`: eigene Konversationen auflisten, lesen, löschen (`app/api/conversations.py`)
- GET `/v1/bots`, GET `/v1/bots/{bot_id}`: Bot-Registry aus Weave-Runtime (`502`, wenn Weave-Runtime nicht antwortet)
- GET/POST `/v1/me/tokens`, DELETE `/v1/me/tokens/{token_id}`: eigene Personal-API-Tokens verwalten — nur mit angemeldeter Sitzung (nicht mit einem API-Token) und nur bei `SELF_SERVICE_API_TOKENS_ENABLED=true`, sonst `403`; höchstens 20 je Nutzer (`409`), `{ label (1–100), expires_in_days? (1–3650, Default 90, null = ohne Ablauf) }` (`app/api/me.py`)
- GET `/v1/portal/releases/{release_id}/artifacts/{filename}`: Bilder einer Wissensportal-Freigabe aus Weave-Ingest, nur wenn der Aufrufer den Wissensbereich lesen darf (sonst `404`), mit `INGEST_SERVICE_TOKEN` (`app/api/portal_artifacts.py`)
- GET `/docs`, `/redoc`, `/openapi.json`: nur bei `API_DOCS_ENABLED=true` (Default `false`, sonst `404`)
- POST `/internal/tokens/introspect`: service-zu-service Token-Introspection für andere Weave-Dienste (z. B. einen künftigen MCP-Dienst)
- OIDC + API-Token Authentifizierung (nach Weave-Ingest-Muster), dazu technische Identitäten (`wti_…`) für Integrationen ohne Person; alternativ die Anmeldung über Weave-Ingest (`/v1/auth/ingest/login`, `/v1/auth/ingest/callback`, aktiv bei gesetztem `INGEST_LOGIN_URL` und `INGEST_API_URL`, ADR-0006)
- Rate-Limiting pro User; eine technische Identität kann ein eigenes Limit haben
- Konversations-State-Verwaltung (Users, Bots, Conversations, Messages)
- Session-Handling und Audit-Logging

## Verantwortlichkeiten

- Authentifizierung und Token-Validierung
- Konversations-Persistierung in PostgreSQL
- Request-Routing zu Weave-Runtime
- Rate-Limiting und Quota-Enforcement
- Error-Handling und HTTP-Status-Mapping
- Metriken und Request-Tracing

## Nicht-Ziele / Abgrenzung

- **Keine Indexierung**: Weave-Knowledge und Weave-Retrieval verwalten Indizes
- **Kein Bot-Management**: Bots sind in Weave-Runtime konfiguriert
- Keine Tool-Ausführung: Tools sind Aufgabe von Weave-Tools
- Keine Chat-Intelligenz: Business-Logik gehört zu Weave-Runtime

## Schnittstellen

**Input:**
- POST `/v1/chat`: { bot_id, conversation_id, message, collections? }
- POST `/v1/chat/stream`: derselbe Body wie `/v1/chat`
- POST `/v1/chat/completions`: { model (= bot_id), messages[], stream? } — OpenAI-Chat-Completions-Format, zustandslos, keine Persistierung, **kein** `collections`-Feld (siehe unten)
- GET `/v1/models`: kein Body
- GET `/v1/collections`: kein Body — die Team-Zugehörigkeit kommt aus dem Bearer-Token/der Session des Aufrufers, nie aus einem Parameter
- GET `/v1/me`: kein Body — das eigene Profil des Aufrufers
- PUT `/v1/me/locale`: { locale: "de" | "en" | null } — eigene UI-Sprachpräferenz setzen/löschen
- POST `/v1/search`: { query, collection? | collections?, filters?, top_k?, final_k?, rerank?, min_score?, score_basis?, mode?, semantic_weight?, language?, query_rewrite?, dedupe?, max_chars_per_hit?, snippet?, timeout_ms? } — Grenzen und Kombinationsregeln (`422`) in `docs/api-referenz.md`. `collection`/`collections`/`filters` können den lesbaren Bereich nur einschränken; eine nicht lesbare Collection liefert eine leere Trefferliste. `filters` kennt genau `tags` (mindestens einer davon am Dokument), `document_type`, `language`, `source` (Original-Dateiname oder Adresse), `document_ids`, `max_classification` (`public` | `internal` | `confidential`) und `valid_at`; ein unbekanntes Feld ist `422` (`SearchFilters` in `app/schemas/search.py`). `filters.valid_at` ist ohne Angabe heute (UTC), `null` schaltet die Prüfung ab. Bei einer technischen Identität füllen deren Such-Vorgaben nicht gesendete Felder, `max_classification` ist eine Grenze (`_with_identity_settings` in `app/api/search.py`)
- GET `/v1/search/statistics?collection=&identity_id=&days=` (1–30, Default 30)
- PUT `/v1/search/{request_id}/feedback`: { hits: [{ rank, rating: "useful" | "not_useful" }] } (1–50) — fremde, unbekannte oder abgelaufene Suche und unbekannter `rank` → einheitlich `404`
- Native Apps (`NATIVE_LOGIN_ENABLED=true`, RFC 8252): beide Login-Wege akzeptieren zusätzlich `return_to=http://127.0.0.1:<port>/callback` (oder `[::1]`) — nur zusammen mit `code_challenge` (PKCE S256). Der Einmal-Code lässt sich dann nur mit dem passenden `code_verifier` einlösen. Die App schickt das Sitzungs-Token danach wie die Chat-Oberfläche als Sitzungs-Cookie: `__Host-weave_api_session` bei https-`WEAVE_API_PUBLIC_BASE_URL`, sonst `weave_api_session`. Weave Desktop kennt diese Einstellung nicht und schickt beide Namen.
- GET `/v1/sources/passage?document_id=<uuid>&chunk_id=<int>&context=<0..3>` (Default `context=1`) — ungültige IDs, nicht lesbare, unbekannte oder ersetzte Dokumente → einheitlich `404`, Weave-Retrieval nicht erreichbar → `502`
- PUT `/v1/messages/{message_id}/feedback`: { rating: "helpful" | "wrong" | "outdated", comment? (max. 2000 Zeichen) } — nur für Antworten (`assistant`) in eigenen Konversationen, sonst `404`; DELETE nimmt die Rückmeldung zurück (`204`, idempotent)
- POST `/internal/tokens/introspect`: { token } — hinter einem eigenen Service-Token, nicht dem End-Nutzer-Bearer-Token
- GET `/v1/branding`: kein Body, **keine Anmeldung**
- GET `/v1/branding/assets/{kind}` (`kind` = `logo` | `busy`): kein Body, **keine Anmeldung**; optional `If-None-Match`
- GET `/v1/auth/oidc/login`, GET `/v1/auth/oidc/callback`, POST `/v1/auth/logout`: OIDC-Browser-Session (siehe "OIDC-Anmeldung einrichten" unten) — kein Body, die `oidc`-Routen nur wenn `OIDC_ISSUER`/`OIDC_CLIENT_ID` gesetzt sind und die Weave-Ingest-Anmeldung nicht konfiguriert ist, `logout` bei einem der beiden Anmeldewege, sonst `404`. `GET /v1/auth/ingest/login` und `/v1/auth/ingest/callback` sind das Gegenstück für die Anmeldung über Weave-Ingest (`INGEST_LOGIN_URL`, `INGEST_API_URL`, `INGEST_HANDOFF_SECRET`). `GET /v1/auth/oidc/login` akzeptiert zusätzlich einen optionalen `return_to`-Query-Parameter (siehe "Cross-Origin-Übergabe" unten)
- POST `/v1/auth/session/exchange`: { code, code_verifier? } — tauscht einen Übergabe-Code aus der Cross-Origin-Übergabe gegen ein echtes Sitzungs-Token; ebenfalls nur erreichbar, wenn OIDC oder die Weave-Ingest-Anmeldung konfiguriert ist, sonst `404`

**Output:**
- POST `/v1/chat`: JSON `{ answer, sources[], trace, created_at, conversation_id, message_id }` — `message_id` ist die ID der gespeicherten Antwort (für `/v1/messages/{message_id}/feedback`); das `done`-Ereignis von `/v1/chat/stream` trägt sie ebenfalls (`{"type":"done","message_id":…}`)
- GET `/v1/conversations/{id}`: jede Nachricht trägt zusätzlich `feedback: { rating, comment, updated_at } | null` (die eigene Rückmeldung)
- GET `/v1/sources/passage`: `{ document_id, source_job_id, title, original_filename, document_version, source_kind, source_url, collection, target_chunk_id, chunks: [{ chunk_id, chunk_index, heading_path, page_start, page_end, text, is_target }] }`
- PUT `/v1/messages/{message_id}/feedback`: `{ message_id, rating, comment, updated_at }`
- POST `/v1/chat/stream`: `text/event-stream` (`trace`/`delta`/`sources`/`done`/`error`-Ereignisse, nach dem ersten `done` eines Gesprächs noch `title`), Header `X-Conversation-Id`
- POST `/v1/chat/completions`: JSON im OpenAI-Format `{ id, object, created, model, choices[], usage? }`, oder — mit `"stream": true` — `text/event-stream` aus `chat.completion.chunk`-Ereignissen + `[DONE]`
- **Kennzeichnung der Antwort (`notices`)**: Ist ein Wissensbereich am Agenten gekennzeichnet (z. B. „Nur intern – nicht an Kunden weitergeben“) und stützt sich die Antwort auf eine Quelle daraus, trägt sie die Hinweise als Metadaten: `notices: string[]` in der `/v1/chat`-Antwort und an jeder Nachricht von `GET /v1/conversations/{id}` (sonst `[]`), `notices` am `sources`-Ereignis von `/v1/chat/stream` (nur wenn gekennzeichnet) und bei `/v1/chat/completions` als `weave: { notices }` — in der JSON-Antwort bzw. am letzten Chunk (mit `finish_reason`), nur wenn gekennzeichnet; eine ungekennzeichnete Antwort bleibt exakt im OpenAI-Format. Die einzelne Quelle trägt ihren Hinweis zusätzlich als `sources[].notice`.
- **Wissensbereiche der Antwort (`knowledge_spaces`)**: Liste `{ collection, refs, notice }` der Wissensbereiche, aus denen die Quellen der Antwort stammen, in der Reihenfolge ihres ersten Auftretens; `refs` sind die Nummern der Quellen, die der Text als `[N]` zitiert. Clients färben jeden Bereich nach seiner Position in der Liste ein, so ist bei gemischten Antworten sichtbar, welcher Text woher stammt. Immer an der `/v1/chat`-Antwort und an jeder Nachricht von `GET /v1/conversations/{id}`; am `sources`-Ereignis von `/v1/chat/stream` und unter `weave` bei `/v1/chat/completions` nur, wenn die Antwort gekennzeichnet ist oder mehr als einen Wissensbereich nutzt (dann zusammen mit `notices`).
- GET `/v1/models`: JSON im OpenAI-Format `{ object: "list", data: [{ id, object, created, owned_by }, ...] }`
- GET `/v1/collections`: JSON-Array `[{ slug, name, description, public }, ...]` — Weave-Retrievals eigenes `CollectionOut`, unverändert durchgereicht
- POST `/v1/search`: `{ api_version: 2, query, results: [{ rank, text, text_truncated, scores, source }], trace }`; alle Felder von `source` (u. a. `classification`, `review_state`, `valid_until`, `citation_id`) und `trace` (u. a. `request_id`, `degraded`) in `docs/api-referenz.md` und `app/schemas/search.py`
- GET `/v1/search/statistics`: `{ first_day, last_day, total, spaces, identities, people, questions_without_hits, found_documents, unfound_documents, scores }` (`app/schemas/search_statistics.py`); PUT `/v1/search/{request_id}/feedback`: `204`
- Jede Antwort trägt `X-Request-Id`, jede auf das Rate-Limit angerechnete zusätzlich `X-RateLimit-Limit`, `-Remaining` und `-Reset`, ein `429` auch `Retry-After` (`app/core/request_id.py`, `app/core/ratelimit.py`)
- GET `/v1/me`: `{ username, locale, chat_url, api_tokens_enabled }` — `api_tokens_enabled` spiegelt `SELF_SERVICE_API_TOKENS_ENABLED` (Default `false`: GET/POST/DELETE `/v1/me/tokens` antworten `403`, der Chat blendet „API-Zugang“ aus); `chat_url` ist `CHAT_PUBLIC_URL` (Herkunft des Web-Chats, ohne abschließenden `/`) oder `null`, wenn nicht gesetzt; die Desktop-App verlinkt damit Unterhaltungen (`<chat_url>/?conversation=<id>`)
  Mit einer technischen Identität stattdessen `{ username, name, kind: "technical", scopes, allowed_collections, allowed_bots, search_defaults, rate_limit_per_minute, log_search_questions }`
- PUT `/v1/me/locale`: `{ locale }` bei Erfolg; `422` bei ungültigem Wert; `503` (Wert bleibt lokal unverändert), wenn der Aufrufer über Weave-Ingest authentifiziert ist und Weave-Ingest nicht erreichbar/konfiguriert ist
- POST `/internal/tokens/introspect`: `{ active: true, user_id, username, team, is_admin }` bei gültigem Token, sonst `{ active: false }` (immer HTTP 200)
- GET `/v1/auth/oidc/login`: `302` zum Provider, setzt ein kurzlebiges signiertes State-Cookie
- GET `/v1/auth/oidc/callback`: `302` nach `/` und setzt das Session-Cookie (`weave_api_session`, httpOnly; bei https-`WEAVE_API_PUBLIC_BASE_URL` `__Host-weave_api_session`, die Flow-Cookies dann `__Secure-weave_api_oidc_state`/`__Secure-weave_api_ingest_state`) — bei gültigem `return_to` stattdessen `302` nach `<return_to>?code=<code>` (siehe unten), dann **ohne** Session-Cookie; ein `return_to` im State, das nicht mehr gegen die Allowlist validiert, liefert `400`
- POST `/v1/auth/session/exchange`: `{ session_token, expires_at }` bei gültigem, noch nicht verbrauchtem und nicht abgelaufenem Code, sonst generisch `400` (ununterscheidbar, ob unbekannt/abgelaufen/bereits verbraucht)
- POST `/v1/auth/logout`: `{ "status": "ok" }`, löscht Session-Zeile und Cookie
- GET `/v1/branding`: immer `200`, `{ primary_color, accent_color, palette: { light, dark } | null, logo, busy, updated_at }` (siehe "GET /v1/branding" unten)
- GET `/v1/branding/assets/{kind}`: die Datei (`image/svg+xml`, `image/gif` oder `image/png`) mit Sandbox-CSP, `304` bei passendem `If-None-Match`, `404` ohne Datei, `502` bei Fehlern von Weave-Ingest

**Abhängigkeiten:**
- Weave-Runtime: Message-Verarbeitung; mit `query_rewrite` auch das Umformulieren der Suchfrage (`POST /internal/search-query`)
- Weave-Retrieval: Collections-Lese-Autorität (GET `/v1/collections`), Suche, Dokumenttitel der Such-Statistik, Zustand von Einbettungen und Reranker
- Weave-Ingest: Erscheinungsbild (öffentliches GET `/api/v1/branding` und `/api/v1/branding/assets/{kind}`, ohne Token, über `INGEST_API_URL`); mit `INGEST_SERVICE_TOKEN` Release-Bilder, Qualitätssignale, die Introspektion technischer Identitäten und die Wissensbereiche, die eine Person besitzt (Such-Statistik)
- PostgreSQL: Konversations-Persistierung
- OIDC-Provider (optional, siehe unten) oder Personal-API-Token
- Weave Chat (`services/chat`) oder ein optionaler OpenAI-kompatibler Client

## Entwicklung

Das Backend liegt unter `backend/` und folgt demselben Layout wie die
anderen Weave-Services (`app/{core,models,schemas,api,services}`,
`alembic/`, `tests/`).

### Setup

```bash
cd backend
python3.12 -m venv ../.venv
../.venv/bin/pip install -r requirements.txt
cp ../.env.example ../.env   # und Werte anpassen
```

`SECRET_KEY` muss gesetzt sein (mindestens 32 Zeichen, etwa
`openssl rand -hex 32`): mit dem eingebauten Default oder einem kürzeren
Wert verweigert der Service den Start. Nur für einen lokalen Dev-Server
hebt `ALLOW_INSECURE_DEV_SECRET_KEY=true` das auf. Request-Bodies über
`MAX_REQUEST_BODY_BYTES` (Default 1 MiB) werden mit 413 abgewiesen.

Ohne weitere Konfiguration läuft der Service gegen eine lokale SQLite-Datei
(`DATABASE_URL`-Default) -- für eine echte Bereitstellung eine eigene
`weave_api`-PostgreSQL-Datenbank verwenden (ADR-0004: eine Database pro
Service, keine geteilten Tabellen).

### Tests

```bash
cd /pfad/zu/Weave-API
.venv/bin/python -m pytest backend/tests -q
```

Die Testsuite läuft komplett gegen SQLite (kein Postgres nötig) -- inklusive
eines eigenen `alembic upgrade head`/`downgrade base`-Durchlaufs gegen eine
frische SQLite-Datei (`backend/tests/test_migrations.py`).

### Alembic

```bash
cd backend
../.venv/bin/alembic upgrade head      # Migrationen anwenden
../.venv/bin/alembic downgrade base    # zurückrollen
../.venv/bin/alembic revision -m "..."  # neue Migration anlegen
```

`DATABASE_URL` (Env-Var oder `.env`) bestimmt das Ziel; ohne echte Postgres-
Verbindung läuft `alembic upgrade head` gegen die konfigurierte SQLite-Datei.

### CLI

Es gibt noch keine Selbstregistrierung -- Nutzer und ihre API-Tokens werden
über eine kleine Verwaltungs-CLI angelegt (`app/cli.py`):

```bash
cd backend
../.venv/bin/python -m app.cli create-user --username alice [--team <weave-ingest-team-id>]
../.venv/bin/python -m app.cli create-token --username alice [--expires-days 30]
../.venv/bin/python -m app.cli disable-user --username alice   # sperrt und löscht Tokens/Sitzungen
```

Beide Befehle geben das rohe Bearer-Token genau EINMAL auf stdout aus --
gespeichert wird ausschließlich `sha256(token)` (`ApiToken.token_sha256`);
ein verlorenes Token ist nicht wiederherstellbar, nur durch `create-token`
ersetzbar.

`--team` (optional) ist die Weave-Ingest-Team-ID (`teams.id`, abrufbar über
Weave-Ingests `GET /api/v1/directory/teams`; kein Teamname) und
die Team-Zugehörigkeit, die dieses
Gateway an jeder Stelle propagiert, an der Team-Kontext gebraucht wird:
als `user.team` in `POST /v1/chat`s Aufruf an Weave-Runtimes eigene
`allowed_teams`-Prüfung, und als `team`-Query-Parameter, den
`GET /v1/collections` an Weave-Retrievals Collections-Lese-Autorität
weiterreicht, um zu bestimmen, welche Collections dieser Nutzer lesen darf.
Ein Nutzer ohne `--team` sieht dort nur öffentliche Collections
(`visibility == "public"`, siehe `contracts/chunk-store.md`) -- ein
über die CLI angelegter lokaler Nutzer hat zudem kein bekanntes
Weave-Ingest-`subject`, sieht also auch keine ihm persönlich per
`read_users` freigegebenen Collections (nur der öffentliche und der
Team-Anteil der Regel gilt, siehe `contracts/internal-chat.md`). Es
gibt noch kein `--admin`-Flag -- ein `is_admin`
gesetzter Nutzer (siehe `POST /internal/tokens/introspect` unten) muss
aktuell direkt in der Datenbank markiert werden.

### Technische Identitäten

Ein Bearer mit dem Präfix `wti_` gehört zu keiner Person: Weave-API fragt
Weave-Ingest (`POST /api/v1/internal/technical-identities/introspect`, mit
`INGEST_API_URL` und `INGEST_SERVICE_TOKEN`), was ein Admin ihm erlaubt hat
(`app/services/technical_identity.py`). Das Ergebnis gilt
`TECHNICAL_IDENTITY_CACHE_SECONDS` (Default 45, 0–60); ein Widerruf wirkt also
spätestens danach. Antwortet Weave-Ingest nicht, ist die Antwort `503`
`Identity authority unavailable`, nie ein stiller Zugriff.

In `users` entsteht beim ersten Aufruf eine Zeile mit `kind='technical'` und
der Identitäts-ID als Schlüssel; Rate-Limit, Konversationen und Feedback hängen
daran. Anmelden oder API-Tokens bekommen kann sie nicht. Welche Route welchen
Scope braucht, steht in `TECHNICAL_ROUTE_SCOPES` (`app/core/auth.py`): **eine
neue Route ist für technische Identitäten gesperrt, bis sie dort steht.** Jede
Anfrage schreibt eine Log-Zeile `gateway call: kind=technical …`
(`app/core/technical_audit.py`). Such-Vorgaben, `max_classification`, eigenes
Rate-Limit und die Freigabe, Fragen zu speichern, kommen mit derselben Antwort;
eine unbrauchbare Vorgabe wird übergangen, ein unlesbares `max_classification`
zählt als `public`. Parallele Anfragen mit demselben Token teilen sich eine
Introspektion, außer bei einer Cache-Zeit von 0. Vertrag samt Routentabelle und Fehlern:
`contracts/technical-identities.md`, Begründung: ADR-0012.

### OIDC-Anmeldung einrichten

Zusätzlich zum Personal-API-Token oben (der Weg für **Maschinen** --
Skripte und andere programmatische Anbindungen, und bleibt es
auch nach dieser Änderung) kann sich ein **Mensch im Browser** über OIDC
anmelden und bekommt dafür ein serverseitiges, httpOnly Session-Cookie
statt eines Bearer-Tokens (`app/api/auth.py`, `app/core/auth.py`s
`get_current_user` akzeptiert seitdem beides gleichwertig). Anders als
Weave-Ingests eigene, admin-verwaltete Mehr-Provider-Tabelle ist hier genau
**ein** Provider fest per Env-Var konfiguriert:

```bash
OIDC_ISSUER=https://keycloak.example.org/realms/weave
OIDC_CLIENT_ID=weave-api
OIDC_CLIENT_SECRET=...
OIDC_REDIRECT_URL=https://api.weave.example.org/v1/auth/oidc/callback
OIDC_SCOPES=openid email profile   # Default, meist ausreichend
```

Ein Team leitet Weave-API aus IdP-Gruppen **nicht** ab: gleich
lautende Gruppennamen sind keine Weave-Teams. Ein Direkt-OIDC-Konto hat
deshalb kein Team und -- außer als Admin -- keinen Wissenszugang; Team- und
Bereichsrechte kommen nur über die Weave-Ingest-Anmeldung (ADR 0006). Eine
Sitzung gilt fest 12 Stunden; Sitzungen und API-Tokens eines
Direkt-OIDC-Kontos gelten nur bis 12 Stunden nach dessen letzter
OIDC-Anmeldung. Offboarding sofort: `python -m app.cli disable-user
--username <name>`.

OIDC gilt als **aktiviert**, sobald `OIDC_ISSUER` UND `OIDC_CLIENT_ID`
beide gesetzt sind und die Anmeldung über Weave-Ingest (`INGEST_LOGIN_URL`
und `INGEST_API_URL`) nicht konfiguriert ist -- beide Wege schließen sich
aus, die Weave-Ingest-Anmeldung hat Vorrang (`oidc_enabled()` in
`app/api/auth.py`). Ansonsten antworten `GET /v1/auth/oidc/login` und
`GET /v1/auth/oidc/callback` mit `404`, als gäbe es sie nicht;
`POST /v1/auth/session/exchange` und `POST /v1/auth/logout` gibt es nur,
solange einer der beiden Browser-Anmeldewege konfiguriert ist. Ohne beide
bleibt das Personal-API-Token der einzige Weg.

**Beim Provider zu hinterlegende Redirect-URI:** exakt der Wert von
`OIDC_REDIRECT_URL` -- der Provider vergleicht das beim Code-Austausch
byte-genau. Für einen lokalen Dev-Server typischerweise
`http://localhost:8004/v1/auth/oidc/callback`, produktiv die öffentlich
erreichbare HTTPS-URL dieses Gateways.

**Keycloak:** einen Client vom Typ "OpenID Connect" / "confidential" mit
"Standard flow" (Authorization Code) anlegen, die Redirect-URI oben unter
"Valid redirect URIs" eintragen, Client-ID/-Secret aus dem Client in
`OIDC_CLIENT_ID`/`OIDC_CLIENT_SECRET` übernehmen, `OIDC_ISSUER` auf
`https://<host>/realms/<realm>` setzen (Keycloaks eigene Discovery-URL
`.well-known/openid-configuration` hängt sich automatisch daran).

**Microsoft Entra ID:** eine "App registration" mit Plattform "Web"
anlegen, die Redirect-URI oben eintragen, unter "Certificates & secrets"
ein Client-Secret erzeugen, `OIDC_ISSUER` auf
`https://login.microsoftonline.com/<tenant-id>/v2.0` setzen. Entra
v1.0-Tokens liefern `email`/`preferred_username` nicht immer verlässlich --
für den Anzeigenamen genügt hier bereits ein beliebiger `preferred_username`/
`upn`/`name`-Claim (siehe `app/api/auth.py`s `_username_base_from_claims`).

Ein Nutzer, der sich erstmals über OIDC anmeldet, wird automatisch
angelegt (Benutzername aus der Claim-Kette, ohne Team) und über `oidc_subject` (die `sub`-Claim des
ID-Tokens) dauerhaft mit diesem Provider-Konto verknüpft -- ein in der
Datenbank deaktivierter Nutzer (`disabled=true`) wird bei jedem weiteren
Login-Versuch abgewiesen, unabhängig vom Provider.

### Cross-Origin-Übergabe (`return_to`)

Das obige Session-Cookie funktioniert nur, solange die Oberfläche, die den
Login anstößt, auf **derselben Herkunft** wie dieses Gateway läuft --
läuft sie auf einer anderen Herkunft (eigene Domain, eigener Port),
erreicht das Cookie sie nie, egal wie der Callback antwortet. Für genau
diesen Fall gibt es eine explizite, serverseitige Übergabe:

1. Die Oberfläche schickt den Nutzer auf
   `GET /v1/auth/oidc/login?return_to=<URL der Oberfläche>`. `return_to`
   wird gegen `OIDC_POST_LOGIN_ALLOWED_URLS` geprüft (Schema/Host/Port
   exakt, Pfad als Präfix mit Grenze am Trenner, Dot-Segmente abgelehnt --
   dieselbe Prüfung wie Weave-Runtimes `N8N_ALLOWED_BASE_URLS`/
   `_base_url_matches`, hier als `app/api/auth.py`s
   `_return_to_matches_base` nachgebaut). Passt `return_to` zu keinem
   Eintrag -- oder ist die Liste leer, der Default -- wird es **stillschweigend
   ignoriert**: kein Fehler, kein Redirect dorthin, einfach der bisherige
   feste Pfad `/`, byte-für-byte wie vor dieser Funktion.
2. Nach erfolgreichem Callback erzeugt das Gateway einen einmal
   verwendbaren Übergabe-Code (kryptografisch zufällig, nur als sha256 in
   `session_exchange_codes.code_hash` gespeichert, 60 Sekunden gültig) und
   leitet auf `<return_to>?code=<code>` weiter -- **statt** des gewohnten
   Session-Cookies: eine Übergabe-Anmeldung bekommt nur den Code, das
   Cookie setzt der Callback nur bei einer Anmeldung ohne `return_to`.
   Validiert das im signierten State gespeicherte `return_to` beim Callback
   nicht mehr (z. B. Allowlist inzwischen geändert), antwortet der Callback
   mit `400` statt still auf `/` umzulenken.
3. Die Oberfläche tauscht den Code **serverseitig** (nie aus Browser-JS)
   gegen ein echtes Sitzungs-Token: `POST /v1/auth/session/exchange
   { code }` → `{ session_token, expires_at }`. Ein optionales
   `code_challenge` (PKCE S256) am `/login` bindet den Code auch bei einem
   freigegebenen `return_to` (Weave Chat schickt immer eines) -- dann lässt
   er sich nur mit `{ code, code_verifier }` einlösen. Umgekehrt löst ein
   `code_verifier` nur einen an seine Challenge gebundenen Code ein: wer
   einen Verifier mitschickt, ohne den Login mit `code_challenge`
   begonnen zu haben, bekommt dieselbe `400`. Der Code wird dabei in
   derselben Transaktion sofort entwertet -- ein zweiter Versuch mit
   demselben Code scheitert, ein unbekannter oder abgelaufener Code liefert
   dieselbe generische `400`-Antwort wie ein bereits verbrauchter, nie
   unterscheidbar. Der Code erscheint in keinem Log.
4. Die Oberfläche legt `session_token` in ihr **eigenes** httpOnly-Cookie
   (genau wie heute ein Personal-API-Token) und schickt es bei
   serverseitigen Aufrufen als Cookie-Header an dieses Gateway. Es landet
   nie in Browser-JavaScript.

```bash
OIDC_POST_LOGIN_ALLOWED_URLS=["https://chat.weave.example.org"]
```

**Warnung:** Jeder Eintrag in `OIDC_POST_LOGIN_ALLOWED_URLS` bekommt bei
jedem Login dort einen frisch ausgestellten, einmal einlösbaren
Sitzungscode zugestellt -- hier gehören ausschließlich Oberflächen hinein,
denen genauso vertraut wird wie diesem Gateway selbst, niemals eine
Drittanbieter-Domain. Leer (der Default) deaktiviert die Übergabe komplett
-- `return_to` wird dann immer ignoriert.

### Start (lokal, ohne Docker)

```bash
cd backend
../.venv/bin/uvicorn app.main:app --reload --port 8004
```

`GET /health` prüft dabei per `SELECT 1` aktiv die Datenbankverbindung und
fragt keinen anderen Dienst; nur das gehört in Proben. `GET /health?deep=1`
(`app/services/deep_health.py`) fragt auch Weave-Retrieval nach Einbettungen und
Reranker, höchstens alle 10 s je Prozess. Im Container hält uvicorn ungenutzte
Verbindungen 75 s offen (`entrypoint.sh`).
Jede `/v1/*`-Route außer `/v1/branding` (siehe unten) und den
Anmelde-Routen unter `/v1/auth` verlangt `Authorization: Bearer <Token>`
oder das Sitzungs-Cookie (siehe `app/core/auth.py`) und läuft
zusätzlich durch das Rate-Limiting aus `app/core/ratelimit.py`
(`RATE_LIMIT_PER_MINUTE`, Default 30 Requests pro Nutzer und festem
60-Sekunden-Fenster). Gezählt wird in der eigenen Datenbank (Tabelle
`rate_limit_windows`), sodass sich alle Replicas und alle `/v1/*`-Routen ein
Budget pro Nutzer teilen. Eine technische Identität mit eigenem Limit zählt gegen
dieses.

### Such-Statistik

Jede angenommene Suche über `POST /v1/search` wird gespeichert, sobald die Antwort
gesendet ist (`app/services/search_statistics.py`), in vier Tabellen aus Migration
`0012_search_statistics`:

| Tabelle | Inhalt |
|---|---|
| `search_events` | eine Zeile je Suche: Tag, technische Identität, Ergebnis, Dauer, Trefferzahl, ggf. die maskierte Frage |
| `search_event_spaces` | durchsuchte Wissensbereiche |
| `search_event_hits` | Treffer: Dokument, Score-Stufe, Bewertung |
| `search_space_persons` | Prüfwert je Person und Bereich, nur um verschiedene Personen zu zählen |

Die Zeilen leben 30 Tage; ein Thread löscht beim Start und stündlich. Schlägt das
Speichern fehl, fehlt die Suche in der Statistik, die Antwort ist nie betroffen.
Fragetexte gibt es nur von Identitäten mit `log_search_questions`, nur von
vollständigen Suchen ohne Treffer, zuerst maskiert (`question_masking.py`) und dann
gekürzt. **Eine Frage darf nie in ein Log gelangen.** Was gespeichert wird und warum:
[ADR-0013](../../docs/adr/0013-such-statistik.md).

### Beispiel: POST /v1/chat

```bash
# Personal-API-Token vorher per CLI erzeugen (siehe "CLI" oben)
curl -s http://localhost:8004/v1/chat \
  -H "Authorization: Bearer $WEAVE_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"bot_id": "legal-support", "message": "Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?"}' | jq
```

Die Antwort enthält `conversation_id` — bei einer Folgefrage in derselben Konversation wird diese `conversation_id` im nächsten Request mitgeschickt, statt `bot_id`/`message` erneut ohne Kontext zu senden.

### Optionalen OpenAI-kompatiblen Client anbinden

`POST /v1/chat/completions` ist ein optionaler OpenAI-kompatibler Shim (`app/api/openai_compat.py`) vor demselben `Weave-Runtime`-Backend wie `POST /v1/chat`. Er bindet Protokoll-kompatible Clients an, ohne dass Weave-API dafür eine eigene Konversation anlegt: jede Anfrage trägt ihren kompletten `messages`-Verlauf selbst und wird eigenständig verarbeitet, es gibt kein `conversation_id`-Äquivalent und **nichts** wird in `conversations`/`messages` persistiert. Für Menschen und persistente Gespräche ist `services/chat` über `/v1/chat` beziehungsweise `/v1/chat/stream` der vorgesehene Weg.

Weil jede Anfrage den ganzen Verlauf mitschickt, kann ein langer Verlauf (oder ein großes eingefügtes Dokument) die Request-Body-Grenze `MAX_REQUEST_BODY_BYTES` (Default 1 MiB) überschreiten und mit `413` abgewiesen werden; für solche Clients diesen Wert in der Umgebung von Weave-API erhöhen. Die aktuelle Nachricht ist wie bei `/v1/chat` auf `CHAT_MESSAGE_MAX_LENGTH` Zeichen begrenzt (sonst `422`), jede Nachricht im Verlauf auf 32.000 Zeichen und der Verlauf auf 200 Nachrichten; an Weave-Runtime gehen nur die letzten `HISTORY_MAX_MESSAGES` Nachrichten.

Der Client erhält als Base-URL `http://<weave-api-host>:8004/v1` und als API-Key ein Personal-API-Token dieses Nutzers. `GET /v1/models` wird aus derselben Bot-Registry wie `GET /v1/bots` gespeist. Jeder Weave-Runtime-Bot erscheint als Modell; die Bot-ID ist dessen `id`.

```bash
curl -s http://localhost:8004/v1/models -H "Authorization: Bearer $WEAVE_API_TOKEN" | jq
```

```json
{"object": "list", "data": [{"id": "legal-support", "object": "model", "created": 1735689600, "owned_by": "weave"}]}
```

```bash
curl -s http://localhost:8004/v1/chat/completions \
  -H "Authorization: Bearer $WEAVE_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
        "model": "legal-support",
        "messages": [
          {"role": "user", "content": "Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?"}
        ]
      }' | jq
```

Antwortformat wie bei OpenAI: `choices[0].message.content` trägt die Antwort, `model` echot die angefragte Bot-ID, `usage` wird nicht mitgeschickt (Weave-Runtimes eigener Chat-Vertrag liefert keine Token-Zahlen, siehe `app/schemas/openai.py`).

**Streaming:** mit `"stream": true` liefert derselbe Endpunkt `text/event-stream`: ein Chunk pro Textfragment (`choices[0].delta.content`), das erste Chunk zusätzlich mit `delta.role: "assistant"`, zum Schluss ein Chunk mit `finish_reason: "stop"` und danach `data: [DONE]`. Ohne `"stream"` bleibt die einzelne JSON-Antwort unverändert.

```bash
curl -s -N http://localhost:8004/v1/chat/completions \
  -H "Authorization: Bearer $WEAVE_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
        "model": "legal-support",
        "stream": true,
        "messages": [
          {"role": "user", "content": "Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?"}
        ]
      }'
```

```
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1735689600,"model":"legal-support","choices":[{"index":0,"delta":{"role":"assistant","content":"Laut"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1735689600,"model":"legal-support","choices":[{"index":0,"delta":{"content":" Vertrag..."},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1735689600,"model":"legal-support","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

Bricht Weave-Runtimes eigene Generierung mitten im Stream ab (`type: "error"` auf `POST /internal/chat/stream`, siehe Weave-Runtimes `contracts/internal-chat.md`), endet dieser Stream einfach ohne `finish_reason`-Chunk und ohne `[DONE]` — es gibt in OpenAIs Chat-Completions-Stream-Format kein Fehler-Chunk, und der `200`-Status ist zu diesem Zeitpunkt bereits an den Client committed, kann also nicht mehr geändert werden (siehe `app/api/openai_compat.py:_stream_openai_chunks`).

### POST /v1/chat/stream (eigene UI)

Die streamende Variante von `POST /v1/chat` oben, für die eigene Chat-Oberfläche: derselbe Request-Body (`bot_id`, `message`, optional `conversation_id`), aber `text/event-stream` statt einer einzelnen JSON-Antwort — Weave-Runtimes eigene Stream-Ereignisse (`trace`/`delta`/`sources`/`done`/`error`, siehe Weave-Runtimes `contracts/internal-chat.md`) werden nahezu unverändert durchgereicht. Die Nutzer-Nachricht wird wie bei `POST /v1/chat` sofort persistiert; die Antwort des Bots wird aber **nur bei einem sauberen `done`-Ereignis** gespeichert — bricht der Stream vorher ab (Weave-Runtime schickt ein `error`-Ereignis, die Verbindung reißt ab, oder der Stream endet einfach ohne `done`), entsteht **keine** Assistant-Nachricht; die bereits gespeicherte Nutzer-Nachricht bleibt erhalten und der Turn kann wiederholt werden (siehe `app/api/chat.py:_stream_and_persist` für die vollständige Begründung). Ein neu angelegtes Gespräch (`conversation_id` weggelassen) teilt seine ID über den Response-Header `X-Conversation-Id` mit, da die fünf Stream-Ereignistypen selbst dafür kein Feld vorsehen. Den Header tragen auch die Fehlerantworten nach einem gescheiterten Runtime-Aufruf (`502`, durchgereichtes `4xx`, bei `POST /v1/chat` ebenso): Der Fallback und eine Wiederholung setzen so dieselbe Konversation fort, statt je eine neue mit derselben Frage anzulegen. Nach dem `done` der ersten Antwort eines Gesprächs folgt noch ein `{"type":"title","title":"…"}`-Ereignis mit dem erzeugten Titel; `done` wartet nicht mehr darauf. Ein Client, der beim `done` aufhört zu lesen, verpasst nur dieses Ereignis.

```bash
curl -s -N http://localhost:8004/v1/chat/stream \
  -H "Authorization: Bearer $WEAVE_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"bot_id": "legal-support", "message": "Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?"}'
```

```
data: {"type":"trace","trace":{"intent":"knowledge", ...}}

data: {"type":"delta","text":"Laut"}

data: {"type":"delta","text":" Vertrag..."}

data: {"type":"sources","sources":[...]}

data: {"type":"done"}
```

### GET /v1/collections

Liefert die Collections, die der aufrufende Nutzer lesen darf -- authentifiziert
und rate-limited wie jede andere `/v1/*`-Route. Weave-API beantwortet das
nicht selbst, sondern fragt Weave-Retrievals eigene Collections-Lese-
Autorität (`GET /api/v1/collections`, dort `app/api/collections.py`) nach den
**Teams des aufrufenden Nutzers UND, falls bekannt, seinem
Weave-Ingest-`subject`** (das per `oidc_subject`-Präfix erkannte
Weave-Ingest-Nutzer-Id eines über die Ingest-Anmeldung eingeloggten Nutzers,
siehe `app/services/ingest_identity.py` -- ein rein lokal angelegter Nutzer
hat keins) -- niemals nach einem anderen Nutzer/Team, dafür
gibt es keinen Parameter (`app/services/retrieval_client.py`,
`app/api/collections.py`). Ein Nutzer ohne `team` und ohne bekanntes
`subject` bekommt nur öffentliche Collections zurück, exakt Weave-Retrievals
eigene `team=None`/`user=None`-Semantik.

```bash
curl -s http://localhost:8004/v1/collections \
  -H "Authorization: Bearer $WEAVE_API_TOKEN" | jq
```

```json
[
  {"slug": "legal-2026", "name": "Recht 2026", "description": null, "public": false}
]
```

Ist Weave-Retrieval nicht erreichbar (oder lehnt den Aufruf ab, z. B. wegen
eines falsch konfigurierten `RETRIEVAL_API_TOKEN` auf dieser Seite), antwortet
der Endpunkt mit `502` und einer Detail-Meldung, die den zugrundeliegenden
Fehler benennt -- konfiguriert wird das Ziel über `RETRIEVAL_BASE_URL`
(Default `http://localhost:8002`) und `RETRIEVAL_API_TOKEN` (siehe
`.env.example`).

### GET /v1/branding (öffentlich)

Das Erscheinungsbild (Primär- und Akzentfarbe, die daraus abgeleitete
Palette für helles und dunkles Design, Logo und Lade-Animation) gehört
Weave-Ingest; eine Administration pflegt es dort unter Administration ›
Betrieb › Erscheinungsbild. Der Chat spricht nur mit Weave-API, deshalb
reicht `app/api/branding.py` es nur lesend durch. Beide Routen sind bewusst
**ohne Anmeldung** erreichbar (auch die Anmeldeseite ist gebrandet) und
liegen nicht unter `/v1/auth`, das ohne Browser-Anmeldung `404` liefert.
Weave-Ingest wird unter `INGEST_API_URL` ebenfalls ohne Token gefragt.

- `GET /v1/branding` fragt `GET /api/v1/branding` (Timeout 3 s) und hält die
  Antwort 30 s im Prozess vor (`Cache-Control: public, max-age=30`). Ein
  Fehler bei Weave-Ingest bricht den Chat nie: Es kommt der zuletzt gültige
  Stand, gab es keinen, alle Felder als `null` (= eingebautes Aussehen),
  jeweils mit `200`. Nach einem Fehler fragt Weave-API frühestens nach 5 s
  wieder. Jeder Wert wird erneut geprüft: Eine Palette mit einem Wert, der
  nicht auf `^#[0-9a-f]{6}$` passt, entfällt ganz; eine Datei mit anderem Typ
  als SVG/GIF/PNG oder ungültigem `sha256` entfällt. Die `url` der Dateien
  zeigt auf `/v1/branding/assets/<kind>?v=<sha256[:16]>`.
- `GET /v1/branding/assets/{kind}` (`logo` oder `busy`, sonst `404`) reicht
  `GET /api/v1/branding/assets/{kind}` durch, samt `If-None-Match`. `404` und
  `304` von Weave-Ingest kommen unverändert an. Ein anderer Typ als
  `image/svg+xml`, `image/gif` oder `image/png` oder eine Datei über 1 MiB
  ergibt `502`. Die Antwort trägt genau `Content-Type`, `ETag`,
  `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src
  'none'; style-src 'unsafe-inline'; img-src data:; sandbox`,
  `Content-Disposition: inline; filename="branding-<kind>.<ext>"` und
  `Cache-Control: public, max-age=300`. Weave-API hält jede Datei 300 s vor;
  nennt ein neuerer Stand von `GET /v1/branding` eine andere Datei, wird sie
  sofort neu geholt. Ebenso, wenn `?v=` (16 Hex-Zeichen, sonst ignoriert)
  eine andere Datei nennt als die vorgehaltene, etwa aus dem neueren Stand
  einer anderen Instanz; dann fragt Weave-API höchstens alle 5 s, auch an
  einem gemerkten `404` vorbei. Passt die ausgelieferte Datei nicht zu `?v=`,
  trägt sie `Cache-Control: no-cache`, damit Browser sie nicht unter dieser
  URL festhalten.

Es gibt kein Rate-Limit (ohne Anmeldung gibt es keinen Nutzer, dem es
zugerechnet werden könnte); die Caches begrenzen die Last auf Weave-Ingest.
Das ist nötig, weil Weave-Ingest alle Aufrufe von Weave-API über ein
gemeinsames Limit pro Adresse zählt, auch die Login-Übergabe. Deshalb fragt
Weave-API je Ressource höchstens einmal gleichzeitig, merkt sich ein `404`
30 s und andere Fehler 5 s, und ein `304` von Weave-Ingest gilt 300 s für
weitere Anfragen mit demselben `If-None-Match`.

```bash
curl -s http://localhost:8004/v1/branding | jq
```

```json
{
  "primary_color": "#1d6a53",
  "accent_color": null,
  "palette": {"light": {"accent": "#1d6a53", "accent_hover": "#195a47", "accent_ink": "#1d6a53", "accent_soft": "#e4eeeb", "on_accent": "#ffffff"},
              "dark": {"accent": "#5fa08b", "accent_hover": "#77ae9c", "accent_ink": "#8fc0b0", "accent_soft": "#1f3a32", "on_accent": "#0c1511"}},
  "logo": {"content_type": "image/svg+xml", "sha256": "3f2a…", "size_bytes": 1830, "url": "/v1/branding/assets/logo?v=3f2a9c0d41b7e865"},
  "busy": null,
  "updated_at": "2026-11-16T10:00:00+00:00"
}
```

### Token-Introspection (intern)

`POST /internal/tokens/introspect` macht Weave-API zur **Identitäts-
Autorität** des Gesamtsystems: ein anderer Dienst, der ein rohes
Personal-API-Token in der Hand hält (z. B. ein künftiger MCP-Dienst), kann
darüber die dahinterstehende Identität auflösen, ohne selbst Zugriff auf
`users`/`api_tokens` zu bekommen.

```bash
curl -s http://localhost:8004/internal/tokens/introspect \
  -H "Authorization: Bearer $INTROSPECTION_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"token": "<irgendein-personal-api-token>"}' | jq
```

Bei einem gültigen, nicht abgelaufenen Token eines aktiven Nutzers:

```json
{"active": true, "user_id": "...", "username": "alice", "team": "<weave-ingest-team-id>", "is_admin": false}
```

Bei jedem anderen Fall -- unbekanntes Token, abgelaufen, deaktivierter
Nutzer -- immer `{"active": false}` mit HTTP **200**, niemals 401/404: der
Endpunkt gibt keinem Aufrufer ein Orakel darüber, ob ein Token-String
überhaupt jemals existiert hat.

**Warnung:** `INTROSPECTION_SERVICE_TOKEN` (siehe `.env.example`) ist ein
komplett eigenes Geheimnis, unabhängig von `RUNTIME_API_TOKEN` und
`RETRIEVAL_API_TOKEN` -- jene authentifizieren Weave-API als Aufrufer BEI
einem anderen Service, dieses hier authentifiziert einen anderen Dienst,
der HIER anfragt. **Wer dieses Token kennt, kann die Identität hinter
JEDEM Personal-API-Token dieser Datenbank auflösen** -- wie einen
Master-Key behandeln: nicht in Logs, nicht in Client-seitigem Code, nur an
Dienste geben, die tatsächlich Introspection brauchen. Ein Personal-API-
Token eines normalen Nutzers ist hier NICHT als Bearer-Token gültig -- der
Endpunkt prüft ausschließlich gegen `INTROSPECTION_SERVICE_TOKEN`
(`hmac.compare_digest`, siehe `app/core/auth.py`); ein leer gelassenes
`INTROSPECTION_SERVICE_TOKEN` lässt den Endpunkt hart mit `503` antworten,
niemals unauthentifiziert offen.

### Docker

```bash
docker build -f backend/Dockerfile -t weave-api backend
```

Der Compose-Service (`weave-api`, Host-Port `${API_PORT:-8004}` auf
Container-Port `8000`) ist Teil von `deploy/docker-compose.weave.yml` im
Repo-Wurzelverzeichnis.

## Status

**In Arbeit (Phase 4)** — Service-Skeleton (Config, Models, Alembic-
Migration, Bearer-Token-Auth, Rate-Limiting, Verwaltungs-CLI,
FastAPI-Health/Conversations/Bots-Proxy-Endpunkte, Tests, Docker/CI) steht.
`POST /v1/chat` ist implementiert: Konversation auflösen/anlegen,
User-Nachricht persistieren, History aufbauen, `Weave-Runtime`s
`/internal/chat` aufrufen (`app/services/runtime_client.py`, Feld-für-Feld
gegen Weave-Runtimes echte Pipeline geprüft — siehe dessen
`contracts/internal-chat.md`), Antwort samt `sources`/`trace` persistieren
und zurückgeben. Ist Weave-Runtime nicht erreichbar, antwortet mit `5xx`
(u. a. `503`, wenn dessen eigene Weave-Retrieval-Anbindung ausfällt), liefert
der Endpunkt `502` — die bereits persistierte User-Nachricht bleibt dabei
erhalten und der Turn kann wiederholt werden. Eine Wiederholung mit derselben
`conversation_id` und demselben Text, solange diese Nachricht noch die
neueste und unbeantwortet ist, verwendet sie wieder, statt sie ein zweites
Mal zu speichern (auch über `POST /v1/chat/stream` hinweg). Zwei gleichzeitige
identische Anfragen können weiterhin zwei Antworten auf eine Frage erzeugen;
ein Retry ohne `conversation_id` startet wie bisher eine neue Konversation.
Lehnt Weave-Runtime die
Anfrage ab (z. B. unbekannter Bot, keine Berechtigung), wird dessen
`4xx`-Status unverändert durchgereicht.

Zusätzlich gibt es jetzt `POST /v1/chat/completions`
(`app/api/openai_compat.py`) — einen zustandslosen, OpenAI-kompatiblen Shim
vor demselben Weave-Runtime-Backend, gedacht für optionale kompatible
Integrationen. Anders als `/v1/chat`
persistiert dieser Endpunkt nichts in `conversations`/`messages` — jede
Anfrage trägt ihren eigenen `messages`-Verlauf und wird unabhängig
verarbeitet.

Weave-Runtime bietet inzwischen `POST /internal/chat/stream` als SSE-
Gegenstück zu `POST /internal/chat` an (identischer Request-Body, identische
Pipeline, siehe dessen `contracts/internal-chat.md`) — Weave-API nutzt das
jetzt an zwei Stellen (`app/services/runtime_client.py:chat_stream`):

- `GET /v1/models` (`app/api/openai_compat.py`, über `list_bots`, nicht
  `chat_stream`) liefert die Bot-Registry im OpenAI-Modellformat.
- `POST /v1/chat/completions` akzeptiert jetzt `"stream": true` und liefert
  dann `text/event-stream` im OpenAI-`chat.completion.chunk`-Format;
  ohne `"stream"` bleibt die bisherige, einzelne JSON-Antwort unverändert.
- `POST /v1/chat/stream` (`app/api/chat.py`) ist die streamende Variante von
  `POST /v1/chat` für eine eigene UI: dieselbe Konversations-Persistierung,
  aber Weave-Runtimes Stream-Ereignisse (`trace`/`delta`/`sources`/`done`/
  `error`) werden direkt durchgereicht. Die Assistant-Nachricht wird dabei
  bewusst nur bei einem sauberen `done` persistiert, nie bei einem Abbruch
  mittendrin (siehe "POST /v1/chat/stream (eigene UI)" oben für die volle
  Begründung und `app/api/chat.py:_stream_and_persist`).

Beide neuen Streaming-Pfade liegen hinter derselben Auth+Rate-Limit-Kette
wie jede andere `/v1/*`-Route.

Die Testsuite deckt alle vier Chat-Endpunkte End-to-End gegen eine gemockte
Weave-Runtime-HTTP-Schicht ab (`tests/test_chat_e2e.py` für die
nicht-streamenden, `tests/test_streaming_api.py` für `GET /v1/models` und
beide Streaming-Pfade — beide gemockt auf Transport-Ebene via
`httpx.MockTransport` statt am `runtime_client`-Objekt selbst, der reale
`httpx.Client` inkl. Auth-Header/Base-URL/Timeout läuft dabei tatsächlich
mit) sowie weiterhin gegen `runtime_client.chat()` selbst
(`tests/test_chat_api.py`). Der Integrationstest gegen eine tatsächlich
laufende Weave-Runtime-Instanz steht noch aus.

Weave-API ist jetzt außerdem die **Identitäts-Autorität** des Systems
(siehe "Token-Introspection (intern)" und "GET /v1/collections" oben):

- `POST /internal/tokens/introspect` (`app/api/internal.py`) löst ein rohes
  Personal-API-Token zu seiner Identität auf (`user_id`, `username`, `team`,
  `is_admin`), geschützt durch ein eigenes `INTROSPECTION_SERVICE_TOKEN`
  (`app/core/auth.py:require_introspection_service_token`, dasselbe
  503-bei-nicht-konfiguriert/401-bei-falsch-Muster wie Weave-Retrievals
  `require_service_token`) -- niemals mit einem End-Nutzer-Bearer-Token
  erreichbar. `User.is_admin` (neue Spalte, Migration `0002_add_users_
  is_admin`) hat noch keine CLI-Verwaltung; bis dahin direkt in der
  Datenbank gesetzt.
- `GET /v1/collections` (`app/api/collections.py`) proxied zu Weave-
  Retrievals Collections-Lese-Autorität (`app/services/retrieval_client.py`)
  mit dem Team des aufrufenden Nutzers -- nie mit einem anderen, dafür gibt
  es keinen Parameter. Nicht erreichbares Weave-Retrieval -> `502`.

Beide Surfaces sind komplett gegen gemockte HTTP-Schichten getestet
(`tests/test_introspection_api.py`, `tests/test_collections_api.py`),
inklusive der 503/401-Pfade der jeweiligen Service-Token-Prüfung.

`ChatRequest` (`app/schemas/chat.py`) trägt jetzt ein optionales
`collections: list[str] | None`-Feld -- ein reiner Einschränkungs-Filter
pro Anfrage auf `POST /v1/chat`/`POST /v1/chat/stream`, unverändert an
Weave-Runtimes eigenes `/internal/chat`(`/stream`) durchgereicht
(`app/services/runtime_client.py`); `None` (Default, weggelassen) bleibt
byte-für-byte das bisherige Verhalten, `[]` ("nichts") ist ein davon
unterscheidbarer, expliziter Wert. Ob und wie stark dieser Filter den
tatsächlichen Suchraum einschränkt, entscheidet ausschließlich
Weave-Runtimes eigene Rechte-Kette (Bot-Collections ∩ vom Nutzer lesbare
Collections) -- Weave-API selbst interpretiert diesen Filter nie, reicht
ihn nur durch. Der OpenAI-kompatible Shim (`POST /v1/chat/completions`,
`app/api/openai_compat.py`) bekommt dieses Feld bewusst NICHT, da OpenAIs
Chat-Completions-Format dafür kein Gegenstück kennt und ein
selbsterfundenes Extra-Feld dort die Kompatibilität bräche.

Diese Anmeldung läuft jetzt zusätzlich zum Personal-API-Token: OIDC-Login
für menschliche Browser-Sessions (ADR-0002, `app/api/auth.py`,
`app/services/oidc.py`) ist implementiert, nach Weave-Ingests eigenem
Muster (authlib für State/PKCE/Nonce, joserfc für die ID-Token-Prüfung
gegen die JWKS des Providers) aber auf EINEN statisch per Env-Var
konfigurierten Provider vereinfacht (siehe "OIDC-Anmeldung einrichten"
oben) statt Weave-Ingests admin-verwalteter Mehr-Provider-Tabelle.
`app/core/auth.py`s `get_current_user` akzeptiert seitdem gleichwertig
entweder ein Bearer-Token ODER ein Session-Cookie -- Rate-Limiting
(`app/core/ratelimit.py`) greift für beide identisch, da es nur den
aufgelösten `User` sieht, nie welcher Weg dorthin geführt hat. Ist
`OIDC_ISSUER`/`OIDC_CLIENT_ID` nicht gesetzt, antworten alle vier
OIDC-Endpunkte (inklusive `POST /v1/auth/session/exchange`) mit `404`, als
gäbe es sie nicht. Komplett gegen einen gemockten Provider getestet
(`tests/test_oidc_auth.py`, echte RSA-signierte ID-Tokens gegen eine
gemockte Discovery/Token/JWKS-HTTP-Schicht via `httpx.MockTransport` --
kein Netzzugriff): erfolgreicher Login samt Nutzer-/Session-Anlage,
falscher State, falsche Nonce, abgelaufenes/falsch signiertes ID-Token,
deaktivierter Nutzer, Session-Cookie-Auth, abgelaufene Session, Logout,
OIDC-nicht-konfiguriert sowie dass das Post-Login-Ziel sich nicht auf eine
fremde Domain lenken lässt.

Die Cross-Origin-Übergabe (`return_to`, `POST /v1/auth/session/exchange`,
"Cross-Origin-Übergabe" oben) ist ebenda mitgetestet: erfolgreiche Übergabe
nur mit Code (ohne Gateway-Cookie), getauschtes Token authentifiziert
echte Endpunkte, Code genau einmal einlösbar, abgelaufener und unbekannter
Code liefern dieselbe generische Antwort, `return_to` ohne konfigurierte
Allowlist bzw. außerhalb davon wird ignoriert, sowie Umgehungsversuche
gegen die Allowlist (angehängte Domain, anderer Port, `userinfo@`-
Schmuggel, Dot-Segmente) -- und dass der Übergabe-Code in keinem Log
auftaucht. Migration `0004_session_exchange_codes` (die neue
`session_exchange_codes`-Tabelle) hat ihren eigenen Auf-/Abwärts-Roundtrip-
Test in `tests/test_migrations.py`.

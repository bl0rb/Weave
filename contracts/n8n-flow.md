# Vertrag: n8n als Bot-Provider

**Vertrag-Version:** 3
**Status:** angenommen (Weave-Runtime und Weave-Tools sind in diesem Monorepo implementiert; konkrete n8n-Flows werden vom jeweiligen Betreiber in n8n gepflegt)
**Anbieter (Owner):** Weave-Runtime — ruft den Webhook auf (`backend/app/services/n8n_client.py`), entscheidet WELCHE Chat-Turns dorthin gehen (`backend/app/services/chat.py`s `_run_n8n_turn`), und stellt das Delegations-Token aus (`backend/app/services/delegation.py`).
**Konsument (Caller dieses Vertrags, in der Gegenrichtung Anbieter der Token-Pruefung):** ein n8n-Agentenflow, adressiert ueber `bot.n8n.webhook_url` (`backend/app/schemas/bot.py`s `N8nConfig`; der Bot kann aus einer lokalen YAML-Datei oder aus der zentralen Ingest-Administration stammen) — und, sobald jener Flow das Delegations-Token gegen Weave-Tools einloest, Weave-Tools selbst als Token-Verifizierer.

## Zweck

Ein Bot kann `model.provider: n8n` setzen, um seinen kompletten Chat-Turn an einen n8n-Agentenflow zu delegieren, statt ihn an ein direktes LLM zu schicken. Der n8n-Flow bekommt dabei — verpackt in ein kurzlebiges, signiertes **Delegations-Token** — GENAU den Lese-Umfang (Collections), den der gerade anfragende Mensch ohnehin schon hat, nie mehr. Damit kann der Flow selbststaendig gegen Weave-Tools (MCP oder REST) suchen und Aktionen ausfuehren, ohne dass Weave-Runtime selbst etwas ueber DIESE Suche/Aktion wissen muss — Weave-Runtime sieht am Ende nur `{answer, sources?}` zurueck.

Zwei getrennte kryptographische Pruefungen stecken in diesem Vertrag, mit unterschiedlichem Zweck und **getrennten Schluesseln** (ab v3):

- `WEAVE_N8N_WEBHOOK_SECRET` — haben Weave-Runtime und die n8n-Flows; signiert nur die Anfrage (1).
- `WEAVE_DELEGATION_SECRET` — haben **ausschliesslich** Weave-Runtime und Weave-Tools; signiert nur das Delegations-Token (2). Er darf NIE in n8n, in einem Task-Runner oder in einem Flow hinterlegt werden: wer ihn kennt, kann sich Tokens mit beliebigen Teams und Laufzeiten ausstellen. n8n reicht das Token nur unveraendert weiter und muss es nie pruefen.

Weave-Runtime verweigert das Signieren, wenn `WEAVE_N8N_WEBHOOK_SECRET` leer oder identisch mit `WEAVE_DELEGATION_SECRET` ist (kein Aufruf, kein Fallback).

1. **Anfrage-Signatur** (`X-Weave-Signature: v3=…` samt Zeitstempel, Event-ID und Bot-ID): beweist n8n, dass DIESER Webhook-Aufruf frisch, einmalig und fuer diesen Bot von Weave-Runtime kommt, nicht von irgendwem, der nur die `webhook_url` kennt oder einen frueheren Aufruf mitgeschnitten hat.
2. **Delegations-Token** (`delegation_token`-Feld im Body): beweist Weave-Tools, WELCHEN Lese-Umfang der Aufrufer (der n8n-Flow, im Auftrag des urspruenglichen Menschen) fuer DIESEN einen Turn tatsaechlich hat.

## Grundregel Rechte (gilt fuer jede Stufe dieser Kette)

> Der erlaubte Collection-Umfang wird IMMER serverseitig aus der Identitaet abgeleitet (Personal-Token → Weave-API-Introspection → Team → lesbare Collections via Weave-Retrieval; ODER Delegations-Token → eingebetteter Umfang). Ein Collection-Name aus einem Tool-Argument, einem Anfrage-Body oder einer Modell-Ausgabe ist IMMER nur eine Einschraenkung INNERHALB des erlaubten Umfangs und niemals eine Erlaubnis. Fragt jemand nach einer Collection ausserhalb seines Umfangs: leeres Ergebnis, kein Fehler, kein Hinweis auf deren Existenz.

Konkret fuer diesen Vertrag: der n8n-Flow (und jedes Tool, das er aufruft) darf `allowed_collections`/eine vom LLM innerhalb des Flows vorgeschlagene Collection nur als FILTER innerhalb dessen verwenden, was das Delegations-Token tatsaechlich signiert — niemals als Nachweis, dass eine Collection ausserhalb davon zugaenglich sein sollte. Weave-Tools (der Token-Verifizierer) ist die Instanz, die das durchsetzt; ein n8n-Flow, der stattdessen dem `allowed_collections`-Feld im Webhook-Body selbst vertraut, verlaesst sich auf unsignierte Daten und untergraebt diese Grundregel.

## Wer entscheidet, ob ein Turn überhaupt hierher geht

Der Intent-Router (`backend/app/services/router.py`) läuft für einen n8n-Bot **unveraendert** wie für jeden anderen (siehe `backend/app/services/chat.py`s Modul-Docstring, Schritt 3/3a) — inklusive Permissions (`bot.permissions.teams`) und Collections-Scope-Aufloesung (`resolve_collection_scope`), die exakt dieselbe Funktion nutzt wie ein retrieval-gestuetzter Bot. Erst danach entscheidet der klassifizierte Intent, ob DIESER Turn ueberhaupt an n8n geht (`backend/app/services/chat.py`s `_run_n8n_turn`):

| Intent | Geht an n8n? | Warum |
|---|---|---|
| `conversational` | **Nein** — fester Antworttext, kein Webhook-Aufruf, kein Delegations-Token. | Ein Agentenflow existiert fuer Tool-/Suchaufgaben; einen vollen Webhook-Roundtrip (samt eigenem Fehlschlags-Risiko, `N8nUnavailable` eingeschlossen) fuer "Hallo" zu bezahlen, brächte niemandem etwas. |
| `knowledge`, `document`, `action`, `complex` | **Ja.** | Genau die Intents, fuer die ein Agentenflow mit Tool-Zugriff gedacht ist — insbesondere `document`/`action`/`complex`, die diese Pipeline fuer jeden ANDEREN Bot-Provider noch nicht unterstuetzt (V1-Platzhalter, siehe `contracts/internal-chat.md`), hier aber echt bedient werden. |

## Request: Weave-Runtime → n8n-Webhook

`POST bot.n8n.webhook_url` (siehe `backend/app/schemas/bot.py`s `N8nConfig`, bereits beim Zusammenstellen des Bot-Rosters gegen `N8N_ALLOWED_BASE_URLS` geprueft — fuer lokale YAML-Dateien ebenso wie fuer zentral verwaltete Bots, nie erst beim Aufruf; siehe `backend/app/services/botconfig.py`).

**Header:**

| Header | Wert |
|---|---|
| `Content-Type` | `application/json` |
| `X-Weave-Timestamp` | Unix-Sekunden beim Signieren. |
| `X-Weave-Event-Id` | 32 Hex-Zeichen (Kleinbuchstaben), zufaellig, neu fuer jeden Aufruf. Runtime sendet jeden Aufruf genau einmal (keine Wiederholung), eine bekannte Event-ID ist also immer ein Replay. |
| `X-Weave-Bot-Id` | `BotConfig.id`, gleich `bot_id` im Body. |
| `X-Weave-Signature` | `v3=` + hex(HMAC-SHA256(`WEAVE_N8N_WEBHOOK_SECRET`, `"v3\n" + Timestamp + "\n" + Event-ID + "\n" + Bot-ID + "\n" + <rohe Body-Bytes>`)) — siehe "Signatur-Pruefung" unten. Es gibt keine andere Version. |
| `Authorization` | Optional: `Bearer <bot.n8n.auth_token>`, nur wenn am Bot ein `n8n.auth_token` hinterlegt ist (zweiter Faktor fuer n8n-Installationen, die ihren Webhook per Bearer-Token schuetzen; gilt fuer blockierende und gestreamte Aufrufe). Das Token ist ein Geheimnis des einzelnen Bots, wird von der Steuerungsebene verschluesselt gespeichert und nur an Runtime ausgeliefert; es ersetzt NICHT die Pruefung von `X-Weave-Signature`. Nicht zu verwechseln mit dem `delegation_token` im Body. |

**Body** (`backend/app/services/n8n_client.py`s `run_flow`, kanonisch mit `sort_keys=True, separators=(',',':')` serialisiert — die exakten Bytes, ueber die die Signatur oben berechnet wird):

| Feld | Typ | Bedeutung |
|---|---|---|
| `message` | `string` | Die aktuelle Nutzer-Nachricht (`ChatRequest.message`, unveraendert). |
| `history` | `list[{role, content}]` | Bisheriger Verlauf, aelteste zuerst, OHNE `message` selbst — identisch zu `ChatRequest.history` (`backend/app/schemas/chat.py`), nur zu Klartext-Dicts entpackt. |
| `user` | `{id, username, team, teams}` | Propagierte Identitaet. `teams` ist die vollstaendige Mitgliederliste; `team` bleibt das primaere Team zur Abwaertskompatibilitaet. Beide tragen Weave-Ingest-Team-IDs (`teams.id`), keine Teamnamen. |
| `bot_id` | `string` | `BotConfig.id` — der n8n-Flow kann darueber (falls ein Flow mehrere Bots bedient) sein eigenes Prompting/Verhalten adressieren; der Bot-eigene `system_prompt` wird NICHT separat mitgeschickt (siehe "Warum kein `system_prompt`-Feld" unten). |
| `allowed_collections` | `list[string]` | Der von `resolve_collection_scope` aufgeloeste Scope, UNVERAENDERT — kann den Sentinel `"__none__"` enthalten (Altbestand, siehe `contracts/internal-chat.md`). Eine bequeme, unsignierte Kopie desselben Scopes, der auch im `delegation_token` signiert steckt — siehe "Grundregel Rechte" oben: ein Flow, der SICH SELBST auf dieses Feld statt auf die Token-Pruefung verlaesst, verlaesst sich auf unsignierte Daten. |
| `delegation_token` | `string` | Frisch fuer GENAU diesen Aufruf ausgestellt (siehe "Delegations-Token" unten) — niemals wiederverwendet, niemals gecacht. |
| `tools_base_url` | `string` | `settings.tools_base_url` — wo Weave-Tools fuer den Flow erreichbar ist (MCP oder REST), damit der Flow keine eigene Konfiguration dafuer braucht. |

**Warum kein `system_prompt`-Feld:** ein n8n-Flow ist bereits eindeutig ueber `webhook_url` (und, falls ein Flow mehrere Bots bedient, zusaetzlich `bot_id`) adressiert — sein Verhalten/Prompting lebt als Teil DIESES Flows in n8n selbst, nicht als Text, den Weave-Runtime bei jedem Aufruf erneut mitschicken muesste. `BotConfig.system_prompt` bleibt trotzdem ein Pflichtfeld (rein dokumentarisch fuer einen Operator, der die Bot-YAML liest, ohne den n8n-Flow selbst zu oeffnen — siehe `bots/n8n-agent.yaml.example`).

## Delegations-Token

Ausgestellt von `backend/app/services/delegation.py`s `mint_delegation_token(user, collections, bot_id)`, einmal PRO Webhook-Aufruf (nie gecacht). Format bewusst ohne neue Abhaengigkeit — nur `hashlib`/`hmac`/`json`/`base64` der Standardbibliothek:

```
token = b64url(json(payload)) + "." + b64url(hmac_sha256(secret, b64url(json(payload))))
```

`b64url` = URL-safe Base64 OHNE Padding. `json(payload)` = `json.dumps(payload, sort_keys=True, separators=(',', ':'))` — deterministisch, damit ein Verifizierer dieselben Bytes exakt rekonstruieren kann.

**`payload`** (jedes Feld immer vorhanden, einzige Ausnahme ist `kind`):

| Feld | Typ | Bedeutung |
|---|---|---|
| `v` | `int` | Token-Format-Version, immer `2` (ab Vertrag v3). |
| `typ` | `string` | Immer `"delegation"`. |
| `iss` | `string` | Immer `"weave-runtime"`. |
| `aud` | `string` | Immer `"weave-tools"`. |
| `sub` | `string` | `user.id`, oder `""` wenn nicht propagiert. |
| `username` | `string` | `user.username`, faellt auf `user.id` zurueck, dann auf `""` — nie `null` (anders als `team`/`bot`). |
| `team` | `string \| null` | `user.team`, unveraendert — eine Weave-Ingest-Team-ID, kein Name. |
| `teams` | `list[string]` | Vollstaendige verifizierte Mitgliedschaften als Weave-Ingest-Team-IDs. Eine leere Liste erteilt keine Teamrechte; niemals auf `team` zurueckfallen, wenn `teams` vorhanden ist. |
| `subject` | `string \| null` | Weave-Ingest-ID fuer die erneute Pruefung von Personenfreigaben. |
| `collections` | `list[string]` | Der von `resolve_collection_scope` aufgeloeste Scope — kann `"__none__"` (Altbestand-Sentinel) enthalten. **Das ist der eigentliche Umfang, den dieses Token gewaehrt.** |
| `bot` | `string \| null` | `BotConfig.id` — bei jedem heutigen Aufrufer (`_run_n8n_turn`) immer gesetzt. |
| `iat` | `int` | Ausstellungszeitpunkt, Unix-Sekunden. |
| `exp` | `int` | Hoechstens `iat + DELEGATION_TOKEN_TTL_SECONDS` (Default 300, erlaubt 1–300, bei Runtime und Tools gleich); ein blockierender Aufruf kuerzt auf `timeout_seconds + 10`. |
| `kind` | `string`, optional | Nur bei einer technischen Identitaet, einziger erlaubter Wert `"technical"` (seit 2026-12-16). Bei Menschen fehlt der Schluessel ganz, ihr Token bleibt Byte fuer Byte wie zuvor. Dann gilt zwingend `team: null`, `teams: []`, `subject: null`; `sub` ist die Identitaets-ID, `collections` enthaelt nie `"__none__"`. |

**Ausstellung (Weave-Runtime, `mint_delegation_token`):** `WEAVE_DELEGATION_SECRET` nicht konfiguriert → **harter Fehler** (`DelegationConfigError`), kein unsigniertes Token, kein Fallback. `collections` kommt unveraendert von `resolve_collection_scope` — diese Funktion selbst trifft KEINE eigene Zugriffsentscheidung, sie signiert nur, was ihr Aufrufer bereits aufgeloest hat (siehe `contracts/internal-chat.md`s Collections-Abschnitt fuer die volle `resolve_collection_scope`-Logik, hier unveraendert wiederverwendet).

**Pruefung (Weave-Tools, der Verifizierer in `services/tools`):**

1. Signatur pruefen mit `hmac.compare_digest` (konstante Zeit) — Schluessel: dasselbe `WEAVE_DELEGATION_SECRET`.
2. Genau die Felder der Tabelle oben, keines fehlt, keines mehr (`kind` darf fehlen; ist es da, muss es `"technical"` sein und `team`/`teams`/`subject` leer); Typen wie angegeben. `v == 2`, `typ == "delegation"`, `iss == "weave-runtime"`, `aud == "weave-tools"`.
3. `iat` und `exp` ganze Zahlen; `iat <= jetzt + 60`, `exp > jetzt` (ohne Toleranz), `0 < exp - iat <= DELEGATION_TOKEN_TTL_SECONDS`.
4. Bei IRGENDEINEM Fehler in 1-3: EIN generischer Fehler zurueckgeben. Niemals unterscheiden, WORAN es lag (falsche Signatur vs. abgelaufen vs. falsche Version) — das wuerde einem Angreifer verraten, welcher Teil eines gefaelschten/manipulierten Tokens als naechstes zu reparieren waere.
5. Der derart verifizierte `payload.collections` (plus `payload.team`, falls fuer eine feinere Pruefung noetig) ist der GESAMTE erlaubte Umfang fuer diesen Aufruf, vor der Suche noch durch den Live-Abgleich der Collections eingeschraenkt (siehe unten) — jede Collection, die ein MCP-Tool-Argument oder ein REST-Body-Feld zusaetzlich nennt, ist wie in der Grundregel oben nur eine Einschraenkung DAVON, nie eine Erweiterung.

**Geheimhaltung:** das Token ist ein Bearer-Geheimnis, exakt wie `RUNTIME_API_TOKEN`/`RETRIEVAL_API_TOKEN`. NIE in Logs, NIE in einer Fehlermeldung, NIE in einer Trace-Ausgabe — weder auf Weave-Runtime- noch auf n8n-/Weave-Tools-Seite. `backend/app/services/n8n_client.py` und `backend/app/services/delegation.py` halten sich beide explizit daran (siehe deren eigene Docstrings); ein n8n-Flow, der das Token in seinem eigenen Execution-Log mitschreibt (n8n tut das standardmaessig fuer JEDEN Node-Input/Output!), verletzt diesen Vertrag — ein produktiver Flow MUSS das Token-Feld vor dem Logging redigieren oder n8ns "Save Manual Executions"/Log-Level entsprechend einschraenken.

Teamlisten werden vor Verwendung typgeprüft; `teams` ist Pflicht, es gibt
keinen Rückfall auf das Einzelteam `team`. Teammitgliedschaften (`teams`) und Personen-ID (`subject`) sind ein
Snapshot bis `exp`, keine Live-Abfrage der Mitgliedschaften. Die Collections dagegen gleicht Weave-Tools bei jedem
Aufruf live ab (`services/tools/app/services/scope.py`, `_currently_delegated_collections`): `payload.collections` wird
auf die Collections eingeschraenkt, die diese `teams` und dieses `subject` laut Weave-Retrievals Registry
(`GET /api/v1/collections`, einschliesslich „Nur im Chat"-Bereichen) in diesem Moment noch lesen duerfen. Ein danach
entzogener Wissensbereich wirkt damit beim naechsten Tool-Aufruf, nicht erst nach Ablauf; erweitern kann der Abgleich
den Umfang nie. Ist Weave-Retrieval nicht erreichbar, scheitert der Aufruf mit dem generischen Fehler (fail closed).
Der Standard-TTL beträgt 300 Sekunden.

**Technische Identitaeten (`kind: "technical"`)** haben weder Teams noch Person. Weave-Tools gleicht `payload.collections`
deshalb gegen `POST /api/v1/collections/lookup` ab: geloeschte und „Nur im Chat"-Bereiche fallen weg, ebenso `"__none__"`.
Ob die Identitaet inzwischen widerrufen wurde, prueft dieser Schritt nicht; ein bereits ausgestelltes Token wirkt noch
hoechstens bis `exp` (300 s), neue stellt Weave-Runtime ihr nach Ablauf des Gateway-Caches nicht mehr aus.

## Wie der n8n-Flow Weave-Tools damit aufruft (REST vs. MCP)

Das `delegation_token` allein genuegt NICHT, um Weave-Tools' REST-Oberflaeche zu erreichen. Diese Repo-Grenze wird in der Praxis leicht uebersehen, weil der Rest dieses Vertrags nur den einen Header dokumentiert, den der Flow selbst AUSSTELLT (den `Authorization`-Header seines eigenen Weave-Tools-Aufrufs, mit dem `delegation_token` als Bearer-Wert) — tatsaechlich verlangt Weave-Tools' REST-Router (`services/tools/app/api/tools.py`) auf JEDER `/api/v1/tools/*`-Route zusaetzlich einen ZWEITEN, unabhaengigen Header, erzwungen von dessen `backend/app/api/deps.py`s `require_tools_service_token`:

| Header | Wert | Beantwortet welche Frage | Wer stellt ihn aus |
|---|---|---|---|
| `X-Tools-Service-Token` | `TOOLS_API_TOKEN` (Weave-Tools' eigenes Deployment-Geheimnis) | **Darf DIESER AUFRUFER (diese n8n-Instanz) ueberhaupt mit Weave-Tools reden?** Ein Service-zu-Service-Geheimnis, unabhaengig von jedem einzelnen Chat-Turn — dieselbe Rolle wie `RUNTIME_API_TOKEN`/`RETRIEVAL_API_TOKEN` an ihrer jeweiligen Dienstgrenze. | Der n8n-Flow selbst, als EIGENE, fest hinterlegte Zugangsdaten (z. B. ein n8n "Header Auth"-Credential am HTTP-Request-Node) — NIEMALS von Weave-Runtime im Webhook-Body mitgeschickt. |
| `Authorization` | `Bearer <delegation_token>` | **Mit wessen Rechten laeuft DIESER eine Aufruf?** Der kurzlebige, pro-Turn signierte Umfang, unveraendert aus dem Webhook-Body weitergereicht (siehe "Delegations-Token" oben). | Kommt aus dem Webhook-Body, den Weave-Runtime pro Turn frisch mitschickt — der Flow reicht ihn 1:1 an Weave-Tools weiter. |

Ist `TOOLS_API_TOKEN` bei Weave-Tools selbst nicht konfiguriert: `503` (`service token not configured`), egal was der Aufrufer schickt. Fehlt `X-Tools-Service-Token` oder ist er falsch: `401` (`invalid service token`) — BEIDES, bevor Weave-Tools ueberhaupt das `Authorization`-Delegations-Token anschaut (`require_tools_service_token` laeuft an dieser REST-Oberflaeche vor `get_scope`). Ein Flow, der nur den `Authorization`-Header nach diesem Vertrag setzt — wie eine Lektuere allein des Beispiel-Ablaufs unten nahelegen koennte — bekommt gegen Weave-Tools' REST-Endpunkte zuverlaessig `401`/`503` statt einer Antwort, nie ein stilles Falsch-Verhalten.

**Wichtig — wo `TOOLS_API_TOKEN` lebt:** es ist ein Service-Geheimnis VON Weave-Tools, kein Feld dieses Vertrags und kein Feld des Webhook-Bodys. Weave-Runtime kennt es nicht, besitzt es nicht und schickt es nirgends mit — ein Service-Geheimnis gehoert nicht in einen Payload, den ein anderer Dienst pro Turn zusammenstellt. Der Operator, der den n8n-Flow baut, hinterlegt `TOOLS_API_TOKEN` EIGENSTAENDIG als n8n-Zugangsdaten fuer den HTTP-Request-Node, der Weave-Tools' REST-Endpunkte aufruft — komplett ausserhalb dessen, was Weave-Runtime pro Chat-Turn kontrolliert oder auch nur sehen kann.

**MCP-Weg zum Vergleich:** ruft der Flow stattdessen Weave-Tools' MCP-Server auf (`services/tools/app/mcp_server.py`, streamable-HTTP), genuegt EIN einziger Header — `Authorization: Bearer <delegation_token>`. Der MCP-Server hat keine zu `require_tools_service_token` aequivalente Pruefung; jedes MCP-Tool (`list_collections`, `search`) loest seinen Scope ausschliesslich aus diesem einen Header auf. Ein Flow, der ueber MCP statt REST spricht, braucht `TOOLS_API_TOKEN` also gar nicht erst zu konfigurieren — das ist ein bewusster Unterschied zwischen den beiden Transportwegen, keine Luecke in einem von beiden.

**REST nur mit Bearer:** setzt der Betreiber bei Weave-Tools `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false`, entfaellt das `X-Tools-Service-Token`-Gate auch an der REST-Oberflaeche — der Flow schickt dann wie beim MCP-Weg nur `Authorization: Bearer <delegation_token>` und braucht kein eigenes Weave-Tools-Credential. Die Token-Pruefung selbst (Abschnitt "Delegations-Token" oben) bleibt unveraendert. Default ist `true` (Verhalten wie oben beschrieben).

## Signatur-Pruefung (n8n prueft Weave-Runtime)

Beim EMPFANG des Webhook-Aufrufs prueft der n8n-Flow selbst, in dieser Reihenfolge und vor JEDEM anderen Schritt (Weave-Tools-Aufruf, LLM-Aufruf, Ticket, Nachricht — alles, was kostet oder Zustand aendert). Jede Ablehnung beendet den Lauf mit einer Fehlerantwort (z. B. HTTP 401 bzw. 409); es gibt keine zweite Signaturversion und keinen Rueckfall:

1. `X-Weave-Signature` hat die Form `v3=<64 Hex-Zeichen>`, `X-Weave-Timestamp` ist eine ganze Zahl, `X-Weave-Event-Id` hat 32 Hex-Zeichen, `X-Weave-Bot-Id` ist genau die Bot-ID, fuer die dieser Flow gebaut ist. Sonst ablehnen.
2. `|jetzt - Timestamp| <= 60` Sekunden, sonst ablehnen.
3. Rohen Request-Body als Bytes lesen (nicht erst JSON-parsen und neu serialisieren), `"v3\n" + Timestamp + "\n" + Event-ID + "\n" + Bot-ID + "\n"` davorsetzen, HMAC-SHA256 mit `WEAVE_N8N_WEBHOOK_SECRET`, `v3=` + Hex mit dem Header in konstanter Zeit vergleichen (z. B. Node.js' `crypto.timingSafeEqual`). Sonst ablehnen.
4. `bot_id` im Body gleich `X-Weave-Bot-Id`, sonst ablehnen.
5. **Event-ID atomar reservieren** in einem Speicher, den ALLE n8n-Instanzen, Worker und Webhook-Prozesse dieses Flows teilen, fuer mindestens 300 Sekunden (deckt das Fenster von ±60 s samt Uhrabweichung zwischen den Workern ab). Nur der erste Aufruf mit dieser Event-ID darf weiterlaufen; jeder weitere wird abgelehnt. Geeignet: Redis `INCR` (genau ein Aufrufer erhaelt `1`) mit Ablaufzeit oder `SET NX EX`, ein Unique-Insert in PostgreSQL. Nicht geeignet: Speicher im Prozess, n8n-"Static Data", alles, was nicht atomar ueber alle Worker gilt.
   Der Referenzknoten setzt nach jedem `INCR` die Ablaufzeit mit einem separaten `EXPIRE` auf 300 Sekunden. Ein Duplikat verlaengert die Sperre. Die Eintraege muessen ueber das gesamte Fenster erhalten bleiben, auch bei Speicherknappheit und Failover. Nach der Reservierung die Gueltigkeitsfrist erneut pruefen, bevor Nutzdaten weiterverarbeitet werden.
6. Ist der Speicher nicht erreichbar oder antwortet er fehlerhaft: ablehnen (fail closed), nie ohne Reservierung weiterlaufen.

**Was Weave garantiert, was die n8n-Installation garantieren muss.** Weave-Runtime garantiert: jeder Aufruf traegt einen frischen Zeitstempel, eine neue, zufaellige Event-ID und die Bot-ID, alles zusammen mit dem Body signiert; ohne gueltige, getrennte Schluessel wird nichts gesendet; jeder Aufruf geht genau einmal raus. Den Replay-Schutz selbst — Zeitfenster, Bot-Bindung und die atomare Event-ID-Pruefung — leistet ausschliesslich der n8n-Flow; Weave kann ihn weder erzwingen noch beobachten. Verbindlich fuer jede n8n-Installation: Schritte 1–6 oben in jedem Flow, ein von allen Workern geteilter atomarer Speicher (Queue-Mode-Redis genuegt), per NTP synchronisierte Uhren bei Weave-Runtime, n8n und allen Workern. Ein Flow ohne diese Pruefung darf nicht aktiviert werden. Der Referenzflow `docs/integrations/n8n-rag-openai.workflow.json` setzt die Schritte 1–6 um (Code-Node "Signatur prüfen", Redis-Node "Event-ID einmalig reservieren" mit `INCR` und 300 s Ablaufzeit, danach "Event-ID neu?").

## Response: n8n-Webhook → Weave-Runtime

`200 OK`, JSON-Body:

| Feld | Typ | Pflicht | Bedeutung |
|---|---|---|---|
| `answer` | `string` | ja | Fertiger Antworttext. |
| `sources` | `list[Source]` | nein | Wie `backend/app/schemas/chat.py`s `Source` — `source` (`string`, leer erlaubt — `""` ist die gleiche Konvention wie bei einem retrieval-gestuetzten Treffer ohne Herkunftssystem, siehe dortiges `_to_source`), `document_id` (`string`) und `chunk_id` (`int`) sind PFLICHT auf jedem Eintrag; alle anderen Felder (`original_filename`, `page_start`, `page_end`, `document_version`, `score`, `collection`) optional. `collection` (`string \| null`) benennt, welcher Collection dieser Fund laut Flow entstammt — `null`/fehlend bedeutet Altbestand ohne Collection, identische Bedeutung wie bei einem retrieval-gestuetzten Treffer (`Weave-Retrievals SearchResult.collection`). Fehlt das `sources`-Feld komplett, wird `[]` angenommen — das ist ein normaler, unauffaelliger Fall (siehe unten), kein Fehler. |

**Fehlerbilder** (`backend/app/services/n8n_client.py`):

| Bedingung | Weave-Runtime-Verhalten |
|---|---|
| Timeout, Verbindungsfehler, oder `5xx` | `N8nUnavailable` → `503` (identisch zu Weave-Retrievals `RetrievalUnavailable`, README's Response Guard). |
| Beliebiger anderer `4xx` | `N8nError` → bewusst NICHT abgefangen, Standard-`500` (Deployment-Fehler im Flow selbst, kein Teil des regulaeren Fehlerbilds — identisch zu Weave-Retrievals `RetrievalError`-Behandlung). |
| `200`, aber Body ohne string `answer`, oder `sources` weder fehlend/`null` noch eine Liste, oder ein `sources`-Eintrag ohne `source`/`document_id`/`chunk_id` | `N8nError` (klare Fehlermeldung, nennt `webhook_url`) → ebenfalls `500`. |

### Quellen sind eine Behauptung, keine Berechtigung

Die von n8n zurueckgemeldeten `sources` sind unbelegter Text aus einer EXTERNEN Quelle — dieser Vertrag verifiziert nur, DASS der Webhook-Aufruf von Weave-Runtime kam (Signatur-Pruefung oben) und dass die ANTWORT dem Schema entspricht (Tabelle oben), NIE, ob der Flow selbst innerhalb seines eigenen, durch das Delegations-Token belegten Umfangs geblieben ist. Ein fehlerhafter, falsch konfigurierter oder kompromittierter Flow koennte hier grundsaetzlich eine `collection` eintragen, auf die der urspruenglich fragende Mensch gar keinen Zugriff hat — und ohne eigene Pruefung wuerde das niemand bemerken.

Weave-Runtime vertraut deshalb NICHT blind auf `sources[].collection`. Nach jedem n8n-Aufruf prueft `backend/app/services/chat.py`s `_run_n8n_turn` (via `_filter_n8n_sources_by_scope`) JEDE gemeldete Quelle einzeln gegen genau den Umfang, der in DIESEM Aufruf ins Delegations-Token signiert wurde (denselben, der auch als `allowed_collections` im Request-Body oben stand) — dieselbe "Grundregel Rechte" wie ueberall sonst in diesem Vertrag, hier auf die RUECKRICHTUNG angewendet:

- Traegt eine Quelle eine `collection`, die NICHT im signierten Umfang liegt: die Quelle wird VERWORFEN.
- Traegt eine Quelle GAR KEINE `collection` (`null`/fehlend): sie gilt als Altbestand-Behauptung und wird nur behalten, wenn der signierte Umfang selbst den Sentinel `"__none__"` enthaelt — dieselbe Sentinel-Regel, mit der `resolve_collection_scope` entscheidet, ob dieser Sentinel ueberhaupt in den Umfang aufgenommen wird (siehe `contracts/internal-chat.md`), hier nur in umgekehrter Richtung angewendet.
- Verworfen wird IMMER nur die einzelne Quelle, nie der ganze Aufruf — eine Antwort mit teils gueltigen, teils verworfenen Quellen liefert die gueltigen trotzdem aus, mit `answer` unveraendert.
- Die Anzahl verworfener Quellen landet in `trace.n8n.dropped_sources` (`0` im Normalfall); Weave-Runtime loggt zusaetzlich eine Warnung mit `bot_id` und dieser Anzahl — NIE mit Quelleninhalten (kein Dokument, keine Collection, kein Text).
- Bleiben nach dieser Pruefung keine Quellen mehr uebrig UND verlangt der Bot Quellen (`bot.guard.require_sources`): der normale Guard greift, exakt wie im Absatz "Guard nach dem n8n-Aufruf" unten beschrieben (`no_context`) — unabhaengig davon, ob n8n urspruenglich ueberhaupt Quellen gemeldet hatte.

Ein n8n-Flow, der eine Collection ausserhalb seines eigenen, durch das Token belegten Umfangs meldet, bekommt also KEINEN Fehler zurueck — die betroffene Quelle verschwindet einfach, unauffaellig, aus der Antwort. Das ist bewusst dieselbe "leeres Ergebnis, kein Fehler, kein Hinweis auf deren Existenz"-Haltung wie bei jeder anderen Umfangs-Ueberschreitung in diesem Vertrag (siehe "Grundregel Rechte" oben).

**Guard nach dem n8n-Aufruf:** verlangt der Bot Quellen (`bot.guard.require_sources`, Default an) und `sources` ist NACH der obigen Umfangs-Pruefung leer/fehlt, ersetzt Weave-Runtime `answer` durch `bot.guard.no_context_reply` (`trace.guard = {triggered: true, reason: "no_context"}`) — exakt dasselbe Guard-Verhalten wie bei einer retrieval-gestuetzten Wissensfrage ohne Treffer, nur ausgeloest durch n8n's eigene (gefilterte) Antwort statt durch Weave-Retrieval. Liefert n8n Quellen, die die Umfangs-Pruefung ueberstehen, werden GENAU diese als `ChatResponse.sources` uebernommen.

## Streaming

**Seit Vertrag-Version 2 kann n8n selbst inkrementell antworten**, statt wie in v1 nur blockierend in einem Stueck. Ob ein Bot das nutzt, steuert `bot.n8n.streaming` (`backend/app/schemas/bot.py`s `N8nConfig`) — die Einstellung entscheidet nur, WIE Weave-Runtime den Webhook aufruft (`run_flow` vs. `run_flow_stream`, `backend/app/services/n8n_client.py`), NICHT ob `POST /internal/chat/stream` selbst streamt: das tut es immer, mit oder ohne n8n-Streaming, unveraendert seit v1 (`trace` → `delta`* → `sources`+`done`/`error`).

### Request-Erweiterung (additiv, `bot.n8n.streaming: true`)

`run_flow_stream` sendet denselben Body wie `run_flow` (Abschnitt "Request" oben) mit EINEM zusaetzlichen Feld `"stream": true` — Signatur und die drei v3-Header werden wie gewohnt ueber die resultierenden kanonischen Bytes berechnet, es gibt keinen separaten Signierweg. Zusaetzlich setzt `run_flow_stream` einen erweiterten `Accept`-Header: `text/event-stream, application/json-lines, application/x-ndjson, application/json` — n8n (bzw. der jeweilige Trigger-Node) waehlt daraus sein bevorzugtes Antwortformat; Weave-Runtime erkennt das tatsaechlich gelieferte Format am `Content-Type` der Antwort (siehe unten), nicht an dem, was es angefragt hat.

### Response-Formate (unterschieden nach `Content-Type`)

n8n kann auf drei Arten antworten; `run_flow_stream` liest den Response-Koerper inkrementell (`httpx`, `stream=True`) und behandelt ihn je nach `Content-Type`:

1. **`text/event-stream`** — Weave-Runtimes EIGENER SSE-Vertrag, `Content-Type` ausschliesslich fuer diesen Fall zu verwenden (kein n8n-Eigenformat): Zeilen der Form `data: {json}\n\n`, jedes JSON-Objekt hat ein `type`-Feld:
   | `type` | Weitere Felder | Bedeutung |
   |---|---|---|
   | `delta` | `text` (`string`) | Ein Antwort-Fragment; mehrere `delta`-Frames werden aneinandergehaengt. |
   | `sources` | `sources` (`list[Source]`, Schema wie im Abschnitt "Response" oben) | Quellen fuer diesen Turn — hoechstens einmal, vor `done`. |
   | `done` | — | Erfolgreiches Ende des Flows. |
   | `error` | `detail` (`string`) | Der Flow ist fehlgeschlagen; `detail` ist eine fuer den Endnutzer sichere Kurzbeschreibung (keine internen URLs/Secrets). |
   Ein n8n-Flow, der dieses Format liefert, spricht also direkt denselben Frame-Vertrag, den `POST /internal/chat/stream` seinerseits nach aussen zeigt (Abschnitt "SSE-Frames" in `contracts/internal-chat.md`) — Weave-Runtime reicht `delta`/`sources`/`error` inhaltlich weiter, angewendet werden lediglich Quellen-Filterung und Guard wie unten beschrieben.
2. **`application/json-lines`, `application/x-ndjson`, `application/jsonl`, oder `text/plain` mit einem JSON-Objekt pro Zeile** — n8ns EIGENER "Streaming response"-Modus (Webhook-/Respond-to-Webhook-/Chat-Trigger-Node mit Response-Mode "Streaming"). n8ns oeffentliche Dokumentation legt das exakte Chunk-Schema nicht offen (Stand dieses Vertrags); `run_flow_stream` parst deshalb TOLERANT statt gegen ein hartkodiertes Schema: jedes Objekt mit einem String-Feld `content` UND `type` in `{item, chunk}` gilt als `delta` mit `text = content`; `type` in `{end, done, complete}` beendet den Flow erfolgreich, OHNE Quellen (n8ns natives Format kennt keinen Quellen-Kanal); `type == error` (mit `content` als Detailtext) wird zu `error`; jeder andere `type` wird ignoriert. **Vor produktivem Einsatz gegen eine konkrete n8n-Instanz pruefen** (Network-Tab einer echten "Streaming response"-Ausfuehrung oder n8ns Quellcode), ob deren tatsaechliche Feldnamen von dieser toleranten Annahme abweichen — dieser Abschnitt beschreibt den Fallback-Parser, keine verifizierte n8n-Spezifikation.
3. **`application/json` (n8n antwortet trotz `bot.n8n.streaming: true` nicht-inkrementell)** — wird exakt wie eine `run_flow`-Antwort in v1 geparst (`{answer, sources}`, Abschnitt "Response" oben) und als GENAU EIN `delta`-Ereignis plus `sources`+`done` emittiert, identisch zur v1-Ein-Delta-Behandlung. Ein Operator, der `streaming: true` setzt, bevor der eigentliche Flow selbst inkrementell antwortet, bekommt also weiterhin eine funktionierende, nur nicht-inkrementelle Antwort — kein Bruch.

### Quellen und Guard bei n8n-eigenem Streaming

Fuer Bots mit `bot.guard.require_sources: true` puffert Weave-Runtime ALLE `delta`-Fragmente, bis `sources`/`done` eintrifft — es wird also NIE ein Teiltext ausgeliefert, der anschliessend durch den Guard verworfen werden muesste. Erst nach `_filter_n8n_sources_by_scope` (Abschnitt "Quellen sind eine Behauptung, keine Berechtigung" oben) und der Guard-Pruefung wird entweder `bot.guard.no_context_reply` (Guard ausgeloest) oder der gepufferte Text als EIN `delta` plus die gefilterten `sources`+`done` gestreamt. Bots OHNE `require_sources` leiten `delta`-Fragmente dagegen sofort inkrementell weiter, sobald sie eintreffen; erst die abschliessenden `sources` werden weiterhin durch `_filter_n8n_sources_by_scope` gefiltert. Fuer den nicht-inkrementellen Fall (Content-Type `application/json`, oder `bot.n8n.streaming: false`) gilt unveraendert die v1-Ein-Delta-Behandlung.

### Idle-Timeout statt Gesamt-Zeitlimit

`bot.n8n.timeout_seconds` ist bei `run_flow_stream` ein LEERLAUF-Timeout zwischen zwei empfangenen Chunks (httpx' `read`-Timeout greift bereits pro Socket-Read), kein Gesamtzeitlimit fuer den Flow — ein Flow, der regelmaessig (schneller als `timeout_seconds`) weitere Chunks liefert, kann beliebig lange laufen. Waehrend Weave-Runtime auf den naechsten n8n-Chunk wartet, haelt es die eigene SSE-Antwort ueber Keepalive-Kommentarzeilen offen (`contracts/internal-chat.md`, Abschnitt "Keepalive"); ein Ausbleiben von n8n-Chunks fuer laenger als `timeout_seconds` fuehrt weiterhin zu `N8nUnavailable`/einem terminalen `error`-Frame, exakt wie ein Timeout bei `run_flow` in v1.

### Fehlerabbildung

Nicht-2xx-Antworten und Transportfehler (Verbindungsabbruch, DNS, TLS) werden bei `run_flow_stream` auf dieselben Klassen abgebildet wie bei `run_flow` (`N8nUnavailable`/`N8nError`, Abschnitt "Fehlerbilder" oben) — der einzige Unterschied ist, WANN der Fehler auftreten kann: da der Webhook-Aufruf jetzt WAEHREND der bereits offenen SSE-Antwort laeuft (siehe `contracts/internal-chat.md`), kann ein solcher Fehler nicht mehr als HTTP-Statuscode VOR Stream-Beginn erscheinen, sondern wird als terminales `{type: "error", detail}`-Ereignis im Stream ausgeliefert. `detail` ist dabei bewusst NICHT die `N8nUnavailable`/`N8nError`-Meldung (die den `webhook_url` und bis zu 200-500 rohe Zeichen der n8n-Antwort nennt), sondern ein generischer deutscher Text (nicht erreichbar/Timeout · ungueltige Antwort · unerwartet fehlgeschlagen); die vollstaendige Meldung wird in Weave-Runtime geloggt. Auf dem Stream-Pfad reicht Weave-API `detail` unveraendert bis zum Browser durch — deshalb gilt hier die Garantie: `detail` enthaelt nie `webhook_url`, interne Adressen oder Antwortfragmente. Nur ein vom Flow selbst gemeldeter Fehlertext (`{type: "error"}`) wird — wie ein Antworttext, auf 500 Zeichen gekuerzt — durchgereicht.

## Beispiel-Ablauf

1. Ein Mitarbeiter im Team „Legal“ (Weave-Ingest-Team-ID `9b2d6c1e-4f7a-4c33-9e21-0a5b7d8c1f42`, unten gekuerzt `9b2d…`; Teams werden ueberall per ID referenziert) fragt den Bot `legal-agent` (`model.provider: n8n`): *"Welche Vertraege laufen naechsten Monat aus, und lege dafuer ein Erinnerungs-Ticket an."*
2. Weave-API loest Identitaet/Team auf (`{id: "u-42", username: "j.schmidt", team: "9b2d…", teams: ["9b2d…"]}`) und ruft `POST /internal/chat` (oder `/stream`) bei Weave-Runtime auf.
3. Weave-Runtime: `load_bot("legal-agent")` → Permissions-Check (`9b2d…` steht in `permissions.teams`) → Router klassifiziert `complex` (Suche UND Aktion in einer Nachricht) → `bot.model.provider == 'n8n'` → `_run_n8n_turn`.
4. `_run_n8n_turn` ruft `resolve_collection_scope(bot, user)` auf — exakt wie ein retrieval-gestuetzter Bot es taete — und erhaelt z. B. `["vertraege", "__none__"]` (die Team-ID `9b2d…` steht in `read_teams` von `vertraege`, plus Altbestand).
5. `mint_delegation_token(user, ["vertraege", "__none__"], "legal-agent")` signiert genau diesen Scope, mit `sub="u-42", username="j.schmidt", team="9b2d…", teams=["9b2d…"]`, `exp` 300 Sekunden in der Zukunft.
6. Weave-Runtime POSTet an `bot.n8n.webhook_url` mit dem oben spezifizierten Body und den v3-Headern.
7. Der n8n-Flow: prueft Signatur, Zeitfenster, Bot-ID und reserviert die Event-ID (Abschnitt "Signatur-Pruefung" oben) → extrahiert `delegation_token`/`tools_base_url` → ruft Weave-Tools' Such-Tool auf (MCP: nur `Authorization: Bearer <delegation_token>`; REST: ZUSAETZLICH `X-Tools-Service-Token` aus den eigenen n8n-Zugangsdaten, siehe "Wie der n8n-Flow Weave-Tools damit aufruft" oben), mit einem Suchbegriff wie "Vertraege Laufzeit naechster Monat" und optional `collection: "vertraege"` als zusaetzlichem FILTER (siehe Grundregel Rechte: das grenzt nur innerhalb des Tokens ein, es erweitert nichts).
8. Weave-Tools verifiziert das Token (Abschnitt "Delegations-Token" oben) und fuehrt die Suche NUR innerhalb `["vertraege", "__none__"]` aus — eine vom Flow (oder einem darin laufenden LLM) versehentlich oder absichtlich angefragte andere Collection liefert ein leeres Ergebnis, keinen Fehler, keinen Hinweis auf deren Existenz.
9. Der n8n-Flow erhaelt die Treffer, ruft anschliessend ein zweites Tool auf, um das Erinnerungs-Ticket anzulegen (ausserhalb des Collections-Umfangs, aber innerhalb dessen, wofuer dieser Flow ueberhaupt gebaut wurde), und formuliert eine Antwort.
10. Der Flow antwortet `200 OK` mit `{"answer": "Die folgenden drei Vertraege laufen im naechsten Monat aus: ... Ich habe dafuer Ticket LEGAL-482 angelegt.", "sources": [{"document_id": "doc-17", "chunk_id": 3, "source": "sharepoint", "score": 0.91}, ...]}`.
11. Weave-Runtime validiert die Form, prueft jede gemeldete Quelle gegen den signierten Umfang `["vertraege", "__none__"]` (Abschnitt "Quellen sind eine Behauptung, keine Berechtigung" oben — hier bleiben alle Quellen erhalten, da der Flow sich an seinen eigenen Umfang gehalten hat), prueft den Guard (Quellen vorhanden → kein Guard-Treffer), und liefert `ChatResponse`/den SSE-Stream mit dieser Antwort und diesen Quellen zurueck — fuer den Aufrufer nicht unterscheidbar von einer retrieval-gestuetzten Antwort, ausser dass `trace.model` `null` bleibt und `trace.timings_ms` ein `n8n_ms` statt `llm_ms` traegt.

## Versionierungsregel

Dieselbe Disziplin wie `contracts/internal-chat.md`: additiv (ein neues optionales Feld im Webhook-Body/in der Response, ein neuer `timings_ms`-Schluessel) erfordert keine Versionserhoehung; ein bestehendes Pflichtfeld aendern/entfernen, das Token-Format aendern, oder die Signatur-Berechnung aendern ist breaking und erfordert ein koordiniertes Deployment-Fenster ueber Weave-Runtime UND jeden existierenden n8n-Flow UND Weave-Tools' Verifizierer gleichzeitig.

## Änderungsprotokoll

- **v3, additiv (2026-12-16):** Optionaler Payload-Schluessel `kind: "technical"` im Delegations-Token, wenn eine technische Identitaet (`contracts/technical-identities.md`) mit einem n8n-Bot chattet. Tokens fuer Menschen sind unveraendert, n8n-Flows reichen das Token weiter wie bisher und brauchen keine Aenderung. Ein aelteres Weave-Tools lehnt ein Token mit `kind` ab (unbekanntes Feld, fail closed) — Weave-Tools vor Weave-Runtime ausrollen.
- **v3, Werte-Umstellung (2026-12-07, harter Schnitt):** `user.team`/`teams` im Webhook-Body und `team`/`teams` im Delegations-Token tragen die stabile Weave-Ingest-Team-ID (`teams.id`) statt des Teamnamens. Kein neues Feld, keine Formatversion. Ein Flow, der Teamnamen vergleicht, muss auf IDs umgestellt werden (IDs: Weave-Ingest `GET /api/v1/directory/teams`). Bestehende Delegationstokens laufen nach hoechstens `DELEGATION_TOKEN_TTL_SECONDS` ab.
- **v3 (Schluesseltrennung, harter Schnitt ohne Legacy-Modus; Ausrollen nur nach `docs/betrieb.md` 9.0 und den Live-Abnahmen):** breaking. **Teil 1 (umgesetzt):** getrennte Schluessel — `X-Weave-Signature` mit `WEAVE_N8N_WEBHOOK_SECRET`, Delegations-Token weiter mit `WEAVE_DELEGATION_SECRET` (neuer Wert, nur Runtime und Tools); beide Schluessel beim Upgrade von Hand neu erzeugt und ersetzt (harter Schnitt, `docs/betrieb.md` 9.0); n8n-Flows muessen den neuen Webhook-Schluessel verwenden und `WEAVE_DELEGATION_SECRET` entfernen. **Teil 2 (umgesetzt):** Replay-Schutz — `X-Weave-Signature: v3=…` ueber Version, Zeitstempel, Event-ID, Bot-ID und rohen Body, Fenster ±60 s, verpflichtende atomare Event-ID-Reservierung in einem von allen n8n-Workern geteilten Speicher (Referenzflow mit Redis `INCR`); ersetzt die Signatur ueber den reinen Body vollstaendig, sie wird nirgends mehr angenommen. Token-Haertung — Format `v: 2` mit Pflichtfeldern `typ`/`iss`/`aud`/`iat`, exakter Feldsatz, `exp - iat <= DELEGATION_TOKEN_TTL_SECONDS` (1–300 s, Runtime und Tools gleich), `iat` hoechstens 60 s in der Zukunft; Token `v: 1` und Tokens ohne `teams` werden abgelehnt.
- **v2 (2026-09-18):** n8n-eigenes inkrementelles Antworten (`bot.n8n.streaming: true`, `run_flow_stream`) — additiv im Request (`stream: true`-Feld, erweiterter `Accept`-Header), aber ein neues Antwortformat auf der n8n-Seite (SSE, JSON-Lines/NDJSON, oder weiterhin `application/json`), deshalb Versionserhoehung statt rein additiver Aenderung. Abschnitt "Streaming" komplett neu gefasst: die drei Content-Type-Faelle, Pufferung fuer `require_sources`-Bots, Leerlauf- statt Gesamt-Timeout-Semantik, Fehlerabbildung auf ein terminales `error`-Frame statt eines Vor-Stream-HTTP-Fehlers. Siehe `contracts/internal-chat.md` fuer die Keepalive-Kommentarzeilen, die waehrend eines laufenden n8n-Aufrufs die SSE-Verbindung offen halten.
- **v1 (2026-08-31):** Initialer Vertrag — n8n als Bot-Provider, Delegations-Token-Ausstellung (`backend/app/services/delegation.py`), Anfrage-Signatur und Webhook-Aufruf (`backend/app/services/n8n_client.py`), Routing-Entscheidung und Guard-Integration (`backend/app/services/chat.py`s `_run_n8n_turn`), SSRF-Allowlist fuer `webhook_url` (`backend/app/services/botconfig.py`). Die Weave-Tools-seitige Token-Pruefung ist in `services/tools` implementiert; nur der konkrete n8n-Flow liegt außerhalb von Weave.
- **v1, Haertung (2026-08-31, Sicherheits-Review):** additiv, keine Versionserhoehung. (1) `sources[].collection` neu dokumentiert; Weave-Runtime prueft jede von n8n gemeldete Quelle nach dem Aufruf gegen den im Delegations-Token signierten Umfang und verwirft, was nicht passt (`_filter_n8n_sources_by_scope`, Abschnitt "Quellen sind eine Behauptung, keine Berechtigung") — `trace.n8n.dropped_sources` zaehlt mit. (2) Abschnitt "Wie der n8n-Flow Weave-Tools damit aufruft" ergaenzt: Weave-Tools' REST-Oberflaeche verlangt zusaetzlich zum `Authorization`-Delegations-Token einen `X-Tools-Service-Token`-Header (eigene n8n-Zugangsdaten, NIE von Weave-Runtime mitgeschickt); der MCP-Weg braucht diesen zweiten Header nicht. (3) `_validate_n8n_webhook_allowlist` (`backend/app/services/botconfig.py`) vergleicht `N8N_ALLOWED_BASE_URLS`-Eintraege jetzt scheme/host/port-EXAKT (`urllib.parse`) statt per rohem String-Praefix — schliesst Bypass-Varianten ueber angehaengte Domains/Ports oder `userinfo@`-Host-Smuggling.

# ADR 0011: LLM-Zugang je Wissensbereich

**Status:** angenommen, 15.12.2026

## Kontext

Bisher entscheidet allein der Bot, welches LLM die Inhalte eines Wissensbereichs sieht
(`model.endpoint`, sonst der zentrale Endpunkt `default`). Der Besitzer eines Bereichs hat darauf
keinen Einfluss, und der zentrale Zugang steht jedem Bereich offen.

## Entscheidung

### 1. Jeder Bereich hat genau einen wirksamen Zugang

| `mode` | Wann | Was passiert |
|---|---|---|
| `own` | Der Besitzer hat einen eigenen, eingeschalteten Zugang hinterlegt | Nur dieses LLM sieht Inhalte des Bereichs |
| `global` | Kein eigener Zugang, ein Admin hat den globalen genehmigt | Das LLM des Bots (bzw. der Subagenten, des Wissensgedächtnisses) darf ihn nutzen |
| `none` | Sonst | Kein LLM sieht Inhalte des Bereichs; der Chat sagt, dass die Freigabe fehlt |

Ein eigener Zugang geht vor. Ist er hinterlegt, aber nicht nutzbar (Schlüssel nicht lesbar, Adresse ungültig oder nicht mehr erlaubt), gilt
`none`, nie ersatzweise `global`. Nach dem Update ist **kein** bestehender Bereich genehmigt.
Dokumente ohne Wissensbereich haben keinen Besitzer und folgen dem Bot.

### 2. Genehmigung

Besitzer beantragen den globalen Zugang (`requested`), Admins genehmigen (`approved`), lehnen ab
(`denied`) oder ziehen zurück (`revoked`), einzeln oder für mehrere Bereiche. Wer wann entschieden
hat, steht am Bereich. Admins können auch ohne Antrag genehmigen.

### 3. Schnittstellen (Weave-Ingest)

Besitzer des Bereichs oder Admin, Präfix `/api/v1/collections/{collection_id}/llm-access`:

- `GET` → `SpaceLlmAccess`
- `PUT` `{enabled, base_url, model, api_key?, clear_api_key?, timeout_seconds, temperature?}` → `SpaceLlmAccess`
- `DELETE` (eigenen Zugang entfernen) → `SpaceLlmAccess`
- `POST /test` → `{ok, detail, latency_ms}`
- `POST /global-request` `{note?}` und `DELETE /global-request` → `SpaceLlmAccess`

Admin:

- `GET /api/v1/auth/admin/llm-access` → `{items: AdminSpaceLlmAccess[]}`
- `POST /api/v1/auth/admin/llm-access/decision` `{collection_ids: string[], approved: bool, note?}` → `{items}`

`SpaceLlmAccess`: `{collection_id, effective: own|global|none, own: {configured, enabled, base_url,
model, has_api_key, timeout_seconds, temperature, problem}, global_status: none|requested|approved|denied|revoked,
requested_by, requested_at, request_note, decided_by, decided_at, decision_note}` (Personen als
Benutzername oder `null`). `AdminSpaceLlmAccess` ergänzt `slug`, `name` und zeigt vom eigenen Zugang
nur Adresse und Modell, nie den Schlüssel.

Intern (Runtime, Knowledge): `GET /api/v1/internal/llm-access?collections=<slug>&…` →
`{items: [{collection, mode, base_url, model, api_key, timeout_seconds, temperature, allow_private}]}`,
dazu `knowledge_memory_mode`, `Cache-Control: no-store`. Unbekannte Slugs kommen als `none`.

### 4. Chat

Runtime fragt die Zugänge bei jedem Turn ab; ein Widerruf wirkt ab der nächsten Frage. Ohne Antwort
von Ingest wird nicht geantwortet (503), nie ersatzweise mit dem globalen LLM. Ohne zentrale
Konfiguration (Standalone) gibt es keine Zugänge und keine Einschränkung.

Betrifft eine Frage Bereiche mit verschiedenen Zugängen, bestimmt eine Vorsuche ohne LLM, welche
Bereiche Treffer haben. Dann entsteht je Zugang ein eigener Abschnitt: eigene Suche, eigener
Kontext, eigenes Glossar, eigenes LLM. Die Bereiche mit globalem Zugang teilen sich einen Abschnitt.
Höchstens fünf Abschnitte; weitere Bereiche mit Treffern nennt die Antwort. Scheitert ein Abschnitt,
bleiben die anderen stehen, auch wenn das globale LLM nicht erreichbar ist.

Der Gesprächsverlauf wird je Abschnitt gefiltert: Frühere Antworten, die auf anderen Bereichen
beruhen, gehen nicht an dieses LLM (`history[].collections`). Dabei zählt alles, was dem LLM vorlag
(`trace.content_spaces`: Beschreibungen, Glossar, Treffer, frühere Antworten), nicht nur die zitierten
Quellen. Ein Widerruf blendet deshalb alle Antworten aus, bei denen der Bereich im Prompt stand.
Fehlt die Angabe und kann die Person Bereiche ohne globalen Zugang lesen, entfällt die Antwort aus
dem Verlauf. Das gilt auch für n8n-Bots; bei Bots ohne Suche bleibt eine Antwort ohne Angabe stehen. Eine Antwort aus mehreren
Abschnitten beruht auf allen ihren Bereichen und fehlt deshalb in der nächsten Runde bei jedem LLM,
das nicht alle sehen darf. Gesprächstitel entstehen nur noch aus der Frage.

Agentenmodus gilt nur für Bereiche mit globalem Zugang; eigene Zugänge antworten mit direkter Suche.
Das globale LLM erfährt von Bereichen mit eigenem Zugang nur den Namen (für „Welches Wissen hast du?“).
n8n-Bots dürfen nur Bereiche mit globalem Zugang durchsuchen, weil ihr Flow selbst ein LLM wählt.

### 5. Weitere LLM-Aufrufe

Wissensgedächtnis und Wissenskarten (Knowledge), KI-Prüfung von Dokumenten und Widersprüchen und die
Aufbereitung von Transkripten (Ingest, auch im Profilvergleich) nutzen denselben wirksamen Zugang.
Das Bewertungs-LLM der Antwortmessung (`--judge-endpoint`) sieht nur Antworten und Fundstellen aus
Bereichen mit globalem Zugang, sonst wird lexikalisch bewertet. Ohne Zugang baut das
Gedächtnis extraktiv und holt den Rest nach, sobald der Bereich einen Zugang hat; die übrigen Funktionen melden „nicht eingerichtet“.

Nachtrag 16.12.2026: Die Such-API kann auf Wunsch des Aufrufers (`query_rewrite`) die Frage vor der
Suche vom zentralen LLM umformulieren lassen (`POST /internal/search-query`,
`contracts/internal-chat.md`). Das LLM sieht nur die Frage, keine Inhalte. Weil die Frage selbst
Vertrauliches oder Personendaten enthalten kann, gilt trotzdem: nur wenn **jeder** durchsuchte Bereich
`global` ist. Bei `own`, `none`, unbekanntem Zugang oder einem Fehler wird mit der ursprünglichen Frage gesucht, nie
ersatzweise mit dem zentralen LLM umformuliert.

### 6. Adressen

Die Adresse eines eigenen Zugangs kommt nicht von einem Admin. Sie muss `https` verwenden und darf
nur auf öffentliche Adressen zeigen; geprüft wird beim Verbinden, auf die geprüfte IP festgelegt,
ohne Weiterleitungen, mit Grenzen für Dauer und Größe der Antwort. Ausnahme sind Ziele in `CHAT_LLM_PRIVATE_HOST_ALLOWLIST`
(`allow_private = true`). Der Schlüssel ist verschlüsselt gespeichert und an die Adresse gebunden.

## Folgen

- Nach dem Update antwortet der Chat erst wieder aus Wissensbereichen, wenn ein Admin sie genehmigt
  oder Besitzer einen eigenen Zugang hinterlegen.
- Mischfragen kosten einen Aufruf je Abschnitt und eine zusätzliche Suche.
- Nicht erfasst: Such-API, MCP und technische Identitäten (geben Inhalte an externe Aufrufer, ohne
  LLM von Weave; Ausnahme ist das Umformulieren der Frage, siehe Abschnitt 5) sowie Vision-Modelle
  der Texterkennung (je Profil von Admins eingerichtet).
- Bereits erzeugte Zusammenfassungen bleiben nach einem Widerruf bestehen.

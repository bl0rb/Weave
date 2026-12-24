# Weave-Runtime

## Einordnung

Weave-Runtime ist der **Bot-Orchestrator** des Weave-Systems. Sie empfängt Nutzer-Nachrichten von Weave-API, routet sie intent-basiert an spezialisierte LLM-Bots, und koordiniert Tool-Aufrufe sowie Retrieval. Sie ist das zentrale Gehirn für Konversations-Logik, ohne selbst Auth oder Persistierung zu verwalten.

## Zweck

- Intent-Router: Klassifizierung eingehender Queries als conversational, knowledge, document, action oder complex
- YAML-basierte Bot-Konfiguration (Model, System-Prompt, Retrieval, Tools, Permissions)
- LLM-Provider-Abstraktion: `fake` (Tests) und `openai` (jeder OpenAI-kompatible Endpunkt, auch lokale Modelle), dazu `n8n` als delegierender Bot-Provider (`backend/app/services/llm.py:get_llm`)
- Response Guard: Erzwingung von Quellenangaben für Knowledge/Document-Responses
- Koordination von Weave-Retrieval und Weave-Tools Aufrufen

## Verantwortlichkeiten

- Intent-Erkennung und Bot-Selektion
- LLM-Provider-Verwaltung und Fallback-Logik
- Tool-Aufrufe und Fehlerbehandlung
- Prompt-Engineering und guardrails
- Trace-Generierung für Debugging und Audit

## Nicht-Ziele / Abgrenzung

- **Keine Nutzer-Auth**: Authentication erfolgt in Weave-API (OIDC, API-Tokens)
- **Kein Indexieren**: Knowledge wird von Weave-Knowledge gepflegt
- Keine Konversations-Persistierung: State wird von Weave-API verwaltet
- Keine Tool-Implementierung: Tools stellt Weave-Tools zur Verfügung

## Schnittstellen

**Input:**
- POST `/internal/chat` und `/internal/chat/stream`: Message, Bot-ID, History, Context (User, optionale Collections, Endpunkt) — von Weave-API (siehe "API" unten)

**Output:**
- JSON: Answer-Text, Sources (mit Links), Execution-Trace, Warnings

**Abhängigkeiten:**
- Weave-Retrieval: Knowledge-Suche, lesbare Collections, Wissensgedächtnis (`POST /api/v1/memory`)
- Weave-Tools: Ziel der Delegations-Token, mit denen n8n-Flows im Auftrag des Nutzers suchen
- Weave-Ingest (optional, `CHAT_CONFIG_BASE_URL`): zentral verwaltete Bots, Chat-Provider und LLM-Endpunkte
- LLM-Provider: Model-Zugang

## Bot-Konfiguration

Lokale Beispiel- und Fallback-Bots sind YAML-Dateien unter `bots/` (Default-Verzeichnis, konfigurierbar über `BOTS_DIR`), validiert gegen `BotConfig` (`backend/app/schemas/bot.py`). Ist die zentrale Steuerung über `CHAT_CONFIG_BASE_URL` und `CHAT_CONFIG_SERVICE_TOKEN` eingerichtet, liest Runtime zusätzlich vor jedem Zugriff die aktivierten n8n-Bots aus Weave-Ingest. Administratoren pflegen sie dort unter **Administration → Bots**. Eine zentrale Bot-ID überschreibt eine gleichnamige lokale YAML-ID; dadurch bleibt Runtime zustandslos und eine Änderung gilt ab der nächsten Anfrage ohne Pod-Neustart. Beide Quellen werden gegen dasselbe `BotConfig`-Schema und dieselbe `N8N_ALLOWED_BASE_URLS`-SSRF-Grenze validiert. Ein Bot besteht aus:

- **`model`**: Provider (Default `fake`, für Dev/Tests ohne echten API-Key), Modellname, optionale Temperatur
- **`system_prompt`**: der Prompt, mit dem der Bot startet
- **`retrieval`**: aus/ein (Default aus), Metadaten-Filter (Team, Abteilung, Tags, Quelle, Sprache, Dokumenttyp), `top_k`/`final_k`/Rerank-Toggle — dieselben Konzepte wie Weave-Retrievals eigene `SearchFilters`/`SearchRequest`; `top_k`/`final_k` sind je optional (Default leer = Weave-Retrievals zentraler Wert aus der Ingest-Admin-Trefferzahl bzw. `SEARCH_TOP_K`/`SEARCH_FINAL_K`; Grenzen und `final_k <= top_k` prüft erst Weave-Retrieval pro Suche, sodass ein unpassender Wert nur die Turns dieses Bots scheitern lässt, nicht das ganze Bot-Verzeichnis) —, sowie `collections` (welche Collections dieser Bot nutzen darf, Default alle vom anfragenden Nutzer lesbaren; siehe Collections-Vertrag unten) Optional `query_rewrite` (Default an, runtime-weit per `RETRIEVAL_QUERY_REWRITE_DEFAULT`, `false` schaltet es für den Bot ab): bei vorhandener History formt ein kleiner LLM-Aufruf die letzte Nachricht in eine eigenständige Suchanfrage um („und bei Teilzeit?" → „Kündigungsfrist bei Teilzeit"), bevor Weave-Retrieval gefragt wird; das antwortende LLM sieht weiterhin die Originalnachricht. Der Aufruf hat ein eigenes kurzes Budget (ein Versuch; die Suche wartet höchstens 5 s darauf; ein kürzerer Timeout des LLM-Endpunkts, aus der zentralen Chat-Konfiguration bzw. `LLM_TIMEOUT_SECONDS` im Standalone-Betrieb, gilt weiter), damit ein langsames Modell die Suche nicht um Timeout und Wiederholungen der Antwort verzögert. Jeder Fehler fällt auf die Rohnachricht zurück; die gesuchte Anfrage steht in `trace.retrieval.rewritten_query`, die Dauer in `timings_ms.rewrite_ms` (Teil von `retrieval_ms`). Der Rerank-Toggle (`rerank`, Default an) wird pro Suche als `rerank: false` an Weave-Retrieval geschickt und schaltet einen zentral eingerichteten Reranker für diesen Bot ab, nie an. `memory` (Default an) schaltet das Wissensgedächtnis (ADR-0009) für diesen Bot ab, solange es zentral (`KNOWLEDGE_MEMORY_MODE`) eingeschaltet ist; einschalten kann es ein Bot nicht.
- **`permissions.teams`**: welche User-Teams den Bot nutzen dürfen (leere Liste = alle), als Weave-Ingest-Team-IDs (`teams.id`, abrufbar über Weave-Ingests `GET /api/v1/directory/teams`), nie als Teamnamen — dasselbe gilt für den Retrieval-Filter `filters.team`; daneben `permissions.users` (Weave-Ingest-Nutzer-IDs) und `permissions.public` für von Weave-Ingest verwaltete Bots (ADR 0008: ohne Freigabe geschlossen)
- **`guard`**: erzwingt bei aktiviertem Retrieval eine belegte Antwort (`require_sources`, Default an) statt einer vom LLM erfundenen — ohne brauchbare Quellen antwortet der Bot stattdessen mit `no_context_reply`. Optional `min_score` (0..1): Treffer unter diesem Rerank-Score gehen gar nicht erst ans LLM; fallen alle darunter, greift derselbe Guard. Nur wirksam, wenn Weave-Retrieval rerankt (`RERANK_PROVIDER=api`) -- Treffer ohne Rerank-Score passieren immer. Runtime-weiter Fallback: `GUARD_DEFAULT_MIN_SCORE`. Optional `clarify_below` (0..1): liegt der beste Rerank-Score darunter, stellt der Bot statt einer Antwort die Rückfrage `clarify_question` und bietet bis zu `clarify_max_options` Dokumente aus den Treffern an (`trace.guard.reason == 'clarify'`, Vorschläge in `trace.clarification`, jeder mit fertiger Folgenachricht); wird vor `min_score` geprüft. `uncertainty_hint` (Default an): bei `require_sources` bekommt das LLM nach dem Kontextblock die feste Anweisung, nur aus den Quellen zu antworten statt zu raten, nicht belegte Teile knapp in einem Satz am Ende zu benennen (gern mit konkreter Rückfrage) und Widersprüche zu nennen; mit `weak_context_below` (0..1) kommt bei schwachem bestem Rerank-Score zusätzlich die Anweisung, die Antwort als unsicher zu kennzeichnen
- **`suggestions`** (optional, `true`/`false`; ohne Wert gilt das runtime-weite `CHAT_SUGGESTIONS_DEFAULT`, Default aus): nach einer belegten Antwort eines Wissens-, Überblicks- oder Agentenmodus-Turns schlägt ein zusätzlicher LLM-Aufruf bis zu drei Folgefragen vor, deren Antwort in den Textauszügen der in diesem Turn gefundenen Quellen steht, die die Antwort aber noch nicht gibt (`trace.suggestions.follow_ups`, Dauer in `trace.timings_ms.suggest_ms`). Der Aufruf sieht Frage, Antwort, die Namen der zitierten Quellen und bis zu 12 000 Zeichen dieser Auszüge — nur, was die rechtegeprüfte Suche dieses Turns schon ins Antwort-Prompt gebracht hat. Bei Multi-Agent-Turns sind die Auszüge die belegten Fakten der Subagenten, aus denen die Antwort geschrieben wurde. Ohne Auszüge gibt es keinen Aufruf und keine Vorschläge. `open_questions` bleibt immer leer (das Feld bleibt aus Kompatibilitätsgründen); der Chat zeigt kein „Offen: …“/„Weitersuchen“ mehr. Nie für n8n-Bots und Guard-Antworten; ein Fehler oder ein Aufruf, der nach `CHAT_SUGGESTIONS_TIMEOUT_SECONDS` (Default 12) noch läuft, kostet nur die Vorschläge, nie die Antwort.
- **`answer_max_words`** (optional, 30–2000; ohne Wert keine Vorgabe): Richtwert für die Antwortlänge, als Satz „Halte die Antwort bei höchstens etwa N Wörtern …“ am Ende des Systemprompts; Antworten werden nicht abgeschnitten. Davor steht, solange das runtime-weite `CHAT_ANSWER_FORMAT_DEFAULT` an ist (Default an), eine Formatvorgabe für jeden Bot: zuerst eine kurze, direkte Antwort in ein bis zwei Sätzen, danach kurze Absätze oder Markdown-Aufzählungen, keine eigene Quellenliste. Sie gilt nur, „sofern die Anweisungen oben nichts anderes festlegen“, der eigene `system_prompt` eines Bots hat also Vorrang. `answer_max_words` gilt auch bei abgeschaltetem `CHAT_ANSWER_FORMAT_DEFAULT`. Beides nie für n8n-Bots.
- **`router_mode`** (optional, `rules` oder `llm`): wie dieser Bot Fragen einordnet; ohne Wert gilt das runtime-weite `ROUTER_MODE`. Der verwendete Modus steht in `trace.router_mode`.
- **`show_sources`** (Default `true`) / **`disclaimer`** (optional, max. 500 Zeichen): reine Chat-Anzeige, über `GET /internal/bots` durchgereicht. `show_sources: false` blendet Quellenleiste und Quellen-Knöpfe aus (die Antwort trägt `sources` weiterhin); `disclaimer` zeigt der Chat als Hinweis am Eingabefeld, z. B. „Testsystem – keine verbindlichen Aussagen“. Wissens- und Überblicks-Turns melden in `sources` nur die Quellen, die die Antwort als `[N]` zitiert (keine zitiert = alle).

Zwei Beispiel-Bots liegen bereits vor: `bots/general-assistant.yaml` (kein Retrieval, für jedes Team) und `bots/legal-support.yaml` (Retrieval auf `filters.department: legal` und `collections: [vertraege]` eingeschränkt, nur für zwei Teams, deren Einträge `PLATZHALTER-team-id-legal`/`PLATZHALTER-team-id-management` vor dem Einsatz durch echte Weave-Ingest-Team-IDs zu ersetzen sind — das Beispiel aus dem Weave-Konzept für einen quellenpflichtigen, collection-gebundenen Bot mit eingeschränkten Berechtigungen). Ein dritter, `bots/n8n-agent.yaml.example` (absichtlich mit dieser Endung, nicht `.yaml` — siehe die Datei selbst), zeigt `model.provider: n8n`: statt eines direkten LLM-Aufrufs delegiert ein solcher Bot seinen Turn an einen n8n-Agentenflow, der über ein kurzlebiges, signiertes Delegations-Token GENAU den Lese-Umfang des anfragenden Menschen erhält und darüber selbst gegen Weave-Tools sucht/handelt — voller Vertrag in [`contracts/n8n-flow.md`](../../contracts/n8n-flow.md), Settings `WEAVE_DELEGATION_SECRET` (signiert nur das Token, nie in n8n)/`WEAVE_N8N_WEBHOOK_SECRET` (signiert die Anfrage an n8n, eigener Wert; beide zufällig erzeugt und nie gleich, `docs/betrieb.md` 9.0)/`DELEGATION_TOKEN_TTL_SECONDS`/`N8N_ALLOWED_BASE_URLS`/`TOOLS_BASE_URL`.

Ein vierter, `bots/research-agent.yaml.example`, zeigt den **Agentenmodus** (`agent.enabled: true`, rollout plan "Schritt 2 -- Tool-Calls und ein Subagent") — ein direkt-LLM-Bot (nie `model.provider: n8n`) konfiguriert einen oder mehrere Subagenten, jeder mit eigener Mission, explizit erlaubten Collections/Filtern, erlaubten Tools (in dieser Version nur `search_knowledge`) und eigenem Such-/Laufzeitbudget. Aktivierung setzt voraus, dass das konfigurierte Modell Tool-Calls unterstützt (`model.supports_tools`, geprüft beim Laden der Bot-Konfiguration — `fake` unterstützt das immer). Mit genau EINEM konfigurierten Subagenten recherchiert dieser über eine gebundene `search_knowledge`-Tool-Aufruf-Schleife (`backend/app/services/agents.py`), bevor das Haupt-Bot-LLM anhand der strukturierten Fakten antwortet. Mit MEHR als einem Subagenten läuft stattdessen die LangGraph-Orchestrator-Worker-Pipeline aus "Agentenmodus (LangGraph)" unten. Vertrag-Ergänzung (`trace.agent`) in [`contracts/internal-chat.md`](../../contracts/internal-chat.md).

### Agentenmodus (LangGraph)

Rollout plan "Schritt 3 -- LangGraph mit mehreren Subagenten" (`backend/app/services/agent_graph.py`, `bots/research-agent.yaml.example`s `hr-support`-Subagent): sobald ein Bot **mehr als einen** Subagenten konfiguriert, ersetzt eine `langgraph.graph.StateGraph`-Pipeline Schritt 2's Single-Subagent-Pfad (der für genau einen konfigurierten Subagenten unverändert bleibt) — ein klassisches Orchestrator-Worker-Muster (siehe [docs.langchain.com/oss/python/langgraph/workflows-agents](https://docs.langchain.com/oss/python/langgraph/workflows-agents)):

1. **`plan`** — das Haupt-Bot-LLM bekommt genau EIN Tool angeboten, `research_area(agent_id, question)`, und nur Subagenten mit einem für diesen Aufrufer nicht-leeren effektiven Scope überhaupt zur Auswahl. Mehrere Tool-Aufrufe = mehrere parallele Teilfragen; eine reine Textantwort ohne Tool-Aufruf ist der "einfache Pfad" — dann recherchiert genau der eine am besten passende Subagent (dieselbe Auswahl wie Schritt 2's `_select_subagent`).
2. **`research`** (`langgraph.types.Send`-Fan-out, `RunnableConfig(max_concurrency=agent.limits.max_parallel)`) — je ein Worker pro Teilfrage, jeder wiederum Schritt 2's eigene `agents.run_subagent`, begrenzt durch sein eigenes `subagent.limits` UND das turn-weite, geteilte `agent.limits.budget_searches`.
3. **`merge`** — Treffer nach `(document_id, chunk_id)` dedupliziert; Teilfragen mit `status` `"failed"`/`"partial"` oder ganz ohne Fakten lösen — solange geteiltes Budget/Gesamt-Zeitlimit/`agent.limits.max_followups` es zulassen — eine weitere Recherche-Runde für genau diese Teilfragen aus; inhaltlich widersprüchliche Fakten (eine günstige, rein lexikalische Heuristik) werden für den Schlussprompt markiert.
4. **`answer`** — bei fehlenden Fakten/Quellen greift exakt derselbe `bot.guard.require_sources`-Guard wie überall sonst; andernfalls schreibt das Haupt-Bot-LLM die Antwort aus den verifizierten Fakten, ergänzt um einen festen, deutschen Lückenhinweis pro Subagent, der am Ende ohne Ergebnis blieb, während andere welche lieferten.

Ein `threading.Event` (dieselbe Cancel-Mechanik wie beim n8n-Provider-Streaming) wird zwischen Tool-Aufrufen geprüft und stoppt bei Verbindungsabbruch/Zeitlimit weitere Arbeit — die Antwort entsteht dann aus dem bereits Vorhandenen. Interne Prompts/Reasoning erreichen weder Stream noch Trace, siehe `AgentTrace.plan`s eigene Beschreibung in [`contracts/internal-chat.md`](../../contracts/internal-chat.md). `POST /internal/chat/stream` führt die Recherche innerhalb der bereits offenen Stream-Phase aus (siehe "Turn-Graph" unten), `POST /internal/chat` synchron/blockierend.

### Turn-Graph (ein kompilierter LangGraph-`StateGraph` für jeden Chat-Turn)

Seit der Konsolidierung der Chat-Pipeline läuft JEDER Turn — Direkt-RAG, n8n-Provider, Agentenmodus mit einem oder mehreren Subagenten — durch denselben, einmal beim Import kompilierten `StateGraph` in `backend/app/services/bot_graph.py`; `chat.py` behält die einzelnen Pipeline-Schritte als Funktionen (Permissions, Scope-Auflösung, Retrieval, Guard, n8n-Client, Subagenten-Recherche) und `_prepare_context` (Bot-Lookup, Permissions, zentraler Provider, Knowledge-Overview) vor dem Graphen.

```
START → route → { n8n_smalltalk | n8n_scope | agent_prepare | unsupported | overview | knowledge | conversational }
      → trace → { n8n_call | agent_single | agent_multi | generate } → generate → finish → END
```

Alles VOR `trace` darf noch mit einem HTTP-Status scheitern (`RetrievalUnavailable` aus Scope-Auflösung oder Retrieval → 503): `POST /internal/chat/stream` startet den Graphen auf einem Thread (`backend/app/services/stream_bridge.py`, die EINE Thread+Queue+Keepalive-Brücke statt der früheren drei) und wartet blockierend, bis der `trace`-Node sein Ereignis geschrieben hat — eine Exception davor wird auf dem Aufrufer-Thread erneut geworfen, bevor eine `StreamingResponse` existiert. Alles NACH `trace` meldet Fehler nur noch in-band (`error`-Ereignis). Nodes schreiben fertige Stream-Ereignisse über LangGraphs `custom`-Stream-Modus (`runtime.stream_writer`); auf der blockierenden Route ist derselbe Writer ein No-op, der Node-Code ist für beide Routen identisch. Per-Turn-Objekte (effektive `BotConfig`, Aufrufer, LLM-Provider, Cancel-Event, Streaming-Flag) reisen im run-scoped `Runtime.context` (`TurnContext`), nicht im State; der Multi-Subagenten-Graph aus `agent_graph.py` läuft als verschachtelter Graph im `agent_multi`-Node (ebenfalls einmal kompiliert, Per-Turn-Eingaben in `AgentContext`). Der Single-Subagent-Pfad bleibt ein eigener Node (`agent_single`), weil seine Status-Ereignisse, sein Schlussprompt und seine Budget-Semantik ein beobachtbarer Vertrag sind und sich vom Graph-Pfad unterscheiden. Struktur-Tests: `backend/tests/test_bot_graph.py`, `backend/tests/test_stream_bridge.py`; das Verhalten selbst decken die unveränderten End-to-End-Tests ab.

#### Fortschritts-Ereignisse (`status`, Rollout-Plan "Schritt 4 -- Administration und Streaming")

Für einen streamenden Agentenmodus-Turn (Single-Subagent UND Graph-Pfad) gibt die Pipeline zusätzlich zu `trace`/`delta`/`sources`/`done`/`error` ein neues `status`-Ereignis aus — eine kurze, fest auf dieser Seite gebaute deutsche Fortschrittszeile pro Phase (`planning`/`researching`/`merging`/`answering`), z. B. `"IT Support wird durchsucht"` oder `"Antwort wird formuliert"`. Der Single-Subagent-Pfad (`bot_graph.py`s `agent_single`-Node) meldet Recherche-Start/-Ende sowie den Beginn der Antwortformulierung; der Graph-Pfad (`agent_graph.py`s `_plan`/`_research`/`_merge`/`_answer`) meldet zusätzlich Planung und jede Merge-Runde, über denselben `progress_cb`-Mechanismus, den jeder Node bereits für `cancel: threading.Event` kennt. `answer` streamt im Graph-Pfad jetzt außerdem echte Deltas (`llm_service.iter_chat_stream` über dieselbe Queue) statt, wie im vorherigen Rollout-Schritt dokumentiert, einen einzigen blockierenden `chat()`-Aufruf danach in Stücke zu zerlegen. `status` trägt nie einen Prompt, eine Suchanfrage, einen Token oder Reasoning — nur `stage`/`agent_id`/`agent_name`/`state` plus die fertige `message`. Der blockierende `POST /internal/chat`-Pfad hat keine Verwendung für `progress_cb` (`None`, No-Op) und bleibt dadurch unverändert. Vertrag in [`contracts/internal-chat.md`](../../contracts/internal-chat.md).

Bricht der Client einen streamenden Turn ab, endet auch der LLM-Stream: `llm.iter_chat_stream(..., cancel=...)` prüft das Cancel-Event des Turns vor jedem Delta und schließt danach den Provider-Stream samt HTTP-Antwort; `OpenAICompatibleLLM.chat_stream` prüft es zusätzlich bei jeder gelesenen SSE-Zeile (auch Reasoning- oder leere Deltas ohne Text) und vor jedem Wiederholungsversuch. Das gilt für `generate` (Wissens-, Gesprächs- und Single-Subagent-Turns; der Turn endet dann ohne `trace`/`sources`/`done` und ohne Folgefragen) und für `answer` im Agentenmodus-Graph (die Teilantwort bleibt Ergebnis des Knotens). Wartet die Verbindung noch auf die erste Zeile des Modells, endet sie erst mit dieser Zeile. Wie schnell Weave-API ihren eigenen Runtime-Stream nach einem geschlossenen Browser-Tab schließt, ist nicht gemessen; im Provider-Log sollte der Completion-Stream wenige Sekunden nach dem Abbruch enden.

Die zentrale Maske verwaltet Anzeigename, Webhook, Timeout, erlaubte Teams, erlaubte Collections und den Quellen-Guard. Team- und Collection-Auswahl sind reine Einschränkungen: Runtime bildet weiterhin die Schnittmenge mit den aktuellen Nutzerrechten. Die vorhandene JSON-Webhook-Anbindung ist aktiv. Die neue inkrementelle n8n-Streaming-Strecke und die Weitergabe eines optional hinterlegten Webhook-Bearer-Tokens bleiben in der Oberfläche deaktiviert, bis der konkrete externe Ziel- und Datenfluss separat freigegeben wurde.

**Collections:** die cross-service Collections-Vertrag (siehe [`contracts/internal-chat.md`](../../contracts/internal-chat.md)) fügt jedem Dokument in Weave-Knowledge optional eine Collection-Zugehörigkeit hinzu, mit einer eigenen, von der Bot-YAML unabhängigen Leserechte-Liste. `bot.retrieval.collections` (oben) grenzt ein, welche dieser Collections DIESER Bot überhaupt nutzen darf; `backend/app/services/chat.py:resolve_collection_scope` schneidet das zur Laufzeit mit den Collections, die der anfragende Nutzer laut Weave-Retrieval (`GET /api/v1/collections`) tatsächlich lesen darf — das Ergebnis geht als `allowed_collections` an Weave-Retrievals Suche, nie `null`. Bleibt davon nichts übrig, wird gar nicht erst gesucht, sondern sofort `guard.no_context_reply` mit `trace.guard.reason == 'no_collections'` beantwortet.

## API

Jede Route unter `/internal/*` verlangt `Authorization: Bearer <RUNTIME_API_TOKEN>` (Weave-API als Aufrufer — siehe `backend/app/core/auth.py`), außer `GET /internal/bot-configs`: Diese nimmt nur Ingests `INGEST_RUNTIME_TOKEN` an (`contracts/technical-identities.md`). `GET /health` ist unauthentifiziert und prüft, ob `BOTS_DIR` lesbar ist und jede darin liegende YAML-Datei gegen `BotConfig` validiert; eine defekte Bot-Datei degradiert den Status, ohne den Prozess selbst als down zu melden.

- `GET /health` — `{status: healthy|degraded, bots: <Anzahl>, invalid_bot_configs?, version}`; Fehlertexte stehen nur im Server-Log, nie in der Antwort; auch eine nicht erreichbare zentrale Bot-Verwaltung meldet `degraded`
- `GET /internal/bots` — Liste aller Bots (`id`, `name`, `description`, `retrieval.enabled`, `kind`, `teams`, …; `BotSummary` in `backend/app/schemas/bot.py`)
- `POST /internal/bots/visible` — nur die Bots, mit denen der übergebene Nutzer chatten darf (dieselbe Prüfung wie ein Chat-Turn)
- `GET /internal/bots/{bot_id}` — die vollständige `BotConfig` eines Bots
- `GET /internal/bot-configs` — alle Bot-Konfigurationen für den Bot-Editor in Weave-Ingest (nur `INGEST_RUNTIME_TOKEN`)
- `POST /internal/conversation-title` — erzeugt den Titel einer neuen Unterhaltung
- `POST /internal/chat` — ein vollständiger Chat-Turn. Vollständiger Feld-für-Feld-Vertrag (Request/Response, Fehlerbilder, Auth, Versionierungsregel) in [`contracts/internal-chat.md`](../../contracts/internal-chat.md). Kurzfassung des Ablaufs in `backend/app/services/chat.py`:
- `POST /internal/chat/stream` — derselbe Chat-Turn, als `text/event-stream` statt einer einzelnen JSON-Antwort: `trace` (einmal, vor dem ersten Textstück) → `delta` (mehrfach) → `sources` + `done`, oder statt der letzten beiden ein abschließendes `error`, falls die Generierung mittendrin fehlschlägt. Volle Ereignis-/Fehlerdefinition im selben Vertrag, Abschnitt "Streaming".
- `POST /internal/search-query` — formuliert eine umgangssprachliche Frage für `query_rewrite` von Weave-APIs `POST /v1/search` in einen Suchtext um (`backend/app/services/search_query.py`), nur wenn jeder durchsuchte Wissensbereich das zentrale LLM nutzen darf. Antwortet bei gültiger Anfrage immer `200`; `{"query": null}` heißt: mit der ursprünglichen Frage suchen. Vertrag: [`contracts/internal-chat.md`](../../contracts/internal-chat.md), Abschnitt "Suchfrage umformulieren".

  1. `load_bot(bot_id)` — unbekannt → `404`.
  2. Permissions: Bot nicht öffentlich und weder Team (`permissions.teams`) noch Person (`permissions.users` gegen `user.subject`) freigegeben, und `user.is_admin` nicht gesetzt → `403`. Für eine technische Identität (`user.kind == 'technical'`) zählt stattdessen nur `user.allowed_bots`; ihre Wissensbereiche kommen aus `user.allowed_collections`, Dokumente ohne Wissensbereich sieht sie nie.
  3. Intent-Routing (`ROUTER_MODE=rules|llm`, siehe `backend/app/services/router.py`) über `conversational`, `knowledge`, `document`, `action`, `complex`.
  4. Je nach Intent:
     - `conversational`: LLM mit `system_prompt` + `history` + `message`, keine Quellen.
     - `knowledge` (nur falls `bot.retrieval.enabled`): zuerst `resolve_collection_scope` (Collections, die dieser Bot UND der anfragende Nutzer beide erlauben) — bleibt davon nichts übrig, direkt `guard.no_context_reply` mit `trace.guard.reason == 'no_collections'`, ohne Weave-Retrieval-Aufruf. Sonst: Weave-Retrieval-Aufruf (`allowed_teams` bevorzugt `[user.team]`, sonst `bot.permissions.teams`; `allowed_collections` das eben resolvte Ergebnis) → nummerierter Kontextblock als System-Kontext → LLM. Findet Retrieval nichts und `guard.require_sources=true`, antwortet der Bot stattdessen mit `guard.no_context_reply` (`trace.guard.reason == 'no_context'`) statt einer unbelegten LLM-Antwort. Ist Weave-Retrieval selbst nicht erreichbar (Collections-Lookup oder Suche), antwortet die Route mit `503` — nie mit einer stillen, unbelegten Antwort.
     - `document` / `action` / `complex`: in dieser Version noch nicht unterstützt — höflicher deutscher Hinweis ("kommt in einer späteren Version"), kein LLM-Aufruf.
  5. `trace` (`ChatTrace`) wird für jeden Intent vollständig gefüllt: `intent`, `confidence`, `needs_retrieval`, `needs_tool`, `retrieval.candidates`/`used`/`collections`, `model`, `router_mode`, `timings_ms`.

## Entwicklung

```bash
# Einmalig: virtuelle Umgebung + Abhaengigkeiten
python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.in

# .env anlegen (Defaults reichen fuer Dev/Tests; ein echtes RUNTIME_API_TOKEN
# wird erst fuer echte Service-Aufrufe benoetigt)
cp .env.example .env

# Tests
.venv/bin/python -m pytest backend/tests -q

# Lokaler Server (vom Repo-Root aus, damit BOTS_DIR=./bots auf bots/ zeigt)
.venv/bin/uvicorn app.main:app --reload --app-dir backend --port 8000
```

**Layout**: `backend/app/` mit `core` (Config, Service-Token-Auth), `schemas` (Pydantic-Modelle fuer Bot-Config und Chat-Request/-Response), `api` (FastAPI-Router), `services` (`botconfig.py` -- Laden/Validieren der YAML-Bots). `bots/` liegt bewusst am Repo-Root statt unter `backend/`, da es Betriebs-/Produktdaten sind (analog zu einer eigenen Konfigurationsablage), nicht Anwendungscode -- `BOTS_DIR`s Default `./bots` setzt das voraus. Bewusst **kein** `alembic/`, **kein** `models/`, **kein** `workers/`: Weave-Runtime ist zustandslos (kein SQLAlchemy, kein Celery/Redis, siehe "Nicht-Ziele").

### Beispiel

```bash
curl -s http://localhost:8000/internal/chat \
  -H "Authorization: Bearer $RUNTIME_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
        "bot_id": "legal-support",
        "message": "Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?",
        "history": [],
        "user": {"id": "u-1", "team": "<weave-ingest-team-id>", "teams": ["<weave-ingest-team-id>"]}
      }' | jq
```

## Antwort-Evaluation

`python -m app.eval_cli answers` misst die Antwortqualität eines Bots gegen ein Golden-Set und vergleicht dabei mehrere Modelle (`backend/app/services/answer_eval.py`, `backend/app/eval_cli.py`). Das Golden-Set ist dieselbe YAML-Datei wie für die Retrieval-Evaluation von Weave-Retrieval (`services/retrieval/backend/eval/golden.example.yaml`): gelesen werden `query`, `relevant[].source_job_id` und der optionale `answer:`-Block (`answerable`, `reference`, `must_include` mit Alternativen als Liste, `must_not_include`, `must_cite`; ohne `must_cite` gelten die `relevant`-Dokumente als erwartete Quellen). Einträge ohne `answer:` werden nur für Suche und Quellenbezug bewertet.

```bash
# mit denselben Umgebungsvariablen wie der Dienst (RETRIEVAL_BASE_URL, CHAT_CONFIG_BASE_URL, ...)
cd services/runtime/backend && BOTS_DIR=../bots ../.venv/bin/python -m app.eval_cli answers \
  --golden ../../retrieval/backend/eval/golden.example.yaml --bot legal-support --team <weave-ingest-team-id> \
  --endpoint default --endpoint gross --judge-endpoint pruefer \
  --json report.json --markdown report.md --min-correctness 0.7
```

Für jedes Modell (`--endpoint`, wiederholbar; ohne Angabe das Standardmodell des Bots) und jede Frage läuft die echte Pipeline in-process (`handle_chat` mit `ChatRequest.llm_endpoint`), also mit derselben Suche, demselben Guard und denselben Rechten wie im Chat (`--team`/`--user` legen den Aufrufer fest). Während eines Turns zeichnet ein über eine `ContextVar` begrenzter Recorder die gefundenen Chunks (`retrieval_client.search`) und den Token-Verbrauch der LLM-Aufrufe auf; außerhalb der Evaluation ändert sich nichts. Kennzahlen, je Modell als Mittelwert über die Fragen, für die sie anwendbar sind (sonst `–`):

- **Suche:** `context_recall` (Anteil der erwarteten Dokumente unter den Treffern), `context_precision` (Anteil der verwendeten Quellen aus erwarteten Dokumenten), `mrr`.
- **Fachliche Richtigkeit:** `key_fact_recall` (Anteil gefundener `must_include`-Fakten, normalisiert, ganze Wörter, eine Alternative genügt), `forbidden_rate` (`must_not_include`, niedriger ist besser), `token_f1` gegen `reference` (SQuAD-Normalisierung), `judge_correctness` (nur mit `--judge-endpoint`).
- **Quellenbezug** (nur wenn der Bot mit Quellen geantwortet hat): `citation_coverage` (Anteil der Sätze mit `[N]`), `citation_precision` (Anteil der Zitate auf erwartete Dokumente), `faithfulness` (lexikalisch: Sätze, deren Inhaltswörter zu mindestens 60 % in einem gefundenen Chunk stehen; mit Judge: Anteil belegter Einzelaussagen nach RAGAS).
- **Abstention:** `abstention_accuracy` — bei `answerable: false` muss der Bot ablehnen (Guard ausgelöst oder keine Quellen), sonst darf er es nicht.
- **Betrieb:** Fehler, Latenz (Mittel, p95), Prompt-/Completion-Tokens pro Frage.

Der Judge wird wie `/internal/conversation-title` gebaut (`fetch_chat_provider(NAME)` + `OpenAICompatibleLLM`) und muss striktes JSON liefern; eine nicht auswertbare Antwort setzt nur die betroffene Kennzahl auf `–`. Die Tabelle erscheint auf stdout, `--json` schreibt alle Einzelergebnisse, `--markdown` die Vergleichstabelle. Exit-Codes: `0` ok, `1` wenn der mittlere `key_fact_recall` des ersten Modells unter `--min-correctness` liegt, `2` bei Lade- oder Konfigurationsfehlern (Golden-Set, unbekannter Bot, fehlende Rechte, nicht freigegebener Endpunkt, Judge nicht verfügbar). Vor dem ersten Turn prüft ein Preflight Bot, Rechte und jeden Endpunkt einmal: ein `--endpoint`, der gar nicht wirken würde (ohne `CHAT_CONFIG_BASE_URL`, bei einem n8n-Bot oder bei deaktiviertem Endpunkt), oder eine nicht erreichbare zentrale Chat-Konfiguration ist ebenfalls Exit `2`; lösen zwei Endpunkte auf dasselbe Modell auf, gibt es eine Warnung. Ein einzelner fehlgeschlagener Turn (z. B. Weave-Retrieval nicht erreichbar, kurzzeitig nicht erreichbare Chat-Konfiguration) wird pro Frage als Fehler gezählt, gelistet und als falsche Antwort gewertet (`key_fact_recall`, `token_f1`, `judge_correctness`, `abstention_accuracy` = 0), damit Fehler den Mittelwert und `--min-correctness` nicht schönen. `faithfulness` prüft nur gegen die Chunks, die das LLM tatsächlich bekam (nach `min_score`), zitierte zuerst; Zitate von Wissensgedächtnis-Quellen zählen für `citation_precision` nicht.

## Status

**In Arbeit (Phase 4)** — Service-Skeleton (Config, Bot-YAML-Schema samt Validierung, Service-Token-Auth, `GET /health`/`GET /internal/bots`) steht, ebenso Intent-Router (`ROUTER_MODE=rules|llm`), LLM-Provider-Abstraktion (`fake`/`openai`) und die Weave-Retrieval-Anbindung als eigenständige, unit-getestete Module. `POST /internal/chat` (und dessen Streaming-Gegenstück `POST /internal/chat/stream`) ist jetzt die vollständige Pipeline (`backend/app/services/chat.py`): Bot-Lookup, Permissions, Intent-Routing, Retrieval mit nummeriertem Kontextblock, LLM-Aufruf und Response-Guard, End-to-End getestet (`backend/tests/test_chat_e2e.py`, `backend/tests/test_chat_stream.py`) mit `FakeLLM` und gemocktem Weave-Retrieval-HTTP. Vertrag in [`contracts/internal-chat.md`](../../contracts/internal-chat.md). n8n als zweiter, agentenfähiger Bot-Provider (Delegations-Token, SSRF-geprüfte Webhook-Anbindung) ist ebenfalls implementiert und getestet — Vertrag in [`contracts/n8n-flow.md`](../../contracts/n8n-flow.md); konkrete n8n-Flows werden außerhalb von Weave betrieben; die Token-Prüfung in `services/tools` ist Teil dieses Monorepos. Ein dritter Modus, der Agentenmodus (`agent.enabled`, `backend/app/services/agents.py`), erlaubt einem direkt-LLM-Bot gebundene `search_knowledge`-Tool-Aufrufe über konfigurierte Subagenten statt einer einzigen direkten Wissenssuche — LLM-Provider-Abstraktion (`app/services/llm.py`) und Bot-Schema (`app/schemas/bot.py`) unterstützen das für `fake` und (bei entsprechend deklariertem `model.supports_tools`) `openai`. Mit mehr als einem konfigurierten Subagenten übernimmt seit Rollout-Schritt 3 eine LangGraph-Orchestrator-Worker-Pipeline (`backend/app/services/agent_graph.py`, Abschnitt "Agentenmodus (LangGraph)" oben) das parallele Fan-out, Zusammenführen und ggf. Nachrecherche mehrerer Subagenten. Offen: echte LLM-Provider-Anbindung in Produktion (bislang nur `fake` in Tests/lokaler Entwicklung durchgespielt), Tool-Aufrufe für `action`/`complex` bei einem NICHT-n8n-, NICHT-Agentenmodus-Bot, Dokumentverarbeitung für `document` bei einem solchen Bot (alle drei antworten dort weiterhin mit einem Hinweis auf eine spätere Version), sowie technische Identitaeten/eine eigene MCP-Bereitstellung fuer Subagenten (laut Rollout-Plan bewusst auf einen spaeteren Schritt verschoben). Seit Rollout-Schritt 4 implementiert: Fortschritts-Events im Chat waehrend einer laufenden Agentenmodus-Recherche (`status`-Ereignis, Abschnitt "Fortschritts-Ereignisse" oben) und eine Admin-Oberfläche für den Agentenmodus (Weave-Ingest Bot-Editor: Subagenten, Collections, Filter, Grenzen). Noch offen aus Schritt 4: der zentrale Chat-Provider (Weave-Ingest) deklariert `supports_tools` noch nicht selbst -- Runtime liest das Feld bereits (`ChatProviderSnapshot.supports_tools`, Default `false`, sicherer Fallback auf RAG), aber die Ingest-seitige Spalte/Migration dafür ist noch nicht angelegt.

**Stand seit v0.7.1:** Bots können neben dem zentralen Chat-Provider benannte, OpenAI-kompatible LLM-Endpunkte nutzen (`model.endpoint`, `model.endpoints`, `['*']` = alle aktivierten); Runtime lädt die Endpunkte aus Ingest und wählt pro Turn (`endpoint` im Chat-Request, siehe [`contracts/internal-chat.md`](../../contracts/internal-chat.md)). Der Zugriff auf einen Bot wird pro Nutzer geprüft (`permissions.teams`/`users`; Ingest-verwaltete Bots senden Besitzer und Nutzer mit), Wissensbereiche gelten nur bei ausdrücklichem Grant. `retrieval.include_uncollected` (Default `true` für YAML-Bots, `false` für neue Ingest-Bots) steuert, ob Dokumente ohne Wissensbereich einbezogen werden.

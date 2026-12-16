# Live-Fragen aus Gesprächen mit Weave beantworten

Szenario: Ein Kundengespräch wird live von einer KI in Text umgewandelt. Stellt
die Kundin eine Frage, soll die Antwort aus Weave noch während des Gesprächs
neben dem Call erscheinen; nach dem Gespräch wird das Transkript ausgewertet.

Weave hört nicht selbst zu: Es gibt keine Spracherkennung und keine Streaming-
oder Push-Suche. Ein kleiner eigener Dienst — hier **Gesprächsassistent**
genannt — liest das Live-Transkript, erkennt Fragen und stellt sie Weave über
die vorhandenen Schnittstellen der [API-Referenz](../api-referenz.md).

```text
Audio ─► Spracherkennung (Streaming, mit Sprecherkennung) ─► Gesprächsassistent (eigener Dienst)
                                                      │ 1. nur Äußerungen der Kundin
                                                      │ 2. Frage erkennen (ggf. eigenständig umformulieren)
                                                      │ 3. Weave fragen ──────► Weg A: Weave-Tools-Suche
                                                      │                        Weg B: Weave-Bot (/v1/chat)
                                                      │ 4. Antwort + Quellen an die Agentin
                                                      └─ nach dem Gespräch: Auswertung, offene Fragen
```

Es gibt zwei Wege, Weave zu fragen. Für die Live-Anzeige ist **Weg A**
empfohlen; Weg B lohnt sich, wenn ausformulierte Antworten wichtiger sind als
Geschwindigkeit.

## Weg A: Passagen über Weave-Tools (empfohlen live)

`POST /api/v1/tools/search` (REST) oder das MCP-Werkzeug `search` von
Weave-Tools liefert die passendsten Textstellen mit Dokument, Seite,
Überschriftenpfad und `source_url` — ohne LLM-Aufruf: Einbettung, Vektor- und
Volltextsuche, Fusion, Reranking (`services/tools/app/services/tools.py`).

- **Schnell und ohne Rate-Limit:** Weave-Tools hat kein eigenes Limit. Weave-API
  dagegen erlaubt 30 Anfragen pro Minute und Person, geteilt über alle Routen.
- **Token ohne Person:** eine technische Identität (`wti_…`), angelegt unter
  *Administration › Technische Identitäten* in Weave-Ingest. Sie sieht genau die
  Wissensbereiche, die ihr dort ausdrücklich freigegeben werden — also nur die
  für den Kundenservice bestimmten. Dafür genügt der Scope `search` (Vorgabe);
  für Weg B braucht sie zusätzlich `chat` und den Bot.
- **Header:** REST braucht `Authorization: Bearer wti_…` **und**
  `X-Tools-Service-Token: <TOOLS_API_TOKEN>` (außer bei
  `TOOLS_REST_REQUIRE_SERVICE_TOKEN=false`). MCP (`/mcp`) braucht nur den
  Bearer-Token.
- **Antwortsatz:** Die Agentin sieht die zwei, drei besten Passagen. Wer einen
  ausformulierten Satz will, lässt ein eigenes LLM ihn **nur aus diesen
  Passagen** formulieren und zeigt die Quellen daneben.
- **Relevanz:** Ob ein Treffer wirklich passt, zeigt nur `scores.rerank`. Das
  setzt einen Reranker voraus (`RERANK_PROVIDER=api` in `weave.yaml`, z. B. der
  mitgelieferte `services/reranker`). Mit dem Default `none` liefert Weave
  immer bis zu `final_k` Treffer, auch unpassende, und `scores.rerank` ist
  `null`.
- **Widerruf:** Weave-Tools hält die Rechte einer technischen Identität kurz im
  Speicher (`technical_identity_cache_seconds`, Default 45 s); ein widerrufenes
  Token wirkt so lange nach.

### Minimal-Loop für Weg A

```python
import os
import requests

TOOLS_URL = os.environ["WEAVE_TOOLS_URL"]          # z. B. https://tools.example.com
WTI_TOKEN = os.environ["WEAVE_WTI_TOKEN"]          # technische Identität, beginnt mit wti_
SERVICE_TOKEN = os.environ["WEAVE_TOOLS_SERVICE_TOKEN"]
MIN_RERANK = 0.5                                   # an eigenen Gesprächen kalibrieren

def search_weave(query: str) -> list[dict]:
    resp = requests.post(
        f"{TOOLS_URL}/api/v1/tools/search",
        headers={
            "Authorization": f"Bearer {WTI_TOKEN}",
            "X-Tools-Service-Token": SERVICE_TOKEN,
        },
        json={"query": query, "top_k": 20, "final_k": 3},
        timeout=2,                                 # live: lieber nichts zeigen als warten
    )
    resp.raise_for_status()
    hits = resp.json()["results"]
    # Ohne Reranker ist scores.rerank null -> dann kein Relevanzfilter möglich.
    return [h for h in hits if h["scores"]["rerank"] is None or h["scores"]["rerank"] >= MIN_RERANK]

def on_utterance(speaker: str, text: str, recent_turns: list[str]) -> None:
    """Wird für jede abgeschlossene (nicht vorläufige) Äußerung der Spracherkennung aufgerufen."""
    if speaker != "customer" or not looks_like_question(text):
        return
    query = make_standalone(text, recent_turns)    # "und was kostet das?" -> "Preis Ersatzteil X"
    try:
        hits = search_weave(query)
    except requests.RequestException:
        show_to_agent(query, [], note="Weave gerade nicht erreichbar")
        return
    show_to_agent(query, [
        {
            "text": h["text"],
            "document": h["source"].get("title") or h["source"]["document"],
            "page": h["source"].get("page_start"),
            "url": h["source"].get("source_url"),
        }
        for h in hits
    ])
```

`looks_like_question`, `make_standalone` und `show_to_agent` gehören zum
eigenen Dienst: Fragezeichen und Fragewörter als einfache Heuristik, für die
Umformulierung ein kleines LLM mit den letzten Gesprächszügen, für die Anzeige
die eigene Oberfläche.

## Weg B: fertige Antwort von einem Weave-Bot

`POST /v1/chat` an Weave-API mit dem Token einer technischen Identität (Scope
`chat`, Bot zugeordnet) oder einem persönlichen API-Token liefert eine
ausformulierte Antwort samt Quellen. Weave übernimmt Prompt, Zitate und
„keine Quellen, keine Antwort“: Findet der Bot nichts Belegtes, ist `sources`
leer und `answer` enthält den `guard.no_context_reply` des Bots.

- **Bot:** einer mit `retrieval.enabled: true`. Mit `retrieval.query_rewrite: true`
  formuliert Weave Anschlussfragen aus dem Konversationsverlauf selbst
  eigenständig um („und bei Teilzeit?“) — dafür alle Fragen eines Gesprächs in
  **eine** Konversation (`conversation_id`) schicken.
- **Langsamer:** Jede Frage wartet auf eine LLM-Antwort (Sekunden), mit
  Query-Rewrite auf zwei. Die erste Antwort einer Konversation erzeugt
  zusätzlich deren Titel per LLM, noch innerhalb derselben Anfrage.
- **Rate-Limit:** 30 Anfragen pro Minute und Person bzw. technischer
  Identität (`RATE_LIMIT_PER_MINUTE`), über alle Replikate und alle
  `/v1/…`-Routen geteilt. Teilen sich viele Agentinnen ein Token, teilen sie
  sich auch dieses Budget — besser ein Token pro Agentin oder das Limit
  anheben. Bei Überschreitung `429` mit `Retry-After`.
- **Rechte:** Der Bot antwortet nur aus Wissensbereichen, die dem Bot
  zugeordnet **und** für die Person bzw. technische Identität des Tokens
  freigegeben sind.
- **Speicherung:** `/v1/chat` speichert die Konversation (Fragen, Antworten,
  Quellen) unter der Person bzw. Identität des Tokens. Nach dem Gespräch mit
  `DELETE /v1/conversations/{id}` löschen, wenn das nicht gewollt ist.
  Unbeantwortete Fragen gehen außerdem anonym als Wissenslücke in die
  *Prüfaufgaben* der Wissensverantwortlichen (abschaltbar mit
  `QUALITY_SIGNALS_ENABLED=false`).
- **Ohne Speicherung:** `POST /v1/chat/completions` (OpenAI-kompatibel, `model`
  = Bot-ID) speichert nichts, liefert aber **keine Quellen** und keinen
  Konversationsverlauf — den Verlauf muss der Client in `messages` selbst
  mitschicken.

### Minimal-Loop für Weg B

```python
import os
import time
import requests

API_URL = os.environ["WEAVE_API_URL"]              # z. B. https://weave.example.com
API_TOKEN = os.environ["WEAVE_API_TOKEN"]          # technische Identität (wti_…) oder persönliches API-Token
BOT_ID = os.environ.get("WEAVE_BOT_ID", "kundenservice")

class CallSession:
    """Eine Weave-Konversation pro Kundengespräch."""

    def __init__(self) -> None:
        self.conversation_id: str | None = None
        self.http = requests.Session()
        self.http.headers["Authorization"] = f"Bearer {API_TOKEN}"

    def ask(self, question: str) -> dict:
        body = {"bot_id": BOT_ID, "message": question[:8000]}   # Default-Grenze: 8000 Zeichen
        if self.conversation_id:
            body["conversation_id"] = self.conversation_id
        resp = self.http.post(f"{API_URL}/v1/chat", json=body, timeout=30)
        if resp.status_code == 429:
            time.sleep(int(resp.headers.get("Retry-After", "5")))
            resp = self.http.post(f"{API_URL}/v1/chat", json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        self.conversation_id = data["conversation_id"]
        return data

    def close(self, keep: bool = False) -> None:
        if self.conversation_id and not keep:
            self.http.delete(f"{API_URL}/v1/conversations/{self.conversation_id}", timeout=10)

def on_utterance(call: CallSession, speaker: str, text: str) -> None:
    if speaker != "customer" or not looks_like_question(text):
        return
    try:
        data = call.ask(text)                      # Anschlussfragen löst der Bot über den Verlauf auf
    except requests.RequestException:
        show_to_agent(text, None, sources=[], note="Weave gerade nicht erreichbar")
        return
    if not data["sources"]:                        # keine belegte Antwort
        show_to_agent(text, None, sources=[], note=data["answer"])
        return
    show_to_agent(text, data["answer"], sources=[
        {"document": s.get("original_filename") or s["source"], "page": s.get("page_start")}
        for s in data["sources"]
    ])
```

Am Ende des Gesprächs `call.close()` aufrufen.

## Vergleich

| | Weg A: Weave-Tools-Suche | Weg B: Weave-Bot (`/v1/chat`) |
|---|---|---|
| Ergebnis | Passagen mit Quellen | ausformulierte Antwort mit Quellen |
| LLM in Weave | nein | ja (Antwort, ggf. Rewrite, Titel) |
| Antwortzeit | Suche + Reranking | zusätzlich LLM, Sekunden |
| Token | technische Identität `wti_…` (Scope `search`) | technische Identität `wti_…` (Scope `chat`, Bot zugeordnet) oder persönliches API-Token |
| Rate-Limit | keins in Weave-Tools | 30/min pro Person bzw. technischer Identität (Default) |
| Anschlussfragen | selbst umformulieren | `retrieval.query_rewrite: true` am Bot |
| Gespeichert in Weave | nichts | Konversation, bis sie gelöscht wird |
| „Keine Antwort“ erkennen | `scores.rerank` unter Schwelle (Reranker nötig) | `sources` leer |

## Worauf achten

- **Frage vor der Suche eigenständig machen:** Gesprochene Fragen beziehen
  sich auf den Kontext („und das kostet?“). Rohe Transkriptfenster liefern
  schlechte Treffer; Weave-Tools begrenzt die Länge der Suchanfrage nicht,
  `/v1/search` auf 2000 Zeichen.
- **Nur endgültige Äußerungen:** vorläufige Ergebnisse der Spracherkennung
  verwerfen und kurz entprellen — eine Anfrage pro Frage, nicht pro
  Zwischenstand.
- **Deutsch:** Die Volltextsuche nutzt die PostgreSQL-Konfiguration `simple`
  ohne Stammformbildung (`services/retrieval/backend/app/services/search.py`);
  gebeugte, gesprochene Formulierungen trägt vor allem die Vektorsuche. Das
  Standard-Einbettungsmodell ist mehrsprachig.
- **Zeitgrenzen:** Weave-Tools wartet bis zu 10 s auf Weave-Retrieval. Live
  sollte der eigene Client nach 1–2 s aufgeben (Weg A) und die Frage still
  übergehen, statt die Anzeige zu blockieren.
- **Mensch entscheidet:** Vorschläge der Agentin zeigen, nicht automatisch an
  die Kundin weitergeben.
- **Datenschutz:** Das Transkript bleibt im eigenen Dienst. Weave sieht nur die
  einzelnen Fragen; bei Weg B werden sie als Konversation gespeichert, bis sie
  gelöscht wird.

## Nach dem Gespräch

- **Auswertung** (Zusammenfassung, Aufgaben, Stimmung) mit einem eigenen LLM.
  Ein Weave-Bot ist dafür nicht gedacht: Aufforderungen wie „fass … zusammen“
  erkennt die Absichtserkennung als `document` und beantwortet sie in V1 mit
  einem Hinweis statt einer Zusammenfassung
  (`services/runtime/backend/app/services/router.py`).
- **Offene Fragen** aus dem Transkript noch einmal mit Weg A oder B prüfen.
- **Als Wissen ablegen** (nur wenn gewollt): Weave-Ingest nimmt Transkripte als
  WebVTT (`.vtt`, mit `<v Sprecher>`-Tags) an und kann sie optional per LLM
  bereinigen (`transcript_instructions`). Audio nimmt Weave nicht an. Durchsuchbar
  wird ein Transkript erst nach ausdrücklicher Freigabe im Wissensportal —
  Kundendaten in einem Wissensbereich sind eine Datenschutzentscheidung.

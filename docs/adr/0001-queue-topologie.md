# ADR 0001: Queue-Topologie

**Status:** angenommen

**Datum:** 2026-08-31

## Kontext

PaddleDoc nutzt heute eine einzige Default-Celery-Queue für alle asynchronen Task-Verarbeitungen. Beim Split in mehrere Microservices (Weave-Ingest, Weave-Knowledge, Weave-Retrieval, Weave-Runtime, Weave-Tools, Weave-API) würden Worker über die Default-Queue gegenseitig Tasks konsumieren. Dies führt zu:

- Unvorhersehbarem Task-Routing zwischen Services
- Schwierigkeiten bei unabhängiger Skalierung der Worker pro Service
- Ressourcen-Konflikten (z.B. Memory-intensive Ingest-Tasks blockieren Knowledge-Worker)

**Überarbeitet:** 2026-12-07 (an die umgesetzte Topologie
angeglichen; die frühere Fassung nannte Queues und Redis-DBs, die es nie gab)

## Entscheidung

Eine gemeinsame Redis-Instanz, aber nur zwei Dienste nutzen Celery:
Weave-Ingest und Weave-Knowledge. Weave-Retrieval, Weave-Runtime, Weave-Tools
und Weave-API sind zustandslose HTTP-Dienste ohne eigenen Worker und ohne
Redis (Weave-API begrenzt Raten in der eigenen Datenbank).

1. **Pro Dienst eigene benannte Celery-Queues:**
   - Weave-Ingest (`app/workers/celery_app.py`): `weave.ingest.ocr` für die
     OCR-Verarbeitung (`process_job`, eigener Worker-Pool), dazu seit P3-20
     die interaktive Spur `weave.ingest.ocr.interactive` für Aufträge, auf
     die jemand wartet (Upload von bis zu drei Dateien im Portal, sonst
     Opt-in `interactive=true`; Neuverarbeitung, Rückfall auf ein
     kleineres Profil, Profilvergleich; jeder OCR-Worker bedient beide
     Spuren abwechselnd, ein Collection-Start bleibt auf der Massenspur), und
     `weave.ingest.default` für alles andere (Import, Webhooks,
     Release-Auslieferung, Ticks; ein Watchdog im Hauptprozess jedes
     Workers startet alle 120 s Tick-Ketten ohne lebendes Lock neu). Ein Worker wählt seine Queues mit `-Q`
     (`CELERY_QUEUES`); ohne Angabe bedient er beide (so in Compose).
   - Weave-Knowledge (`app/workers/celery_app.py`): `weave.knowledge.index`
     für Indizierung, Nacharbeit und die Tick-Kette, seit P3-11
     `weave.knowledge.background` für `reindex_all` und `build_memory` in
     einem eigenen Worker-Pool (`knowledgeWorkerBackground`, Compose
     `weave-knowledge-worker-background`).

2. **Eine logische Redis-DB je Dienst, Broker und Result-Backend zusammen:**
   - DB 0: Weave-Ingest (Broker, Ergebnisse, Ratenbegrenzung eingehender
     API-Anfragen)
   - DB 1: Weave-Knowledge (Broker, Ergebnisse)

   Ein eigenes Cache-DB gibt es nicht.

3. **Explizites Task-Routing via `task_routes`** in jedem der beiden Dienste
   (`process_job` → `weave.ingest.ocr`; `weave.knowledge.reindex_all` und
   `weave.knowledge.build_memory` → `weave.knowledge.background`, alle
   übrigen `weave.knowledge.*` → `weave.knowledge.index`; exakte Namen
   gehen vor dem Glob).

4. **Zugang:** ein gemeinsames Redis-Passwort (`REDIS_PASSWORD`,
   `--requirepass`) für beide Dienste. Es gibt keine Redis-ACL-Benutzer je
   Dienst; die Trennung der DBs verhindert Kollisionen, aber keinen Zugriff:
   wer das Passwort kennt, kann jede DB lesen und schreiben.

## Konsequenzen

**Positiv:**
- OCR blockiert die übrigen Ingest-Aufgaben nicht: zwei Pools
  (`ingest-worker` für die beiden OCR-Spuren, `ingest-worker-io` für
  `weave.ingest.default`, im Chart mit Concurrency 4), die sich getrennt
  skalieren lassen. Seit P3-21 auch in Compose: `weave-ingest-worker`
  (OCR, `INGEST_WORKER_CONCURRENCY`, Standard 1) und `weave-ingest-worker-io`
  (`INGEST_IO_WORKER_CONCURRENCY`, Standard 2).
- Ein einzelner Auftrag, auf den jemand wartet, bekommt spätestens den
  zweiten frei werdenden OCR-Platz je Worker, auch hinter einem
  Collection-Start mit Hunderten Dokumenten (P3-20).
- Innerhalb von `weave.ingest.default` belegt ein Import-Chunk einen Platz
  höchstens etwa `IMPORT_CHUNK_BUDGET_SECONDS` (300 s) plus eine Seite und
  reiht seine Fortsetzung hinten ein. Ticks und Auslieferungen warten
  dahinter also höchstens so lange, nicht bis zum Soft-Limit.
- Jede Nachricht (Ingest und Knowledge) trägt im Header `weave_enqueued_at`
  den Zeitpunkt ihrer Veröffentlichung (ISO 8601, UTC). Die Wartezeit in der
  Queue lässt sich so von der Laufzeit trennen. Eine erneut zugestellte
  Nachricht (Worker verloren, Visibility-Timeout) wird nicht neu
  veröffentlicht und behält ihn. Eine mit `countdown` trägt den Zeitpunkt
  des Absendens, nicht der Fälligkeit. Ein `task.retry()` veröffentlicht neu
  und bekommt einen neuen Stempel, etwa wenn `process_job` vor dem Claim auf
  eine Migration wartet. Startet ein Publikations-Tick mehr als
  `PUBLICATION_TICK_SECONDS` nach seiner Fälligkeit, schreibt der Worker,
  der die Tick-Kette führt, eine Warnung. Ursache ist meist ein Stau in
  `weave.ingest.default` oder kein freier I/O-Worker, seltener ein nach
  Worker-Verlust erneut zugestellter Tick. Reaper, Reconciler und
  Zustellungen verspäten sich um dieselbe Zeit.
- Tiefe und Wartezeit jeder Queue sind ohne Monitoring-Stack sichtbar
  (P4-05): Die Systemstatus-Seite liest je Queue `LLEN` und die Nachrichten
  an beiden Enden (`LINDEX -1` ist die nächste, Kombu reiht mit `LPUSH` ein
  und holt mit `BRPOP`; eine nach Worker-Verlust zurückgelegte Nachricht
  landet bei `LINDEX 0`) und zeigt das Alter des älteren Stempels
  `weave_enqueued_at`. Die Knowledge-Queues meldet
  Weave-Knowledge über `GET /workers`.
- Task-Routing ist explizit und deklarativ
- Keine gegenseitige Task-Konkurrenz zwischen Ingest und Knowledge

**Negativ:**
- Höherer Verwaltungsaufwand (pro Dienst ein Worker-Pool)
- Keine Zugriffsisolation zwischen den Diensten in Redis (ein Passwort)
- Migration auf getrennte Redis-Instanzen oder ACL-Benutzer später möglich,
  aber noch nicht nötig

## Alternativen

1. **Separate Redis-Instanzen pro Service (später):**
   - Volle Isolation, höhere Infrastruktur-Komplexität
   - Wird erwogen bei Skalierungsproblemen

2. **Shared Queue mit Routing-Hints:**
   - Tasks müssen mit Hint versehen sein; fehleranfällig
   - Keine echte Isolierung

3. **Message-Bus (RabbitMQ/Kafka):**
   - Overkill für heutige Anforderungen
   - Deutlich höhere Komplexität

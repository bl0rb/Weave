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
     OCR-Verarbeitung (`process_job`, eigener Worker-Pool) und
     `weave.ingest.default` für alles andere (Import, Webhooks,
     Release-Auslieferung, Ticks). Ein Worker wählt seine Queues mit `-Q`
     (`CELERY_QUEUES`).
   - Weave-Knowledge (`app/workers/celery_app.py`): `weave.knowledge.index`.

2. **Eine logische Redis-DB je Dienst, Broker und Result-Backend zusammen:**
   - DB 0: Weave-Ingest (Broker, Ergebnisse, Ratenbegrenzung)
   - DB 1: Weave-Knowledge (Broker, Ergebnisse)

   Ein eigenes Cache-DB gibt es nicht.

3. **Explizites Task-Routing via `task_routes`** in jedem der beiden Dienste
   (`process_job` → `weave.ingest.ocr`, `weave.knowledge.*` →
   `weave.knowledge.index`).

4. **Zugang:** ein gemeinsames Redis-Passwort (`REDIS_PASSWORD`,
   `--requirepass`) für beide Dienste. Es gibt keine Redis-ACL-Benutzer je
   Dienst; die Trennung der DBs verhindert Kollisionen, aber keinen Zugriff:
   wer das Passwort kennt, kann jede DB lesen und schreiben.

## Konsequenzen

**Positiv:**
- OCR blockiert die übrigen Ingest-Aufgaben nicht; Worker lassen sich je
  Queue getrennt skalieren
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

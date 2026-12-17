# Architecture Decision Records (ADR)

Dieses Verzeichnis enthält die Architektur-Entscheidungen der Weave-Plattform. Jeder ADR dokumentiert ein Problem, die gewählte Lösung und deren Konsequenzen.

## Index

| ADR | Titel | Status | Datum |
|-----|-------|--------|-------|
| [0001](0001-queue-topologie.md) | Queue-Topologie | angenommen | 2026-08-31 |
| [0002](0002-auth-strategie.md) | Authentifizierungs- und Autorisierungsstrategie | angenommen | 2026-08-31 |
| [0003](0003-secrets-strategie.md) | Secrets- und Credentials-Verwaltungsstrategie | angenommen | 2026-08-31 |
| [0004](0004-datenhaltung.md) | Datenhaltungs- und Schemastrategie | angenommen | 2026-08-31 |
| [0005](0005-geteiltes-read-model.md) | Geteiltes Read-Model fuer den Chunk-Store | angenommen | 2026-08-31 |
| [0006](0006-foederierte-anmeldung.md) | Weave-Ingest als Identitaetsanbieter der Plattform | angenommen | 2026-09-01 |
| [0007](0007-zentrale-chat-provider-konfiguration.md) | Zentrale Chat-Provider-Konfiguration in Weave-Ingest | angenommen | 2026-09-02 |
| [0008](0008-besitz-freigaben-metadaten.md) | Besitz, Freigaben und Metadaten für Wissensbereiche und Bots | angenommen | 2026-09-26 |
| [0009](0009-wissensgedaechtnis.md) | Wissensgedächtnis: Zusammenfassungen pro Dokument und Wissensbereich | angenommen | 2026-10-18 |
| [0010](0010-s3-vectors-index.md) | Amazon S3 Vectors als optionaler Vektorindex neben pgvector | angenommen | 2026-11-17 |
| [0011](0011-llm-zugang-je-wissensbereich.md) | LLM-Zugang je Wissensbereich | angenommen | 2026-12-15 |
| [0012](0012-technische-identitaeten-als-principal.md) | Technische Identitäten als eigener Principal | angenommen | 2026-12-16 |
| [0013](0013-such-statistik.md) | Such-Statistik in Weave-API | angenommen | 2026-12-16 |

## Format

Jeder ADR folgt dem Standard-Format:

- **Status:** angenommen / vorgeschlagen / abgelehnt / veraltet
- **Datum:** Annahmendatum
- **Kontext:** Hintergrund und Problemstellung
- **Entscheidung:** Die gewählte Lösung
- **Konsequenzen:** Positive und negative Auswirkungen
- **Alternativen:** Andere erwogene Optionen

## Übersicht der Entscheidungen

### 0001: Queue-Topologie
Zentrale Redis-Instanz; nur Weave-Ingest (Queues `weave.ingest.ocr`/`weave.ingest.ocr.interactive`/`weave.ingest.default`, DB 0) und Weave-Knowledge (`weave.knowledge.index`, DB 1) nutzen Celery, Broker und Ergebnisse jeweils in derselben DB. Ein gemeinsames Redis-Passwort, keine ACL-Benutzer je Dienst. Verhindert gegenseitiges Task-Konsumieren zwischen Services.

### 0002: Auth-Strategie
Menschen melden sich über Weave-Ingest (föderiert, ADR-0006) oder direkt per OIDC an; Maschinen nutzen Personal-API-Tokens. Service-zu-Service mit statischen Bearer-Tokens je Aufrufer × Ziel über unverschlüsseltes HTTP im isolierten internen Netz – keine kurzlebigen Tokens, kein mTLS. Das Restrisiko daraus ist dokumentiert; seine Annahme ist eine offene Entscheidung des Betreibers.

### 0003: Secrets-Strategie
Pro Service eigener SECRET_KEY. Fernet + HKDF-SHA256, ein abgeleiteter Schlüssel je Zweck. Keine automatische Rotation: Ein Schlüsselwechsel ist ein dokumentierter manueller Vorgang mit Ausfallzeit (Sicherung exportieren, Schlüssel wechseln, Sicherung einspielen).

### 0004: Datenhaltung
Ein Postgres-Cluster, aber separate Datenbank pro Service. Kein Sharing von Tabellen. Datenaustausch nur über APIs und Events. Ermöglicht unabhängige Migrationen und Skalierung. Eine benannte Ausnahme dazu: siehe ADR-0005.

### 0005: Geteiltes Read-Model für den Chunk-Store
Bewusste, einmalige Ausnahme zu ADR-0004: Weave-Retrieval liest `documents`/`chunks`/`collections` read-only direkt aus Weave-Knowledges Datenbank, statt über dessen API. Grund: pgvector-KNN und tsvector-Ranking müssen als SQL in der Datenbank laufen. Eigene DB-Rolle mit reinen SELECT-Rechten; das Schema wird zum Vertrag zwischen beiden Services (`contracts/chunk-store.md`).

### 0006: Weave-Ingest als Identitätsanbieter
Weave-API führt keine eigene Kontenwelt mehr, sondern föderiert an Weave-Ingest: dort liegen lokale Benutzer, Teams und eine ganze Tabelle von OIDC-Verbindungen samt Oberfläche. Der Chat schickt zum Anmelden dorthin und bekommt die Identität über einen einmaligen, server-zu-server eingelösten Code zurück. Ein Administrator pflegt Konten an einer Stelle; jede Anmeldeart, die Weave-Ingest kennt, gilt damit auch für den Chat.

### 0007: Zentrale Chat-Provider-Konfiguration
Weave-Ingest speichert den OpenAI-kompatiblen Endpoint, Modellnamen und den verschlüsselten API-Key. Die zustandslose Runtime liest für jeden direkten Chat-Turn einen frischen, dienst-authentifizierten Snapshot. Änderungen gelten damit für alle Replikate ohne Neustart; n8n-Flows behalten ihre eigene Modellkonfiguration.

### 0008: Besitz, Freigaben und Metadaten
Rechte an Wissensbereichen entstehen nur über Freigaben an Personen (lokal oder SSO) oder Teams mit den Rollen Besitzer, Mitglied und Leser; Bots kennen Besitzer und Nutzer. Beim Anlegen werden Zweck, zuständiges Team und Ersteller erfasst. Bots antworten nur aus Bereichen, die der Fragende selbst lesen darf; SSO-Personen sind nach ihrer ersten Anmeldung freigebbar.

### 0009: Wissensgedächtnis
Weave-Knowledge verdichtet nach jeder Änderung an einem Wissensbereich (entprellt, über den bestehenden Sync-Tick) jedes Dokument zu Titel, Typ, Kurzfassung und Kernpunkten und jeden Bereich zu einer Übersicht – per zentralem Chat-Provider oder ohne LLM extraktiv (`KNOWLEDGE_MEMORY_MODE`, Standard `off`). Weave-Retrieval liest die neue Tabelle `knowledge_memory` über dasselbe Rechteprädikat wie die Chunk-Suche; Runtime beantwortet Überblicksfragen (Intent `overview`) daraus mit Quellen und fällt sonst auf die Chunk-Suche zurück. Ergänzt 2026-10-23: Die Dokumentart des Gedächtnisses wird zur zweiten Quelle des Filters `document_type`. Ebenfalls beschlossen, aber nicht umgesetzt (§11): Weave-Tools reicht das Gedächtnis an MCP-Clients durch (`list_collections` mit Übersicht, `memory_lookup`, `search` mit `document_id`/`document_type`).

### 0010: Amazon S3 Vectors als optionaler Vektorindex
Optional und standardmäßig aus (`VECTOR_BACKEND=pgvector`). Mit `s3vectors` spiegelt Weave-Knowledge als einziger Schreiber die Chunk-Embeddings best effort in einen S3-Vectors-Index; Weave-Retrieval holt dort Kandidaten und prüft jeden Treffer mit derselben `apply_filters()`-Abfrage in Postgres nach. Postgres bleibt maßgeblich, bei S3-Fehlern fällt die Suche auf pgvector zurück. Umstellung in fester Reihenfolge: erst Knowledge, `s3vectors init`/`sync`, dann Retrieval.

### 0011: LLM-Zugang je Wissensbereich
Nicht mehr der Bot allein entscheidet, welches LLM Inhalte sieht: Jeder Wissensbereich nutzt seinen eigenen, vom Besitzer hinterlegten Zugang oder – nach widerrufbarer Genehmigung durch einen Admin – den globalen. Ohne beides sieht kein LLM seine Inhalte; nach dem Update ist kein Bereich genehmigt. Trifft eine Frage Bereiche mit verschiedenen Zugängen, schreibt jedes LLM einen eigenen Abschnitt nur aus seinen Bereichen.

### 0012: Technische Identitäten als eigener Principal
Integrationen nutzen Suche, Chat und Dokument-APIs mit ihrem `wti_`-Token, begrenzt auf Scopes, Wissensbereiche und Bots, die ein Admin vergibt. Im Gateway ist eine Identität eine `users`-Zeile mit `kind='technical'` und der Identitäts-ID als Schlüssel; Weave-Ingest legt bewusst keinen Benutzer an. Das bestehende Token API → Ingest öffnet zusätzlich die Introspektion, ein neues Geheimnis gibt es nicht. Gespräche werden nicht automatisch gelöscht, wie bei Menschen.

### 0013: Such-Statistik
Weave-API speichert nach jeder Antwort auf `POST /v1/search` Kennzahlen für 30 Tage: je Tag, Wissensbereich und technischer Identität, nie mit dem Namen einer Person. Personen zählen nur als Summe und erst ab fünf verschiedenen je Bereich mit. Fragetexte gibt es nur von Suchen ohne Treffer, nur nach Freigabe je Identität und nur maskiert; Namen erkennt die Maskierung nicht. Admins sehen alles, andere nur ihre eigenen Bereiche. Der Bericht ist eine API, keine Portalseite.

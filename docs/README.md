# Dokumentation

## Zum Lesen im Browser

Fünf Übersichten als eigenständige HTML-Dateien — einfach im Browser öffnen,
sie brauchen keinen Server und keine Abhängigkeiten außer Webfonts. Sie sind
die im Repo gepflegte Fassung der veröffentlichten Artefakte; die Kopien auf
claude.ai werden aus genau diesen Dateien neu veröffentlicht.

| Datei | Was drinsteht |
|---|---|
| [architektur.html](architektur.html) | Gesamtschaubild: die Dienste, beide Pipelines, Datenflüsse und Umsetzungsstand |
| [architektur-detail.html](architektur-detail.html) | Alle neun Dienste im Detail plus der zeitliche Ablauf einer Wissensfrage |
| [bauplan.html](bauplan.html) | Der Transformationsplan von PaddleDoc zu Weave mit abhakbaren Arbeitspaketen je Phase — bis Phase 6 (Monorepo, eine Konfiguration) |
| [glossar.html](glossar.html) | 82 Fachbegriffe, je allgemein erklärt und auf ihre konkrete Rolle in Weave übersetzt |
| [betriebshandbuch.html](betriebshandbuch.html) | Dienste aus Betreibersicht, Variablen, Anmeldung, stille Fehlkonfigurationen, Selbsttest |

## Zum Nachschlagen im Repo

- **[betrieb.md](betrieb.md)** — dieselbe Betriebsdoku als Markdown. Das ist die
  maßgebliche Fassung; das HTML ist die lesbare Aufbereitung davon.
- **[api-referenz.md](api-referenz.md)** — die Schnittstellen für Fachbereiche und
  Integratoren (Chat, OpenAI-kompatibler Zugang, Suche für Sprachbots und Agenten,
  Wissensbereiche und Dokumente) mit Beispielen in curl und Python. Vorlage für die Referenz auf
  werkworks.de.
- **[adr/](adr/)** — dreizehn Architekturentscheidungen mit Kontext, Konsequenzen und
  verworfenen Alternativen, zuletzt 0012 (technische Identitäten) und 0013
  (Such-Statistik). Sie beantworten die Frage, die in einem Jahr am
  teuersten wird: „Warum eigentlich so?"
- **[firewall-requirements.md](firewall-requirements.md)** — aus dem
  PaddleDoc-Erbe, betrifft weiterhin den Ingest-Dienst.
- **Lieferketten-Härtung** — der Blueprint dazu steht als Beitrag auf
  [werkworks.de](https://werkworks.de/blog/supply-chain-blueprint/)
  ([englisch](https://werkworks.de/en/blog/supply-chain-blueprint/)) und wird
  dort gepflegt; eine zweite Fassung hier würde nur auseinanderlaufen. Was
  davon in **diesem** Repository umgesetzt ist: M1 (alle Actions in
  `.github/workflows/pr-ci.yml` auf Commit-SHA gepinnt, Helm-Tarball per
  `sha256sum` geprüft), M4 (der Frontend-Build scheitert an einem
  `npm audit`-Fund in einer ausgelieferten Abhängigkeit; devDependencies
  prüft der Audit nicht) und M5 (`.github/dependabot.yml` deckt alle neun Dienste
  ab). M3 nur teilweise — hash-gelockt sind bislang allein
  `services/ingest/backend/requirements.txt` und `requirements-worker.txt`;
  die übrigen sieben sind auf exakte Versionen gepinnt, aber ohne Prüfsummen.
- Die Integrationsgrenzen und Rückbauentscheidungen zu Altpfaden werden intern geführt.
- **[wiki/](wiki/)** — die Seiten des [GitHub-Wikis](https://github.com/bl0rb/Weave/wiki)
  als im Repo gepflegte Fassung (Einstieg, Konzepte, Betrieb, häufige Fragen,
  „Was ist neu“ seit v0.7.1); von dort ins Wiki synchronisieren.
- **[screenshots/user-wiki/](screenshots/user-wiki/)** — 31 aktuelle Browseraufnahmen
  in doppelter Pixeldichte mit Beispieldaten für das User-Wiki. Die
  [Galerie](screenshots/user-wiki/index.html) enthält alle Original-PNGs und den
  [Beispielablauf als GIF](screenshots/user-wiki/weave-example-process.gif):
  Anmelden → Hochladen → Verarbeiten → Freigeben → Chat-Mockup.
- **[diagrams/](diagrams/)** — gezeichnete Schaubilder als HTML-Quelle plus
  exportiertes SVG. `network-topology` gehört zum Netzabschnitt der
  [Wurzel-README](../README.md#network-design); `platform-overview` zeigt die
  neun Dienste und wer wen aufruft; `document-journey` zeigt den Weg vom
  Upload über Freigabe und Indizierung bis zur zitierten Antwort samt
  Widerruf; `agent-mode` zeigt einen Chat-Turn durch den LangGraph-Orchestrator
  mit parallelen Recherche-Subagenten; `external-access` zeigt die fünf
  Zugriffswege auf die Wissenssuche und ihre gemeinsame Rechteschnittmenge;
  `platform-coding-agent` (deutsch, `-en` englisch, zusätzlich als PNG) zeigt
  alle Komponenten mit Fachbereichen, Confluence und einem Coding Agent als
  MCP-Client per Entra-SSO; `user-flow` zeigt drei Wege zur Frage (VS Code
  per MCP, Weave-Desktop-App, Browser-Chat), alle über das SSO der
  Organisation, und den gemeinsamen Weg zur Antwort.
- **[screenshots/ui-review/](screenshots/ui-review/)** — Aufnahmen aller
  Menüpunkte von Portal, Administration und Chat für UI-Reviews, mit
  `manifest.json`.
- **[ui-konzept-2026-09-23.html](ui-konzept-2026-09-23.html)** (Text:
  [ui-konzept-2026-09-23.txt](ui-konzept-2026-09-23.txt)) — klickbarer
  Gestaltungsvorschlag vom 23.09.2026 für einen Arbeitsplatz im Alltag und
  einen gegliederten Admin-Modus, mit Beispieldaten.
- **[integrations/mail-ingestion.md](integrations/mail-ingestion.md)** — wie
  Dokumente per Mail hereinkommen und warum die frühere separate Mail-API
  entfernt wurde.
- **[integrations/serviceware-knowledge.md](integrations/serviceware-knowledge.md)** —
  Texte aus Serviceware Knowledge (sabio) als API-Quelle importieren: API-Schlüssel
  und Rechte, Vorlage, Filter, Anhänge, Änderungserkennung und offene Punkte.
- **[integrations/vscode-mcp-sso.md](integrations/vscode-mcp-sso.md)** — VS Code
  und Claude Code per SSO (Entra ID oder Keycloak, OAuth mit PKCE) mit Weave-MCP verbinden.
- **[plan-aufgaben-pods.md](plan-aufgaben-pods.md)** — Umsetzungsplan
  (Stand 2026-12-12) für Aufgabenschnitt und Pod-Ausführung: 67 PRs in fünf
  Phasen (Korrektheit, sicheres Skalieren, Robustheit, Messgrundlagen,
  messabhängige Schritte) mit Tests, Migrationen und Erfolgskriterien.
- **[plan-skalierung-datenbank.md](plan-skalierung-datenbank.md)** — wie Weave
  über PostgreSQL horizontal skaliert (v0.7.0): Objektspeicher, Auftrags-
  Übernahme mit Heartbeat, zwei Worker-Pools, Verbindungsbudget, KEDA-Schalter;
  S3 und Datenbankoptimierung bleiben für später.
- **[integrations/jira-mcp.md](integrations/jira-mcp.md)** — Entwurf für einen
  Helpdesk-Bot mit Jira Data Center: MCP über n8n, native Erweiterungsoption,
  Ticket-/JSM-Werkzeuge und getrennte Benutzerrechte.
- **[integrations/n8n-rag-openai.md](integrations/n8n-rag-openai.md)** —
  importierbarer n8n-Beispielflow: Weave-RAG über Weave-Tools abfragen und mit
  einem externen OpenAI-kompatiblen LLM beantworten.
- **[integrations/live-gespraech.md](integrations/live-gespraech.md)** — Fragen
  aus einem live transkribierten Kundengespräch oder von einem Sprachbot mit Weave
  beantworten: Weg A (Passagen aus der Suche über Weave-API oder Weave-Tools) und
  Weg B (Bot-Antwort über `/v1/chat`), je mit Minimal-Loop.

Die Datenverträge zwischen den Diensten liegen nicht hier, sondern zentral in
[../contracts/](../contracts/).
Das [Wissensportal](wissensportal.md) beschreibt Freigaben, `document.released`, Betriebskonfiguration und den aktuellen Funktionsumfang.

Die Konfiguration der Plattform ist keine Doku, sondern Code: `weave.yaml` im
Wurzelverzeichnis und `scripts/weave_config.py` (`render`, `check`) — erklärt in
[betrieb.md](betrieb.md) Abschnitt 11.

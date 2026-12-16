# ADR 0012: Technische Identitäten als eigener Principal

**Status:** angenommen, 16.12.2026

## Kontext

Technische Identitäten (`wti_…`) konnten bisher nur über Weave-Tools suchen. Wer aus einer
Integration mit einem Bot chatten oder Dokumente hochladen wollte, brauchte das persönliche Token
eines Menschen: Die Integration erbte alle Rechte dieser Person und fiel aus, sobald das Konto ging.
Die Identität soll dieselben Wissens-APIs nutzen können wie ein Mensch, begrenzt auf genau das, was
ein Admin ihr gibt. Offen war, wie Gateway und Ingest sie führen, womit das Gateway Ingest fragt und
ob ihre Gespräche verfallen.

## Entscheidung

### 1. Rechte

Eine Identität trägt `scopes` (`search`, `chat`, `documents:read`, `documents:write`; Vorgabe
`search`), `allowed_collections` und `allowed_bots`. Jede der drei Grenzen gilt für sich. Welche Route
welchen Scope braucht, steht je Dienst in einer festen Liste; was dort fehlt, antwortet `403`. Eine
neue Route ist damit zu, bis jemand sie einträgt. Formate: `contracts/technical-identities.md`.

**`allowed_bots` ist das einzige Kriterium für Bots**, unabhängig von `BotConfig.permissions`. Diese
Freigaben gelten Personen und Teams; eine Identität ist keines von beidem. Ein öffentlicher, nicht
gelisteter Bot ist ihr gesperrt, ein gelisteter Bot mit Team-Freigabe nutzbar. Ohne diese Regel bekäme
jede Identität mit `chat` jeden Bot, der für alle Personen offen ist.

### 2. Gateway: `users.kind = 'technical'`, keine eigene Tabelle

Weave-API legt beim ersten Aufruf eine Zeile in `users` an: `kind = 'technical'`, Primärschlüssel ist
die Identitäts-ID aus Ingest. Die Fremdschlüssel von Konversationen und Feedback bleiben dadurch
gültig, und das Rate-Limit zählt auf die Identitäts-ID. Rechte stehen nicht in der Zeile, sie kommen
bei jedem Aufruf aus der Introspektion (Cache höchstens 60 s). Die Zeile hat kein Passwort und ist nie
Admin; Sitzungen und persönliche API-Tokens lehnen `kind != 'user'` ab.

### 3. Ingest: bewusst kein Benutzer

In Ingest wäre eine `users`-Zeile gefährlich: Dort lassen sich Passwort, Rolle und Freigaben vergeben,
und jede davon umginge die Grenzen der Identität. Die Dokument-APIs arbeiten deshalb mit einem
Aufrufer, der nur während der Anfrage existiert. Wer ein Dokument hochgeladen hat, steht in
`jobs.technical_identity_id`, `owner_id` bleibt leer. Freigeben, Ändern und Löschen bleiben Menschen
vorbehalten.

### 4. Introspektion über das bestehende Token API → Ingest

Weave-API weist sein vorhandenes `API_INGEST_TOKEN` vor; Ingest nimmt es auf der
Introspektions-Route zusätzlich an. Die Dienst-Token-Matrix bleibt bei einem Token je Aufrufer und
Ziel, und Betreiber müssen kein Geheimnis nachziehen. Die MCP-OAuth-Introspektion nimmt weiter nur das
Token von Weave-Tools an.

### 5. Gespräche verfallen nicht

Die Frage war, ob Gespräche „wie bei Menschen“ nach einer Frist gelöscht werden. Eine solche Frist gibt
es nicht: Weave-API löscht Konversationen nur auf Anforderung ihres Besitzers (`DELETE
/v1/conversations`, einzeln oder alle); es gibt keinen Aufräum-Job, und Konten werden deaktiviert, nicht
gelöscht. Technische Identitäten bekommen keine Sonderregel. Wer keine Verläufe
speichern will, nutzt `POST /v1/chat/completions`, das nichts ablegt. Eine Aufbewahrungsfrist wäre eine
eigene Entscheidung für alle Konversationen.

## Verworfen

- **Eigene Principal-Tabelle im Gateway:** saubere Trennung, aber Konversationen, Feedback und
  Qualitätssignale bräuchten einen zweiten Fremdschlüssel und jede Abfrage eine Fallunterscheidung.
- **Eigenes Introspektions-Token für Weave-API:** ein zweites Token für dasselbe Paar aus Aufrufer und
  Ziel, ohne dass es etwas zusätzlich schützt.
- **`BotConfig.permissions` zusätzlich prüfen:** Admins müssten eine Identität an zwei Stellen
  freigeben, und für Identitäten gibt es dort keinen Eintrag.

## Folgen

- Bestandsidentitäten behalten nur `search`. Am Gateway bekommen sie für den Chat `403` statt `401`.
- Ein Widerruf wirkt in Ingest sofort, in Weave-API und Weave-Tools nach der Cache-Zeit. Läuft gerade
  ein n8n-Turn, gilt dessen Delegations-Token bis zu 300 s weiter.
- Ist Ingest nicht erreichbar, antwortet das Gateway technischen Identitäten nach Ablauf des Caches mit
  `503`.
- mTLS-Anbindungen funktionieren nur am MCP-Server; Gateway und Ingest sehen kein Client-Zertifikat.
- Ein gelöschter oder widerrufener Zugang lässt seine Zeile und Gespräche im Gateway stehen.
- Ein Bot lässt sich nicht löschen, solange eine aktive Identität ihn nennt, wie ein Wissensbereich.

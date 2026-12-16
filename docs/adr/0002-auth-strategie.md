# ADR 0002: Authentifizierungs- und Autorisierungsstrategie

**Status:** angenommen

**Datum:** 2026-08-31

## Kontext

Die Weave-Plattform muss mehrere Szenarien authentifizieren:

1. Menschen nutzen die Plattform über Web/CLI
2. Externe Maschinen integrieren sich via API
3. Services kommunizieren untereinander (Service-to-Service)

Zentrale Authentifizierung reduziert Komplexität; dezentralisierte Autorisierung verhindert Single-Points-of-Failure. Die Lösung muss skalierbar und mit bestehenden Enterprise-Systemen integrierbar sein.

**Überarbeitet:** 2026-12-07 (an das
umgesetzte Verhalten angeglichen; Restrisiko des internen Transports ergänzt;
bedingte Risikoakzeptanz eingetragen)

## Entscheidung

### Für Menschen: Anmeldung über Weave-Ingest oder OIDC am Gateway

- **Regelfall:** Weave-Ingest ist der Identitätsanbieter (ADR-0006). Weave-API
  schickt zur Anmeldung dorthin und löst einen einmaligen Code server-zu-server
  ein. Weave-Ingest kennt lokale Konten und beliebig viele OIDC-Verbindungen
  (Keycloak, Entra ID, …).
- **Alternative:** ein statisch konfigurierter OIDC-Provider direkt an
  Weave-API (Authorization Code mit PKCE). Ein solches Konto bekommt kein Team
  aus IdP-Gruppen.
- **Kein Device Grant** und kein CLI-Login per OIDC.
- **Sitzung:** opakes, datenbankgestütztes Session-Cookie (gespeichert als
  SHA-256), kein JWT; feste Lebensdauer 12 Stunden.

### Für Maschinen: Personal-API-Token

- **Pattern:** opaker Bearer-Token, `Authorization: Bearer <token>`
- **Format:** Weave-Ingest `pd_` + `secrets.token_urlsafe(32)`; Weave-API
  `secrets.token_urlsafe(32)` ohne Präfix. Nicht signiert: geprüft wird per
  Datenbank-Lookup von `sha256(token)` im ausstellenden Dienst.
- **Ablaufdatum:** optional (`expires_at`), sonst unbegrenzt bis zum Widerruf
- **Technische Identitäten** (`wti_…`) für Integrationen ohne Person, an
  Weave-Tools, Weave-API und den Dokument-APIs von Weave-Ingest:
  `contracts/technical-identities.md`, ADR-0012.

### Für Service-zu-Service: statische Bearer-Tokens je Aufrufer

- **Typ:** statischer, zufälliger Bearer-Token aus der Umgebung, einer je
  Aufrufer × Zieldienst, gültig nur auf den Routen dieses Aufrufers
  (Token-Matrix: `contracts/technical-identities.md`, Abschnitt
  „Dienst-Token-Matrix“). Prüfung mit `hmac.compare_digest`; kein Token
  gesetzt = `503`, falsches Token = `401`.
- **Lebensdauer:** unbegrenzt, bis der Betreiber den Wert manuell wechselt
  (`docs/betrieb.md`). Es gibt keine kurzlebigen, signierten S2S-Tokens.
- **Ausnahmen mit eigener Signatur:** Ingest→Knowledge-Events (HMAC
  `X-Weave-Ingest-Signature`) und Delegations-Tokens Runtime→Tools (HMAC,
  höchstens 300 s, `contracts/n8n-flow.md`).
- **Transport:** unverschlüsseltes HTTP innerhalb des internen Netzes. Kein
  mTLS, kein Service-Mesh; beides ist nicht geplant.
- **Einzige Voraussetzung:** Netzwerk-Isolation. Compose: Postgres und Redis
  nur im internen Netz `weave_data` (`internal: true`), die Dienste
  untereinander im Bridge-Netz `weave_netbridge`; Helm: NetworkPolicies
  (`networkPolicy.enabled`), die nur mit einem
  durchsetzenden CNI-Plugin wirken.

### Autorisierung

- **Am Gateway (Weave-API):** löst die Identität samt Teams (Weave-Ingest-
  Team-IDs) auf und schickt sie im Anfragekörper mit (`ChatUser`
  in `contracts/internal-chat.md`). Es gibt keinen `X-User-Teams`-Header.
- **In Services:** Weave-Runtime prüft die Bot-Freigaben, Weave-Retrieval
  erzwingt `allowed_teams`/`allowed_collections` in SQL vor jeder Suche,
  Weave-Tools leitet den Umfang aus dem Token ab. Die Dienste vertrauen der
  vom Aufrufer übergebenen Identität; abgesichert ist das nur durch das
  Dienst-Token des Aufrufers.

## Restrisiko: interner Transport ohne Verschlüsselung und ohne Ablauf

Wer Zugriff auf das interne Netz hat (ein kompromittierter Container, ein
weiterer Stack im selben Docker-Netz, ein Pod im Cluster ohne wirksame
NetworkPolicy, Zugriff auf den Host), kann:

- die statischen Dienst-Tokens und alle Daten im Transit mitlesen
  (Dokumentinhalte, Suchanfragen und -treffer, Chat-Verläufe, entschlüsselte
  Provider-Schlüssel aus der Chat-Konfiguration, Identitäten);
- mitgelesene Tokens ohne zeitliche Grenze wiederverwenden, bis der
  Betreiber sie manuell wechselt, und damit als der jeweilige Aufrufer
  auftreten — einschließlich frei gewählter Nutzer- und Teamangaben im
  Anfragekörper.

Begrenzt wird das durch:

- Netzwerk-Isolation (Compose-Netze oben; Helm-NetworkPolicies, die nur mit
  einem durchsetzenden CNI wirken — ohne ein solches gibt es keine Grenze
  innerhalb des Clusters);
- die Token-Matrix nach dem Prinzip der geringsten Rechte: ein Token öffnet
  nur die Routen seines Aufrufers bei genau einem Ziel;
- getrennte Werte je Zweck (`weave_config.py` lehnt Wiederverwendung ab).

**Bedingte Risikoakzeptanz (2026-12-07):** Dieses Restrisiko ist nur
akzeptiert, solange alle folgenden
Bedingungen erfüllt sind:

1. Die internen Netze sind wirksam isoliert (Compose-Netze ohne fremde
   Stacks; im Cluster NetworkPolicies mit einem durchsetzenden CNI).
2. Interne Dienste sind nicht unnötig öffentlich erreichbar (Ingress-Allowlist;
   in Compose die Ports `8000`/`8004` nur lokal oder hinter einem
   TLS-Reverse-Proxy mit Pfad-Allowlist).
3. Secrets sind dienstbezogen und nach geringsten Rechten verteilt
   (Token-Matrix, getrennte Werte je Zweck).
4. Der dokumentierte manuelle Schlüsselwechsel (`docs/betrieb.md`,
   Abschnitt 12) ist funktionsfähig.

Kein Service-Mesh, keine zusätzliche mTLS-Infrastruktur, keine automatische
Schlüsselrotation. Die tatsächliche Netzwerk-Isolation ist eine verbindliche
betriebliche Abnahmevoraussetzung je Installation; ist eine Bedingung nicht
erfüllt, gilt die Akzeptanz dort nicht, und es braucht Verschlüsselung im
internen Netz außerhalb von Weave (etwa ein Mesh oder verschlüsselte
Overlay-Netze der Plattform).

## Konsequenzen

**Positiv:**
- Eine Kontenwelt für Portal und Chat (ADR-0006), ein Ort für Konten
- Einfacher, gut prüfbarer Dienst-zu-Dienst-Schutz ohne Uhrensynchronisation
  und ohne Schlüsselausgabe
- Services arbeiten mit einfacher Metadaten-Filterung

**Negativ:**
- Weave-Ingest und Weave-API sind kritische Komponenten; Ausfall blockiert
  die Anmeldung
- Dienst-Tokens laufen nicht ab und reisen im internen Netz im Klartext
  (Restrisiko oben)
- PAT-Management erfordert Audit-Logging

## Alternativen

1. **Verteilte Auth pro Service:**
   - Komplexer zu verwalten, höheres Konsistenz-Risiko

2. **Nur API-Keys ohne OIDC:**
   - Für Menschen umständlich (kein SSO)

3. **Service-Accounts ohne Isolation:**
   - Sicherheitsrisiko; Services könnten sich gegenseitig spoofing

4. **Kurzlebige signierte S2S-Tokens (JWT/HMAC, 5–15 Minuten):**
   - In der ersten Fassung dieses ADR vorgesehen, nie umgesetzt. Bräuchte
     Ausstellung, Rotation und Uhrensynchronisation; schützt ohne
     Transportverschlüsselung nur gegen spätes Wiederverwenden.

5. **mTLS / Service-Mesh:**
   - Verworfen: zusätzliche Infrastruktur und Zertifikats-
     verwaltung; die Plattform setzt stattdessen auf Netzwerk-Isolation.

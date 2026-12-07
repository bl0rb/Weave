# ADR 0003: Secrets- und Credentials-Verwaltungsstrategie

**Status:** angenommen

**Datum:** 2026-08-31

**Überarbeitet:** 2026-12-07 (an das umgesetzte Verhalten
angeglichen; die frühere Fassung beschrieb eine Key-Rotation, die es nie gab)

## Kontext

Services müssen externe Credentials speichern (API-Keys, OIDC-Client-Secrets,
Webhook-Geheimnisse usw.) und diese ruhend verschlüsseln. Weave-Ingest nutzt
dafür Fernet mit HKDF-SHA256-Ableitung aus einem einzigen `SECRET_KEY`. Wird
dieser Schlüssel geändert, lassen sich alle damit verschlüsselten Werte nicht
mehr entschlüsseln.

Die Strategie muss:

1. Ruhende Credentials verschlüsseln
2. Einen Schlüsselwechsel kontrolliert und dokumentiert möglich machen
3. Pro Service unabhängig arbeiten

## Entscheidung

### Jeder Service hat einen eigenen SECRET_KEY

- Keine Shared-Secrets zwischen Services
- Nicht in `settings.py`, sondern in der Umgebungsvariablen `SECRET_KEY`
- Anforderung (Weave-Ingest, `app/core/config.py`,
  `insecure_secret_key_reason`): mindestens 32 Zeichen, mindestens 8
  verschiedene Zeichen, kein dokumentierter Platzhalter (`change-me`,
  `generate-me`, `insecure`, …). Ohne gültigen Wert startet Weave-Ingest
  nicht — immer, unabhängig von der Datenbank. Erzeugen mit
  `openssl rand -hex 32`.

### Verschlüsselung: Fernet + HKDF-SHA256, ein Schlüssel je Zweck

Weave-Ingest leitet aus dem einen `SECRET_KEY` für jeden Zweck einen eigenen
Fernet-Schlüssel ab (`app/services/security.py`, `_derive_fernet_key`): HKDF-
SHA256, 32 Byte, ohne Salt, mit einem festen `info`-Label je Zweck
(`oidc-client-secret`, `import-source-credential`, `vl-connection-api-key`,
`chat-provider-api-key`, `retrieval-provider-api-key`,
`managed-bot-auth-token`, `webhook-connection-secret`). Ein Schlüssel eines
Zwecks kann die Werte eines anderen Zwecks nicht entschlüsseln. Daneben
signiert `SECRET_KEY` per HMAC-SHA256 die kurzlebigen OIDC-State-Cookies.

Es gibt genau einen aktiven Schlüssel: keine Schlüsselliste (`SECRET_KEYS`),
kein `MultiFernet`, keinen Re-Encrypt-Job und keine Aufzeichnung von
Rotationen. Ein Wert, der mit einem anderen `SECRET_KEY` verschlüsselt wurde,
wird nicht still falsch entschlüsselt, sondern mit einem Fehler abgelehnt.

### Schlüsselwechsel: manuell und dokumentiert

Ein Wechsel des `SECRET_KEY` ist ein geplanter Wartungsvorgang mit
Ausfallzeit, beschrieben in `docs/betrieb.md`, Abschnitt
„Schlüsselwechsel Ingest-SECRET_KEY“: entweder über eine verschlüsselte
Sicherung (`python -m app.cli backup export` mit Passphrase, neuer Schlüssel,
`backup import --force`) oder durch neues Eintragen aller gespeicherten
Zugangsdaten. Dabei werden alle Sitzungen ungültig.

## Konsequenzen

**Positiv:**
- Ein Schlüssel, ein klar definierter Pfad je Zweck; einfach zu prüfen
- Ein falscher Schlüssel fällt sofort als Entschlüsselungsfehler auf
- Keine Hintergrundjobs, keine alten Schlüssel im Speicher

**Negativ:**
- Kein Schlüsselwechsel im laufenden Betrieb: Ausfallzeit und neue Anmeldung
  aller Nutzer
- Wer den Schlüssel ohne die dokumentierte Prozedur ändert, verliert den
  Zugriff auf alle gespeicherten Zugangsdaten (sie müssen neu eingetragen
  werden)

## Alternativen

1. **Automatische Rotation mit versionierter Schlüsselliste (`SECRET_KEYS`,
   `MultiFernet`, nächtlicher Re-Encrypt-Job):**
   - Verworfen. Mehr Code und Betriebszustand (mehrere Schlüssel,
     zuverlässiger Hintergrundjob, Rotationsprotokoll) für einen seltenen
     Vorgang; der dokumentierte manuelle Wechsel genügt.

2. **Hardware-Security-Module (HSM):**
   - Zu komplex für MVP; später evaluieren

3. **Vault (HashiCorp):**
   - Externe Abhängigkeit, heute nicht genutzt

4. **Jeder Credential einzeln versioniert:**
   - Zu granular; erhöht DB-Komplexität

## Nachtrag 2026-12: Dienst-zu-Dienst-Tokens

„Keine Shared-Secrets zwischen Services“ oben betrifft den `SECRET_KEY` je
Dienst. Für Aufrufe zwischen Diensten gilt der tatsächlich umgesetzte Stand:

- **Statische Token-Matrix:** ein Bearer-Token je
  Aufrufer × Zieldienst, das das Ziel nur auf den Routen dieses Aufrufers
  annimmt. Jedes Token ist zwischen genau zwei Diensten geteilt. Matrix:
  `contracts/technical-identities.md`, Abschnitt „Dienst-Token-Matrix“.
- **Ein Wert, ein Zweck:** `weave_config.py render` und `check` lehnen
  denselben Wert für zwei verschiedene Geheimnisse ab und nennen dabei nur
  `weave.yaml`-Zeilen und einen Fingerabdruck. Ein HMAC-Schlüssel (etwa das
  Ingest→Knowledge-Event-Geheimnis) wird nie als Bearer verwendet.
- **Nicht umgesetzt:** kurzlebige signierte S2S-Tokens (ADR-0002, 5–15
  Minuten). Sie bräuchten ein eigenes ADR (Ausstellung, Rotation,
  Uhrensynchronisation) und sind hier nicht zugesagt.
- **Wechsel:** wie beim `SECRET_KEY` manuell. Jedes Ziel erwartet genau
  einen Wert je Aufrufer; Aufrufer und Ziel werden mit dem neuen Wert
  gemeinsam neu erstellt, dazwischen antwortet das Ziel kurz mit `401`
  (`docs/betrieb.md`, Abschnitt „Schlüsselwechsel Ingest-SECRET_KEY“).

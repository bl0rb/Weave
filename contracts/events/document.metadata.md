# `document.metadata` v1

Weave-Ingest sendet dieses signierte Event nach jeder Freigabe und wenn sich an
einem bereits freigegebenen Dokument etwas ändert, das Knowledge neben dem
Inhalt speichert: die Vertraulichkeit, die Prüftermine oder die Tags. Es löst keine neue
Version, keinen Abruf und keine neue Indexierung aus.

## Payload

```json
{
  "event": "document.metadata",
  "job_id": "00000000-0000-0000-0000-000000000001",
  "classification": "confidential",
  "last_reviewed_at": "2026-12-16T09:30:00+00:00",
  "review_due_at": "2027-06-16T00:00:00+00:00",
  "tags": ["preise", "vertrag"]
}
```

Alle Felder außer `tags` sind immer vorhanden. `null` heißt "kein Wert" und
löscht den gespeicherten Wert; es heißt nie "unverändert". Einzige Ausnahme ist
`tags`: Fehlt das Feld (älteres Ingest) oder ist es `null`, bleiben die
gespeicherten Tags unverändert.

- `job_id`: UUID der Version, bei Knowledge `documents.source_job_id`.
- `classification`: `public`, `internal` oder `confidential` als Ausnahme dieses
  Dokuments, sonst `null`: dann gilt der Wert des Wissensbereichs aus der
  Collection-Registry (`GET /api/v1/collections/registry`, Feld
  `classification`). Die Ausnahme darf strenger oder lockerer sein als der
  Bereich. `public` heißt "darf Kunden gesagt werden" und hat nichts mit der
  Sichtbarkeit `visibility = public` eines Bereichs zu tun. Einen unbekannten
  Wert behandelt der Empfänger wie `internal`, nie wie `null`.
- `last_reviewed_at`, `review_due_at`: ISO 8601 mit Zeitzone (UTC) oder `null`.
  Wer geprüft hat, steht bewusst nicht im Event.
- `tags` (additiv, optional): die Tags der Dokument-Linie aus Ingest
  (`job_tags`), sortiert. Sie gelten für alle Versionen einer Linie. Ingest
  sendet das Feld immer, auch als `[]`. Eine Liste, auch `[]`, ersetzt die
  gespeicherten Tags; `[]` entfernt alle. Knowledge bereinigt die Liste, statt
  das Event abzulehnen: Leerzeichen am Rand entfernt, jeder Tag auf 64 Zeichen
  gekürzt, leere und doppelte Einträge entfernt (erstes Auftreten zählt),
  danach höchstens die ersten 200. Die Schreibweise bleibt, Knowledge schreibt
  nichts klein. Ein Element, das kein String ist, oder ein Wert, der weder
  Liste noch `null` ist, ergibt `400`, und nichts wird geändert. Knowledge
  speichert den Wert in `documents.live_tags` und `documents.tags` und setzt
  ihn ohne Index-Lauf in `chunks.meta.tags` aller Abschnitte des Dokuments
  (`contracts/chunk-store.md`, Abschnitt "Tags").

`document.released` trägt dieselben vier Felder mit den Werten zum
Sendezeitpunkt, damit sie ab der ersten Indexierung gelten. Eine Änderung an
einem noch nicht freigegebenen Dokument erzeugt kein eigenes Event.

## Auslöser

- jede Freigabe (siehe "Reihenfolge beim Ausrollen")
- `PUT /api/v1/portal/documents/{job_id}/classification` (nur Besitzer des
  Wissensbereichs und Admins). Der Wert gilt für die ganze Dokument-Linie; das
  Event geht an die aktuelle freigegebene Version und an ältere, die bereits
  zugestellt wurden, weil eine ältere durchsuchbar bleibt, solange die neuere
  nicht indiziert ist.
- `PUT /api/v1/portal/documents/{job_id}/tags` (Admins, wer das Dokument
  hochgeladen hat, und Mitglieder und Besitzer des Wissensbereichs). Wie bei
  der Einstufung gilt der Wert für die ganze Linie, und das Event geht an die
  aktuelle freigegebene Version und an ältere, die bereits zugestellt wurden.
- `POST /api/v1/portal/documents/{job_id}/edit` (Portal-Editor), wenn das
  Frontmatter den Schlüssel `tags` enthält: er ersetzt die Tags der Linie,
  Event wie beim `PUT …/tags`. Ohne den Schlüssel bleiben die Tags, und es gibt
  dafür kein Event.
- `PUT /api/v1/portal/documents/{job_id}/review` und
  `POST /api/v1/portal/documents/{job_id}/review/confirm`
- "Erledigt" an einer Prüfaufgabe `review_due`
- der Admin-Re-Ingest, sobald er nach der Freigabe den Prüfstand der
  Vorgängerversion übernommen hat
- der Index-Neuaufbau und die Wiederherstellung einer Sicherung, je aktueller
  Freigabe
- einmalig Migration `0082_classification`, je aktueller Freigabe
- einmalig Migration `0084_document_tags`, je aktueller Freigabe (dieselben
  Bedingungen wie `0082`; ein bereits offener Auftrag bleibt, wie er ist)

Zurückgezogene Dokumente sind ausgenommen.

Ändert sich nur der Wert des Wissensbereichs, gibt es kein
`document.metadata`, sondern `collection.updated`.

## Transport und Antworten

`POST /api/v1/events/ingest` bei Knowledge, mit derselben Signatur v2 wie
`document.released` (Abschnitt "Signatur und Idempotenz").

| Antwort | Bedeutung | Ingest |
|---|---|---|
| `200` | übernommen, oder das Dokument ist zurückgezogen oder ersetzt | Auftrag erledigt |
| `204` | unbekanntes Event (älteres Knowledge) | wird wiederholt |
| `404` | Dokument (noch) nicht bekannt, z. B. Freigabe unterwegs | wird wiederholt, siehe unten |
| `503` | Dokument gerade gesperrt, z. B. während der Indexierung | wird wiederholt |
| alles andere | Fehler | wird wiederholt |

Nur `200` gilt als zugestellt, auch `202` nicht. Es gibt keinen letzten Versuch:
die Abstände wachsen von 30 Sekunden auf höchstens 4 Minuten. Nach `404` gibt
Ingest nur auf, wenn die Version durch eine neuere Freigabe ersetzt ist oder
ihre Freigabe fehlgeschlagen ist; deren erneute Zustellung trägt die aktuellen
Werte selbst. Für zurückgezogene oder gelöschte Dokumente sendet Ingest nichts.

Das Event ist idempotent und überschreibt immer alle drei Pflichtwerte, die
Tags nur, wenn es sie trägt. Je Dokument ist höchstens eine Zustellung
gleichzeitig unterwegs, die Reihenfolge bleibt also erhalten.

## Ablage in Ingest

Offene Aufträge stehen in `knowledge_metadata_updates`, eine Zeile je Version
und ohne Werte; gesendet wird, was beim Senden gilt. Der Auftrag entsteht in
derselben Transaktion wie die Änderung. Eine Änderung während einer laufenden
Zustellung setzt `requested_at` neu, und der Auftrag bleibt bestehen. Der
Publication-Tick (Standard 30 Sekunden) stellt höchstens 100 Aufträge je
Durchlauf zu, neue Änderungen vor einem Rückstand.

## Reihenfolge beim Ausrollen

Knowledge und Ingest in beliebiger Reihenfolge, auch gleichzeitig. Ein älteres
Knowledge nimmt `document.released` an und ignoriert die zusätzlichen Felder;
auf `document.metadata` antwortet es `204`. Weil jede Freigabe auch einen
eigenen Auftrag anlegt, bleibt dieser stehen und kommt nach dem Update an. Bis
dahin fehlt die Ausnahme in Knowledge, und es gilt der Wert des Bereichs.

Für `tags` erst Knowledge, dann Ingest. Ein älteres Ingest sendet das Feld
nicht, und Knowledge lässt die Tags dann unverändert. Ein älteres Knowledge,
das `document.metadata` schon kennt, antwortet mit `200` und ignoriert `tags`
(`extra='ignore'`); der Auftrag ist damit erledigt. Die Aufträge der
Ingest-Migration `0084_document_tags` für alle aktuellen Freigaben wären so
verbraucht, und bestehende Dokumente (vor allem importierte Seiten) bekämen
ihre Tags erst mit der nächsten Tag-Änderung oder Freigabe. Bis zum ersten
Event mit `tags` gelten in Knowledge die Tags aus dem Frontmatter des
Snapshots.

Innerhalb von Ingest gilt das nicht: eine noch alte Ingest-Instanz legt keinen
Auftrag an und vererbt die Ausnahme nicht an neue Versionen. Ausnahmen erst
setzen, wenn alle Ingest-Instanzen aktualisiert sind. Für Tags ebenso: eine
alte Instanz vererbt sie nicht an neue Versionen und stempelt sie nicht in den
Snapshot.

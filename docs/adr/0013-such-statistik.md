# ADR 0013: Such-Statistik in Weave-API

**Status:** angenommen, 16.12.2026

## Kontext

Wer eine Integration wie einen Sprachbot betreibt, muss sehen, wie gut die Suche für ihn
funktioniert: wie oft und wie schnell gesucht wird, welche Fragen ohne Treffer bleiben, welche
Dokumente nie gefunden werden und welche Schwelle für `min_score` passt. Die Fragen kommen aus
Telefonaten und enthalten Namen, Telefon- und Kundennummern. Über dieselbe Schnittstelle suchen auch
Beschäftigte, deren Verhalten eine Statistik nicht zeigen darf. ADR-0003 regelt Geheimnisse, keine
Aufbewahrung; eine Frist für solche Daten gab es bisher nicht.

## Entscheidung

### 1. Ort und Zeitpunkt

Die Statistik liegt in Weave-API (Migration `0012_search_statistics`), weil nur das Gateway weiß, wer
sucht, und auch Fehler sieht, die Weave-Retrieval nie erreichen. Gespeichert wird erst, wenn die Antwort
vollständig gesendet ist, in höchstens zwei Threads je Prozess. Schlägt das Speichern fehl, fehlt die
Suche in der Statistik; die Antwort ist davon nie betroffen. Erfasst wird jede Suche, die angenommen
wurde: mit und ohne Treffer, unvollständig (`degraded`), ohne lesbaren Bereich, von Weave-Retrieval
abgelehnt, fehlgeschlagen. Nicht erfasst ist, was vorher abgewiesen wird: `401`, `403`, `429` und eine
ungültige Anfrage (`422`).

### 2. Was gespeichert wird

Je Suche: Tag (nicht Uhrzeit), technische Identität, Ergebnis, Dauer, Trefferzahl, durchsuchte Bereiche;
je Treffer Rang, Bereich, Dokument (über alle Versionen hinweg), Score als Zehntelstufe und eine
Bewertung. Nie gespeichert werden Treffertexte, Dokumenttitel (der Bericht holt die aktuellen bei
Weave-Retrieval) und die Angabe, welche Person gesucht hat.

### 3. Fragen

Ein Fragetext wird nur gespeichert, wenn alle Bedingungen erfüllt sind:

- Die technische Identität hat `log_search_questions` (Vorgabe: aus). Fragen von Personen nie.
- Die Suche war vollständig und fand nichts. Nur dafür braucht der Bericht den Text.
- Er ist maskiert, danach auf 120 Zeichen gekürzt. Zuerst zu kürzen ließe halbe Nummern stehen, die
  keine Regel mehr erkennt.

Maskiert werden E-Mail-Adressen, IBAN, Ziffernfolgen ab vier Stellen in jeder Gruppierung (Telefon,
Kundennummer, Datum), Kennungen aus Buchstaben und Ziffern, kürzere Zahlen hinter einem Wort wie
„Kundennummer“, diktierte Zahlen („null eins sieben sechs“, „siebenundvierzigtausendelf“), Daten mit
Monatsnamen, Straßen mit Hausnummer und Kfz-Kennzeichen, auf Deutsch und Englisch und auch so, wie eine
Spracherkennung sie schreibt („max punkt muster at web de“, „Hauptstraße zwölf“). Im Zweifel wird zu viel
maskiert: aus „10.000 Euro“ wird „[…] euro“.

**Grenze:** Namen von Personen und Orten lassen sich nicht zuverlässig erkennen und bleiben stehen. Das
gilt auch für Zahlen bis drei Stellen ohne solches Wort davor, für einzelne Zahlen in Ziffern, die wie
eine Jahreszahl aussehen, für Adressen, deren Straßenname kein Wort wie „Straße“ oder „Weg“ enthält („Am
Markt 5“), und für Kfz-Kennzeichen, die klein und ohne Bindestrich geschrieben sind („k ab 123“),
solange kein Wort wie „Kennzeichen“ davor steht: Sie sehen aus wie gewöhnliche Wörter mit einer Zahl
(„ist ab 12“). Deshalb ist das Speichern aus, bis ein Admin es für eine Identität einschaltet, und der
Dialog nennt die Grenze bei Namen. Ausschalten wirkt nach der Cache-Zeit der Identität (höchstens 60 s);
schon gespeicherte Fragen bleiben bis zum Ende ihrer Frist.

In kein Log gelangt eine Frage, auch nicht bei einem Datenbankfehler: Dann steht dort nur dessen Art.

### 4. Personen nur als Summe

Suchen von Personen zählen in den Zahlen eines Bereichs erst mit, wenn dort innerhalb von 30 Tagen
mindestens fünf verschiedene Personen gesucht haben. Vorher fehlen sie überall, auch bei den gefundenen
Dokumenten; „nie gefunden“ heißt dann: von keiner technischen Identität. Fünf Suchen genügen nicht, sie
könnten von einer Person stammen.

Die Schwelle sagt nichts über einen einzelnen Tag, an dem vielleicht nur eine Person gesucht hat. Suchen von
Personen zeigt deshalb nur der Bericht über die ganzen 30 Tage (`days` = 30, die Vorgabe). In einem kürzeren
fehlen sie ganz, und die Verteilung der Scores, die nach Tagen getrennt ist, kennt nur technische
Identitäten. So lässt sich auch aus zwei Zeiträumen keine einzelne Person errechnen. **Grenze:** Wer den
Bericht über 30 Tage wiederholt abruft, sieht, um wie viel die Summe seitdem gewachsen ist, und kann eine
Suche in einem wenig genutzten Bereich zeitlich einordnen.

Dafür und für die Bewertung (Abschnitt 7) speichert die Datenbank zwei Prüfwerte (HMAC mit `SECRET_KEY`):
einen je Suche und einen je Person und Bereich. Sie verbinden weder die Suchen einer Person noch ihre
Bereiche miteinander. Wer die Datenbank, `SECRET_KEY` und die Liste der Konten hat, kann sie auflösen. Nach
einem Wechsel von `SECRET_KEY` zählt eine Person bis zu 30 Tage lang doppelt.

Eine technische Identität gilt nicht als Person. Wer je Agentin ein eigenes Token vergibt, macht deren
Suchen einzeln auswertbar. Für eine Auswertung ohne Personenbezug teilen sich alle ein Token.

### 5. 30 Tage

Die Frist ist fest, wie bei den Qualitätssignalen. Ein Thread löscht beim Start und dann stündlich, also
auch ohne Verkehr, und jede Abfrage filtert zusätzlich nach Datum. Datenbank-Sicherungen erreicht das
nicht: Dort bleiben die Zeilen, bis der Betreiber die Sicherung löscht.

### 6. Zugriff

`GET /v1/search/statistics` zeigt Admins alles und allen anderen nur die Bereiche, deren Besitzer
(ADR-0008) sie sind. Besitzer kennt nur Weave-Ingest; das Gateway fragt bei jedem Abruf mit seinem
bestehenden Token nach (`/api/v1/internal/owned-collections/{user_id}`). Ohne Antwort gibt es `503`, nie
„alles“ und nie „nichts“; auch das `404` eines älteren Weave-Ingest zählt als „keine Antwort“. Ein fremder
Bereich und einer, den es nicht gibt, sind dasselbe `404`. Technische Identitäten erhalten `403`.

Umfasst eine Suche mehrere Bereiche, sieht ein Besitzer davon nur die Treffer in seinen eigenen und nicht,
wo sonst noch gesucht wurde. Eine Frage ohne Treffer sehen alle Besitzer der durchsuchten Bereiche, denn
sie ging auch an ihren. „Ohne Treffer“ heißt: in keinem der durchsuchten Bereiche.

### 7. Bewertung von Treffern

`PUT /v1/search/{request_id}/feedback` nimmt `useful` oder `not_useful` je Treffer an, nur von dem Aufrufer,
der gesucht hat. Alles andere ist dasselbe `404`. Ein Kommentarfeld gibt es nicht: Freitext könnte Personen
nennen.

## Verworfen

- **Fragen an Weave-Ingest melden** wie unbeantwortete Chat-Fragen: Dort gingen sie unmaskiert in
  Prüfaufgaben ein, und Ingest müsste die Frist eigens umsetzen.
- **Nur beim Suchen aufräumen:** Ohne Verkehr würde nie gelöscht.
- **Seite im Portal:** bräuchte ein neues Token Ingest → API. Der Bericht ist zunächst nur über die API
  abrufbar.
- **Frist als Einstellung:** Sie stünde in `weave.yaml`, Compose und Chart, ohne dass jemand einen anderen
  Wert braucht.

## Folgen

- Vor Weave-API müssen Weave-Ingest und Weave-Retrieval aktualisiert werden. Gegen ein älteres
  Weave-Ingest sehen nur Admins die Statistik; gegen ein älteres Weave-Retrieval fehlen Titel und die nie
  gefundenen Dokumente.
- Die Score-Verteilung kennt nur zurückgegebene Treffer. Wer damit `min_score` einstellen will, lässt die
  Schwelle vorher weg.
- Unbeantwortete Chat-Fragen (`quality_signals.py`) laufen weiter wie bisher und unmaskiert. Das wäre eine
  eigene Entscheidung.
- Chat und MCP sind nicht erfasst: Was dort gefunden wurde, kann hier „nie gefunden“ sein.

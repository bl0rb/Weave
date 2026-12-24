# Serviceware Knowledge (sabio) anbinden

Texte aus Serviceware Knowledge (früher sabio) lassen sich als API-Quelle in einen Wissensbereich importieren. Jeder freigegebene Text wird zu einem Weave-Dokument mit Metadaten und Tags; Dateien, auf die der Text verweist oder die ihm angehängt sind, werden zu Anhängen. Weave liefert dafür die Vorlage **Serviceware Knowledge (sabio)**; es gibt keinen eigenen Programmcode für Serviceware, alles ist Konfiguration einer gewöhnlichen API-Quelle. Allgemeines zu API-Quellen (Anmeldearten, Felder, Vorschau, Änderungserkennung, Netzwerkfreigabe, Frontmatter, Grenzen) steht in [wissensportal.md, „API-Quellen (REST-Schnittstellen)“](../wissensportal.md#api-quellen-rest-schnittstellen).

## Verwendung

1. **API-Schlüssel in Knowledge anlegen.** Für einen Import ist ein API-Schlüssel die empfohlene Anmeldung: Er ist langlebig, an keine Sitzung gebunden und läuft nicht von selbst ab. Er wird in der Knowledge-Oberfläche erzeugt oder per `POST /api-key` (dieser Endpunkt ist nicht Teil der zugrunde gelegten REST-Spezifikation v5.112.1; an der eigenen Instanz prüfen). Der Schlüssel gehört zu einem Benutzer bzw. einer technischen Identität mit den Rechten
   - `SEARCH_READ` – Texte über die Suche aufzählen,
   - `TEXT_READ` – einzelne Texte lesen,
   - `FILE_READ` – Dateien herunterladen (nur nötig, wenn Anhänge importiert werden; ohne dieses Recht antwortet Knowledge mit 403 `FM_FILE_READ_NOT_ALLOWED`).

   Jede Antwort ist auf die Lese- und Inhaltsansichts-Rechte dieser Identität beschränkt. Was sie nicht lesen darf, kommt nicht in Weave an; der Umfang des Imports hängt also an deren Rollen und Gruppen.
2. **Verbindung anlegen** unter **Verbindungen › APIs** mit der Vorlage **Serviceware Knowledge (sabio)**.
   - Basis-URL: `https://<host>/sabio-web/services` (ohne abschließenden Schrägstrich; die Spezifikation nennt keinen Server, der Pfad `/sabio-web/services` stammt aus den offiziellen Beispielen).
   - Anmeldung: **API-Schlüssel** (vorbelegt, Header `sabio-auth-token`) und den Schlüssel eintragen.
   - Alternativen der Vorlage: **Token-Login** (Benutzername und Passwort; Weave ruft `POST /authentication/credentials` mit `{"login": …, "key": …}` auf, liest das Sitzungstoken aus `data.key` und meldet sich nach Ablauf der Sitzung bei HTTP 401 einmal neu an), **OAuth2 Client Credentials** gegen Keycloak (Token-URL des Realms, Client-ID und Client-Secret; nur, wenn die Keycloak-Anbindung in Knowledge eingerichtet ist) oder ein statisches **Bearer-Token** (ein Keycloak-JWT läuft ab und muss dann von Hand erneuert werden).
   - Liegt Knowledge im internen Netz, setzt ein Admin an der Verbindung **Internes Ziel freigeben**; die Freigabe gilt für genau `Host:Port` der Basis-URL, z. B. `kb.intern:443`.
   - **Verbindung testen** führt eine Suche mit einem Treffer aus (`POST /text/search`, `{"query": "*", "start": 0, "limit": 1, "fields": ["id"]}`) und prüft HTTP 2xx und dass die Antwort JSON ist; `success` im Antwort-Umschlag wertet der Test nicht aus (das tun erst die Abfragen eines Laufs).
3. **Quelle anlegen** unter **Quelle hinzufügen › API / Schnittstelle** im gewünschten Wissensbereich und die Verbindung wählen. Die Konfiguration ist aus der Vorlage vorbelegt (siehe Technischer Ablauf). Optional Filter ergänzen (siehe [Filter](#filter)) und eine **Link-Vorlage** eintragen (siehe [Link-Vorlage](#link-vorlage)).
4. **Vorschau** prüfen: Gesamtzahl, Titel, Markdown-Anfang, Metadaten, Tags und erkannte Anhänge der ersten Texte. Die Vorschau lädt keine Dateien und fragt keine Datei-Metadaten ab; Anhänge, die erst über die Relationen eines Textteils gefunden werden, erscheinen dort noch nicht.
5. Rhythmus, OCR für Anhänge und gegebenenfalls automatische Freigabe wählen und die Quelle starten. Empfohlen ist eine tägliche Aktualisierung (siehe [Änderungserkennung](#änderungserkennung)).
6. Die Ergebnisse unter **Prüfen und freigeben** prüfen und freigeben. Erst danach sind sie in der KI-Suche verfügbar.

### Nur freigegebene Texte

Die Detailabfrage `GET /text/{id}?mode=view` liefert in Knowledge standardmäßig die freigegebene Fassung (`version=approved`). Importiert wird also nur, was in Knowledge freigegeben ist; Entwürfe bleiben außen vor. Ein Text, der noch nie freigegeben wurde, beantwortet die Detailabfrage mit 404 (für Nicht-Redakteure mit 403). Die Vorlage setzt deshalb die Überspring-Status auf `[403, 404, 410]`: Solche Texte werden im Lauf als übersprungen vermerkt, nicht als Fehler. War ein solcher Text bereits importiert (etwa weil seine Freigabe zurückgenommen wurde), wird er bei 404 als nicht mehr gefunden gemeldet; bei 403 bleibt sein bisheriger Import unverändert stehen und wird nicht gemeldet, weil 403 auch nur fehlende Leserechte bedeuten kann. Antwortet in einem Lauf jeder Text mit einem Überspring-Status (etwa nach entzogenen Rechten des API-Schlüssels), meldet der Lauf keine fehlenden Texte und vermerkt den Grund. Texte außerhalb ihres Gültigkeitszeitraums (`validFrom`/`validTo`) liefert die Suche nicht; sie werden bei der nächsten vollständigen Aktualisierung als nicht mehr gefunden gemeldet und lassen sich dann im Laufdetail mit **Aus Wissen entfernen** zurückziehen. Weave löscht nie automatisch.

### Filter

Filter gehören in den Body der Listenabfrage (`POST /text/search`, unter **JSON bearbeiten** im Feld `list.request.body`). `filters` ist eine Liste von `{"property": …, "values": […]}`; Werte einer Eigenschaft sind ODER-verknüpft, mehrere Filter UND-verknüpft, ein vorangestelltes `-` vor der Eigenschaft negiert den Filter. Beispiel – nur deutschsprachige Texte:

```json
{
  "query": "*",
  "fields": ["id", "title", "lastModified"],
  "sort": [{"property": "id", "direction": "ASC"}],
  "useDictionary": false,
  "filters": [{"property": "language", "values": ["de"]}]
}
```

Für eine einzelne **Inhaltsansicht** liefert `GET /branch` deren IDs und Titel. Den Namen der filterbaren Eigenschaft für Inhaltsansichten nennt die Spezifikation nicht (dokumentierte Beispiele sind `resource`, `language` und `ownerGroup`); er ist an der eigenen Instanz zu ermitteln, etwa über eine Testsuche mit `facets`, und dann nach demselben Muster einzutragen. Statt eines Filters kann auch der Suchbegriff `query` eingeschränkt werden.

Jede Listenabfrage ist eine eigene Quelle: Unterschiedliche Filter ergeben unterschiedliche Quellen (z. B. je Sprache eine), dieselbe Abfrage im selben Wissensbereich aktualisiert die vorhandene Quelle. Quellen einer Verbindung im selben Wissensbereich müssen die Texte gleich lesen (gleiche Detailabfrage, Abbildung, gleiches Versionsfeld und gleiche Anhang-Einstellungen); eine abweichende wird mit HTTP 409 abgelehnt. Ein nachträglich geänderter Filter wird abgelehnt („Listen-Abfrage ändern = neue Quelle anlegen“); dafür eine neue Quelle anlegen und die alte gegebenenfalls zurückziehen.

### Link-Vorlage

Das URL-Schema der Knowledge-Oberfläche ist nicht dokumentiert, die Vorlage lässt die Link-Vorlage deshalb leer. Wer den Link auf einen Text in der eigenen Installation kennt, trägt ihn mit dem Platzhalter `{id}` ein (optional `{base_url}`), etwa `https://<host>/<Pfad zur Textansicht>/{id}`. Dann zeigt der Chat zu jeder Quelle **Quelle öffnen** und den Abrufstand; ohne Link-Vorlage steht dort „API-Quelle · abgerufen am ‹Datum›“. Die Link-Vorlage nie auf einen REST-Endpunkt zeigen lassen: Er braucht eine Anmeldung und würde eine interne Adresse offenlegen.

## Technischer Ablauf

Die Vorlage konfiguriert folgende Aufrufe, alle relativ zur Basis-URL und mit dem Header `sabio-auth-token`:

- **Aufzählen:** `POST /text/search` mit `{"query": "*", "fields": ["id", "title", "lastModified"], "sort": [{"property": "id", "direction": "ASC"}], "useDictionary": false}`, Offset-Paginierung im Body (`start`, `limit` = 100, das Maximum der Schnittstelle; mehr beantwortet sie mit HTTP 400), Gesamtzahl aus `data.total`, Einträge aus `data.result`, ID aus `id`, Titel aus `title`. Die Aufzählung endet bei einer leeren Seite, bei `start ≥ total` oder wenn eine Seite dieselben IDs wie die vorige liefert. Ändert sich `data.total` während der Aufzählung, wiederholt sich eine Seite oder kommen weniger IDs als `data.total`, gilt sie als unvollständig, und es werden keine fehlenden Texte gemeldet.
- **Text lesen:** `GET /text/{id}?mode=view`, Datensatz unter `data.result`, Erfolgsprüfung über `success` im Umschlag. Inhalt ist das HTML aller Textteile (`fragments[*].content`), Tags kommen aus `fragments[*].tags[*]` (höchstens 30 je Text, je höchstens 64 Zeichen). Sie werden als Auftrags-Tags gespeichert und gehen in die Änderungserkennung ein. Im Frontmatter des Ergebnisses stehen sie nicht, bei der Freigabe setzt Weave sie aber in den Snapshot; damit erreichen sie den Tag-Filter der Suche, in ihrer Schreibweise (siehe [wissensportal.md, „Tags und Metadaten“](../wissensportal.md#tags-und-metadaten)).
- **Metadaten** im Frontmatter: `content_views` (`branches[*].title`), `language` (`branches[*].language`), `tree_path` (`treePath`), `valid_from` (`validFrom`), `valid_to` (`validTo`), `created`, `last_modified` (`lastModified`) und `author` (`lastModifiedBy.login`), zusätzlich die allgemeinen Schlüssel einer API-Quelle (`title`, `source`, `api_source`, `external_id`, `fetched_at`, `content_hash`, `import_run`).
- **Anhänge** (mit `FILE_READ`):
  1. Datei-IDs aus dem Attribut `data-sabio-file-id` im HTML (an `a`, `img`, `object`, `video`, `audio`; deren `href`/`src` sind in Knowledge nur Platzhalter) und aus den Relationen jedes Textteils: `GET /relation/textelement/{fragmentId}?baseOnly=true`, Einträge aus `data.result` mit `entityType = file` und `relationType = attached` (Medientyp und Größe aus `entityDetails`; höchstens 20 solcher Abfragen je Text). Doppelte IDs werden zusammengeführt.
  2. Dateiname über `GET /fm/{id}` (`data.result.filename`, `mimeType`, `size`), weil die Relationen keinen Dateinamen liefern.
  3. Download in zwei Schritten: `POST /fm/resource/{id}?download=true&preview=false` liefert in `data.result.relativeUrl` eine einmal gültige Adresse, die Weave sofort an die Basis-URL anhängt und abruft. Schlägt der zweite Schritt fehl, beginnt Weave höchstens einmal neu mit Schritt 1 und ruft dieselbe Adresse nie zweimal ab. Die Token-Adresse wird weder angezeigt noch gespeichert; als stabile Kennung dient der API-Pfad `/fm/resource/{id}`.

  Die Alternative `GET /fm/url/{id}` (vorsignierte URL auf einem externen Speicher) nutzt die Vorlage bewusst nicht. Verweise im importierten Text zeigen auf die gespeicherte Datei (`artifacts/<Dateiname>`); mit OCR wird jede unterstützte Datei zusätzlich ein eigenes Dokument mit derselben Herkunft.

### Änderungserkennung

Die Vorlage setzt weder in der Liste noch im Text ein Versionsfeld; ob sich ein Text geändert hat, entscheidet ein Hash über den Rohinhalt (das HTML der Textteile), den Titel, die Tags und die abgebildeten Metadaten (Inhaltsansichten, Sprache, Baumpfad, Gültigkeit, Zeitstempel, Autor). Grund: Freigaben sowie Änderungen an Tags oder an der Baumstruktur verschieben `lastModified` nicht, ein Vergleich darüber würde solche Änderungen verpassen. Die Kehrseite: Es gibt keine Abkürzung ohne Detailabruf. Jede Aktualisierung liest jeden Text einmal (eine Detailabfrage je Text plus eine Listenseite je 100 Texte); bei importierten Anhängen kommen je Text eine Relationsabfrage je Textteil und ein Metadatenaufruf `GET /fm/{id}` je Datei hinzu, weil der Anhangsstand verglichen wird. Bei 2000 Texten mit je drei Textteilen und zwei Dateien sind das rund 2000 Detailabfragen, 6000 Relationsabfragen, 4000 Metadatenaufrufe und 20 Listenseiten. Deshalb ist eine tägliche Aktualisierung empfohlen; das Minimum ist `IMPORT_API_MIN_INTERVAL_SECONDS` (Standard eine Stunde). Je Lauf werden höchstens `IMPORT_API_MAX_ITEMS` Texte importiert (Standard 5000); größere Bestände über Filter auf mehrere Quellen verteilen.

### Offene Punkte

Die Vorlage beruht auf der REST-Spezifikation v5.112.1 und den offiziellen Client-Beispielen ([Serviceware/knowledge-api-client-examples](https://github.com/Serviceware/knowledge-api-client-examples)), nicht auf einer Live-Instanz. Vor dem produktiven Einsatz mit der Vorschau und einem ersten Lauf prüfen:

- **Datei-IDs:** Ob die IDs aus den Relationen (`entityDetails`) bzw. aus `data-sabio-file-id` dieselben IDs sind, die `/fm/{id}` erwartet, ist nicht belegt. Schlägt der Metadaten-Aufruf fehl, wird die Datei mit einem vermerkten Fehler übersprungen; der Text selbst wird trotzdem importiert.
- **Link-Muster der Oberfläche:** unbekannt, siehe [Link-Vorlage](#link-vorlage).
- **Filter-Eigenschaften:** Welche Eigenschaften filterbar sind (insbesondere für Inhaltsansichten), nennt die Spezifikation nicht vollständig.
- **Token-Login:** `POST /authentication/credentials` ist in der Spezifikation nicht beschrieben; Antwortformat (Token unter `data.key` laut Client-Beispielen), optionaler `realm` und Sitzungsdauer sind zu prüfen. Ein `realm` lässt sich unter **Erweitert (JSON)** im Login-Body ergänzen. Der API-Schlüssel hat diese Unsicherheit nicht.
- **Tiefe Paginierung:** Ob die Suche ein Limit für tiefe Offsets hat und ob nach `id` sortiert werden kann, ist nicht dokumentiert. Fallen bei großen Beständen Texte weg, die Quelle über Filter aufteilen.
- **Platzhalter im Inhalt:** Textteile können `replacementToken`-Platzhalter für interne Verweise (`textLinks`) enthalten. Sie werden nicht aufgelöst und bleiben als Text bzw. Link ohne Ziel stehen.

## Bestehende Installationen

Die Migration `0065_api_sources` ergänzt an `import_sources` die Spalte `api_config` und verbreitert `auth_type` auf 32 Zeichen; bestehende Verbindungen, Quellen und Dokumente bleiben unverändert. Neue Einstellungen mit Standardwerten: `IMPORT_API_MAX_ITEMS` (5000 Datensätze je Lauf) und `IMPORT_API_MIN_INTERVAL_SECONDS` (3600 Sekunden Mindestabstand zwischen zwei Aktualisierungen einer API-Quelle).

import { describe, expect, it } from 'vitest';
import { ApiError } from '@/lib/api';
import { backendText } from './backend';
import { backendMessages } from './messages/backend';

describe('backendText', () => {
  it('translates stored titles and keeps the file names', () => {
    expect(backendText('Möglicher Widerspruch: „a/Vertrag 2026.pdf“ ↔ „b/Vertrag 2022.pdf“', 'en')).toBe('Possible contradiction: “a/Vertrag 2026.pdf” ↔ “b/Vertrag 2022.pdf”');
    expect(backendText('Rückmeldungen zu Antworten ohne Quellenbezug', 'en')).toMatch(/^Feedback/);
    // Cut at 200 characters by the backend: no closing quote.
    expect(backendText('Möglicher Widerspruch: „a.pdf“ ↔ „ein sehr lan', 'en')).toBe('Possible contradiction: “a.pdf” ↔ “ein sehr lan');
    expect(backendText('Möglicher Widerspruch: „a.pdf“ ↔ „b.pdf“', 'de')).toBe('Möglicher Widerspruch: „a.pdf“ ↔ „b.pdf“');
  });

  it('translates the bot grants of technical identities', () => {
    expect(backendText('Unbekannte Bots: alpha, beta', 'en')).toBe('Unknown bots: alpha, beta');
    expect(backendText('Die Bot-Liste von Weave-Runtime ist nicht erreichbar; neue Bots können gerade nicht zugewiesen werden.', 'en')).toBe('The bot list of Weave-Runtime is unreachable; new bots cannot be assigned at the moment.');
    expect(backendText('Der Bot ist noch einer technischen Identität zugeordnet. Bitte entferne zuerst diese Zuordnung.', 'en')).toBe('The bot is still assigned to a technical identity. Please remove that assignment first.');
  });

  it('translates English details into German, with their values and causes', () => {
    expect(backendText('Job not found', 'de')).toBe('Auftrag nicht gefunden');
    expect(backendText("Unknown profile 'vl:x'", 'de')).toContain('vl:x');
    expect(backendText('https://w.example/a returned HTTP 404 (page not found)', 'de')).toContain('Seite nicht gefunden');
    expect(backendText('worker lost; run stalled (automatic retry in 30s)', 'de')).toMatch(/^Worker verloren.*30 s\)$/);
  });

  it('translates the parts of a version summary', () => {
    expect(backendText('Abschnitt „Tarif“ geändert: 3 Zeilen ersetzt, 2 hinzugefügt, 1 entfernt', 'en'))
      .toBe('Section “Tarif” changed: 3 lines replaced, 2 added, 1 removed');
  });

  it('translates a nested message that contains a comma, also in front of a suffix', () => {
    const unauthorized = 'Unauthorized -- the credential is missing, expired, or was rejected; re-check it on the source';
    expect(backendText(`Confluence API request to https://x returned HTTP 401 (${unauthorized})`, 'de'))
      .toMatch(/^Confluence-API-Anfrage an https:\/\/x lieferte HTTP 401 \(Nicht angemeldet – .*Verbindung\)$/);
    expect(backendText(`Confluence API request to https://x returned HTTP 401 (${unauthorized}) (automatic retry in 60s)`, 'de'))
      .toMatch(/HTTP 401 \(Nicht angemeldet – .*Verbindung\) \(automatischer Neuversuch in 60 s\)$/);
  });

  it('translates the label and the cause of an API import error', () => {
    expect(backendText('Liste konnte nicht gelesen werden: Liste (GET /x): HTTP 403 (Zugriff verweigert)', 'en')).toBe('The list could not be read: List (GET /x): HTTP 403 (access denied)');
    expect(backendText('API-Liste konnte nicht gelesen werden: Liste (GET /x): HTTP 429 (Ratenlimit erreicht) (automatic retry in 60s)', 'en'))
      .toBe('API list could not be read: List (GET /x): HTTP 429 (rate limit reached) (automatic retry in 60s)');
    expect(backendText('Anhang 3: HTTP 404 (nicht gefunden)', 'en')).toBe('Attachment 3: HTTP 404 (not found)');
    expect(backendText('Datensatz 12: Antwort ist kein JSON', 'en')).toBe('Record 12: response is not JSON');
    expect(backendText('Liste (GET /x): request to https://x timed out', 'de')).toBe('Liste (GET /x): Zeitüberschreitung bei der Anfrage an https://x');
    expect(backendText('Es gibt nichts neu einzulesen.', 'en')).toBe('There is nothing to re-ingest.');
    expect(backendText('VTT: Datei zu groß (mehr als 5 Zeichen)', 'en')).toBe('VTT: file too large (more than 5 characters)');
  });

  it('translates request validation without mixing languages', () => {
    expect(backendText('Input should be a valid integer, got a number with a fractional part', 'de')).toBe('muss eine ganze Zahl sein');
    expect(backendText('Input should be a valid list', 'de')).toBe('muss eine Liste sein');
    expect(backendText('Input should be a valid boolean, unable to interpret input', 'de')).toBe('muss wahr oder falsch sein');
    expect(backendText("Input should be 'own'", 'de')).toBe("erlaubt ist nur 'own'");
    expect(backendText('Input should be something new', 'de')).toBe('Input should be something new');
  });

  it('translates the run messages of an import', () => {
    expect(backendText('page https://x/a: https://x/a returned HTTP 500 (server error) (gave up after 21 failures in a row)', 'de'))
      .toBe('Seite https://x/a: https://x/a hat HTTP 500 zurückgegeben (Serverfehler) (nach 21 Fehlern in Folge aufgegeben)');
    expect(backendText('listing children of page 100: Confluence API request to https://x returned HTTP 503 (automatic retry in 60s)', 'de'))
      .toBe('Unterseiten der Seite 100 konnten nicht aufgelistet werden: Confluence-API-Anfrage an https://x lieferte HTTP 503 (automatischer Neuversuch in 60 s)');
    expect(backendText('API-Liste konnte nicht gelesen werden: Liste (GET /x): HTTP 429 (Ratenlimit erreicht) (gave up after 5 automatic retries)', 'en'))
      .toBe('API list could not be read: List (GET /x): HTTP 429 (rate limit reached) (gave up after 5 automatic retries)');
    for (const text of [
      'interrupted while storing the attachments of this page; some of them may be missing',
      'time budget reached: not every attachment was checked for changes; the next sync continues there',
      'listing children of this page failed: timed out',
    ]) expect(backendText(text, 'de')).not.toBe(text);
  });

  it('has a German text for too many redirects', () => {
    expect(backendText('exceeded max_redirects=5 fetching https://x', 'de')).toBe('Mehr als 5 Weiterleitungen beim Abruf von https://x');
  });

  it('counts only numbers as the parts of a version summary', () => {
    expect(backendText('Duplikat entfernt', 'en')).toBe('Duplikat entfernt');
    expect(backendText('The old document was removed', 'de')).toBe('The old document was removed');
  });

  it('leaves unknown texts alone', () => {
    expect(backendText('Wie kündige ich?', 'en')).toBe('Wie kündige ich?');
    expect(backendText('', 'en')).toBe('');
  });

  it('keeps every placeholder on both sides', () => {
    const names = (text: string) => [...text.matchAll(/\{\d+[*#]?\}/g)].map(String).sort();
    for (const [de, en] of backendMessages) {
      if (!en.startsWith('value is not a valid email')) expect(names(en), en).toEqual(names(de));
    }
  });
});

describe('ApiError', () => {
  it('carries the detail in the UI language', () => {
    expect(new ApiError(404, 'Job not found').detail).toBe('Auftrag nicht gefunden');
  });
});

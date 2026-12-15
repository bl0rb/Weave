import { describe, expect, it } from 'vitest';
import { serverText } from './server-texts';

describe('serverText', () => {
  it('translates fixed replies, progress lines and the gap note inside an answer', () => {
    expect(serverText('Ich habe dazu keine belegten Informationen gefunden.', 'en')).toBe('I found no documented information on this.');
    expect(serverText('IT Support wird durchsucht', 'en')).toBe('Searching IT Support');
    expect(serverText('The limit is 30 days.\n\nFür den Bereich HR liegen keine Ergebnisse vor; die Recherche war unvollständig.', 'en'))
      .toBe('The limit is 30 days.\n\nThere are no results for HR; the research was incomplete.');
  });

  it('translates a fixed reply that names spaces without LLM access', () => {
    expect(serverText('Ich habe dazu keine belegten Informationen gefunden. Nicht durchsucht, weil kein LLM-Zugang freigegeben ist: Recht, HR. Besitzer können im Portal einen eigenen Zugang eintragen oder den globalen beantragen.', 'en'))
      .toBe('I found no documented information on this. Not searched because no LLM access is approved: Recht, HR. Owners can enter their own access in the portal or request the global one.');
  });

  it('leaves generated answers and the German UI alone', () => {
    expect(serverText('Die Frist beträgt 30 Tage.', 'en')).toBe('Die Frist beträgt 30 Tage.');
    expect(serverText('Antwort wird formuliert', 'de')).toBe('Antwort wird formuliert');
  });
});

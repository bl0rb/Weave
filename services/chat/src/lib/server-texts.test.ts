import { describe, expect, it } from 'vitest';
import { answerText, progressText } from './server-texts';

describe('answerText', () => {
  it('translates fixed replies and the gap note inside an answer', () => {
    expect(answerText('Ich habe dazu keine belegten Informationen gefunden.', 'en')).toBe('I found no documented information on this.');
    expect(answerText('The limit is 30 days.\n\nFür den Bereich HR liegen keine Ergebnisse vor; die Recherche war unvollständig.', 'en'))
      .toBe('The limit is 30 days.\n\nThere are no results for HR; the research was incomplete.');
  });

  it('translates a fixed reply that names spaces without LLM access', () => {
    expect(answerText('Ich habe dazu keine belegten Informationen gefunden. Nicht durchsucht, weil kein LLM-Zugang freigegeben ist: Recht, HR. Besitzer können im Portal einen eigenen Zugang eintragen oder den globalen beantragen.', 'en'))
      .toBe('I found no documented information on this. Not searched because no LLM access is approved: Recht, HR. Owners can enter their own access in the portal or request the global one.');
  });

  it('leaves generated answers and the German UI alone', () => {
    expect(answerText('Die Frist beträgt 30 Tage.', 'en')).toBe('Die Frist beträgt 30 Tage.');
    expect(answerText('constructor', 'en')).toBe('constructor');
    expect(answerText('Ich habe dazu keine belegten Informationen gefunden.', 'de')).toBe('Ich habe dazu keine belegten Informationen gefunden.');
  });

  it('translates a notice only on a line of its own', () => {
    expect(answerText('### HR\n\nFür diesen Bereich konnte keine Antwort erzeugt werden.\n\n### IT\n\nDie Frist endet.', 'en'))
      .toBe('### HR\n\nNo answer could be generated for this space.\n\n### IT\n\nDie Frist endet.');
    expect(answerText('Die Frist endet.\n\nNicht berücksichtigt, weil eine Antwort höchstens 5 Abschnitte hat: HR, Recht. Frage nach diesen Bereichen einzeln.', 'en'))
      .toBe('Die Frist endet.\n\nNot included because an answer has at most 5 sections: HR, Recht. Ask about these spaces one at a time.');
    const quoted = 'Die Meldung „Für diesen Bereich konnte keine Antwort erzeugt werden.“ ist harmlos.';
    expect(answerText(quoted, 'en')).toBe(quoted);
  });

  it('never applies progress lines to an answer', () => {
    for (const answer of ['Das Archiv wird durchsucht', 'Der Umzug ist abgeschlossen', 'Antwort wird formuliert']) expect(answerText(answer, 'en')).toBe(answer);
  });
});

describe('progressText', () => {
  it('translates the fixed lines and those naming an agent', () => {
    expect(progressText('Antwort wird formuliert', 'en')).toBe('Writing the answer');
    expect(progressText('IT Support wird durchsucht', 'en')).toBe('Searching IT Support');
    expect(progressText('HR abgeschlossen', 'en')).toBe('HR finished');
    expect(progressText('HR abgeschlossen', 'de')).toBe('HR abgeschlossen');
  });
});

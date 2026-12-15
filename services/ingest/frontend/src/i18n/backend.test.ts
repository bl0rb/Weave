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

  it('leaves unknown texts alone', () => {
    expect(backendText('Wie kündige ich?', 'en')).toBe('Wie kündige ich?');
    expect(backendText('', 'en')).toBe('');
  });

  it('keeps every placeholder on both sides', () => {
    const names = (text: string) => [...text.matchAll(/\{\d+\*?\}/g)].map(String).sort();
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

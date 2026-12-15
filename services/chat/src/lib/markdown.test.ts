import { describe, expect, it } from 'vitest';
import { splitAnswerSources } from '@/lib/markdown';

describe('splitAnswerSources', () => {
  it.each(['Quellen', '**Quellen**', '### Quellen', 'Quellen:', '**Quellen:**', 'Sources', '  ## ** Quellen : ** :  ', '__Referenzen__ :'])(
    'splits at a "%s" heading',
    (heading) => {
      const split = splitAnswerSources(`Antwort.\n\n${heading}\n- [source 1] a.pdf\n- [source 2] b.pdf`);
      expect(split.body).toBe('Antwort.');
      expect(split.sources).toBe('- [source 1] a.pdf\n- [source 2] b.pdf');
      expect(split.sourcesLabel?.toLowerCase()).toBe(heading.replace(/[#*_:\s]/g, '').toLowerCase());
    }
  );

  it('keeps the sections after the source list of an earlier one in the body', () => {
    expect(splitAnswerSources('### Allgemein\n\nText [1]\n\nQuellen:\n- [1] a.pdf\n\n### Tier\n\nText [2]\n\n### HR\n\nText [3]')).toEqual({
      body: '### Allgemein\n\nText [1]\n\n### Tier\n\nText [2]\n\n### HR\n\nText [3]', sourcesLabel: 'Quellen', sources: '- [1] a.pdf',
    });
    expect(splitAnswerSources('### A\n\nText\n\n### Quellen\n- a.pdf\n\n### B\n\nText\n\n### Quellen\n- b.pdf').sources).toBe('- b.pdf');
  });

  it.each([
    'Nicht berücksichtigt, weil eine Antwort höchstens 5 Abschnitte hat: HR. Frage nach diesen Bereichen einzeln.',
    'Not included because an answer has at most 5 sections: HR. Ask about these spaces one at a time.',
  ])('keeps a notice below the source list visible: %s', (notice) => {
    expect(splitAnswerSources(`Text\n\nQuellen:\n- a.pdf\n\n${notice}`)).toEqual({
      body: `Text\n\n${notice}`, sourcesLabel: 'Quellen', sources: '- a.pdf',
    });
  });

  it('ignores a heading without text before or after it', () => {
    expect(splitAnswerSources('Quellen\n- a.pdf').sourcesLabel).toBeNull();
    expect(splitAnswerSources('Antwort.\n\nQuellen').sourcesLabel).toBeNull();
  });

  it('ignores a heading inside a code fence and words in running text', () => {
    expect(splitAnswerSources('Antwort.\n```\nQuellen\nx\n```').sourcesLabel).toBeNull();
    expect(splitAnswerSources('Die Quellen sind unten.\nmehr').sourcesLabel).toBeNull();
  });

  // "Quellen" + a long whitespace run + one character used to
  // backtrack polynomially (n=400 took ~2.3 s, n=1000 over a minute) and froze
  // the tab on every stream delta. Linear now: well under a millisecond, so
  // the generous bound only trips on the old behaviour.
  it.each(['', '# ', '**', '### __'])('rejects "%sQuellen" + a long whitespace run in linear time', (prefix) => {
    const line = `${prefix}Quellen${' '.repeat(1_000)}x`;
    const started = performance.now();
    const split = splitAnswerSources(`Antwort.\n${line}\n- a.pdf`);
    expect(performance.now() - started).toBeLessThan(1_000);
    expect(split.sourcesLabel).toBeNull();
  });
});

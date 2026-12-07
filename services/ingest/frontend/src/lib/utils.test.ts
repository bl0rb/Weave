import { expect, it } from 'vitest';
import { firstName, safeExternalUrl } from './utils';

it('uses the first name of a long login', () => {
  expect(firstName('mathias.werk@example.com')).toBe('Mathias');
  expect(firstName('mathias_werk')).toBe('Mathias');
});

it('keeps the local part when the first token is only an initial', () => {
  expect(firstName('m.werk@firma.de')).toBe('m.werk');
});

it('keeps a login without separators', () => {
  expect(firstName('S12345')).toBe('S12345');
});

// Only http(s) URLs become links.
it('keeps absolute http(s) URLs unchanged', () => {
  expect(safeExternalUrl('https://wiki.example/pages/42?x=1#top')).toBe('https://wiki.example/pages/42?x=1#top');
  expect(safeExternalUrl('http://intranet.local/page')).toBe('http://intranet.local/page');
});

it('rejects script, data and relative URLs', () => {
  for (const url of ['javascript:alert(1)', ' JavaScript:alert(1)', 'java\tscript:alert(1)', 'data:text/html,<script>alert(1)</script>', 'vbscript:msgbox(1)', '//evil.example/x', '/jobs/1', 'wiki.example', '', null, undefined]) {
    expect(safeExternalUrl(url)).toBeNull();
  }
});

import { expect, it } from 'vitest';
import { encodeFolderPath } from './document-browser';

it('encodes each folder segment but keeps the separators', () => {
  expect(encodeFolderPath('Q1#draft')).toBe('Q1%23draft');
  expect(encodeFolderPath('a?b/c d/100%')).toBe('a%3Fb/c%20d/100%25');
  expect(encodeFolderPath('Reports/2024')).toBe('Reports/2024');
});

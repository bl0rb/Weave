import { expect, it } from 'vitest';
import { safeReturnTo } from './return-to';

it('keeps a same-origin path with query and hash', () => {
  expect(safeReturnTo('/documents?q=a#x')).toBe('/documents?q=a#x');
  expect(safeReturnTo('/')).toBe('/');
});

it('rejects missing and non-path values', () => {
  expect(safeReturnTo(null)).toBeNull();
  expect(safeReturnTo('')).toBeNull();
  expect(safeReturnTo('https://evil.com/')).toBeNull();
  expect(safeReturnTo('evil.com')).toBeNull();
});

it('rejects values the browser resolves to another host', () => {
  expect(safeReturnTo('//evil.com')).toBeNull();
  expect(safeReturnTo('/\\evil.com')).toBeNull();
  expect(safeReturnTo('/\t/evil.com')).toBeNull();
  expect(safeReturnTo(decodeURIComponent('/%09/evil.com'))).toBeNull();
  expect(safeReturnTo('/\n/evil.com')).toBeNull();
  expect(safeReturnTo('/.//evil.com')).toBeNull();
  expect(safeReturnTo('/a/..//evil.com')).toBeNull();
  expect(safeReturnTo('////evil.com')).toBeNull();
});

import { describe, expect, it } from 'vitest';
import { bodyKeyNames, connectionConfigHasSecretName, looksLikeSecretName, validateEndpointConfig } from './api-sources';
import type { ApiRequest } from './imports';

// Same cases as the backend's test_api_source_import_api.py (looks_like_secret_name).
describe('looksLikeSecretName', () => {
  it.each(['keywords', 'author', 'authorId', 'sortKey', 'tokenizer', 'sort', 'q', 'order_key', 'SortKey', 'idempotency-key'])('allows %s', name => {
    expect(looksLikeSecretName(name)).toBe(false);
  });

  it.each([
    'apikey', 'api_key', 'X-API-Key', 'apiKey', 'key', 'access_token', 'accesstoken', 'X-Auth-Token', 'Authorization2',
    'authentication', 'sessionId', 'password', 'client_secret', 'X-Amz-Signature', 'jwt', 'Cookie-Data', 'X-API-KeY', 'aPiKey', 'PassWord', 'access_ToKen', 'SeCret', 'CooKie', 'AuThorization', 'x-functions-key', 'user_key', 'DD-APPLICATION-KEY', 'masterkey', 'accesskeyid', 'pass', 'passphrase', 'PHPSESSID', 'consumer_key',
  ])('refuses %s', name => {
    expect(looksLikeSecretName(name)).toBe(true);
  });
});

const endpoint = (body: unknown, place: 'list' | 'detail' | 'metadata' | 'download' | 'lookup' = 'list') => {
  const request = { method: 'POST', path: '/search', body };
  return {
    list: { request: place === 'list' ? request : { method: 'GET', path: '/items' } },
    detail: { request: place === 'detail' ? request : { method: 'GET', path: '/items/{id}' } },
    content_paths: ['content'],
    attachments: {
      enabled: false,
      ...(place === 'metadata' ? { metadata: request } : {}),
      ...(place === 'download' ? { download: request } : {}),
      ...(place === 'lookup' ? { lookup: { request } } : {}),
    },
  };
};

describe('bodyKeyNames', () => {
  it('collects keys of nested objects and arrays', () => {
    expect(bodyKeyNames({ query: '*', sort: [{ property: 'id' }], outer: { inner: [[{ deep: 1 }]] } }).sort())
      .toEqual(['deep', 'inner', 'outer', 'property', 'query', 'sort']);
    expect(bodyKeyNames(null)).toEqual([]);
    expect(bodyKeyNames(['a', 1, null])).toEqual([]);
  });
});

// Regression: credentials in a request body of options.api were not caught (only headers and query were checked).
describe('validateEndpointConfig request bodies', () => {
  it.each(['list', 'detail', 'metadata', 'download', 'lookup'] as const)('refuses a secret-looking body key in the %s request', place => {
    expect(validateEndpointConfig(endpoint({ apiKey: 'x' }, place))).toBe('portal.sourceForm.apiJsonSecretName');
    expect(validateEndpointConfig(endpoint({ auth: { user: 'u', password: 'p' } }, place))).toBe('portal.sourceForm.apiJsonSecretName');
    expect(validateEndpointConfig(endpoint([{ filters: [{ access_token: 'x' }] }], place))).toBe('portal.sourceForm.apiJsonSecretName');
  });

  it('allows harmless body keys and secret-looking values', () => {
    expect(validateEndpointConfig(endpoint({
      query: 'password', fields: ['token'], sort: [{ property: 'id', direction: 'ASC' }], useDictionary: false,
      keywords: 'x', searchKey: 'x', sortKey: 'x', start: 0, limit: 10,
    }))).toBeNull();
  });
});

// Same rule as ApiConnectionConfig in the backend (test_api_source_import_api.py).
describe('connectionConfigHasSecretName', () => {
  const login = (request: Partial<ApiRequest>) => ({ token_login: { request: { method: 'POST' as const, path: '/login', ...request }, token_path: 'token' } });

  it('refuses secret-looking names in the test request', () => {
    expect(connectionConfigHasSecretName({ test_request: { method: 'GET', path: '/ping', headers: { 'X-Api-Key': 'x' } } })).toBe(true);
    expect(connectionConfigHasSecretName({ test_request: { method: 'GET', path: '/ping', query: { access_token: 'x' } } })).toBe(true);
    expect(connectionConfigHasSecretName({ test_request: { method: 'GET', path: '/ping?api_key=x' } })).toBe(true);
    expect(connectionConfigHasSecretName({ test_request: { method: 'GET', path: '/ping', query: { q: 'x' } } })).toBe(false);
  });

  it('allows the login placeholders but no literal secret in the login request', () => {
    expect(connectionConfigHasSecretName(login({ body: { login: '{username}', key: '{password}' } }))).toBe(false);
    expect(connectionConfigHasSecretName(login({ query: { user: '{username}', password: '{password}' } }))).toBe(false);
    expect(connectionConfigHasSecretName(login({ query: { password: 'hunter2' } }))).toBe(true);
    expect(connectionConfigHasSecretName(login({ body: { key: 'hunter2' } }))).toBe(true);
    expect(connectionConfigHasSecretName(login({ headers: { 'X-Session': '{password}' } }))).toBe(true);
  });
});

/**
 * Defaults and client-side checks for API sources (kind 'api'). Types live in
 * lib/imports.ts; the backend validates everything again -- these checks only
 * catch mistakes early and keep secrets out of the configuration.
 */

import { apiJson } from '@/lib/api';
import type { MessageKey } from '@/i18n/messages';
import type {
  ApiConnectionConfig,
  ApiEndpointConfig,
  ApiKeyAuthConfig,
  ApiPreset,
  ApiRequest,
  ImportAuthType,
  ImportSource,
  OAuth2ClientConfig,
  TokenLoginAuthConfig,
} from '@/lib/imports';

/** Auth types an API connection may use (IMPORT_AUTH_TYPES_BY_KIND['api']). */
export const API_AUTH_TYPES: ImportAuthType[] = ['none', 'http_basic', 'bearer', 'api_key', 'token_login', 'oauth2_client'];

/** Id of the backend's minimal preset behind the "Benutzerdefiniert" choice. */
export const GENERIC_PRESET_ID = 'generic';

/** Used when the backend offers no generic preset (or the presets could not be loaded). */
export const GENERIC_API_ENDPOINT: ApiEndpointConfig = {
  preset: null,
  list: {
    request: { method: 'GET', path: '/items', query: {}, body: null, headers: {} },
    pagination: { type: 'none', page_size: 50 },
    items_path: '$',
    id_path: 'id',
    title_path: 'title',
    version_path: null,
  },
  detail: { request: { method: 'GET', path: '/items/{id}', query: {}, body: null, headers: {} }, skip_statuses: [404, 410] },
  record_path: '$',
  title_path: 'title',
  content_paths: ['content'],
  content_format: 'html',
  updated_path: null,
  tags_path: null,
  metadata: [],
  link_template: null,
  success_path: null,
  attachments: { enabled: false },
  max_items: null,
};

export const DEFAULT_API_KEY_AUTH: ApiKeyAuthConfig = { location: 'header', name: 'X-API-Key', prefix: '' };
export const DEFAULT_TOKEN_LOGIN_AUTH: TokenLoginAuthConfig = {
  request: { method: 'POST', path: '/login', query: {}, body: { username: '{username}', password: '{password}' }, headers: {} },
  token_path: 'token',
  header_name: 'Authorization',
  header_prefix: 'Bearer ',
};
export const DEFAULT_OAUTH2_AUTH: OAuth2ClientConfig = { token_url: '', scope: null };

/** Deep copy of a JSON value (configs are plain JSON). */
export function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** GET /api/v1/import/api-presets. */
export async function loadApiPresets(): Promise<ApiPreset[]> {
  const data = await apiJson<ApiPreset[] | { items?: ApiPreset[] }>('/api/v1/import/api-presets', { cache: 'no-store' });
  if (Array.isArray(data)) return data;
  return Array.isArray(data?.items) ? data.items : [];
}

/** The endpoint config a new source on this connection starts with: its preset's, otherwise the generic one. */
export function initialEndpointConfig(source: Pick<ImportSource, 'api_config'> | undefined, presets: ApiPreset[]): ApiEndpointConfig {
  const presetId = source?.api_config?.preset;
  const preset = (presetId ? presets.find(entry => entry.id === presetId) : undefined) ?? presets.find(entry => entry.id === GENERIC_PRESET_ID);
  return cloneJson(preset?.endpoint ?? GENERIC_API_ENDPOINT);
}

/** The api_config sent for an auth type: only that type's details, never a secret. */
export function connectionConfigFor(config: ApiConnectionConfig, authType: ImportAuthType, presetId: string | null): ApiConnectionConfig {
  return {
    preset: presetId,
    api_key: authType === 'api_key' ? config.api_key ?? DEFAULT_API_KEY_AUTH : null,
    token_login: authType === 'token_login' ? config.token_login ?? DEFAULT_TOKEN_LOGIN_AUTH : null,
    oauth2: authType === 'oauth2_client' ? config.oauth2 ?? DEFAULT_OAUTH2_AUTH : null,
    test_request: config.test_request ?? null,
  };
}

// Mirrors looks_like_secret_name in the backend's app/schemas/import_.py: matched per name part, so
// 'keywords', 'author', 'sortKey' or 'tokenizer' stay allowed. Parts come from a camelCase+delimiter
// split and from a delimiter-only split of the lowercased name, so 'X-API-KeY' is still refused.
const SECRET_PARTS = new Set([
  'auth', 'authorization', 'authorisation', 'token', 'tokens', 'secret', 'secrets', 'pwd', 'pass', 'passcode',
  'passphrase', 'session', 'sessionid', 'cookie', 'cookies', 'signature', 'sig', 'jwt', 'credential',
  'credentials', 'bearer',
]);
const SECRET_SUFFIXES = [
  'token', 'secret', 'password', 'passwd', 'key', 'keyid', 'sessionid', 'sessid', 'jwt', 'signature', 'credentials',
];
const HARMLESS_KEY_PREFIXES = new Set([
  'sort', 'order', 'group', 'partition', 'primary', 'foreign', 'lookup', 'search', 'filter', 'index', 'row',
  'entity', 'record', 'item', 'object', 'document', 'idempotency', 'cache', 'language', 'locale',
]);

const splitParts = (text: string): string[] => text.split(/[^a-z0-9]+/).filter(Boolean);

function secretParts(parts: string[]): boolean {
  return parts.some((part, index) => {
    if (SECRET_PARTS.has(part) || part.startsWith('passw')) return true;
    if (part.startsWith('authoriz') || part.startsWith('authoris') || (part.startsWith('auth') && !part.startsWith('author'))) return true;
    if (part === 'key') return index === 0 || !HARMLESS_KEY_PREFIXES.has(parts[index - 1]);
    if (part.endsWith('key') && HARMLESS_KEY_PREFIXES.has(part.slice(0, -3))) return false;
    return SECRET_SUFFIXES.some(suffix => part.endsWith(suffix));
  });
}

/** Whether a header name, query key or JSON body key looks like a credential (the backend rejects it in
 * options.api, which space members can read). */
export function looksLikeSecretName(name: string): boolean {
  const spaced = name.replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2').replace(/([a-z0-9])([A-Z])/g, '$1 $2');
  return secretParts(splitParts(spaced.toLowerCase())) || secretParts(splitParts(name.toLowerCase()));
}

const isObject = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);

function validRequest(value: unknown): value is ApiRequest {
  return isObject(value) && (value.method === 'GET' || value.method === 'POST') && typeof value.path === 'string' && value.path.startsWith('/') && !value.path.startsWith('//');
}

/** Every object key in a JSON request body, at any depth (like body_key_names in the backend), except
 * keys whose value is one of `placeholders` (the slots a login request fills at run time). */
export function bodyKeyNames(body: unknown, placeholders: ReadonlySet<unknown> = new Set()): string[] {
  const names: string[] = [];
  const stack: unknown[] = [body];
  while (stack.length) {
    const value = stack.pop();
    if (Array.isArray(value)) {
      for (const item of value) stack.push(item);
    } else if (isObject(value)) {
      for (const [key, item] of Object.entries(value)) {
        if (!placeholders.has(item)) names.push(key);
        stack.push(item);
      }
    }
  }
  return names;
}

const LOGIN_PLACEHOLDERS: ReadonlySet<unknown> = new Set(['{username}', '{password}']);

function requestHasSecretName(request: unknown, placeholders: ReadonlySet<unknown> = new Set()): boolean {
  if (!isObject(request)) return false;
  const names = [
    ...(isObject(request.headers) ? Object.keys(request.headers) : []),
    ...(isObject(request.query) ? Object.entries(request.query).filter(([, value]) => !placeholders.has(value)).map(([key]) => key) : []),
    ...bodyKeyNames(request.body, placeholders),
  ];
  if (typeof request.path === 'string' && request.path.includes('?')) {
    names.push(...Array.from(new URLSearchParams(request.path.slice(request.path.indexOf('?') + 1)).keys()));
  }
  return names.some(looksLikeSecretName);
}

/** Whether the connection details carry credential material (like ApiConnectionConfig in the backend):
 * a secret-looking name in the test request, or in the login request unless its value is exactly the
 * '{username}' / '{password}' placeholder filled in at run time. */
export function connectionConfigHasSecretName(config: ApiConnectionConfig): boolean {
  return requestHasSecretName(config.test_request) || requestHasSecretName(config.token_login?.request, LOGIN_PLACEHOLDERS);
}

/** Enabled attachments need a source (items_path, html_attribute or lookup) and a
 * download method (url_path or download), like the backend's ApiAttachmentsConfig. */
export function attachmentsProblem(value: unknown): MessageKey | null {
  if (!isObject(value) || !isObject(value.attachments) || value.attachments.enabled !== true) return null;
  const { items_path, html_attribute, lookup, url_path, download } = value.attachments;
  if (!items_path && !html_attribute && !lookup) return 'portal.sourceForm.apiAttachmentsIncomplete';
  if (!url_path && !download) return 'portal.sourceForm.apiAttachmentsIncomplete';
  return null;
}

/** First problem of a parsed endpoint config (as a message key), or null when it looks usable. */
export function validateEndpointConfig(value: unknown): MessageKey | null {
  if (!isObject(value)) return 'portal.sourceForm.apiJsonNotObject';
  if (!isObject(value.list) || !validRequest(value.list.request)) return 'portal.sourceForm.apiJsonListRequired';
  if (!isObject(value.detail) || !validRequest(value.detail.request)) return 'portal.sourceForm.apiJsonDetailRequired';
  const paths = value.content_paths;
  if (!Array.isArray(paths) || paths.length === 0 || paths.length > 10 || paths.some(path => typeof path !== 'string' || !path.trim())) return 'portal.sourceForm.apiJsonContentPaths';
  const attachments = isObject(value.attachments) ? value.attachments : {};
  const lookup = isObject(attachments.lookup) ? attachments.lookup.request : undefined;
  if ([value.list.request, value.detail.request, attachments.metadata, attachments.download, lookup].some(request => requestHasSecretName(request))) return 'portal.sourceForm.apiJsonSecretName';
  return attachmentsProblem(value);
}

/** Content paths typed as a comma- or line-separated list. */
export function splitPaths(text: string): string[] {
  return text.split(/[,\n]/).map(path => path.trim()).filter(Boolean);
}

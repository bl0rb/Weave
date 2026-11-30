// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import type { ApiPreset } from '@/lib/imports';
import { ApiSetupDialog } from './api-setup-dialog';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ user: { role: 'admin' } }) }));
const api = vi.mocked(apiJson);

const sabio: ApiPreset = {
  id: 'serviceware_knowledge', label: 'Serviceware Knowledge (sabio)', description: 'Wissensdatenbank von Serviceware',
  docs_url: 'https://github.com/Serviceware/knowledge-api-client-examples', base_url_hint: 'https://<host>/sabio-web/services',
  auth_types: ['api_key', 'token_login', 'oauth2_client', 'bearer'], default_auth_type: 'api_key',
  connection: {
    preset: 'serviceware_knowledge',
    api_key: { location: 'header', name: 'sabio-auth-token', prefix: '' },
    token_login: { request: { method: 'POST', path: '/authentication/credentials', query: {}, body: { login: '{username}', key: '{password}' }, headers: {} }, token_path: 'data.key', header_name: 'sabio-auth-token', header_prefix: '' },
    oauth2: null,
    test_request: { method: 'POST', path: '/text/search', query: {}, body: { query: '*', start: 0, limit: 1, fields: ['id'] }, headers: {} },
  },
  endpoint: {
    list: { request: { method: 'POST', path: '/text/search' } },
    detail: { request: { method: 'GET', path: '/text/{id}' } },
    content_paths: ['fragments[*].content'],
  },
};

// The backend always lists its generic preset next to the named ones.
const generic: ApiPreset = {
  id: 'generic', label: 'Benutzerdefinierte REST-API', description: 'Beliebige REST/JSON-Schnittstelle', docs_url: null, base_url_hint: 'https://<host>/api',
  auth_types: ['none', 'api_key', 'bearer', 'http_basic', 'token_login', 'oauth2_client'], default_auth_type: 'api_key',
  connection: { preset: 'generic', api_key: { location: 'header', name: 'X-API-Key', prefix: '' }, token_login: null, oauth2: null, test_request: null },
  endpoint: { list: { request: { method: 'GET', path: '/items' } }, detail: { request: { method: 'GET', path: '/items/{id}' } }, content_paths: ['content'] },
};

beforeEach(() => {
  api.mockReset();
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/api-presets') return [sabio, generic];
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return { id: 'kb', name: 'Serviceware Knowledge (sabio)', kind: 'api', base_url: 'https://kb.example.com/sabio-web/services', server_kind: '', auth_type: 'api_key', has_credential: true };
    if (path === '/api/v1/import/sources/kb/test') return { ok: true, detail: 'OK', server_kind: 'api' };
    return {};
  });
});
afterEach(cleanup);

async function choosePreset() {
  await screen.findByRole('option', { name: 'Serviceware Knowledge (sabio)' });
  fireEvent.change(screen.getByRole('combobox', { name: /Vorlage/ }), { target: { value: 'serviceware_knowledge' } });
}

it('fills name, auth choices and connection config from a preset and sends the key only as the credential', async () => {
  const onCreated = vi.fn();
  const { container } = render(<ApiSetupDialog onClose={() => {}} onCreated={onCreated} />);
  const nameInput = screen.getByRole('textbox', { name: 'Name' }) as HTMLInputElement;
  expect(nameInput.value).toBe('API');
  await choosePreset();
  expect(nameInput.value).toBe('Serviceware Knowledge (sabio)');
  // Back to "Benutzerdefiniert" and again: the untouched name follows the preset each time.
  fireEvent.change(screen.getByRole('combobox', { name: /Vorlage/ }), { target: { value: 'generic' } });
  expect(nameInput.value).toBe('API');
  await choosePreset();
  expect(nameInput.value).toBe('Serviceware Knowledge (sabio)');
  const baseUrl = screen.getByRole('textbox', { name: /^Basis-URL/ }) as HTMLInputElement;
  expect(baseUrl.placeholder).toBe('https://<host>/sabio-web/services');
  // Only the preset's auth types are offered, its default is preselected.
  expect(screen.getByRole('button', { name: /^API-Schlüssel/ }).getAttribute('aria-pressed')).toBe('true');
  expect(screen.getByRole('button', { name: /^Login mit Token/ })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /^Ohne Zugangsdaten/ })).toBeNull();
  expect(screen.queryByRole('button', { name: /^Benutzername \+ Passwort/ })).toBeNull();
  expect(screen.getByDisplayValue('sabio-auth-token')).toBeTruthy();
  expect(screen.getByDisplayValue('/text/search')).toBeTruthy();

  fireEvent.change(baseUrl, { target: { value: 'https://kb.example.com/sabio-web/services' } });
  const key = container.querySelector('input[type="password"]') as HTMLInputElement;
  expect(key.autocomplete).toBe('new-password');
  expect(key.hasAttribute('data-1p-ignore')).toBe(true);
  fireEvent.change(key, { target: { value: 's3cr3t-key' } });
  const json = screen.getByLabelText(/Verbindungskonfiguration/) as HTMLTextAreaElement;
  expect(json.value).not.toContain('s3cr3t-key');
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));

  await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
  const create = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST');
  const body = JSON.parse(create?.[1]?.body as string);
  expect(body).toEqual({
    name: 'Serviceware Knowledge (sabio)', kind: 'api', base_url: 'https://kb.example.com/sabio-web/services', auth_type: 'api_key',
    auth_username: '', credential: 's3cr3t-key', allow_private_target: false,
    api_config: { preset: 'serviceware_knowledge', api_key: sabio.connection.api_key, token_login: null, oauth2: null, test_request: sabio.connection.test_request },
  });
  expect(JSON.stringify(body.api_config)).not.toContain('s3cr3t-key');
  expect(api.mock.calls.some(([path]) => path === '/api/v1/import/sources/kb/test')).toBe(true);
  expect(onCreated.mock.calls[0][0]).toMatchObject({ id: 'kb', server_kind: 'api' });
});

it('keeps the username for a token login and refuses a configuration that repeats the password', async () => {
  const { container } = render(<ApiSetupDialog onClose={() => {}} onCreated={() => {}} />);
  await choosePreset();
  fireEvent.click(screen.getByRole('button', { name: /^Login mit Token/ }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Basis-URL/ }), { target: { value: 'https://kb.example.com/sabio-web/services' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Benutzername' }), { target: { value: 'importer' } });
  fireEvent.change(container.querySelector('input[type="password"]')!, { target: { value: 'geheim-123' } });
  const json = screen.getByLabelText(/Verbindungskonfiguration/) as HTMLTextAreaElement;
  const config = JSON.parse(json.value);
  expect(config.token_login.request.body).toEqual({ login: '{username}', key: '{password}' });
  expect(config.api_key).toBeNull();
  config.token_login.request.body.key = 'geheim-123';
  fireEvent.change(json, { target: { value: JSON.stringify(config) } });
  fireEvent.blur(json);
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await screen.findByText(/Die Konfiguration enthält die Zugangsdaten/);
  expect(api.mock.calls.some(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST')).toBe(false);

  // With the placeholder back the connection is created with the username kept.
  config.token_login.request.body.key = '{password}';
  fireEvent.change(json, { target: { value: JSON.stringify(config) } });
  fireEvent.blur(json);
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await waitFor(() => expect(api.mock.calls.some(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST')).toBe(true));
  const create = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST');
  const body = JSON.parse(create?.[1]?.body as string);
  expect(body).toMatchObject({ auth_type: 'token_login', auth_username: 'importer', credential: 'geheim-123' });
  expect(body.api_config.token_login.request.body).toEqual({ login: '{username}', key: '{password}' });
  expect(JSON.stringify(body.api_config)).not.toContain('geheim-123');
});

it('offers every API auth type for a custom connection and flags invalid JSON inline', async () => {
  render(<ApiSetupDialog onClose={() => {}} onCreated={() => {}} />);
  await screen.findByRole('option', { name: 'Serviceware Knowledge (sabio)' });
  expect((screen.getByRole('combobox', { name: /Vorlage/ }) as HTMLSelectElement).value).toBe('generic');
  for (const name of [/^Ohne Zugangsdaten/, /^Benutzername \+ Passwort/, /^Bearer-Token/, /^API-Schlüssel/, /^Login mit Token/, /^OAuth2/]) {
    expect(screen.getByRole('button', { name })).toBeTruthy();
  }
  const json = screen.getByLabelText(/Verbindungskonfiguration/) as HTMLTextAreaElement;
  fireEvent.change(json, { target: { value: '{"api_key":' } });
  fireEvent.blur(json);
  await screen.findByText(/Kein gültiges JSON/);
  // jsdom would stop at the empty required fields; the JSON check must hold on its own.
  fireEvent.submit(screen.getByRole('button', { name: 'Verbindung hinzufügen' }).closest('form')!);
  await screen.findByText('Bitte zuerst die JSON-Konfiguration korrigieren.');
  expect(api.mock.calls.some(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST')).toBe(false);
});

it('moves the login body into the query when the token login switches to GET, so the create passes the no-body-on-GET rule', async () => {
  const { container } = render(<ApiSetupDialog onClose={() => {}} onCreated={() => {}} />);
  await choosePreset();
  fireEvent.click(screen.getByRole('button', { name: /^Login mit Token/ }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Basis-URL/ }), { target: { value: 'https://kb.example.com/sabio-web/services' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Benutzername' }), { target: { value: 'importer' } });
  fireEvent.change(container.querySelector('input[type="password"]')!, { target: { value: 'geheim-123' } });
  const method = screen.getByRole('combobox', { name: /^Methode/ });
  fireEvent.change(method, { target: { value: 'GET' } });
  const json = screen.getByLabelText(/Verbindungskonfiguration/) as HTMLTextAreaElement;
  expect(JSON.parse(json.value).token_login.request).toMatchObject({ method: 'GET', query: { login: '{username}', key: '{password}' }, body: null });
  // Back to POST keeps the query as it is (no body is invented).
  fireEvent.change(method, { target: { value: 'POST' } });
  expect(JSON.parse(json.value).token_login.request).toMatchObject({ method: 'POST', query: { login: '{username}', key: '{password}' }, body: null });
  fireEvent.change(method, { target: { value: 'GET' } });

  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await waitFor(() => expect(api.mock.calls.some(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST')).toBe(true));
  const create = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST');
  const request = JSON.parse(create?.[1]?.body as string).api_config.token_login.request;
  // Backend ApiRequest._check_body: "a GET request cannot have a body".
  expect(request.method).toBe('GET');
  expect(request.body ?? null).toBeNull();
  expect(request.query).toEqual({ login: '{username}', key: '{password}' });
});

it('replaces the config with the edited JSON, so a removed key stays removed', async () => {
  const { container } = render(<ApiSetupDialog onClose={() => {}} onCreated={() => {}} />);
  await choosePreset();
  const json = screen.getByLabelText(/Verbindungskonfiguration/) as HTMLTextAreaElement;
  const config = JSON.parse(json.value);
  expect(config.test_request).toEqual(sabio.connection.test_request);
  delete config.test_request;
  fireEvent.change(json, { target: { value: JSON.stringify(config) } });
  fireEvent.blur(json);
  // Regression: the old merge ({...current, ...parsed}) silently restored test_request.
  expect(JSON.parse(json.value).test_request).toBeNull();
  expect((screen.getByRole('textbox', { name: /^Pfad für den Verbindungstest/ }) as HTMLInputElement).value).toBe('');
  // The other auth types' preset details (shown as null in the box) survive for switching over.
  fireEvent.click(screen.getByRole('button', { name: /^Login mit Token/ }));
  expect(JSON.parse(json.value).token_login).toEqual(sabio.connection.token_login);
  fireEvent.click(screen.getByRole('button', { name: /^API-Schlüssel/ }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Basis-URL/ }), { target: { value: 'https://kb.example.com/sabio-web/services' } });
  fireEvent.change(container.querySelector('input[type="password"]')!, { target: { value: 's3cr3t-key' } });
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await waitFor(() => expect(api.mock.calls.some(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST')).toBe(true));
  const create = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST');
  expect(JSON.parse(create?.[1]?.body as string).api_config).toEqual({
    preset: 'serviceware_knowledge', api_key: sabio.connection.api_key, token_login: null, oauth2: null, test_request: null,
  });
});

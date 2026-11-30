'use client';

import { useEffect, useState } from 'react';
import { LoaderCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { ErrorNotice, errorMessage, Field, inputClass, Modal } from '@/components/admin/admin-shared';
import {
  API_AUTH_TYPES,
  DEFAULT_API_KEY_AUTH,
  DEFAULT_OAUTH2_AUTH,
  DEFAULT_TOKEN_LOGIN_AUTH,
  GENERIC_PRESET_ID,
  cloneJson,
  connectionConfigFor,
  loadApiPresets,
} from '@/lib/api-sources';
import type { ApiConnectionConfig, ApiHttpMethod, ApiPreset, ImportAuthType, ImportSource } from '@/lib/imports';
import { useImportSourceTest } from '@/lib/use-import-source-test';
import type { MessageKey } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';

const AUTH_LABEL: Partial<Record<ImportAuthType, { title: MessageKey; hint: MessageKey }>> = {
  none: { title: 'portal.connections.website.authNoneTitle', hint: 'portal.connections.api.authNoneHint' },
  http_basic: { title: 'portal.connections.website.authBasicTitle', hint: 'portal.connections.website.authBasicHint' },
  bearer: { title: 'portal.connections.website.authBearerTitle', hint: 'portal.connections.website.authBearerHint' },
  api_key: { title: 'portal.connections.api.authApiKeyTitle', hint: 'portal.connections.api.authApiKeyHint' },
  token_login: { title: 'portal.connections.api.authTokenLoginTitle', hint: 'portal.connections.api.authTokenLoginHint' },
  oauth2_client: { title: 'portal.connections.api.authOauthTitle', hint: 'portal.connections.api.authOauthHint' },
};

// The username field carries the login name (basic, token login) or the OAuth client id.
const NEEDS_USERNAME: ImportAuthType[] = ['http_basic', 'token_login', 'oauth2_client'];

/**
 * REST/JSON API connection setup (POST /api/v1/import/sources with kind
 * 'api'). A preset from GET /api-presets fills the auth choices and the
 * non-secret connection details (api_config); "Benutzerdefiniert" starts
 * from scratch. The secret (key, password, token, client secret) is only
 * ever sent as the write-only credential, never inside api_config. Only
 * admins may release an internal (private-network) target. The new
 * connection is tested right away, same as the website dialog.
 */
export function ApiSetupDialog({ onClose, onCreated, initialBaseUrl = '', initialName = '' }: {
  onClose: () => void; onCreated: (source: ImportSource) => void | Promise<void>; initialBaseUrl?: string; initialName?: string;
}) {
  const { t } = useI18n();
  const { user } = useAuth();
  const isAdmin = user?.role === 'admin';
  const [presets, setPresets] = useState<ApiPreset[]>([]);
  const [presetError, setPresetError] = useState<string | null>(null);
  const [presetId, setPresetId] = useState(GENERIC_PRESET_ID);
  const [name, setName] = useState(initialName || 'API');
  const [baseUrl, setBaseUrl] = useState(initialBaseUrl);
  const [authType, setAuthType] = useState<ImportAuthType>('api_key');
  const [config, setConfig] = useState<ApiConnectionConfig>({});
  const [username, setUsername] = useState('');
  const [credential, setCredential] = useState('');
  const [allowPrivate, setAllowPrivate] = useState(false);
  // null: the JSON box shows the current config; otherwise the text being edited.
  const [jsonDraft, setJsonDraft] = useState<string | null>(null);
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<ImportSource | null>(null);
  const { test, testingId, cooldownSecondsFor } = useImportSourceTest();
  const testing = testingId !== null;
  const cooldownSeconds = created ? cooldownSecondsFor(created.id) : 0;

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const items = await loadApiPresets();
        if (!cancelled) setPresets(items);
      } catch (err) {
        if (!cancelled) setPresetError(errorMessage(err));
      }
    })();
    return () => { cancelled = true; };
  }, []);

  const preset = presets.find(entry => entry.id === presetId);
  const choosablePresets = presets.filter(entry => entry.id !== GENERIC_PRESET_ID);
  const authTypes = preset?.auth_types.filter(type => API_AUTH_TYPES.includes(type)) ?? API_AUTH_TYPES;
  const effectiveConfig = connectionConfigFor(config, authType, presetId === GENERIC_PRESET_ID ? null : presetId);
  const apiKey = effectiveConfig.api_key ?? DEFAULT_API_KEY_AUTH;
  const tokenLogin = effectiveConfig.token_login ?? DEFAULT_TOKEN_LOGIN_AUTH;
  const oauth2 = effectiveConfig.oauth2 ?? DEFAULT_OAUTH2_AUTH;

  const updateConfig = (next: ApiConnectionConfig) => { setConfig(next); setJsonDraft(null); setJsonError(null); };

  const selectPreset = (id: string) => {
    const next = presets.find(entry => entry.id === id);
    const defaultName = initialName || 'API';
    // The name is still a default (the generic one or the previous preset's label): follow the preset.
    if (!name.trim() || name.trim() === defaultName || name.trim() === preset?.label) setName(id === GENERIC_PRESET_ID || !next ? defaultName : next.label);
    setPresetId(id);
    const allowed = next?.auth_types.filter(type => API_AUTH_TYPES.includes(type)) ?? API_AUTH_TYPES;
    setAuthType(next && allowed.includes(next.default_auth_type) ? next.default_auth_type : allowed[0] ?? 'none');
    setCredential('');
    updateConfig(next ? cloneJson(next.connection) : {});
  };

  /** A GET login cannot carry a body (backend rule): its string entries move into the query. */
  const selectLoginMethod = (method: ApiHttpMethod) => {
    const { request } = tokenLogin;
    if (method === 'GET' && request.body != null) {
      const fromBody = typeof request.body === 'object' && !Array.isArray(request.body)
        ? Object.fromEntries(Object.entries(request.body).filter((entry): entry is [string, string] => typeof entry[1] === 'string'))
        : {};
      updateConfig({ ...config, token_login: { ...tokenLogin, request: { ...request, method, query: { ...(request.query ?? {}), ...fromBody }, body: null } } });
      return;
    }
    updateConfig({ ...config, token_login: { ...tokenLogin, request: { ...request, method } } });
  };

  const selectAuthType = (next: ImportAuthType) => {
    if (next !== authType) setCredential('');
    setAuthType(next);
    setJsonDraft(null);
    setJsonError(null);
  };

  /** Applies the edited JSON (on blur): it replaces the config, so a removed key is gone. Only the
   * details of the other auth types, which the box shows as null, are kept for switching back. */
  const applyJson = () => {
    if (jsonDraft === null) return;
    try {
      const parsed: unknown = JSON.parse(jsonDraft);
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) throw new Error(t('portal.connections.api.jsonNotObject'));
      setConfig(current => ({
        ...(parsed as ApiConnectionConfig),
        ...(authType === 'api_key' ? {} : { api_key: current.api_key }),
        ...(authType === 'token_login' ? {} : { token_login: current.token_login }),
        ...(authType === 'oauth2_client' ? {} : { oauth2: current.oauth2 }),
      }));
      setJsonDraft(null);
      setJsonError(null);
    } catch (err) {
      setJsonError(err instanceof SyntaxError ? t('portal.connections.api.jsonInvalid', { detail: err.message }) : errorMessage(err));
    }
  };

  async function testCreated(source: ImportSource) {
    setError(null);
    const outcome = await test(source.id);
    if (outcome.kind === 'result' && outcome.result.ok) {
      await onCreated({ ...source, server_kind: outcome.result.server_kind ?? source.server_kind, last_validated_at: new Date().toISOString() });
      return;
    }
    if (outcome.kind === 'result') setError(`${t('portal.connections.confluence.testFailed')}${outcome.result.detail ? `: ${outcome.result.detail}` : ''}`);
    else setError(outcome.rateLimited ? errorMessage(outcome.error) : `${t('portal.connections.confluence.testFailed')}: ${errorMessage(outcome.error)}`);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (jsonDraft !== null || jsonError) { setError(t('portal.connections.api.jsonFixFirst')); return; }
    const secret = authType === 'none' ? '' : credential.trim();
    // The secret belongs in the encrypted credential only -- refuse a config that repeats it.
    if (secret.length >= 4 && JSON.stringify(effectiveConfig).includes(secret)) { setError(t('portal.connections.api.secretInConfig')); return; }
    setBusy(true);
    setError(null);
    try {
      const source = await apiJson<ImportSource>('/api/v1/import/sources', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name.trim(), kind: 'api', base_url: baseUrl.trim(), auth_type: authType,
          auth_username: NEEDS_USERNAME.includes(authType) ? username.trim() : '',
          credential: secret,
          allow_private_target: isAdmin && allowPrivate,
          api_config: effectiveConfig,
        }),
      });
      setCreated(source);
      setBusy(false);
      await testCreated(source);
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  }

  const authOption = (value: ImportAuthType) => (
    <button key={value} type="button" aria-pressed={authType === value} onClick={() => selectAuthType(value)}
      className={`rounded-xl border p-3 text-left ${authType === value ? 'border-emerald-300 bg-emerald-50' : 'border-slate-200 bg-white'}`}>
      <p className="text-sm font-semibold text-slate-950">{AUTH_LABEL[value] ? t(AUTH_LABEL[value].title) : value}</p>
      {AUTH_LABEL[value] && <p className="mt-1 text-xs text-slate-600">{t(AUTH_LABEL[value].hint)}</p>}
    </button>
  );
  const credentialInput = (label: string, placeholder?: string) => (
    <Field label={label} hint={t('portal.connections.confluence.credentialHint')}>
      <input value={credential} onChange={(e) => setCredential(e.target.value)} type="password" className={inputClass} required placeholder={placeholder} autoComplete="new-password" data-1p-ignore data-lpignore="true" />
    </Field>
  );
  const usernameInput = (label: string) => (
    <Field label={label}>
      <input value={username} onChange={(e) => setUsername(e.target.value)} className={inputClass} required autoComplete="off" data-1p-ignore data-lpignore="true" />
    </Field>
  );

  return (
    <Modal title={t('portal.connections.api.modalTitle')} onClose={created ? () => void onCreated(created) : onClose}>
      <form onSubmit={submit} className="space-y-4">
        <fieldset disabled={created !== null} className="min-w-0 space-y-4 border-0 p-0">
          <Field label={t('portal.connections.api.presetLabel')} hint={preset?.description ?? t('portal.connections.api.presetCustomHint')}>
            <select value={presetId} onChange={(e) => selectPreset(e.target.value)} className={inputClass}>
              {choosablePresets.map(entry => <option key={entry.id} value={entry.id}>{entry.label}</option>)}
              <option value={GENERIC_PRESET_ID}>{t('portal.connections.api.presetCustom')}</option>
            </select>
          </Field>
          {presetError && <p className="text-xs text-amber-800">{t('portal.connections.api.presetsFailed', { detail: presetError })}</p>}
          {preset?.docs_url && <p className="text-xs text-slate-600"><a className="font-medium text-emerald-700 hover:text-emerald-800" href={preset.docs_url} target="_blank" rel="noopener noreferrer">{t('portal.connections.api.docsLink')}</a></p>}
          <Field label={t('portal.connections.confluence.nameLabel')}>
            <input value={name} onChange={(e) => setName(e.target.value)} className={inputClass} required autoFocus />
          </Field>
          <Field label={t('portal.connections.confluence.baseUrlLabel')} hint={t('portal.connections.api.baseUrlHint')}>
            <input type="url" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} className={inputClass} required placeholder={preset?.base_url_hint || 'https://api.example.com/v1'} />
          </Field>
          <div>
            <p className="text-sm font-medium text-slate-700">{t('portal.connections.confluence.authenticationLabel')}</p>
            <div className="mt-1 grid gap-3 sm:grid-cols-3">{authTypes.map(authOption)}</div>
          </div>
          {authType === 'http_basic' && <>
            {usernameInput(t('portal.connections.website.usernameLabel'))}
            {credentialInput(t('portal.connections.website.passwordLabel'))}
          </>}
          {authType === 'bearer' && credentialInput(t('portal.connections.website.tokenLabel'))}
          {authType === 'api_key' && <>
            <div className="grid gap-3 sm:grid-cols-3">
              <Field label={t('portal.connections.api.apiKeyLocationLabel')}>
                <select value={apiKey.location} onChange={(e) => updateConfig({ ...config, api_key: { ...apiKey, location: e.target.value as 'header' | 'query' } })} className={inputClass}>
                  <option value="header">{t('portal.connections.api.apiKeyLocationHeader')}</option>
                  <option value="query">{t('portal.connections.api.apiKeyLocationQuery')}</option>
                </select>
              </Field>
              <Field label={apiKey.location === 'query' ? t('portal.connections.api.apiKeyParamLabel') : t('portal.connections.api.apiKeyHeaderLabel')}>
                <input value={apiKey.name} onChange={(e) => updateConfig({ ...config, api_key: { ...apiKey, name: e.target.value } })} className={inputClass} required autoComplete="off" />
              </Field>
              <Field label={t('portal.connections.api.apiKeyPrefixLabel')}>
                <input value={apiKey.prefix ?? ''} onChange={(e) => updateConfig({ ...config, api_key: { ...apiKey, prefix: e.target.value } })} className={inputClass} autoComplete="off" placeholder={t('portal.connections.api.apiKeyPrefixPlaceholder')} />
              </Field>
            </div>
            {credentialInput(t('portal.connections.api.apiKeyLabel'))}
          </>}
          {authType === 'token_login' && <>
            {usernameInput(t('portal.connections.website.usernameLabel'))}
            {credentialInput(t('portal.connections.website.passwordLabel'))}
            <details className="rounded-xl border border-slate-200 px-3 py-2">
              <summary className="cursor-pointer text-sm font-medium text-slate-700">{t('portal.connections.api.loginAdvanced')}</summary>
              <div className="mt-3 space-y-3">
                <div className="grid gap-3 sm:grid-cols-[110px_1fr]">
                  <Field label={t('portal.connections.api.methodLabel')}>
                    <select value={tokenLogin.request.method} onChange={(e) => selectLoginMethod(e.target.value as ApiHttpMethod)} className={inputClass}>
                      <option value="POST">POST</option><option value="GET">GET</option>
                    </select>
                  </Field>
                  <Field label={t('portal.connections.api.loginPathLabel')}>
                    <input value={tokenLogin.request.path} onChange={(e) => updateConfig({ ...config, token_login: { ...tokenLogin, request: { ...tokenLogin.request, path: e.target.value } } })} className={inputClass} required autoComplete="off" />
                  </Field>
                </div>
                <div className="grid gap-3 sm:grid-cols-3">
                  <Field label={t('portal.connections.api.tokenPathLabel')}>
                    <input value={tokenLogin.token_path} onChange={(e) => updateConfig({ ...config, token_login: { ...tokenLogin, token_path: e.target.value } })} className={inputClass} required autoComplete="off" />
                  </Field>
                  <Field label={t('portal.connections.api.tokenHeaderLabel')}>
                    <input value={tokenLogin.header_name ?? ''} onChange={(e) => updateConfig({ ...config, token_login: { ...tokenLogin, header_name: e.target.value } })} className={inputClass} autoComplete="off" />
                  </Field>
                  <Field label={t('portal.connections.api.tokenPrefixLabel')}>
                    <input value={tokenLogin.header_prefix ?? ''} onChange={(e) => updateConfig({ ...config, token_login: { ...tokenLogin, header_prefix: e.target.value } })} className={inputClass} autoComplete="off" />
                  </Field>
                </div>
                <p className="text-xs text-slate-500">{t('portal.connections.api.loginBodyHint')}</p>
              </div>
            </details>
          </>}
          {authType === 'oauth2_client' && <>
            <div className="grid gap-3 sm:grid-cols-[2fr_1fr]">
              <Field label={t('portal.connections.api.oauthTokenUrlLabel')} hint={t('portal.connections.api.oauthTokenUrlHint')}>
                <input type="url" value={oauth2.token_url} onChange={(e) => updateConfig({ ...config, oauth2: { ...oauth2, token_url: e.target.value } })} className={inputClass} required placeholder="https://login.example.com/realms/x/protocol/openid-connect/token" />
              </Field>
              <Field label={t('portal.connections.api.oauthScopeLabel')}>
                <input value={oauth2.scope ?? ''} onChange={(e) => updateConfig({ ...config, oauth2: { ...oauth2, scope: e.target.value.trim() ? e.target.value : null } })} className={inputClass} autoComplete="off" />
              </Field>
            </div>
            {usernameInput(t('portal.connections.api.oauthClientIdLabel'))}
            {credentialInput(t('portal.connections.api.oauthClientSecretLabel'))}
          </>}
          <Field label={t('portal.connections.api.testPathLabel')} hint={t('portal.connections.api.testPathHint')}>
            <input value={effectiveConfig.test_request?.path ?? ''} placeholder="/"
              onChange={(e) => updateConfig({ ...config, test_request: e.target.value.trim() ? { ...(config.test_request ?? { method: 'GET' }), path: e.target.value } : null })}
              className={inputClass} autoComplete="off" />
          </Field>
          <details className="rounded-xl border border-slate-200 px-3 py-2">
            <summary className="cursor-pointer text-sm font-medium text-slate-700">{t('portal.connections.api.advancedJson')}</summary>
            <div className="mt-3">
              <Field label={t('portal.connections.api.advancedJsonLabel')} error={jsonError} hint={t('portal.connections.api.advancedJsonHint')}>
                <textarea value={jsonDraft ?? JSON.stringify(effectiveConfig, null, 2)} onChange={(e) => setJsonDraft(e.target.value)} onBlur={applyJson}
                  rows={12} spellCheck={false} className={`${inputClass} font-mono text-xs`} aria-invalid={jsonError ? true : undefined} />
              </Field>
            </div>
          </details>
          <p className="text-xs text-amber-800">{t('portal.connections.api.noSecretsInConfig')}</p>
          <label className="flex items-start gap-2 text-sm text-slate-700">
            <input type="checkbox" className="mt-1" checked={allowPrivate} disabled={!isAdmin} onChange={(e) => setAllowPrivate(e.target.checked)} />
            <span>{t('portal.connections.website.privateTargetLabel')}<span className="block text-xs text-slate-500">{isAdmin ? t('portal.connections.website.privateTargetHint') : t('portal.connections.website.privateTargetAdminOnly')}</span></span>
          </label>
        </fieldset>
        <ErrorNotice message={error} />
        {testing && (
          <p role="status" className="flex items-center gap-2 text-sm text-slate-600"><LoaderCircle className="h-4 w-4 animate-spin" />{t('portal.connections.confluence.testing')}</p>
        )}
        {created ? (
          <div className="flex justify-end gap-2 pt-1">
            <Button type="button" variant="outline" size="sm" onClick={() => void onCreated(created)} disabled={testing}>{t('portal.connections.confluence.keepUntested')}</Button>
            <Button type="button" size="sm" onClick={() => void testCreated(created)} disabled={testing || cooldownSeconds > 0}>
              {testing && <LoaderCircle className="h-4 w-4 animate-spin" />}
              {cooldownSeconds > 0 ? t('portal.connections.confluence.testWithCooldown', { seconds: cooldownSeconds }) : t('portal.connections.confluence.test')}
            </Button>
          </div>
        ) : (
          <div className="flex justify-end gap-2 pt-1">
            <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={busy}>{t('portal.connections.confluence.cancel')}</Button>
            <Button type="submit" size="sm" disabled={busy}>{busy && <LoaderCircle className="h-4 w-4 animate-spin" />}{t('portal.connections.website.add')}</Button>
          </div>
        )}
      </form>
    </Modal>
  );
}

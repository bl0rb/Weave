'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Copy, KeyRound, Plus, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { PortalPage } from '@/components/portal/shared';
import {
  ApiError,
  apiJson,
  type ApiTokenCreateResponse,
  type ApiTokenListResponse,
  type ApiTokenSummary,
} from '@/lib/api';
import {
  apiSend,
  ConfirmDialog,
  ErrorNotice,
  errorMessage,
  Field,
  inputClass,
  LoadingState,
  SectionCard,
  Toggle,
} from '@/components/admin/admin-shared';
import { useI18n } from '@/i18n/provider';
import { useAuth } from '@/lib/auth-context';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

const TOKENS_PATH = '/api/v1/auth/tokens';

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleString(INTL_LOCALE[activeLocale()]) : '—';
}

/** Personal preferences stored on the account (PATCH /api/v1/auth/me). */
function PreferencesCard() {
  const { t } = useI18n();
  const { user, refresh } = useAuth();
  // Optimistic value while a save is in flight; null = show the account's value.
  const [pending, setPending] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);
  const enabled = pending ?? Boolean(user?.advanced_options_enabled);

  const setAdvanced = async (next: boolean) => {
    setPending(next);
    setError(null);
    try {
      await apiJson('/api/v1/auth/me', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ advanced_options_enabled: next }),
      });
      // Profile selectors read the flag from the auth context.
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setPending(null);
    }
  };

  return (
    <SectionCard title={t('portal.settingsPage.preferencesTitle')} description={t('portal.settingsPage.preferencesDescription')}>
      <ErrorNotice message={error} />
      <Toggle
        checked={enabled}
        disabled={!user || pending !== null}
        onChange={(next) => void setAdvanced(next)}
        label={t('portal.settingsPage.advancedOptionsLabel')}
      />
      <p className="mt-2 text-xs text-[var(--muted)]">{t('portal.settingsPage.advancedOptionsHint')}</p>
    </SectionCard>
  );
}

export default function SettingsPage() {
  const { t } = useI18n();
  const nameRef = useRef<HTMLInputElement>(null);
  const [tokens, setTokens] = useState<ApiTokenSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [name, setName] = useState('');
  const [expiresInDays, setExpiresInDays] = useState('');
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [createdToken, setCreatedToken] = useState<ApiTokenCreateResponse | null>(null);
  const [copied, setCopied] = useState(false);

  const [revoking, setRevoking] = useState<ApiTokenSummary | null>(null);

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiJson<ApiTokenListResponse>(TOKENS_PATH);
      setTokens(data.items);
      setUnavailable(false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setLoading(false);
    }
  };

  // Initial load only — mirrors useAdminList's mount effect (admin-shared.tsx):
  // `load` above is for post-mutation refreshes triggered from event
  // handlers, not called here directly, since `loading` already starts
  // `true` and the effect body's first statement must be the `await` (not a
  // synchronous setState) for react-hooks/set-state-in-effect.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await apiJson<ApiTokenListResponse>(TOKENS_PATH);
        if (cancelled) return;
        setTokens(data.items);
        setUnavailable(false);
        setError(null);
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setUnavailable(true);
        } else {
          setError(errorMessage(err));
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const createToken = async (event: React.FormEvent) => {
    event.preventDefault();
    setCreating(true);
    setCreateError(null);
    try {
      const days = expiresInDays.trim();
      const body: { name: string; expires_in_days?: number } = { name: name.trim() };
      if (days) {
        body.expires_in_days = Number(days);
      }
      const created = await apiJson<ApiTokenCreateResponse>(TOKENS_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      setCreatedToken(created);
      setCopied(false);
      setName('');
      setExpiresInDays('');
      await load();
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
      } else {
        setCreateError(errorMessage(err));
      }
    } finally {
      setCreating(false);
    }
  };

  const copyToken = async () => {
    if (!createdToken) return;
    try {
      await navigator.clipboard.writeText(createdToken.token);
      setCopied(true);
    } catch {
      // Clipboard API unavailable — the token stays visible/selectable.
    }
  };

  return (
    <PortalPage title={t('portal.settingsPage.title')} description={t('portal.settingsPage.subtitle')}>
        <PreferencesCard />
        <SectionCard
          title={t('portal.settingsPage.cardTitle')}
          description={t('portal.settingsPage.cardDescription')}
        >
          {unavailable ? (
            <p className="py-6 text-center text-sm text-slate-500">{t('portal.settingsPage.notAvailable')}</p>
          ) : (
            <>
              <ErrorNotice message={error} />

              <form
                onSubmit={createToken}
                className="mb-6 flex flex-wrap items-end gap-3 rounded-xl border border-slate-200 bg-slate-50 p-4"
              >
                <div className="w-full max-w-xs">
                  <Field label={t('portal.settingsPage.nameLabel')}>
                    <input
                      ref={nameRef}
                      value={name}
                      onChange={(event) => setName(event.target.value)}
                      className={inputClass}
                      placeholder={t('portal.settingsPage.namePlaceholder')}
                      required
                    />
                  </Field>
                </div>
                <div className="w-full max-w-[180px]">
                  {/* No `hint` here on purpose: Field renders it as a block below the
                      input, which — combined with items-end on the row — would push
                      this input off the baseline shared with the Name field and the
                      submit button. The "optional" cue lives in the placeholder instead. */}
                  <Field label={t('portal.settingsPage.expiresLabel')}>
                    <input
                      type="number"
                      min={1}
                      value={expiresInDays}
                      onChange={(event) => setExpiresInDays(event.target.value)}
                      className={inputClass}
                      placeholder={t('portal.settingsPage.expiresPlaceholder')}
                    />
                  </Field>
                </div>
                <Button type="submit" size="sm" disabled={creating}>
                  <Plus className="h-4 w-4" />
                  {creating ? t('portal.settingsPage.creating') : t('portal.settingsPage.createToken')}
                </Button>
              </form>
              <ErrorNotice message={createError} />

              {createdToken && (
                <div className="mb-6 rounded-xl border border-emerald-300 bg-emerald-50 p-4">
                  <p className="text-sm font-semibold text-emerald-900">{t('portal.settingsPage.tokenCreated', { name: createdToken.name })}</p>
                  <div className="mt-2 flex items-center gap-2">
                    <code className="flex-1 overflow-x-auto rounded-lg border border-emerald-200 bg-white px-3 py-2 text-xs text-slate-950">
                      {createdToken.token}
                    </code>
                    <Button type="button" size="sm" variant="outline" onClick={copyToken}>
                      {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
                      {copied ? t('portal.settingsPage.copied') : t('portal.settingsPage.copy')}
                    </Button>
                  </div>
                  <p className="mt-2 text-xs font-medium text-emerald-800">{t('portal.settingsPage.tokenShownOnce')}</p>
                </div>
              )}

              {loading ? (
                <LoadingState label={t('portal.settingsPage.loadingTokens')} />
              ) : tokens.length === 0 ? (
                <div className="flex flex-col items-center gap-3 py-10 text-center">
                  <KeyRound className="h-8 w-8 text-slate-300" />
                  <p className="text-sm text-slate-500">{t('portal.settingsPage.emptyBody')}</p>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      nameRef.current?.focus();
                      nameRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                    }}
                  >
                    <Plus className="h-4 w-4" />
                    {t('portal.settingsPage.createToken')}
                  </Button>
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full table-auto text-left text-xs sm:text-sm">
                    <thead className="text-slate-500">
                      <tr>
                        <th className="pb-2 pr-3 font-medium">{t('portal.settingsPage.colName')}</th>
                        <th className="pb-2 pr-3 font-medium">{t('portal.settingsPage.colToken')}</th>
                        <th className="hidden pb-2 pr-3 font-medium md:table-cell">{t('portal.settingsPage.colCreated')}</th>
                        <th className="hidden pb-2 pr-3 font-medium lg:table-cell">{t('portal.settingsPage.colLastUsed')}</th>
                        <th className="hidden pb-2 pr-3 font-medium sm:table-cell">{t('portal.settingsPage.colExpires')}</th>
                        <th className="pb-2 font-medium" />
                      </tr>
                    </thead>
                    <tbody>
                      {tokens.map((token) => (
                        <tr key={token.id} className="border-t border-slate-100">
                          <td className="py-3 pr-3 font-medium text-slate-950">{token.name}</td>
                          <td className="py-3 pr-3 font-mono text-xs text-slate-600">{token.token_prefix}…</td>
                          <td className="hidden py-3 pr-3 text-slate-700 md:table-cell">{formatDate(token.created_at)}</td>
                          <td className="hidden py-3 pr-3 text-slate-700 lg:table-cell">{formatDate(token.last_used_at)}</td>
                          <td className="hidden py-3 pr-3 text-slate-700 sm:table-cell">{formatDate(token.expires_at)}</td>
                          <td className="py-3">
                            <div className="flex justify-end">
                              <button
                                onClick={() => setRevoking(token)}
                                aria-label={t('portal.settingsPage.revokeAria', { name: token.name })}
                                title={t('portal.settingsPage.revoke')}
                                className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-red-50 hover:text-red-600"
                              >
                                <Trash2 className="h-4 w-4" />
                              </button>
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}
        </SectionCard>

        {revoking && (
          <ConfirmDialog
            title={t('portal.settingsPage.revokeDialogTitle')}
            body={
              <p>
                {t('portal.settingsPage.revokeDialogBodyPrefix')} <span className="font-semibold text-slate-950">{revoking.name}</span>{t('portal.settingsPage.revokeDialogBodySuffix')}
              </p>
            }
            confirmLabel={t('portal.settingsPage.revokeDialogTitle')}
            onClose={() => setRevoking(null)}
            onConfirm={async () => {
              await apiSend(`${TOKENS_PATH}/${revoking.id}`, { method: 'DELETE' });
              setRevoking(null);
              await load();
            }}
          />
        )}
    </PortalPage>
  );
}

'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { Cable, CircleCheck, CircleX, KeyRound, LoaderCircle, Pencil, PlugZap, Plus, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ApiError, apiJson } from '@/lib/api';
import {
  Badge,
  ErrorNotice,
  errorMessage,
  inputClass,
  LoadingState,
  SectionCard,
} from '@/components/admin/admin-shared';
import {
  TEST_COOLDOWN_FALLBACK_MS,
  sourceKind,
  type ImportSource,
  type ImportSourceListResponse,
  type ImportSourceTestResponse,
  type ImportSync,
  type ImportSyncListResponse,
} from '@/lib/imports';
import { useAuth } from '@/lib/auth-context';
import { testFailureDetail } from '@/lib/use-import-source-test';
import { useI18n } from '@/i18n/provider';
import { ConfluenceSetupDialog } from './confluence-setup-dialog';
import { ConfluenceSyncs } from './confluence-syncs';
import { DeleteConnectionDialog } from './delete-connection-dialog';
import { ReplaceCredentialDialog } from './replace-credential-dialog';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

export function ConfluenceConnectionsTab() {
  const { t } = useI18n();
  const [sources, setSources] = useState<ImportSource[]>([]);
  const [syncs, setSyncs] = useState<ImportSync[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  // 404 means the backend hasn't shipped this endpoint yet, not a real
  // failure (mirrors vl-connections-tab.tsx's `unavailable` state).
  const [unavailable, setUnavailable] = useState(false);

  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<ImportSource | null>(null);
  const [replacing, setReplacing] = useState<ImportSource | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, ImportSourceTestResponse>>({});
  // Deadline (Date.now() + window) per source id -- the server enforces the
  // cooldown per source, so tracked as a map rather than one global timer.
  const [testCooldowns, setTestCooldowns] = useState<Record<string, number>>({});
  const [nowTick, setNowTick] = useState(() => Date.now());

  // Reusable for post-mutation refreshes (create/delete). NOT called from the
  // mount effect below -- react-hooks/set-state-in-effect requires an
  // effect's own body stay await-first, so the mount fetch duplicates this
  // logic instead of calling `reload()` directly.
  const reload = useCallback(async () => {
    try {
      const [data, syncData] = await Promise.all([
        apiJson<ImportSourceListResponse>('/api/v1/import/sources', { cache: 'no-store' }),
        apiJson<ImportSyncListResponse>('/api/v1/import/syncs', { cache: 'no-store' }),
      ]);
      setSources(data.items.filter((source) => sourceKind(source) === 'confluence'));
      setSyncs(syncData.items);
      setListError(null);
      setUnavailable(false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
        setListError(null);
      } else {
        setListError(errorMessage(err));
        setUnavailable(false);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [data, syncData] = await Promise.all([
          apiJson<ImportSourceListResponse>('/api/v1/import/sources', { cache: 'no-store' }),
          apiJson<ImportSyncListResponse>('/api/v1/import/syncs', { cache: 'no-store' }),
        ]);
        if (cancelled) return;
        setSources(data.items.filter((source) => sourceKind(source) === 'confluence'));
        setSyncs(syncData.items);
        setListError(null);
        setUnavailable(false);
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setUnavailable(true);
          setListError(null);
        } else {
          setListError(errorMessage(err));
          setUnavailable(false);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Countdown ticker for the per-source test cooldowns; self-stops once every
  // deadline has passed.
  useEffect(() => {
    if (Object.keys(testCooldowns).length === 0) return;
    const timer = window.setInterval(() => {
      const now = Date.now();
      setNowTick(now);
      setTestCooldowns((current) => {
        const next: Record<string, number> = {};
        let changed = false;
        for (const [id, until] of Object.entries(current)) {
          if (until > now) next[id] = until;
          else changed = true;
        }
        return changed ? next : current;
      });
    }, 250);
    return () => window.clearInterval(timer);
  }, [testCooldowns]);

  const cooldownSecondsFor = (id: string): number => {
    const until = testCooldowns[id];
    if (until === undefined) return 0;
    return Math.max(0, Math.ceil((until - nowTick) / 1000));
  };

  const armTestCooldown = (id: string) => {
    setTestCooldowns((current) => ({ ...current, [id]: Date.now() + TEST_COOLDOWN_FALLBACK_MS }));
  };

  const testSource = async (source: ImportSource) => {
    setTestingId(source.id);
    setTestResults((prev) => {
      const next = { ...prev };
      delete next[source.id];
      return next;
    });
    try {
      const result = await apiJson<ImportSourceTestResponse>(`/api/v1/import/sources/${source.id}/test`, {
        method: 'POST',
      });
      setTestResults((prev) => ({ ...prev, [source.id]: result }));
      armTestCooldown(source.id);
      if (result.ok && result.server_kind) {
        setSources((current) =>
          current.map((entry) =>
            entry.id === source.id
              ? { ...entry, server_kind: result.server_kind ?? entry.server_kind, last_validated_at: new Date().toISOString() }
              : entry,
          ),
        );
      }
    } catch (err) {
      // A 429 here is itself the per-source cooldown, not a fresh failure --
      // still arm the client-side timer so the button re-enables in step
      // with the server (matches imports/new/page.tsx's testConnection).
      if (err instanceof ApiError && err.status === 429) {
        armTestCooldown(source.id);
      }
      setTestResults((prev) => ({ ...prev, [source.id]: { ok: false, detail: errorMessage(err), server_kind: null } }));
    } finally {
      setTestingId(null);
    }
  };

  const startRename = (source: ImportSource) => {
    setRenamingId(source.id);
    setRenameValue(source.name);
    setActionError(null);
  };

  const saveRename = async (source: ImportSource) => {
    const name = renameValue.trim();
    if (!name) {
      setActionError(t('portal.connections.confluence.nameEmpty'));
      return;
    }
    setBusyId(source.id);
    try {
      const updated = await apiJson<ImportSource>(`/api/v1/import/sources/${source.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      });
      setSources((current) => current.map((entry) => (entry.id === source.id ? updated : entry)));
      setRenamingId(null);
      setActionError(null);
    } catch (err) {
      setActionError(errorMessage(err));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="space-y-6">
      <SectionCard
        title={t('portal.connections.confluence.title')}
        description={t('portal.connections.confluence.description')}
        actions={
          <Button size="sm" onClick={() => setCreating(true)}>
            <Plus className="h-4 w-4" />
            {t('portal.connections.confluence.add')}
          </Button>
        }
      >
        <ErrorNotice message={listError} />
        {unavailable && (
          <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            {t('portal.connections.confluence.unavailable')}
          </div>
        )}
        {!unavailable && actionError && <ErrorNotice message={actionError} />}
        {loading ? (
          <LoadingState label={t('portal.connections.confluence.loading')} />
        ) : unavailable ? null : sources.length === 0 ? (
          <div className="flex flex-col items-center gap-3 py-10 text-center">
            <Cable className="h-8 w-8 text-slate-300" />
            <p className="text-sm text-slate-500">{t('portal.connections.confluence.empty')}</p>
            <Button variant="outline" size="sm" onClick={() => setCreating(true)}>
              <Plus className="h-4 w-4" />
              {t('portal.connections.confluence.add')}
            </Button>
          </div>
        ) : (
          <ul className="space-y-4">
            {sources.map((source) => (
              <li key={source.id} className="rounded-xl border border-slate-200 p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    {renamingId === source.id ? (
                      <div className="flex flex-wrap items-center gap-2">
                        <input
                          value={renameValue}
                          onChange={(event) => setRenameValue(event.target.value)}
                          aria-label={t('portal.connections.confluence.nameAria')}
                          onKeyDown={(event) => {
                            if (event.key === 'Enter') void saveRename(source);
                            if (event.key === 'Escape') setRenamingId(null);
                          }}
                          className={inputClass}
                          autoFocus
                        />
                        <Button size="sm" onClick={() => void saveRename(source)} disabled={busyId === source.id}>
                          {t('portal.connections.confluence.save')}
                        </Button>
                        <Button size="sm" variant="outline" onClick={() => setRenamingId(null)}>
                          {t('portal.connections.confluence.cancel')}
                        </Button>
                      </div>
                    ) : (
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-semibold text-slate-950">{source.name}</span>
                        <span
                          className={`rounded px-2 py-0.5 text-xs ${
                            source.server_kind ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100 text-slate-600'
                          }`}
                        >
                          {source.server_kind === 'cloud'
                            ? t('portal.connections.confluence.badgeCloud')
                            : source.server_kind === 'datacenter'
                              ? t('portal.connections.confluence.badgeServerDc')
                              : t('portal.connections.confluence.badgeUntested')}
                        </span>
                        <Badge tone="slate">
                          {source.auth_type === 'cloud_basic' ? t('portal.connections.confluence.authCloud') : t('portal.connections.confluence.authPat')}
                        </Badge>
                      </div>
                    )}
                    <dl className="mt-2 space-y-1 text-xs text-slate-500">
                      <div className="flex gap-2">
                        <dt className="w-16 flex-shrink-0 font-medium">{t('portal.connections.confluence.baseUrlLabel')}</dt>
                        <dd className="break-all">{source.base_url}</dd>
                      </div>
                      <div className="flex gap-2">
                        <dt className="w-16 flex-shrink-0 font-medium">{t('portal.connections.confluence.createdLabel')}</dt>
                        <dd>{new Date(source.created_at).toLocaleDateString(INTL_LOCALE[activeLocale()])}</dd>
                      </div>
                    </dl>
                  </div>
                  <div className="flex flex-shrink-0 items-center gap-1">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => void testSource(source)}
                      disabled={testingId !== null || cooldownSecondsFor(source.id) > 0}
                    >
                      {testingId === source.id ? (
                        <LoaderCircle className="h-4 w-4 animate-spin" />
                      ) : (
                        <PlugZap className="h-4 w-4" />
                      )}
                      {cooldownSecondsFor(source.id) > 0 ? t('portal.connections.confluence.testWithCooldown', { seconds: cooldownSecondsFor(source.id) }) : t('portal.connections.confluence.test')}
                    </Button>
                    <button
                      onClick={() => startRename(source)}
                      aria-label={t('portal.connections.confluence.renameAria', { name: source.name })}
                      title={t('portal.connections.confluence.rename')}
                      disabled={busyId === source.id}
                      className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-50 hover:text-slate-700 disabled:pointer-events-none disabled:opacity-50"
                    >
                      <Pencil className="h-4 w-4" />
                    </button>
                    <button
                      onClick={() => setReplacing(source)}
                      aria-label={t('portal.connections.confluence.replaceCredentialAria', { name: source.name })}
                      title={t('portal.connections.confluence.replaceCredential')}
                      disabled={busyId === source.id || testingId !== null}
                      className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-50 hover:text-slate-700 disabled:pointer-events-none disabled:opacity-50"
                    >
                      <KeyRound className="h-4 w-4" />
                    </button>
                    <button
                      onClick={() => setDeleting(source)}
                      aria-label={t('portal.connections.confluence.deleteAria', { name: source.name })}
                      title={t('portal.connections.confluence.delete')}
                      disabled={busyId === source.id}
                      className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-red-50 hover:text-red-600 disabled:pointer-events-none disabled:opacity-50"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                </div>
                {testResults[source.id] && <TestResult result={testResults[source.id]} source={source} />}
                <ConfluenceSyncs sourceId={source.id} syncs={syncs.filter((sync) => sync.source_id === source.id)} onChanged={reload} />
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      <p className="text-sm text-slate-500">
        {t('portal.connections.confluence.importsLivePrefix')}{' '}
        <Link href="/imports" className="text-emerald-700 hover:text-emerald-800">
          {t('portal.connections.confluence.importsLiveLink')}
        </Link>
      </p>

      {creating && (
        <ConfluenceSetupDialog
          onClose={() => setCreating(false)}
          onCreated={async () => {
            setCreating(false);
            await reload();
          }}
        />
      )}

      {replacing && (
        <ReplaceCredentialDialog
          source={replacing}
          cooldownSeconds={cooldownSecondsFor(replacing.id)}
          onClose={() => setReplacing(null)}
          onSaved={(updated) => {
            setSources((current) => current.map((entry) => (entry.id === updated.id ? updated : entry)));
            setReplacing(null);
            void testSource(updated);
          }}
        />
      )}

      {deleting && (
        <DeleteConnectionDialog
          title={t('portal.connections.confluence.deleteDialogTitle')}
          source={deleting}
          syncs={syncs}
          onClose={() => setDeleting(null)}
          onDeleted={async () => {
            setDeleting(null);
            await reload();
          }}
        />
      )}
    </div>
  );
}

function TestResult({ result, source }: { result: ImportSourceTestResponse; source: ImportSource }) {
  const { t } = useI18n();
  const { user } = useAuth();
  const detail = testFailureDetail(result, { isAdmin: user?.role === 'admin', source }, t);
  return (
    <div
      className={`mt-3 rounded-xl border px-4 py-3 text-sm ${
        result.ok ? 'border-emerald-200 bg-emerald-50 text-emerald-800' : 'border-red-200 bg-red-50 text-red-700'
      }`}
    >
      <div className="flex items-center gap-2 font-medium">
        {result.ok ? <CircleCheck className="h-4 w-4 flex-shrink-0" /> : <CircleX className="h-4 w-4 flex-shrink-0" />}
        {result.ok ? t('portal.connections.confluence.testSuccess') : t('portal.connections.confluence.testFailed')}
      </div>
      {detail && <p className="mt-1 text-xs">{detail}</p>}
    </div>
  );
}

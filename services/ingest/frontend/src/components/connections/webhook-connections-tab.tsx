'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { CircleCheck, CircleX, LoaderCircle, Pencil, PlugZap, Plus, Trash2, Webhook } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import {
  Badge,
  ConfirmDialog,
  ErrorNotice,
  errorMessage,
  Field,
  inputClass,
  LoadingState,
  Modal,
  SectionCard,
  Toggle,
} from '@/components/admin/admin-shared';
import {
  WEBHOOK_EVENTS,
  WEBHOOK_TEST_COOLDOWN_FALLBACK_MS,
  type WebhookConnection,
  type WebhookConnectionTestResponse,
  type WebhookDelivery,
  type WebhookEvent,
  createWebhookConnection,
  deleteWebhookConnection,
  listWebhookConnections,
  listWebhookDeliveries,
  testWebhookConnection,
  updateWebhookConnection,
  webhookDeliveryStatusChip,
  webhookEventLabel,
} from '@/lib/webhooks';
import { useI18n } from '@/i18n/provider';
import { backendText } from '@/i18n/backend';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

export function WebhookConnectionsTab() {
  const { t, locale } = useI18n();
  const eventLabel = webhookEventLabel(locale);
  const [connections, setConnections] = useState<WebhookConnection[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  // 404 means the backend hasn't shipped this endpoint yet, not a real
  // failure; the panel then hides unavailable controls.
  const [unavailable, setUnavailable] = useState(false);

  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<WebhookConnection | null>(null);
  const [deleting, setDeleting] = useState<WebhookConnection | null>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const testRun = useRef(0);
  const [testResults, setTestResults] = useState<Record<string, WebhookConnectionTestResponse>>({});
  // Deadline (Date.now() + window) per connection id -- test cooldown is
  // per-connection server-side, so tracked as a map rather than one timer.
  const [testCooldowns, setTestCooldowns] = useState<Record<string, number>>({});
  const [nowTick, setNowTick] = useState(() => Date.now());

  const [deliveries, setDeliveries] = useState<WebhookDelivery[]>([]);
  const [deliveriesLoading, setDeliveriesLoading] = useState(true);
  const [deliveriesError, setDeliveriesError] = useState<string | null>(null);
  const [expandedDeliveryId, setExpandedDeliveryId] = useState<string | null>(null);

  // Reusable for post-mutation refreshes (ConnectionModal's onSaved,
  // ConfirmDialog's onConfirm below). NOT called from the mount effect (see
  // that effect's own comment) -- react-hooks/set-state-in-effect requires
  // an effect's own body stay await-first, so the mount fetch below
  // duplicates this logic instead of calling `reload()` directly.
  const reload = useCallback(async () => {
    try {
      const data = await listWebhookConnections();
      setConnections(data.items);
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

  const reloadDeliveries = useCallback(async () => {
    try {
      const data = await listWebhookDeliveries({ limit: 20 });
      setDeliveries(data.items);
      setDeliveriesError(null);
    } catch (err) {
      // A 404 here just means the same not-yet-deployed backend the
      // connections list already reports -- no separate banner needed.
      if (!(err instanceof ApiError && err.status === 404)) {
        setDeliveriesError(errorMessage(err));
      }
    } finally {
      setDeliveriesLoading(false);
    }
  }, []);

  // Initial loads only: each IIFE's first statement is its `await`, not a synchronous setState, per
  // react-hooks/set-state-in-effect.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await listWebhookConnections();
        if (cancelled) return;
        setConnections(data.items);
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

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await listWebhookDeliveries({ limit: 20 });
        if (cancelled) return;
        setDeliveries(data.items);
        setDeliveriesError(null);
      } catch (err) {
        if (cancelled) return;
        if (!(err instanceof ApiError && err.status === 404)) {
          setDeliveriesError(errorMessage(err));
        }
      } finally {
        if (!cancelled) setDeliveriesLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Countdown ticker for the per-connection test cooldowns; self-stops once
  // every deadline has passed (pruned inline so the effect doesn't keep an
  // interval alive forever).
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
    setTestCooldowns((current) => ({ ...current, [id]: Date.now() + WEBHOOK_TEST_COOLDOWN_FALLBACK_MS }));
  };

  const testConnection = async (id: string) => {
    setTestingId(id);
    const run = ++testRun.current;
    setTestResults((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
    try {
      const result = await testWebhookConnectionSafe(id);
      if (run === testRun.current) setTestResults((prev) => ({ ...prev, [id]: result }));
      armTestCooldown(id);
    } finally {
      setTestingId(null);
    }
  };

  const discardTestResult = (id: string) => {
    if (testingId === id) testRun.current += 1;
    setTestResults((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
  };

  return (
    <div className="space-y-6">
      <SectionCard
        title={t('portal.connections.webhooks.title')}
        description={t('portal.connections.webhooks.description')}
        actions={
          <Button size="sm" onClick={() => setCreating(true)}>
            <Plus className="h-4 w-4" />
            {t('portal.connections.webhooks.add')}
          </Button>
        }
      >
        <ErrorNotice message={listError} />
        {unavailable && (
          <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            {t('portal.connections.webhooks.unavailable')}
          </div>
        )}
        {loading ? (
          <LoadingState label={t('portal.connections.webhooks.loading')} />
        ) : unavailable ? null : connections.length === 0 ? (
          <div className="flex flex-col items-center gap-3 py-10 text-center">
            <Webhook className="h-8 w-8 text-slate-300" />
            <p className="text-sm text-slate-500">{t('portal.connections.webhooks.empty')}</p>
            <Button variant="outline" size="sm" onClick={() => setCreating(true)}>
              <Plus className="h-4 w-4" />
              {t('portal.connections.webhooks.add')}
            </Button>
          </div>
        ) : (
          <>
            <ul className="space-y-4">
              {connections.map((connection) => (
                <li key={connection.id} className="rounded-xl border border-slate-200 p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-semibold text-slate-950">{connection.name}</span>
                        <Badge tone={connection.enabled ? 'emerald' : 'slate'}>
                          {connection.enabled ? t('portal.connections.webhooks.enabled') : t('portal.connections.webhooks.disabled')}
                        </Badge>
                        <Badge tone={connection.has_secret ? 'emerald' : 'slate'}>
                          {connection.has_secret ? t('portal.connections.webhooks.secretSet') : t('portal.connections.webhooks.noSecret')}
                        </Badge>
                      </div>
                      <dl className="mt-2 space-y-1 text-xs text-slate-500">
                        <div className="flex gap-2">
                          <dt className="w-16 flex-shrink-0 font-medium">{t('portal.connections.webhooks.urlLabel')}</dt>
                          <dd className="break-all">{connection.url}</dd>
                        </div>
                        <div className="flex gap-2">
                          <dt className="w-16 flex-shrink-0 font-medium">{t('portal.connections.webhooks.createdLabel')}</dt>
                          <dd>{new Date(connection.created_at).toLocaleDateString(INTL_LOCALE[activeLocale()])}</dd>
                        </div>
                      </dl>
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {connection.events.length === 0 ? (
                          <span className="text-xs text-slate-400">{t('portal.connections.webhooks.noEventsSelected')}</span>
                        ) : (
                          connection.events.map((event) => (
                            <span
                              key={event}
                              className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600"
                            >
                              {eventLabel[event]}
                            </span>
                          ))
                        )}
                      </div>
                    </div>
                    <div className="flex flex-shrink-0 items-center gap-1">
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => void testConnection(connection.id)}
                        disabled={testingId !== null || cooldownSecondsFor(connection.id) > 0}
                      >
                        {testingId === connection.id ? (
                          <LoaderCircle className="h-4 w-4 animate-spin" />
                        ) : (
                          <PlugZap className="h-4 w-4" />
                        )}
                        {cooldownSecondsFor(connection.id) > 0
                          ? t('portal.connections.webhooks.testWithCooldown', { seconds: cooldownSecondsFor(connection.id) })
                          : t('portal.connections.webhooks.test')}
                      </Button>
                      <button
                        onClick={() => setEditing(connection)}
                        aria-label={t('portal.connections.webhooks.editAria', { name: connection.name })}
                        title={t('portal.connections.webhooks.edit')}
                        className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-50 hover:text-slate-700"
                      >
                        <Pencil className="h-4 w-4" />
                      </button>
                      <button
                        onClick={() => setDeleting(connection)}
                        aria-label={t('portal.connections.webhooks.deleteAria', { name: connection.name })}
                        title={t('portal.connections.webhooks.delete')}
                        className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 transition hover:bg-red-50 hover:text-red-600"
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </div>
                  {testResults[connection.id] && <TestResult result={testResults[connection.id]} />}
                </li>
              ))}
            </ul>
            <p className="mt-4 text-xs text-slate-500">
              {t('portal.connections.webhooks.signatureHint')}
            </p>
          </>
        )}
      </SectionCard>

      <SectionCard title={t('portal.connections.webhooks.recentTitle')} description={t('portal.connections.webhooks.recentDescription')}>
        <ErrorNotice message={deliveriesError} />
        {deliveriesLoading ? (
          <LoadingState label={t('portal.connections.webhooks.loadingDeliveries')} />
        ) : deliveries.length === 0 ? (
          <div className="flex flex-col items-center gap-3 py-10 text-center">
            <Webhook className="h-8 w-8 text-slate-300" />
            <p className="text-sm text-slate-500">{t('portal.connections.webhooks.noDeliveries')}</p>
          </div>
        ) : (
          <ul className="divide-y divide-slate-100">
            {deliveries.map((delivery) => (
              <li key={delivery.id} className="py-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium text-slate-950">{eventLabel[delivery.event]}</p>
                    <p className="mt-0.5 text-xs text-slate-500">
                      {t('portal.connections.webhooks.viaLabel', { name: delivery.connection_name, date: new Date(delivery.created_at).toLocaleString(INTL_LOCALE[activeLocale()]) })}
                      {delivery.http_status !== null && <span className="ml-2">{t('portal.connections.webhooks.httpStatus', { status: delivery.http_status })}</span>}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <span className={`rounded px-2 py-1 text-xs ${webhookDeliveryStatusChip[delivery.status]}`}>
                      {delivery.status}
                    </span>
                    {delivery.error_message && (
                      <button
                        type="button"
                        onClick={() =>
                          setExpandedDeliveryId((current) => (current === delivery.id ? null : delivery.id))
                        }
                        className="text-xs text-emerald-700 hover:text-emerald-800"
                      >
                        {expandedDeliveryId === delivery.id ? t('portal.connections.webhooks.hideError') : t('portal.connections.webhooks.showError')}
                      </button>
                    )}
                  </div>
                </div>
                {expandedDeliveryId === delivery.id && delivery.error_message && (
                  <p className="mt-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                    {backendText(delivery.error_message)}
                  </p>
                )}
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      {creating && (
        <ConnectionModal
          onClose={() => setCreating(false)}
          onSaved={async () => {
            setCreating(false);
            await reload();
          }}
        />
      )}

      {editing && (
        <ConnectionModal
          connection={editing}
          onClose={() => setEditing(null)}
          onSaved={async () => {
            setEditing(null);
            discardTestResult(editing.id);
            await reload();
          }}
        />
      )}

      {deleting && (
        <ConfirmDialog
          title={t('portal.connections.webhooks.deleteDialogTitle')}
          body={
            <p>
              {t('portal.connections.webhooks.deleteDialogPrefix')} <span className="font-semibold text-slate-950">{deleting.name}</span>{t('portal.connections.webhooks.deleteDialogSuffix')}
            </p>
          }
          confirmLabel={t('portal.connections.webhooks.deleteConfirm')}
          onClose={() => setDeleting(null)}
          onConfirm={async () => {
            await deleteWebhookConnection(deleting.id);
            setDeleting(null);
            await reload();
            await reloadDeliveries();
          }}
        />
      )}
    </div>
  );
}

/** testWebhookConnection, but never throws -- a failed probe (incl. a 429 cooldown hit) is itself a result to render, not an error state. */
async function testWebhookConnectionSafe(id: string): Promise<WebhookConnectionTestResponse> {
  try {
    return await testWebhookConnection(id);
  } catch (err) {
    return { ok: false, detail: errorMessage(err) };
  }
}

function TestResult({ result }: { result: WebhookConnectionTestResponse }) {
  const { t } = useI18n();
  return (
    <div
      className={`mt-3 rounded-xl border px-4 py-3 text-sm ${
        result.ok ? 'border-emerald-200 bg-emerald-50 text-emerald-800' : 'border-red-200 bg-red-50 text-red-700'
      }`}
    >
      <div className="flex items-center gap-2 font-medium">
        {result.ok ? <CircleCheck className="h-4 w-4 flex-shrink-0" /> : <CircleX className="h-4 w-4 flex-shrink-0" />}
        {result.ok ? t('portal.connections.webhooks.testSuccess') : t('portal.connections.webhooks.testFailed')}
      </div>
      {result.detail && <p className="mt-1 text-xs">{backendText(result.detail)}</p>}
    </div>
  );
}

/** Create (no `connection`) or edit (with `connection`) a webhook connection. */
function ConnectionModal({
  connection,
  onClose,
  onSaved,
}: {
  connection?: WebhookConnection;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const { t, locale } = useI18n();
  const eventLabel = webhookEventLabel(locale);
  const isEdit = connection !== undefined;

  const [name, setName] = useState(connection?.name ?? '');
  const [url, setUrl] = useState(connection?.url ?? '');
  const [secret, setSecret] = useState('');
  // Explicit tri-state for the stored secret on edit: the PATCH contract
  // treats an omitted `secret` as "keep", '' as "clear" -- without this
  // checkbox the clear state would be unreachable from the UI.
  const [clearSecret, setClearSecret] = useState(false);
  const [enabled, setEnabled] = useState(connection?.enabled ?? true);
  const [events, setEvents] = useState<WebhookEvent[]>(connection?.events ?? []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const toggleEvent = (event: WebhookEvent) => {
    setEvents((current) => (current.includes(event) ? current.filter((e) => e !== event) : [...current, event]));
  };

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (events.length === 0) {
      setError(t('portal.connections.webhooks.selectEventError'));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (isEdit) {
        await updateWebhookConnection(connection.id, {
          name: name.trim(),
          url: url.trim(),
          enabled,
          events,
          ...(clearSecret ? { secret: '' } : secret ? { secret } : {}),
        });
      } else {
        await createWebhookConnection({
          name: name.trim(),
          url: url.trim(),
          enabled,
          events,
          ...(secret ? { secret } : {}),
        });
      }
      await onSaved();
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  }

  return (
    <Modal title={isEdit ? t('portal.connections.webhooks.editModalTitle', { name: connection.name }) : t('portal.connections.webhooks.addModalTitle')} onClose={onClose}>
      <form onSubmit={submit} className="space-y-4">
        <Field label={t('portal.connections.webhooks.nameLabel')}>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            className={inputClass}
            required
            autoFocus
          />
        </Field>
        <Field label={t('portal.connections.webhooks.urlLabel')} hint={t('portal.connections.webhooks.urlHint')}>
          <input
            type="url"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            className={inputClass}
            required
            placeholder="https://export.example.com/weave-events"
          />
        </Field>
        <Field label={t('portal.connections.webhooks.secretLabel')} hint={isEdit ? t('portal.connections.webhooks.secretHintEdit') : t('portal.connections.webhooks.secretHintCreate')}>
          <input
            type="password"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
            className={inputClass}
            placeholder={isEdit ? t('portal.connections.webhooks.secretPlaceholder') : undefined}
            autoComplete="new-password"
            disabled={clearSecret}
            data-1p-ignore
            data-lpignore="true"
          />
        </Field>
        {isEdit && connection.has_secret && (
          <label className="flex items-center gap-2 text-sm text-slate-700">
            <input
              type="checkbox"
              checked={clearSecret}
              onChange={(e) => {
                setClearSecret(e.target.checked);
                if (e.target.checked) setSecret('');
              }}
              className="h-4 w-4 rounded border-slate-300 text-emerald-600"
            />
            {t('portal.connections.webhooks.removeSecretLabel')}
          </label>
        )}
        <fieldset>
          <legend className="text-sm font-medium text-slate-700">{t('portal.connections.webhooks.eventsLegend')}</legend>
          <div className="mt-2 space-y-2">
            {WEBHOOK_EVENTS.map((event) => (
              <label key={event} className="flex items-center gap-2 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={events.includes(event)}
                  onChange={() => toggleEvent(event)}
                  className="h-4 w-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500"
                />
                {eventLabel[event]}
              </label>
            ))}
          </div>
        </fieldset>
        <Toggle checked={enabled} onChange={setEnabled} label={t('portal.connections.webhooks.enabledLabel')} />
        <ErrorNotice message={error} />
        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button type="submit" size="sm" disabled={busy}>
            {busy && <LoaderCircle className="h-4 w-4 animate-spin" />}
            {isEdit ? t('portal.connections.webhooks.saveChanges') : t('portal.connections.webhooks.add')}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

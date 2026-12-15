'use client';

import { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';

import { AdminPageShell, PageHead } from '@/components/admin/admin-page-shared';
import { Badge, ErrorNotice, LoadingState, SectionCard, errorMessage } from '@/components/admin/admin-shared';
import { Button } from '@/components/ui/button';
import { useI18n } from '@/i18n/provider';
import { useVisiblePolling } from '@/lib/data-cache';
import type { MessageKey, MessageVars } from '@/i18n/messages';
import {
  loadAdminSystemStatus, versionWarning,
  type JobActivity, type LoadedAdminSystemStatus, type QueueStatus, type SchemaState, type SystemArea, type SystemStatusValue, type SystemVersions,
  type VersionState, type VersionWarning,
} from '@/lib/system-status';
import { backendText } from '@/i18n/backend';

const POLL_MS = 30_000;
const AREAS: SystemArea[] = ['portal', 'processing', 'chat'];
const TONE: Record<SystemStatusValue, 'emerald' | 'amber' | 'red'> = { ok: 'emerald', degraded: 'amber', down: 'red' };
const VERSION_TONE: Record<VersionState, 'emerald' | 'red' | 'slate'> = { ok: 'emerald', outdated: 'red', dev: 'slate', unknown: 'slate' };
const SCHEMA_TONE: Record<SchemaState, 'emerald' | 'amber' | 'red' | 'slate'> = { ok: 'emerald', pending: 'red', ahead: 'amber', unknown: 'slate' };

type Translate = (key: MessageKey, vars?: MessageVars) => string;

export default function AdminStatusPage() {
  // Inside the shell: only mounted (and polling) for administrators.
  return <AdminPageShell><SystemStatusView /></AdminPageShell>;
}

function SystemStatusView() {
  const { t, formatDate } = useI18n();
  const [data, setData] = useState<LoadedAdminSystemStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback((force: boolean) => loadAdminSystemStatus(force)
    .then((value) => { setData(value); setError(null); })
    .catch((err) => setError(`${t('admin.system.loadFailed')} ${errorMessage(err)}`)), [t]);

  useEffect(() => {
    void load(false);
  }, [load]);
  // Paused while the tab is hidden, refreshed at once when it is shown again.
  useVisiblePolling(() => void load(false), POLL_MS);

  const head = (
    <PageHead
      title={t('admin.system.pageTitle')}
      description={t('admin.system.pageDescription')}
      actions={
        <Button type="button" variant="outline" disabled={refreshing} onClick={() => { setRefreshing(true); void load(true).finally(() => setRefreshing(false)); }}>
          <RefreshCw size={16} className={refreshing ? 'animate-spin' : ''} />
          {t('admin.system.refresh')}
        </Button>
      }
    />
  );

  if (!data) return <>{head}{error ? <ErrorNotice message={error} /> : <LoadingState />}</>;

  const problems = data.components.filter((component) => component.status !== 'ok').length;
  const warning = versionWarning(data, data.frontendVersion);
  return (
    <>
      {head}
      <div className="space-y-6">
        <ErrorNotice message={error} />
        <div className={`flex flex-wrap items-center justify-between gap-3 rounded-xl border px-5 py-4 ${problems ? 'border-[var(--warn)] bg-[var(--warn-bg)]' : 'border-[var(--line)] bg-[var(--ok-bg)]'}`}>
          <p className="text-[15px] font-semibold text-[var(--ink)]">
            {problems ? t('admin.system.summary.problems', { count: problems }) : t('admin.system.summary.ok')}
          </p>
          <p className="text-sm text-[var(--muted)]">
            {t('admin.system.checkedAt', { time: formatDate(data.checked_at, { dateStyle: 'short', timeStyle: 'medium' }) })}
          </p>
        </div>
        {warning && <VersionWarningNotice warning={warning} t={t} />}
        {AREAS.map((area) => {
          const components = data.components.filter((component) => component.area === area);
          if (!components.length) return null;
          return (
            <SectionCard key={area} title={t(`portal.systemStatus.area.${area}`)}>
              <div className="-mx-5 -my-5 overflow-x-auto">
                <table className="w-full min-w-[640px] table-fixed text-left text-sm">
                  <thead className="text-xs uppercase tracking-wide text-[var(--muted)]">
                    <tr className="border-b border-[var(--line)]">
                      <th scope="col" className="w-[40%] px-5 py-2.5 font-semibold">{t('admin.system.col.service')}</th>
                      <th scope="col" className="w-[18%] px-5 py-2.5 font-semibold">{t('admin.system.col.status')}</th>
                      <th scope="col" className="w-[17%] px-5 py-2.5 font-semibold">{t('admin.system.col.latency')}</th>
                      <th scope="col" className="px-5 py-2.5 font-semibold">{t('admin.system.col.detail')}</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--line)]">
                    {components.map((component) => (
                      <tr key={component.key}>
                        <th scope="row" className="px-5 py-3 font-medium text-[var(--ink)]">
                          {componentLabel(t, component.key)}
                          {component.target && <span className="block truncate font-mono text-xs font-normal text-[var(--muted)]">{component.target}</span>}
                        </th>
                        <td className="px-5 py-3"><Badge tone={TONE[component.status]}>{t(`admin.system.status.${component.status}`)}</Badge></td>
                        <td className="px-5 py-3 tabular-nums text-[var(--ink-2)]">{component.latency_ms === null ? '—' : `${component.latency_ms} ms`}</td>
                        <td className="px-5 py-3 text-[var(--ink-2)]">{component.detail ? backendText(component.detail) : '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </SectionCard>
          );
        })}
        {Array.isArray(data.queues) && <QueuesSection queues={data.queues} jobs={data.jobs ?? null} t={t} />}
        <VersionsSection versions={Array.isArray(data.versions?.components) ? data.versions : undefined} t={t} />
      </div>
    </>
  );
}

/** Warn box above the areas: what does not match and what the admin should do about it. */
function VersionWarningNotice({ warning, t }: { warning: VersionWarning; t: Translate }) {
  const lines: string[] = [];
  let target: string | null;
  if (warning.kind === 'backendUnversioned') {
    lines.push(t('admin.system.versions.warning.backendUnversioned', { version: warning.frontendVersion }));
    target = warning.frontendVersion.replace(/^v/, '');
  } else {
    lines.push(t('admin.system.versions.warning.mismatch'));
    if (warning.outdated.length) {
      const components = warning.outdated.map((row) =>
        `${componentLabel(t, row.key)}${row.instance ? ` ${row.instance}` : ''} (${row.version ?? t('admin.system.versions.noVersion')})`);
      lines.push(t('admin.system.versions.warning.outdated', { components: components.join(', ') }));
    }
    const { revision, head, state } = warning.database;
    if (state === 'pending' || state === 'ahead') {
      const key = state === 'pending' ? 'admin.system.versions.warning.databasePending' : 'admin.system.versions.warning.databaseAhead';
      lines.push(t(key, { revision: revision ?? '–', head: head ?? '–' }));
    }
    target = warning.expected;
  }
  lines.push(target ? t('admin.system.versions.warning.actionVersion', { version: target }) : t('admin.system.versions.warning.action'));
  return (
    <div role="alert" className="rounded-xl border border-[var(--warn)] bg-[var(--warn-bg)] px-5 py-4">
      <p className="text-[15px] font-semibold text-[var(--ink)]">{lines[0]}</p>
      {lines.slice(1).map((line) => <p key={line} className="mt-1 text-sm text-[var(--ink-2)]">{line}</p>)}
    </div>
  );
}

/** Reported version per component and worker, plus the ingest database's schema revision. */
function VersionsSection({ versions, t }: { versions: SystemVersions | undefined; t: Translate }) {
  if (!versions) {
    // Backend predates version reporting.
    return (
      <SectionCard title={t('admin.system.versions.title')} description={t('admin.system.versions.description')}>
        <p className="text-sm text-[var(--ink-2)]">{t('admin.system.versions.unavailable')}</p>
      </SectionCard>
    );
  }
  const database = versions.database ?? { revision: null, head: null, state: 'unknown' as const };
  return (
    <SectionCard
      title={t('admin.system.versions.title')}
      description={t('admin.system.versions.description')}
      actions={
        <p className="text-sm font-medium text-[var(--ink-2)]">
          {versions.expected ? t('admin.system.versions.expected', { version: versions.expected }) : t('admin.system.versions.expectedUnknown')}
        </p>
      }
    >
      <div className="-mx-5 -my-5 overflow-x-auto">
        <table className="w-full min-w-[640px] table-fixed text-left text-sm">
          <thead className="text-xs uppercase tracking-wide text-[var(--muted)]">
            <tr className="border-b border-[var(--line)]">
              <th scope="col" className="w-[34%] px-5 py-2.5 font-semibold">{t('admin.system.versions.col.component')}</th>
              <th scope="col" className="w-[24%] px-5 py-2.5 font-semibold">{t('admin.system.versions.col.instance')}</th>
              <th scope="col" className="w-[24%] px-5 py-2.5 font-semibold">{t('admin.system.versions.col.version')}</th>
              <th scope="col" className="px-5 py-2.5 font-semibold">{t('admin.system.versions.col.state')}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--line)]">
            {versions.components.map((row) => (
              <tr key={`${row.key}:${row.instance ?? ''}`}>
                <th scope="row" className="px-5 py-3 font-medium text-[var(--ink)]">{componentLabel(t, row.key)}</th>
                <td className="truncate px-5 py-3 font-mono text-xs text-[var(--ink-2)]">{row.instance ?? '–'}</td>
                <td className="px-5 py-3 font-mono text-xs text-[var(--ink-2)]">{row.version ?? '–'}</td>
                <td className="px-5 py-3"><Badge tone={VERSION_TONE[row.state] ?? 'slate'}>{t(`admin.system.versions.state.${row.state}`)}</Badge></td>
              </tr>
            ))}
            <tr>
              <th scope="row" className="px-5 py-3 font-medium text-[var(--ink)]">{t('admin.system.versions.database')}</th>
              <td className="px-5 py-3 text-[var(--ink-2)]">–</td>
              <td className="px-5 py-3 font-mono text-xs text-[var(--ink-2)]">
                {t('admin.system.versions.databaseDetail', { revision: database.revision ?? '–', head: database.head ?? '–' })}
              </td>
              <td className="px-5 py-3"><Badge tone={SCHEMA_TONE[database.state] ?? 'slate'}>{t(`admin.system.versions.schema.${database.state}`)}</Badge></td>
            </tr>
          </tbody>
        </table>
      </div>
    </SectionCard>
  );
}

/** Waiting messages per broker queue and how long the oldest one has waited. */
function QueuesSection({ queues, jobs, t }: { queues: QueueStatus[]; jobs: JobActivity | null; t: Translate }) {
  return (
    <SectionCard title={t('admin.system.queues.title')} description={t('admin.system.queues.description')}>
      {queues.length > 0 && (
        <div className="-mx-5 -mt-5 mb-4 overflow-x-auto border-b border-[var(--line)]">
          <table className="w-full min-w-[640px] table-fixed text-left text-sm">
            <thead className="text-xs uppercase tracking-wide text-[var(--muted)]">
              <tr className="border-b border-[var(--line)]">
                <th scope="col" className="w-[50%] px-5 py-2.5 font-semibold">{t('admin.system.queues.col.queue')}</th>
                <th scope="col" className="w-[20%] px-5 py-2.5 font-semibold">{t('admin.system.queues.col.depth')}</th>
                <th scope="col" className="px-5 py-2.5 font-semibold">{t('admin.system.queues.col.oldest')}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--line)]">
              {queues.map((queue) => {
                const label = queueLabel(t, queue.name);
                return (
                  <tr key={`${queue.service}:${queue.name}`}>
                    <th scope="row" className="px-5 py-3 font-medium text-[var(--ink)]">
                      {label}
                      {label !== queue.name && <span className="block truncate font-mono text-xs font-normal text-[var(--muted)]">{queue.name}</span>}
                    </th>
                    <td className="px-5 py-3 tabular-nums text-[var(--ink-2)]">{queue.depth ?? t('admin.system.queues.unknown')}</td>
                    <td className="px-5 py-3 tabular-nums text-[var(--ink-2)]">{queue.oldest_age_seconds === null ? '—' : formatAge(queue.oldest_age_seconds)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="text-sm text-[var(--ink-2)]">
        {jobs ? t('admin.system.queues.jobs', { running: jobs.running, stale: jobs.stale }) : t('admin.system.queues.jobsUnknown')}
      </p>
    </SectionCard>
  );
}

/** Seconds as "42 s", "2 min" or "1 h 6 min". */
function formatAge(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function queueLabel(t: Translate, name: string): string {
  const messageKey = `admin.system.queue.${name}` as MessageKey;
  const label = t(messageKey);
  return label === messageKey ? name : label;
}

function componentLabel(t: Translate, key: string): string {
  const messageKey = `admin.system.component.${key}` as MessageKey;
  const label = t(messageKey);
  return label === messageKey ? key : label;
}

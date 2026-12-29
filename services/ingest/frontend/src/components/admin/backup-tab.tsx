'use client';

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { AlertTriangle, Archive, CloudUpload, HardDriveDownload, RotateCcw, Trash2, Upload } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { FileDrop } from '@/components/ui/file-drop';
import { ApiError, apiFetch, apiJson, loginUrl } from '@/lib/api';
import { resolveApiBaseUrl } from '@/lib/api-base';
import { useVisiblePolling } from '@/lib/data-cache';
import { useI18n } from '@/i18n/provider';
import { useAuth } from '@/lib/auth-context';
import {
  Badge,
  ConfirmDialog,
  ErrorNotice,
  Field,
  LoadingState,
  SectionCard,
  apiSend,
  errorMessage,
  inputClass,
  saveResponseAsFile,
} from './admin-shared';
import { backendText } from '@/i18n/backend';

const BASE_PATH = '/api/v1/admin/backup';
const MIN_PASSPHRASE_LENGTH = 12;
const POLL_INTERVAL_MS = 2000;

type BackupRunStatus = 'queued' | 'running' | 'finished' | 'failed';
type BackupRunKind = 'export' | 'import';

type ImportReport = {
  tables: Record<string, number>;
  files_restored: number;
  warnings: string[];
  skipped: string[];
  requeued_releases: number;
  missing_objects?: number;
  requires_relogin: boolean;
  indexing_note: string;
};

type ExportReport = { tables: Record<string, number>; location?: string; warnings?: string[]; missing_objects?: number };

type BackupRun = {
  id: string;
  kind: BackupRunKind;
  status: BackupRunStatus;
  file_name: string | null;
  size_bytes: number | null;
  progress: { table?: string; rows_done?: number };
  report: ExportReport | ImportReport | null;
  error_message: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  finished_at: string | null;
};

type TargetState = { fresh: boolean; reasons: string[] };

type S3Archive = { key: string; file_name: string; size_bytes: number | null; last_modified: string | null };
type S3Listing = { configured: boolean; location: string; archives: S3Archive[] };

function isRunActive(run: BackupRun | null | undefined): boolean {
  return run != null && (run.status === 'queued' || run.status === 'running');
}

function formatBytes(value: number | null, formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string): string {
  if (value == null) return '–';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${formatNumber(size, { maximumFractionDigits: unit === 0 ? 0 : 1 })} ${units[unit]}`;
}

function rowTotal(tables: Record<string, number> | undefined): number {
  if (!tables) return 0;
  return Object.values(tables).reduce((sum, count) => sum + count, 0);
}

export function BackupTab() {
  const { t } = useI18n();
  // Export and restore re-check the admin's own password when the
  // account has one; without one, a re-authentication at the identity
  // provider is needed instead (ReauthNotice).
  const { user } = useAuth();
  const needsPassword = user?.has_password === true;
  const [runs, setRuns] = useState<BackupRun[]>([]);
  const [runsLoading, setRunsLoading] = useState(true);
  const [runsError, setRunsError] = useState<string | null>(null);
  const [targetState, setTargetState] = useState<TargetState | null>(null);
  const [targetStateError, setTargetStateError] = useState<string | null>(null);
  const [s3, setS3] = useState<S3Listing | null>(null);
  const [s3Error, setS3Error] = useState<string | null>(null);
  const [deletingS3, setDeletingS3] = useState<S3Archive | null>(null);
  // A finished import wipes-and-reinserts `users`, which cascades onto the
  // importing admin's own session row (see backup.py's module docstring on
  // requires_relogin). The very next poll after that commit gets a 401, so
  // we use skipAuthRedirect here and show our own "please log in again"
  // panel instead of letting apiFetch hard-redirect the admin away before
  // the completion report can be seen.
  const [sessionExpired, setSessionExpired] = useState(false);

  const reloadRuns = useCallback(async () => {
    try {
      const data = await apiJson<{ runs: BackupRun[] }>(`${BASE_PATH}/runs`, { skipAuthRedirect: true });
      setRuns(data.runs);
      setRunsError(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setSessionExpired(true);
        return;
      }
      setRunsError(errorMessage(err));
    } finally {
      setRunsLoading(false);
    }
  }, []);

  const reloadTargetState = useCallback(async () => {
    try {
      const data = await apiJson<TargetState>(`${BASE_PATH}/target-state`, { skipAuthRedirect: true });
      setTargetState(data);
      setTargetStateError(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setSessionExpired(true);
        return;
      }
      setTargetStateError(errorMessage(err));
    }
  }, []);

  const reloadS3 = useCallback(async () => {
    try {
      setS3(await apiJson<S3Listing>(`${BASE_PATH}/s3`, { skipAuthRedirect: true }));
      setS3Error(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return;
      setS3Error(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    // The loaders only set state after their first await, so nothing
    // cascades synchronously; the rule can't see through the async call.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void reloadRuns();
    void reloadTargetState();
    void reloadS3();
  }, [reloadRuns, reloadTargetState, reloadS3]);

  const activeRun = runs.find(isRunActive) ?? null;

  useVisiblePolling(() => {
    void reloadRuns();
  }, activeRun && !sessionExpired ? POLL_INTERVAL_MS : null);

  // A finished/failed import changes what target-state reports (freshness),
  // so refresh it whenever the active run disappears.
  const hadActiveRun = useRef(false);
  useEffect(() => {
    if (activeRun) {
      hadActiveRun.current = true;
    } else if (hadActiveRun.current) {
      hadActiveRun.current = false;
      void reloadTargetState();
      void reloadS3();
    }
  }, [activeRun, reloadTargetState, reloadS3]);

  const exportRuns = runs.filter((run) => run.kind === 'export');
  const latestImportRun = runs.find((run) => run.kind === 'import') ?? null;

  return (
    <div className="space-y-4">
      {user && !needsPassword && <ReauthNotice />}
      <SectionCard
        title={t('admin.backup.createTitle')}
        description={t('admin.backup.createDescription')}
      >
        <ExportForm
          disabled={isRunActive(activeRun)}
          s3Configured={s3?.configured ?? false}
          needsPassword={needsPassword}
          onStarted={reloadRuns}
        />

        <h3 className="mt-6 mb-2 font-semibold text-slate-950">{t('admin.backup.existingHeading')}</h3>
        <ErrorNotice message={runsError} />
        {runsLoading ? (
          <LoadingState label={t('admin.backup.loadingRuns')} />
        ) : exportRuns.length === 0 ? (
          <p className="py-4 text-sm text-slate-500">{t('admin.backup.noBackupsYet')}</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {exportRuns.map((run) => (
              <ExportRunRow key={run.id} run={run} />
            ))}
          </ul>
        )}
      </SectionCard>

      <SectionCard
        title={t('admin.backup.restoreTitle')}
        description={t('admin.backup.restoreDescription')}
      >
        {sessionExpired ? (
          <SessionExpiredNotice />
        ) : (
          <>
            <TargetStateBadge state={targetState} error={targetStateError} />
            <ImportForm
              disabled={isRunActive(activeRun)}
              allowForce={targetState ? !targetState.fresh : false}
              needsPassword={needsPassword}
              onStarted={async () => {
                await reloadRuns();
              }}
            />
            {latestImportRun && <ImportRunStatusPanel run={latestImportRun} />}
          </>
        )}
      </SectionCard>

      <SectionCard
        title={t('admin.backup.s3Title')}
        description={
          !s3 ? undefined : s3.configured ? t('admin.backup.s3Location', { location: s3.location }) : t('admin.backup.s3NotConfigured')
        }
      >
        <ErrorNotice message={s3Error} />
        {!s3 ? (
          !s3Error && <LoadingState label={t('admin.backup.loadingRuns')} />
        ) : s3.configured && s3.archives.length === 0 ? (
          <p className="py-4 text-sm text-slate-500">{t('admin.backup.noBackupsYet')}</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {s3.archives.map((archive) => (
              <S3ArchiveRow
                key={archive.key}
                archive={archive}
                disabled={isRunActive(activeRun) || sessionExpired}
                allowForce={targetState ? !targetState.fresh : false}
                needsPassword={needsPassword}
                onStarted={reloadRuns}
                onDelete={() => setDeletingS3(archive)}
              />
            ))}
          </ul>
        )}
      </SectionCard>

      {deletingS3 && (
        <ConfirmDialog
          title={t('admin.backup.deleteDialogTitle')}
          body={<p>{t('admin.backup.s3DeleteBody', { fileName: deletingS3.file_name })}</p>}
          confirmLabel={t('admin.backup.deleteDialogTitle')}
          onClose={() => setDeletingS3(null)}
          onConfirm={async () => {
            await apiSend(`${BASE_PATH}/s3/archives?key=${encodeURIComponent(deletingS3.key)}`, { method: 'DELETE' });
            setDeletingS3(null);
            await reloadS3();
          }}
        />
      )}
    </div>
  );
}

// The wipe-and-reinsert of `users` during an import invalidates the
// importing admin's own session (see backup.py's requires_relogin). The
// completion report only lands in the DB after that commit, so it can
// never be fetched by the now-dead session — the admin has to log back in
// to see it. Shown in place of the import form/status once a 401 fires.
function SessionExpiredNotice() {
  const { t } = useI18n();
  return (
    <div className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
      <div className="flex items-center gap-2 font-medium">
        <AlertTriangle size={15} />
        {t('admin.backup.sessionExpiredTitle')}
      </div>
      <p className="mt-1">{t('admin.backup.sessionExpiredBody')}</p>
      <a className="mt-2 inline-block font-medium text-amber-900 underline" href={loginUrl()}>
        {t('admin.backup.goToLogin')}
      </a>
    </div>
  );
}

// An account without a local password proves a new
// sign-in at its identity provider before export or restore. The server
// accepts it for 5 minutes and only for this browser session.
function ReauthNotice() {
  const { t } = useI18n();
  const href =
    typeof window === 'undefined'
      ? '#'
      : `${resolveApiBaseUrl()}/api/v1/auth/oidc/reauth?return_to=${encodeURIComponent(
          `${window.location.pathname}${window.location.search}${window.location.hash}`,
        )}`;
  return (
    <div className="rounded-xl border border-sky-200 bg-sky-50 px-4 py-3 text-sm text-sky-900">
      <div className="flex items-center gap-2 font-medium">
        <AlertTriangle size={15} />
        {t('admin.backup.reauthTitle')}
      </div>
      <p className="mt-1">{t('admin.backup.reauthBody')}</p>
      <a className="mt-2 inline-block font-medium text-sky-950 underline" href={href}>
        {t('admin.backup.reauthLink')}
      </a>
    </div>
  );
}

function TargetStateBadge({ state, error }: { state: TargetState | null; error: string | null }) {
  const { t } = useI18n();
  if (error) return <ErrorNotice message={error} />;
  if (!state) return <LoadingState label={t('admin.backup.targetStateChecking')} />;
  if (state.fresh) {
    return (
      <div className="mb-4 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
        {t('admin.backup.targetFresh')}
      </div>
    );
  }
  return (
    <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
      <div className="flex items-center gap-2 font-medium">
        <AlertTriangle size={15} />
        {t('admin.backup.targetNotFresh')}
      </div>
      {state.reasons.length > 0 && (
        <ul className="mt-2 list-disc space-y-0.5 pl-5">
          {state.reasons.map((reason) => (
            <li key={backendText(reason)}>{backendText(reason)}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ExportForm({
  disabled,
  s3Configured,
  needsPassword,
  onStarted,
}: {
  disabled: boolean;
  s3Configured: boolean;
  needsPassword: boolean;
  onStarted: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [target, setTarget] = useState<'download' | 's3'>('download');
  const [passphrase, setPassphrase] = useState('');
  const [confirmPassphrase, setConfirmPassphrase] = useState('');
  const [currentPassword, setCurrentPassword] = useState('');
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const tooShort = passphrase.length > 0 && passphrase.length < MIN_PASSPHRASE_LENGTH;
  const mismatch = confirmPassphrase.length > 0 && passphrase !== confirmPassphrase;
  const canStart =
    !disabled &&
    !starting &&
    passphrase.length >= MIN_PASSPHRASE_LENGTH &&
    passphrase === confirmPassphrase &&
    (!needsPassword || currentPassword.length > 0);
  const payload = JSON.stringify(needsPassword ? { passphrase, current_password: currentPassword } : { passphrase });

  async function start(event: FormEvent) {
    event.preventDefault();
    if (!canStart) return;
    setStarting(true);
    setError(null);
    try {
      if (target === 's3') {
        // Runs in the background on the server; the run list polls it.
        await apiJson<BackupRun>(`${BASE_PATH}/s3/exports`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: payload,
        });
        setPassphrase('');
        setConfirmPassphrase('');
        setCurrentPassword('');
        await onStarted();
        return;
      }
      // The server streams the archive straight into this response -- it
      // keeps no copy, so there is nothing to download later.
      const response = await apiFetch(`${BASE_PATH}/exports`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: payload,
      });
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { detail?: unknown } | null;
        throw new ApiError(
          response.status,
          typeof body?.detail === 'string' ? body.detail : t('admin.backup.exportFailed'),
        );
      }
      await saveResponseAsFile(response, 'weave.weave-backup');
      setPassphrase('');
      setConfirmPassphrase('');
      setCurrentPassword('');
      await onStarted();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setStarting(false);
    }
  }

  return (
    <form className="space-y-4" onSubmit={start}>
      <ErrorNotice message={error} />
      <div className="grid gap-4 sm:grid-cols-2">
        <Field
          label={t('admin.backup.passphraseLabel')}
          hint={t('admin.backup.passphraseHint', { min: MIN_PASSPHRASE_LENGTH })}
        >
          <input
            className={inputClass}
            type="password"
            required
            minLength={MIN_PASSPHRASE_LENGTH}
            value={passphrase}
            onChange={(event) => setPassphrase(event.target.value)}
            autoComplete="new-password"
          />
          {tooShort && (
            <span className="mt-1 block text-xs text-red-600">
              {t('admin.backup.passphraseTooShort', { min: MIN_PASSPHRASE_LENGTH })}
            </span>
          )}
        </Field>
        <Field label={t('admin.backup.passphraseConfirmLabel')}>
          <input
            className={inputClass}
            type="password"
            required
            value={confirmPassphrase}
            onChange={(event) => setConfirmPassphrase(event.target.value)}
            autoComplete="new-password"
          />
          {mismatch && <span className="mt-1 block text-xs text-red-600">{t('admin.backup.passphraseMismatch')}</span>}
        </Field>
      </div>
      {needsPassword && (
        <CurrentPasswordField value={currentPassword} onChange={setCurrentPassword} />
      )}
      <div className="flex flex-wrap gap-4 text-sm text-slate-700">
        <label className="flex items-center gap-2">
          <input type="radio" name="backup-target" checked={target === 'download'} onChange={() => setTarget('download')} />
          {t('admin.backup.targetDownload')}
        </label>
        <label className={`flex items-center gap-2 ${s3Configured ? '' : 'opacity-50'}`}>
          <input
            type="radio"
            name="backup-target"
            disabled={!s3Configured}
            checked={target === 's3'}
            onChange={() => setTarget('s3')}
          />
          {t('admin.backup.targetS3')}
        </label>
      </div>
      {target === 'download' && (
        <p className="text-xs text-slate-500">
          {s3Configured ? t('admin.backup.targetDownloadMemoryHint') : t('admin.backup.targetDownloadMemoryHintNoS3')}
        </p>
      )}
      <Button type="submit" disabled={!canStart}>
        {target === 's3' ? <CloudUpload size={15} /> : <HardDriveDownload size={15} />}
        {starting ? t('admin.backup.starting') : disabled ? t('admin.backup.runActive') : t('admin.backup.createTitle')}
      </Button>
    </form>
  );
}

function ExportRunRow({ run }: { run: BackupRun }) {
  const { t, formatDate, formatNumber } = useI18n();
  const report = run.report as ExportReport | null;
  return (
    <li className="flex flex-wrap items-center justify-between gap-3 py-3">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <Archive size={15} className="text-emerald-700" />
          <span className="font-medium text-slate-950">
            {run.file_name ?? t('admin.backup.unnamedBackup', { id: run.id.slice(0, 8) })}
          </span>
          {report?.missing_objects ? <Badge tone="amber">{t('admin.backup.statusIncomplete')}</Badge> : <RunStatusBadge status={run.status} />}
        </div>
        <div className="mt-1 flex flex-wrap gap-x-4 gap-y-0.5 text-xs text-slate-500">
          <span>{formatDate(run.created_at, { dateStyle: 'medium', timeStyle: 'short' })}</span>
          <span>{formatBytes(run.size_bytes, formatNumber)}</span>
          {report?.location && <span className="break-all">{report.location}</span>}
          {report && (
            <span>{t('admin.backup.rowsInTables', { rows: rowTotal(report.tables), tables: Object.keys(report.tables).length })}</span>
          )}
        </div>
        {run.status === 'running' && run.progress.table && (
          <p className="mt-1 text-xs text-slate-500">
            {t('admin.backup.exportRunning', { table: run.progress.table, rows: run.progress.rows_done ?? 0 })}
          </p>
        )}
        {run.status === 'failed' && run.error_message && (
          <p className="mt-1 text-xs text-red-600">{backendText(run.error_message)}</p>
        )}
        {report?.warnings?.map((warning, index) => (
          <p key={index} className="mt-1 text-xs text-amber-800">{backendText(warning)}</p>
        ))}
      </div>
    </li>
  );
}

function CurrentPasswordField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const { t } = useI18n();
  return (
    <Field label={t('admin.backup.currentPasswordLabel')} hint={t('admin.backup.currentPasswordHint')}>
      <input
        className={inputClass}
        type="password"
        required
        value={value}
        onChange={(event) => onChange(event.target.value)}
        autoComplete="current-password"
      />
    </Field>
  );
}

function RunStatusBadge({ status }: { status: BackupRunStatus }) {
  const { t } = useI18n();
  const labels: Record<BackupRunStatus, string> = {
    queued: t('admin.backup.statusQueued'),
    running: t('admin.backup.statusRunning'),
    finished: t('admin.backup.statusFinished'),
    failed: t('admin.backup.statusFailed'),
  };
  const tones: Record<BackupRunStatus, 'slate' | 'amber' | 'emerald' | 'red'> = {
    queued: 'slate',
    running: 'amber',
    finished: 'emerald',
    failed: 'red',
  };
  return <Badge tone={tones[status]}>{labels[status]}</Badge>;
}

function ImportForm({
  disabled,
  allowForce,
  needsPassword,
  onStarted,
}: {
  disabled: boolean;
  allowForce: boolean;
  needsPassword: boolean;
  onStarted: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [file, setFile] = useState<File | null>(null);
  const [passphrase, setPassphrase] = useState('');
  const [currentPassword, setCurrentPassword] = useState('');
  const [force, setForce] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const canStart =
    !disabled &&
    !starting &&
    file != null &&
    passphrase.length > 0 &&
    (!needsPassword || currentPassword.length > 0) &&
    (allowForce ? force : true);

  async function start(event: FormEvent) {
    event.preventDefault();
    if (!file || !canStart) return;
    setStarting(true);
    setError(null);
    try {
      const body = new FormData();
      body.append('file', file);
      body.append('passphrase', passphrase);
      body.append('force', String(force));
      if (needsPassword) body.append('current_password', currentPassword);
      const response = await apiFetch(`${BASE_PATH}/imports`, { method: 'POST', body });
      if (!response.ok) {
        let detail = t('admin.backup.importFailedFallback', { status: response.status });
        try {
          const responseBody = await response.json();
          if (typeof responseBody?.detail === 'string') detail = backendText(responseBody.detail);
        } catch {
          // Non-JSON error body — keep the generic message.
        }
        throw new Error(detail);
      }
      setFile(null);
      setPassphrase('');
      setCurrentPassword('');
      setForce(false);
      await onStarted();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setStarting(false);
    }
  }

  return (
    <form className="space-y-4 border-t border-slate-100 pt-4" onSubmit={start}>
      <ErrorNotice message={error} />
      <FileDrop className="text-[13px] text-[var(--ink-2)]" required accept=".weave-backup" disabled={starting} label={t('admin.backup.archiveFieldLabel')}
        hint={t('admin.backup.archiveFieldHint')} file={file} onClear={() => setFile(null)} onFiles={([picked]) => setFile(picked.file)} />
      <Field label={t('admin.backup.archivePassphraseLabel')} hint={t('admin.backup.archivePassphraseHint')}>
        <input
          className={inputClass}
          type="password"
          required
          value={passphrase}
          onChange={(event) => setPassphrase(event.target.value)}
          autoComplete="off"
        />
      </Field>
      {needsPassword && <CurrentPasswordField value={currentPassword} onChange={setCurrentPassword} />}
      {allowForce && (
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={force} onChange={(event) => setForce(event.target.checked)} />
          {t('admin.backup.overwriteExisting')}
        </label>
      )}
      <Button type="submit" disabled={!canStart}>
        <Upload size={15} />
        {starting ? t('admin.backup.starting') : disabled ? t('admin.backup.runActive') : t('admin.backup.startRestore')}
      </Button>
    </form>
  );
}

function ImportRunStatusPanel({ run }: { run: BackupRun }) {
  const { t } = useI18n();
  if (run.status === 'queued' || run.status === 'running') {
    return (
      <div className="mt-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
        <div className="flex items-center gap-2 font-medium">
          <RotateCcw size={15} className="animate-spin" />
          {t('admin.backup.restoreRunning')}
        </div>
        {run.progress.table && (
          <p className="mt-1 text-xs">
            {t('admin.backup.tableProgress', { table: run.progress.table, rows: run.progress.rows_done ?? 0 })}
          </p>
        )}
      </div>
    );
  }
  if (run.status === 'failed') {
    return (
      <div className="mt-4 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
        <p className="font-medium">{t('admin.backup.restoreFailed')}</p>
        {run.error_message && <p className="mt-1">{backendText(run.error_message)}</p>}
      </div>
    );
  }
  if (run.status === 'finished' && run.report) {
    const report = run.report as ImportReport;
    return (
      <div className="mt-4 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
        {report.missing_objects
          ? <p className="font-medium text-amber-800">{t('admin.backup.restoreIncomplete')}</p>
          : <p className="font-medium">{t('admin.backup.restoreComplete')}</p>}
        <ul className="mt-2 space-y-0.5">
          <li>{t('admin.backup.rowsRestored', { rows: rowTotal(report.tables), tables: Object.keys(report.tables).length })}</li>
          <li>{t('admin.backup.filesRestored', { count: report.files_restored })}</li>
          <li>{t('admin.backup.releasesRequeued', { count: report.requeued_releases })}</li>
        </ul>
        <p className="mt-2 font-medium">{t('admin.backup.indexRebuildNotice')}</p>
        <p className="mt-1 text-xs text-emerald-800">{report.indexing_note}</p>
        {report.requires_relogin && (
          <p className="mt-2 font-medium text-emerald-900">{t('admin.backup.pleaseSignInAgain')}</p>
        )}
        {report.skipped.length > 0 && (
          <p className="mt-2 text-xs">{t('admin.backup.skippedLabel', { items: report.skipped.join(', ') })}</p>
        )}
        {report.warnings.length > 0 && (
          <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-amber-800">
            {report.warnings.map((warning, index) => (
              <li key={index}>{backendText(warning)}</li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  return null;
}

function S3ArchiveRow({
  archive,
  disabled,
  allowForce,
  needsPassword,
  onStarted,
  onDelete,
}: {
  archive: S3Archive;
  disabled: boolean;
  allowForce: boolean;
  needsPassword: boolean;
  onStarted: () => Promise<void>;
  onDelete: () => void;
}) {
  const { t, formatDate, formatNumber } = useI18n();
  const [open, setOpen] = useState(false);
  const [passphrase, setPassphrase] = useState('');
  const [currentPassword, setCurrentPassword] = useState('');
  const [force, setForce] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const canStart =
    !disabled &&
    !starting &&
    passphrase.length > 0 &&
    (!needsPassword || currentPassword.length > 0) &&
    (allowForce ? force : true);

  async function start(event: FormEvent) {
    event.preventDefault();
    if (!canStart) return;
    setStarting(true);
    setError(null);
    try {
      await apiJson<BackupRun>(`${BASE_PATH}/s3/imports`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(
          needsPassword
            ? { key: archive.key, passphrase, force, current_password: currentPassword }
            : { key: archive.key, passphrase, force },
        ),
      });
      setOpen(false);
      setPassphrase('');
      setCurrentPassword('');
      setForce(false);
      await onStarted();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setStarting(false);
    }
  }

  return (
    <li className="py-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Archive size={15} className="text-emerald-700" />
            <span className="font-medium text-slate-950">{archive.file_name}</span>
          </div>
          <div className="mt-1 flex flex-wrap gap-x-4 gap-y-0.5 text-xs text-slate-500">
            {archive.last_modified && (
              <span>{formatDate(archive.last_modified, { dateStyle: 'medium', timeStyle: 'short' })}</span>
            )}
            <span>{formatBytes(archive.size_bytes, formatNumber)}</span>
          </div>
        </div>
        <div className="flex gap-1">
          <Button variant="ghost" size="sm" disabled={disabled} onClick={() => setOpen((value) => !value)}>
            <RotateCcw size={15} />
            {t('admin.backup.startRestore')}
          </Button>
          <Button variant="ghost" size="sm" onClick={onDelete}>
            <Trash2 size={15} />
            {t('common.delete')}
          </Button>
        </div>
      </div>
      {open && (
        <form className="mt-3 space-y-3 rounded-xl border border-slate-100 p-4" onSubmit={start}>
          <ErrorNotice message={error} />
          <Field label={t('admin.backup.archivePassphraseLabel')} hint={t('admin.backup.archivePassphraseHint')}>
            <input
              className={inputClass}
              type="password"
              required
              value={passphrase}
              onChange={(event) => setPassphrase(event.target.value)}
              autoComplete="off"
            />
          </Field>
          {needsPassword && <CurrentPasswordField value={currentPassword} onChange={setCurrentPassword} />}
          {allowForce && (
            <label className="flex items-center gap-2 text-sm text-slate-700">
              <input type="checkbox" checked={force} onChange={(event) => setForce(event.target.checked)} />
              {t('admin.backup.overwriteExisting')}
            </label>
          )}
          <Button type="submit" disabled={!canStart}>
            <Upload size={15} />
            {starting ? t('admin.backup.starting') : t('admin.backup.startRestore')}
          </Button>
        </form>
      )}
    </li>
  );
}

'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Gauge, Play, Square } from 'lucide-react';

import { Badge, ErrorNotice, LoadingState, SectionCard, errorMessage } from '@/components/admin/admin-shared';
import { Button } from '@/components/ui/button';
import { useI18n } from '@/i18n/provider';
import type { MessageKey, MessageVars } from '@/i18n/messages';
import { apiJson } from '@/lib/api';
import {
  QUEUE_AGE_THRESHOLD_S, SAMPLED_QUEUES, SAMPLE_DURATION_MS, SAMPLE_GAP_MS, SAMPLE_INTERVAL_MS, SAMPLE_PATH,
  loadGates, measureGate, percentile, queueAges,
  type Gate, type GateList, type GateResult, type GateStatus, type SampledQueue,
} from '@/lib/gates';

type Translate = (key: MessageKey, vars?: MessageVars) => string;
type Tone = 'emerald' | 'amber' | 'red' | 'slate';

// Display order of the groups; a group the catalog adds later goes last.
const GROUPS = ['queues', 'ocr', 'vl', 'memory', 'resources', 'knowledge', 'database', 'chat'];
const TONE: Record<GateStatus, Tone> = {
  ok: 'emerald', triggered: 'red', attention: 'amber', insufficient: 'slate', info: 'slate', staging_only: 'slate',
  timeout: 'amber', error: 'red', busy: 'slate', unsupported: 'slate',
};
// Rows of a query shown under "Details"; the backend keeps up to 200.
const DETAIL_ROWS = 20;
// Answers the backend does not cache: they leave the last verdict on screen.
const TRANSIENT: GateStatus[] = ['busy', 'unsupported'];

/** "admin.<prefix>.<key>" if the catalog knows it, else the key itself. */
function label(t: Translate, prefix: string, key: string): string {
  const messageKey = `admin.${prefix}.${key}` as MessageKey;
  const text = t(messageKey);
  return text === messageKey ? key : text;
}

type FormatNumber = (value: number) => string;

function formatValue(value: unknown, t: Translate, num: FormatNumber): string {
  if (value === null || value === undefined) return '–';
  if (typeof value === 'boolean') return value ? t('admin.gates.yes') : t('admin.gates.no');
  if (typeof value === 'number') return num(value);
  if (Array.isArray(value)) return value.length ? value.map((item) => formatValue(item, t, num)).join(', ') : '–';
  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>);
    return entries.length ? entries.map(([key, item]) => `${key}: ${formatValue(item, t, num)}`).join(', ') : '–';
  }
  return String(value);
}

export function GatesTab() {
  const { t, formatNumber } = useI18n();
  const num = useCallback((value: number) => formatNumber(value, { maximumFractionDigits: 2 }), [formatNumber]);
  const [data, setData] = useState<GateList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [measuring, setMeasuring] = useState<string | null>(null);
  const [notices, setNotices] = useState<Record<string, string>>({});
  const [batch, setBatch] = useState<{ done: number; total: number; stopped: string | null } | null>(null);

  useEffect(() => {
    loadGates().then(setData).catch((err) => setError(`${t('admin.gates.loadFailed')} ${errorMessage(err)}`));
  }, [t]);

  const store = useCallback((result: GateResult) => {
    setData((current) => current && {
      ...current,
      gates: current.gates.map((gate) => (gate.id === result.gate_id ? { ...gate, result } : gate)),
    });
  }, []);

  /** Measures one gate; a busy or unsupported answer is returned, not stored. */
  const measure = useCallback(async (id: string): Promise<GateResult> => {
    setMeasuring(id);
    try {
      const result = await measureGate(id);
      if (TRANSIENT.includes(result.status)) {
        const reason = label(t, 'gates.status', result.status);
        setNotices((current) => ({ ...current, [id]: result.detail ? `${reason}: ${result.detail}` : reason }));
      } else {
        store(result);
        setNotices((current) => {
          const next = { ...current };
          delete next[id];
          return next;
        });
      }
      setError(null);
      return result;
    } finally {
      setMeasuring(null);
    }
  }, [store, t]);

  const measureOne = (id: string) => void measure(id).catch((err) => setError(errorMessage(err)));

  // One after the other: the backend runs one measurement at a time anyway,
  // and a rate limit or failure ends the batch instead of repeating itself.
  const measureAll = async () => {
    const ids = (data?.gates ?? []).filter((gate) => gate.measurable).map((gate) => gate.id);
    setBatch({ done: 0, total: ids.length, stopped: null });
    for (let index = 0; index < ids.length; index += 1) {
      try {
        const result = await measure(ids[index]);
        // Another measurement holds the lock: every further gate would say the same.
        if (result.status === 'busy') {
          setBatch({ done: index, total: ids.length, stopped: label(t, 'gates.status', 'busy') });
          return;
        }
      } catch (err) {
        setBatch({ done: index, total: ids.length, stopped: errorMessage(err) });
        return;
      }
      setBatch({ done: index + 1, total: ids.length, stopped: null });
    }
  };

  if (!data) return error ? <ErrorNotice message={error} /> : <LoadingState />;

  const groups = [...GROUPS, ...new Set(data.gates.map((gate) => gate.group).filter((group) => !GROUPS.includes(group)))];
  const running = measuring !== null;
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-5 py-4">
        <div className="max-w-3xl text-sm text-[var(--ink-2)]">
          <p>{t('admin.gates.description')}</p>
          <p className="mt-1 text-[var(--muted)]">
            {t('admin.gates.timeoutHint', { seconds: Math.round(data.statement_timeout_ms / 1000) })}
          </p>
        </div>
        <div className="flex flex-col items-end gap-1">
          <Button type="button" onClick={() => void measureAll()} disabled={running}>
            <Gauge size={16} />
            {t('admin.gates.measureAll')}
          </Button>
          {batch && (
            <p className="text-xs text-[var(--muted)]" role="status">
              {batch.stopped
                ? t('admin.gates.measureAllStopped', { done: batch.done, total: batch.total, reason: batch.stopped })
                : t('admin.gates.measureAllProgress', { done: batch.done, total: batch.total })}
            </p>
          )}
        </div>
      </div>
      <ErrorNotice message={error} />
      {groups.map((group) => {
        const gates = data.gates.filter((gate) => gate.group === group);
        if (!gates.length) return null;
        return (
          <SectionCard key={group} title={label(t, 'gates.group', group)}>
            <div className="-mx-5 -my-5 overflow-x-auto">
              <table className="w-full min-w-[760px] table-fixed text-left text-sm">
                <thead className="text-xs uppercase tracking-wide text-[var(--muted)]">
                  <tr className="border-b border-[var(--line)]">
                    <th scope="col" className="w-[30%] px-5 py-2.5 font-semibold">{t('admin.gates.col.gate')}</th>
                    <th scope="col" className="w-[16%] px-5 py-2.5 font-semibold">{t('admin.gates.col.status')}</th>
                    <th scope="col" className="px-5 py-2.5 font-semibold">{t('admin.gates.col.values')}</th>
                    <th scope="col" className="w-[14%] px-5 py-2.5 font-semibold">{t('admin.gates.col.action')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--line)]">
                  {gates.map((gate) => (
                    <GateRow key={gate.id} gate={gate} t={t} num={num} busy={running} measuring={measuring === gate.id}
                      notice={notices[gate.id]} onMeasure={() => measureOne(gate.id)} />
                  ))}
                </tbody>
              </table>
            </div>
          </SectionCard>
        );
      })}
    </div>
  );
}

function GateRow({ gate, t, num, busy, measuring, notice, onMeasure }: {
  gate: Gate; t: Translate; num: FormatNumber; busy: boolean; measuring: boolean; notice?: string; onMeasure: () => void;
}) {
  const { formatDate } = useI18n();
  const section = gate.section.replaceAll('`', '');
  const name = label(t, 'gates.gate', gate.id);
  const result = gate.result;
  return (
    <tr className="align-top">
      <th scope="row" className="px-5 py-3 font-medium text-[var(--ink)]">
        {name}
        {gate.plan.length > 0 && <span className="ml-2 font-mono text-xs font-normal text-[var(--muted)]">{gate.plan.join(', ')}</span>}
        <span className="block text-xs font-normal text-[var(--muted)]">{t('admin.gates.section', { section })}</span>
        {(gate.kind === 'partial' || gate.kind === 'staging') && (
          <span className="block text-xs font-normal text-[var(--muted)]">{t(`admin.gates.kind.${gate.kind}`)}</span>
        )}
      </th>
      <td className="px-5 py-3">
        {gate.kind === 'command' && <Badge tone="slate">{t('admin.gates.kind.command')}</Badge>}
        {gate.kind === 'sampler' && <Badge tone="slate">{t('admin.gates.kind.sampler')}</Badge>}
        {gate.measurable && (result
          ? <Badge tone={TONE[result.status] ?? 'slate'}>{label(t, 'gates.status', result.status)}</Badge>
          : <Badge tone="slate">{t('admin.gates.notMeasured')}</Badge>)}
        {result && (
          <span className="mt-1 block text-xs text-[var(--muted)]">
            {formatDate(result.measured_at, { dateStyle: 'short', timeStyle: 'short' })} · {t('admin.gates.duration', { ms: result.duration_ms })}
          </span>
        )}
        {notice && <span className="mt-1 block text-xs text-amber-700" role="status">{notice}</span>}
      </td>
      <td className="px-5 py-3 text-[var(--ink-2)]">
        {gate.kind === 'sampler' ? <QueueAgeSampler t={t} /> : result && (
          <>
            {result.detail && <p className="text-xs text-[var(--muted)]">{result.detail}</p>}
            <ul className="space-y-0.5">
              {Object.entries(result.values).map(([key, value]) => (
                <li key={key}>{label(t, 'gates.value', key)}: {formatValue(value, t, num)}</li>
              ))}
            </ul>
            <ResultRows rows={result.rows} t={t} num={num} />
          </>
        )}
      </td>
      <td className="px-5 py-3">
        {gate.measurable && (
          <Button type="button" variant="outline" size="sm" onClick={onMeasure} disabled={busy}
            aria-label={t('admin.gates.measureGate', { gate: name })}>
            {measuring ? t('admin.gates.measuring') : t('admin.gates.measure')}
          </Button>
        )}
      </td>
    </tr>
  );
}

function ResultRows({ rows, t, num }: { rows: Record<string, unknown>[][]; t: Translate; num: FormatNumber }) {
  const parts = rows.filter((part) => part.length);
  if (!parts.length) return null;
  return (
    <details className="mt-2">
      <summary className="cursor-pointer text-xs text-[var(--muted)]">{t('admin.gates.rows')}</summary>
      {parts.map((part, index) => {
        const columns = Object.keys(part[0]);
        return (
          <div key={index} className="mt-2 overflow-x-auto">
            <table className="text-xs">
              <thead>
                <tr>{columns.map((column) => <th key={column} scope="col" className="pr-3 text-left font-mono font-normal text-[var(--muted)]">{column}</th>)}</tr>
              </thead>
              <tbody>
                {part.slice(0, DETAIL_ROWS).map((row, rowIndex) => (
                  <tr key={rowIndex}>{columns.map((column) => <td key={column} className="pr-3 tabular-nums">{formatValue(row[column], t, num)}</td>)}</tr>
                ))}
              </tbody>
            </table>
            {part.length > DETAIL_ROWS && <p className="text-xs text-[var(--muted)]">{t('admin.gates.moreRows', { count: part.length - DETAIL_ROWS })}</p>}
          </div>
        );
      })}
    </details>
  );
}

type SamplerRun = {
  startedAt: number;
  lastAt: number | null;
  samples: Partial<Record<SampledQueue, number[]>>;
  /** Queues an answer did not list at all (a release before P4-05). */
  missing: SampledQueue[];
  polls: number;
  failures: number;
  /** Intervals the browser stretched (hidden tab, sleep): the run is not the documented hour of 30 s steps. */
  gaps: number;
  done: boolean;
};

/**
 * P5-08: samples the admin system status (P4-05) every 30 s for one hour of
 * wall-clock time and shows p95 of the oldest message's age per queue. Runs
 * only while the page is open and visible; the result is not stored.
 */
function QueueAgeSampler({ t }: { t: Translate }) {
  const [run, setRun] = useState<SamplerRun | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState(false);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  // A stop or restart invalidates answers still on their way.
  const runId = useRef(0);
  const pending = useRef(false);
  const startedAt = useRef(0);

  const stop = useCallback(() => {
    if (timer.current) clearInterval(timer.current);
    timer.current = null;
    runId.current += 1;
    pending.current = false;
    setActive(false);
  }, []);
  useEffect(() => stop, [stop]);

  const sample = useCallback(async () => {
    if (pending.current) return; // the previous round is still running: skip this tick
    pending.current = true;
    const id = runId.current;
    let answer: Partial<Record<SampledQueue, number | null>> | null = null;
    try {
      answer = queueAges(await apiJson<{ queues?: [] }>(SAMPLE_PATH));
      if (id === runId.current) setError(null);
    } catch (err) {
      if (id === runId.current) setError(errorMessage(err));
    } finally {
      if (id === runId.current) pending.current = false;
    }
    if (id !== runId.current) return;
    const now = Date.now();
    const finished = now - startedAt.current >= SAMPLE_DURATION_MS;
    setRun((current) => {
      if (!current) return current;
      const next: SamplerRun = {
        ...current, polls: current.polls + 1, lastAt: now,
        gaps: current.gaps + (current.lastAt !== null && now - current.lastAt > SAMPLE_GAP_MS ? 1 : 0),
        failures: current.failures + (answer ? 0 : 1),
        samples: { ...current.samples },
        missing: [...current.missing],
      };
      for (const name of SAMPLED_QUEUES) {
        const age = answer?.[name];
        if (typeof age === 'number') next.samples[name] = [...(next.samples[name] ?? []), age];
        if (answer && age === undefined && !next.missing.includes(name)) next.missing.push(name);
      }
      next.done = finished;
      return next;
    });
    if (finished) stop();
  }, [stop]);

  const start = () => {
    stop();
    startedAt.current = Date.now();
    setRun({ startedAt: startedAt.current, lastAt: null, samples: {}, missing: [], polls: 0, failures: 0, gaps: 0, done: false });
    setError(null);
    setActive(true);
    void sample();
    timer.current = setInterval(() => void sample(), SAMPLE_INTERVAL_MS);
  };

  const elapsed = run ? Math.floor(((run.lastAt ?? run.startedAt) - run.startedAt) / 60_000) : 0;
  return (
    <div className="space-y-1">
      <p className="text-xs text-[var(--muted)]">{t('admin.gates.sampler.threshold', { seconds: QUEUE_AGE_THRESHOLD_S })}</p>
      {run && (
        <div role="status" className="space-y-1">
          {SAMPLED_QUEUES.map((name) => {
            const values = run.samples[name] ?? [];
            const p95 = percentile(values, 0.95);
            if (run.missing.includes(name)) return <p key={name}>{t('admin.gates.sampler.missing', { name })}</p>;
            return (
              <p key={name} className="tabular-nums">
                {p95 === null
                  ? t('admin.gates.sampler.empty', { name, count: values.length })
                  : t(p95 > QUEUE_AGE_THRESHOLD_S ? 'admin.gates.sampler.over' : 'admin.gates.sampler.under', { name, count: values.length, p95 })}
              </p>
            );
          })}
          <p className="text-xs text-[var(--muted)]">
            {run.done
              ? t(run.failures || run.gaps ? 'admin.gates.sampler.doneGaps' : 'admin.gates.sampler.done',
                { polls: run.polls, failures: run.failures, gaps: run.gaps })
              : t('admin.gates.sampler.preliminary', { minutes: elapsed, polls: run.polls, failures: run.failures, gaps: run.gaps })}
          </p>
        </div>
      )}
      {error && <p className="text-xs text-red-700" role="alert">{error}</p>}
      <Button type="button" variant="outline" size="sm" onClick={active ? stop : start}>
        {active ? <Square size={14} /> : <Play size={14} />}
        {active ? t('admin.gates.sampler.stop') : t('admin.gates.sampler.start')}
      </Button>
    </div>
  );
}

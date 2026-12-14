import { apiJson } from '@/lib/api';

/** How Weave-Ingest gets a gate's numbers (app/services/gate_catalog.py). */
export type GateKind = 'measured' | 'partial' | 'staging' | 'sampler' | 'command';

/** A verdict, or why a measurement has none. */
export type GateStatus =
  | 'ok' | 'triggered' | 'attention' | 'insufficient' | 'info' | 'staging_only'
  | 'timeout' | 'error' | 'busy' | 'unsupported';

export type GateResult = {
  gate_id: string;
  status: GateStatus;
  values: Record<string, unknown>;
  /** One row list per query of the gate. */
  rows: Record<string, unknown>[][];
  measured_at: string;
  duration_ms: number;
  detail: string | null;
};

export type Gate = {
  id: string;
  group: string;
  plan: string[];
  kind: GateKind;
  /** Paragraph of docs/betrieb.md section 13.1 with the query or command. */
  section: string;
  measurable: boolean;
  result: GateResult | null;
};

export type GateList = { gates: Gate[]; statement_timeout_ms: number };

const BASE = '/api/v1/admin/gates';

export function loadGates(): Promise<GateList> {
  return apiJson<GateList>(BASE);
}

export function measureGate(id: string): Promise<GateResult> {
  return apiJson<GateResult>(`${BASE}/${encodeURIComponent(id)}/measure`, { method: 'POST' });
}

/** Nearest-rank percentile, the rule of the commands in docs/betrieb.md section 13.1. */
export function percentile(values: number[], q: number): number | null {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.max(1, Math.ceil(q * sorted.length)) - 1];
}

// P5-08 (section 13.1 "Wartezeit IO- und knowledge-Queue"): one hour of samples
// every 30 s of the oldest message's age, p95 per queue against 60 s.
export const SAMPLED_QUEUES = ['weave.ingest.default', 'weave.knowledge.index'] as const;
export type SampledQueue = (typeof SAMPLED_QUEUES)[number];
export const SAMPLE_INTERVAL_MS = 30_000;
export const SAMPLE_DURATION_MS = 60 * 60_000;
/** A gap this much longer than the interval means the browser throttled the page. */
export const SAMPLE_GAP_MS = SAMPLE_INTERVAL_MS * 1.5;
export const QUEUE_AGE_THRESHOLD_S = 60;
export const SAMPLE_PATH = '/api/v1/auth/admin/system-status?refresh=true';

type QueueSample = { name?: unknown; depth?: unknown; oldest_age_seconds?: unknown };

/**
 * One system-status answer per sampled queue: its age, null when it cannot be
 * read (broker down: depth null; a waiting head message without a stamp), and
 * undefined when the answer does not list it at all (a release before P4-05,
 * Knowledge not reporting). An empty queue has no oldest message: 0 s.
 */
export function queueAges(status: { queues?: QueueSample[] }): Partial<Record<SampledQueue, number | null>> {
  const ages: Partial<Record<SampledQueue, number | null>> = {};
  for (const queue of status.queues ?? []) {
    const name = queue.name as SampledQueue;
    if (!SAMPLED_QUEUES.includes(name)) continue;
    if (queue.depth === 0) ages[name] = 0;
    else if (typeof queue.depth === 'number' && typeof queue.oldest_age_seconds === 'number') ages[name] = queue.oldest_age_seconds;
    else ages[name] = null;
  }
  return ages;
}

import { resolveApiBaseUrl } from '@/lib/api-base';
import { backendText } from '@/i18n/backend';

/** Error thrown by {@link apiJson} for non-ok responses; `detail` is already in the UI language. */
export class ApiError extends Error {
  status: number;
  detail: string;
  /** The backend's own text, for telling errors apart -- never for display. */
  raw: string;

  constructor(status: number, detail: string) {
    const text = backendText(detail);
    super(text);
    this.name = 'ApiError';
    this.status = status;
    this.detail = text;
    this.raw = detail;
  }
}

export interface ApiFetchInit extends RequestInit {
  /**
   * Suppress the automatic hard-redirect to /login on a 401 response.
   * Use for probes where a 401 is an expected outcome (e.g. GET /me,
   * failed login attempts).
   */
  skipAuthRedirect?: boolean;
}

/** Paths where a 401 must never trigger a redirect (would loop). */
const AUTH_PAGES = ['/login', '/join'];

function onAuthPage(): boolean {
  if (typeof window === 'undefined') return false;
  const { pathname } = window.location;
  return AUTH_PAGES.some((p) => pathname === p || pathname.startsWith(`${p}/`));
}

/** Shared by auth-context.tsx's own mount-time redirect so both paths to
 * /login carry the same returnTo target. */
export function loginUrl(): string {
  if (typeof window === 'undefined') return '/login';
  const returnTo = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  return `/login?returnTo=${encodeURIComponent(returnTo)}`;
}

/**
 * Fetch wrapper for all backend API calls.
 *
 * - Prefixes the runtime-resolved API base URL when `path` starts with '/'.
 * - Always sends credentials (httpOnly session cookie).
 * - On 401 (unless `skipAuthRedirect`, or already on /login or /setup),
 *   hard-redirects the browser to /login. The response is still returned.
 */
export async function apiFetch(path: string, init?: ApiFetchInit): Promise<Response> {
  const { skipAuthRedirect, ...rest } = init ?? {};
  const url = path.startsWith('/') ? `${resolveApiBaseUrl()}${path}` : path;

  const res = await fetch(url, {
    ...rest,
    credentials: 'include',
    headers: rest.headers,
  });

  if (res.status === 401 && !skipAuthRedirect && typeof window !== 'undefined' && !onAuthPage()) {
    window.location.assign(loginUrl());
  }

  return res;
}

/**
 * Disambiguates a 401 from a password-capable job endpoint (which uses
 * skipAuthRedirect because 401 normally means "wrong/missing document
 * password"): probes GET /me, and if the session itself is dead,
 * hard-redirects to /login and returns true. Returns false when the
 * session is alive (the 401 really was about the document password)
 * or when the probe fails (can't tell — let the caller handle it).
 */
export async function redirectIfSessionExpired(): Promise<boolean> {
  try {
    const res = await apiFetch('/api/v1/auth/me', { skipAuthRedirect: true });
    if (res.status === 401 && typeof window !== 'undefined' && !onAuthPage()) {
      window.location.assign(loginUrl());
      return true;
    }
  } catch {
    // Backend unreachable — treat as a document-password 401.
  }
  return false;
}

/**
 * Request headers carrying a job's document password for the
 * password-capable `/api/v1/jobs/{id}/...` endpoints. Sent as a header, not
 * `?password=`, so it stays out of URLs, access logs and browser history;
 * percent-encoded because header values cannot carry arbitrary UTF-8.
 */
export function documentPasswordHeaders(password?: string | null): Record<string, string> {
  return password ? { 'X-Document-Password': encodeURIComponent(password) } : {};
}

/**
 * Flattens a FastAPI request-validation `detail` array
 * (`[{loc, msg, type}, …]`) into a readable field-prefixed message.
 * Returns null when the shape does not match.
 */
function formatValidationDetail(detail: unknown): string | null {
  if (!Array.isArray(detail)) return null;
  const messages = detail
    .map((entry) => {
      if (typeof entry !== 'object' || entry === null) return null;
      const { loc, msg } = entry as { loc?: unknown; msg?: unknown };
      if (typeof msg !== 'string') return null;
      const field = Array.isArray(loc)
        ? loc.filter((part): part is string => typeof part === 'string' && part !== 'body').join('.')
        : '';
      const text = backendText(msg.replace(/^Value error, /, ''));
      return field ? `${field}: ${text}` : text;
    })
    .filter((message): message is string => Boolean(message));
  return messages.length > 0 ? messages.join('; ') : null;
}

/**
 * {@link apiFetch} + ok-check + JSON parse.
 * Throws {@link ApiError} carrying the backend `detail` when available —
 * either the plain string or a flattened Pydantic validation-error array.
 */
export async function apiJson<T>(path: string, init?: ApiFetchInit): Promise<T> {
  const res = await apiFetch(path, init);

  if (!res.ok) {
    let detail = `Request failed with status ${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === 'string') {
        detail = body.detail;
      } else {
        detail = formatValidationDetail(body?.detail) ?? detail;
      }
    } catch {
      // Non-JSON error body — keep the generic message.
    }
    throw new ApiError(res.status, detail);
  }

  return (await res.json()) as T;
}

/** Filter value for GET /api/v1/auth/admin/worker-logs — acts as a floor (e.g. WARNING also returns ERROR/CRITICAL). */
export type QualityFindingKind = 'gibberish' | 'repeated_line' | 'symbol_heavy' | 'field_validation';

/** execution.quality_gate.findings entry; 1-based line/column in the result markdown. Absent on older jobs. */
export interface QualityFinding {
  line: number;
  column: number;
  kind: QualityFindingKind;
  text: string;
}

export type LogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL';

/**
 * WorkerLogEntry from the backend (GET /api/v1/auth/admin/worker-logs).
 * `level` is not DB-enum-constrained on the backend — treat it as a plain
 * string when rendering (values outside {@link LogLevel} are possible).
 */
export interface WorkerLogEntry {
  id: string;
  created_at: string; // ISO 8601
  level: string;
  service: string;
  logger_name: string;
  worker_name: string;
  /** Null for log lines emitted outside a running Celery task. */
  task_id: string | null;
  task_name: string | null;
  /** Hard server-side truncation at 4000 chars. */
  message: string;
  /** Full traceback when the record carried exception info; hard truncation at 8000 chars. */
  exc_text: string | null;
}

/** GET /api/v1/auth/admin/worker-logs */
export interface WorkerLogsResponse {
  items: WorkerLogEntry[];
  /** Total rows matching the filters, ignoring limit/offset. */
  total: number;
}

/** One row of GET /api/v1/jobs/{id}/versions, newest-version-first. */
export interface JobVersionEntry {
  job_id: string;
  document_version: number;
  content_sha256: string | null;
  status: 'PENDING' | 'RUNNING' | 'FINISHED' | 'FAILED';
  created_at: string;
  uploaded_by: string | null;
  is_current: boolean;
}

/** GET /api/v1/jobs/{id}/versions */
export interface JobVersionsResponse {
  items: JobVersionEntry[];
}

/** Row of GET /api/v1/auth/tokens — the full token value is never re-shown after creation. */
export interface ApiTokenSummary {
  id: string;
  name: string;
  token_prefix: string;
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
}

/** GET /api/v1/auth/tokens */
export interface ApiTokenListResponse {
  items: ApiTokenSummary[];
}

/** POST /api/v1/auth/tokens — the only response that carries the full token. */
export interface ApiTokenCreateResponse {
  id: string;
  name: string;
  token: string;
  token_prefix: string;
  created_at: string;
  expires_at: string | null;
}

/* -------------------------------------------------------------------------
 * VL connections — admin-configured vision endpoints, usable as processing
 * profiles (`vl:<id>`).
 * ---------------------------------------------------------------------- */

/** GET /api/v1/vl-connections — enabled connections only, no key material. */
export interface VLConnection {
  id: string;
  name: string;
  model: string;
}

/** GET /api/v1/vl-connections */
export interface VLConnectionListResponse {
  items: VLConnection[];
}

/** quality_gate.py never emits D/F — A/B/C is exhaustive. */
export const qualityGradeChip: Record<'A' | 'B' | 'C', string> = {
  A: 'bg-emerald-50 text-emerald-700',
  B: 'bg-amber-50 text-amber-700',
  C: 'bg-red-50 text-red-700',
};

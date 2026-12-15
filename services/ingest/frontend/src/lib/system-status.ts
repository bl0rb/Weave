import { apiJson } from '@/lib/api';
import { resolveFrontendVersion } from '@/lib/api-base';

export type SystemStatusValue = 'ok' | 'degraded' | 'down';
export type SystemArea = 'portal' | 'processing' | 'chat';

/** What every signed-in person sees: functional areas only. */
export type SystemStatus = {
  status: SystemStatusValue;
  checked_at: string;
  areas: { key: SystemArea; status: SystemStatusValue }[];
};

export type ComponentStatus = {
  key: string; area: SystemArea; status: SystemStatusValue;
  latency_ms: number | null; detail: string | null; target: string | null;
};

export type VersionState = 'ok' | 'outdated' | 'dev' | 'unknown';
export type SchemaState = 'ok' | 'pending' | 'ahead' | 'unknown';

/** One version row: per component, workers once per hostname (``instance``). */
export type ComponentVersion = { key: string; instance: string | null; version: string | null; state: VersionState };

export type SystemVersions = {
  /** Highest release version among all rows (without leading "v"); null when only dev builds report. */
  expected: string | null;
  mismatch: boolean;
  components: ComponentVersion[];
  /** Applied alembic revision of the ingest database vs. the newest migration the backend ships. */
  database: { revision: string | null; head: string | null; state: SchemaState };
};

/**
 * One broker queue. ``depth`` is null when the broker could not be read;
 * ``oldest_age_seconds``: the older stamp of the queue's two ends; null for an empty queue or without a readable stamp.
 */
export type QueueStatus = {
  service: 'ingest' | 'knowledge'; name: string; depth: number | null; oldest_age_seconds: number | null;
};

/** RUNNING jobs; ``stale`` of them stopped heartbeating. */
export type JobActivity = { running: number; stale: number };

/**
 * ``versions`` is missing when the backend predates version reporting,
 * ``queues`` and ``jobs`` when it predates the queue report; ``jobs`` is null when the database is down or the count failed.
 */
export type AdminSystemStatus = SystemStatus & {
  components: ComponentStatus[]; versions?: SystemVersions; queues?: QueueStatus[]; jobs?: JobActivity | null;
};

/** As loaded: plus the version the frontend serves now, the one compared with the rest. */
export type LoadedAdminSystemStatus = AdminSystemStatus & { frontendVersion: string | null };

/** What to warn administrators about; null when all versions match. */
export type VersionWarning =
  | { kind: 'mismatch'; expected: string | null; outdated: ComponentVersion[]; database: SystemVersions['database'] }
  /** New frontend, backend without version reporting: the backend is most likely older (v0.7.37 vs. v0.7.38). */
  | { kind: 'backendUnversioned'; frontendVersion: string };

// Same character set and length the backend accepts for ``frontend_version``
// (anything else is answered with 422 and would break the whole status page).
const VERSION_PARAM = /^[0-9A-Za-z.+-]{1,64}$/;
// Same release pattern as the backend (app/core/version.py): anything else counts as a dev build.
const RELEASE = /^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/;

export function loadSystemStatus(signal?: AbortSignal): Promise<SystemStatus> {
  return apiJson('/api/v1/system-status', { signal });
}

/**
 * The version the frontend serves now (/frontend-version), not the one this
 * tab loaded: a tab left open across an update must not report the old one.
 * Falls back to the loaded value when the route cannot be read.
 */
export async function servedFrontendVersion(signal?: AbortSignal): Promise<string | null> {
  try {
    const response = await fetch('/frontend-version', { cache: 'no-store', signal });
    if (response.ok) {
      const body: unknown = await response.json();
      const version = typeof body === 'object' && body !== null ? (body as { version?: unknown }).version : undefined;
      if (version === null) return null;
      if (typeof version === 'string') return version.trim() || null;
    }
  } catch (err) {
    if (signal?.aborted) throw err;
  }
  return resolveFrontendVersion();
}

/**
 * ``refresh`` skips the backend's short probe cache ("Jetzt prüfen"). The
 * frontend's own version goes along so the backend can compare it as well.
 */
export async function loadAdminSystemStatus(refresh = false, signal?: AbortSignal): Promise<LoadedAdminSystemStatus> {
  const frontendVersion = await servedFrontendVersion(signal);
  const params = new URLSearchParams();
  if (refresh) params.set('refresh', 'true');
  if (frontendVersion && VERSION_PARAM.test(frontendVersion)) params.set('frontend_version', frontendVersion);
  const query = params.toString();
  const status = await apiJson<AdminSystemStatus>(`/api/v1/auth/admin/system-status${query ? `?${query}` : ''}`, { signal });
  return { ...status, frontendVersion };
}

function hasVersions(status: AdminSystemStatus): status is AdminSystemStatus & { versions: SystemVersions } {
  const versions = status.versions;
  return typeof versions === 'object' && versions !== null && Array.isArray(versions.components);
}

export function versionWarning(status: AdminSystemStatus, frontendVersion: string | null): VersionWarning | null {
  if (!hasVersions(status)) {
    // Dev builds of the frontend run against anything; only a release frontend
    // knows that its backend must report versions too.
    return frontendVersion && RELEASE.test(frontendVersion) ? { kind: 'backendUnversioned', frontendVersion } : null;
  }
  const { versions } = status;
  if (!versions.mismatch) return null;
  return {
    kind: 'mismatch',
    expected: versions.expected,
    outdated: versions.components.filter((component) => component.state === 'outdated'),
    database: versions.database ?? { revision: null, head: null, state: 'unknown' },
  };
}

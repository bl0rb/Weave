import { loginUrl } from '@/lib/api';
import { API_BASE_URL } from '@/lib/api-base';
import { DEFAULT_LOCALE, type Locale } from '@/i18n/config';
import { translate } from '@/i18n/messages';

export type JobStatus = 'PENDING' | 'RUNNING' | 'FINISHED' | 'FAILED';

export type Job = {
  id: string;
  original_filename: string;
  status: JobStatus;
  tags: string[];
  error_message?: string | null;
  /**
   * Added to the backend job list response in parallel with this change
   * (see schemas/import_.py's ImportRunOwner for the shape) — read
   * defensively, older cached payloads and pre-rollout responses omit it.
   */
  owner?: { id: string; username: string } | null;
  processing_info?: {
    settings?: {
      folder?: string | null;
      subfolder?: string | null;
    };
  } | null;
  created_at: string;
};

export type PaddleSettings = {
  default_profile: string;
  /** The Celery soft time limit that stops a conversion; read-only (P3-22). */
  timeout_seconds: number;
};

export type PaddleOption = {
  value: string;
  label: string;
  description: string;
  /**
   * Static OCR profiles omit this (treat as 'ocr'); dynamic entries for
   * enabled VL connections (value `vl:<connection-id>`) carry kind: 'vl'.
   * Optional/additive so older cached capabilities responses stay valid.
   */
  kind?: 'ocr' | 'vl';
};

export type PaddleCapabilities = {
  profiles: PaddleOption[];
};

export type UploadMode = 'single' | 'collection';

export type UploadProgress = {
  phase: 'single' | 'collection';
  currentFile: string;
  filesCompleted: number;
  filesTotal: number;
  bytesLoaded: number;
  bytesTotal: number;
};

export type FolderOptions = Record<string, string[]>;

export const API = API_BASE_URL;

export function formatBytes(bytes: number | null) {
  if (bytes === null) {
    return 'n/a';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = bytes / 1024;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[unitIndex]}`;
}

/**
 * Builds a sorted folder -> subfolders map from the job list. Existing entries
 * are preserved so locally-created folders survive a refresh that has not yet
 * produced jobs for them.
 */
export function buildFolderOptions(previous: FolderOptions, jobs: Job[]): FolderOptions {
  const map = new Map<string, Set<string>>();

  for (const [folderName, subfolders] of Object.entries(previous)) {
    const set = map.get(folderName) ?? new Set<string>();
    for (const entry of subfolders) {
      if (entry.trim()) set.add(entry.trim());
    }
    map.set(folderName, set);
  }

  for (const job of jobs) {
    const folderName = (job.processing_info?.settings?.folder ?? '').trim();
    const subfolderName = (job.processing_info?.settings?.subfolder ?? '').trim();
    if (!folderName) continue;
    const set = map.get(folderName) ?? new Set<string>();
    if (subfolderName) set.add(subfolderName);
    map.set(folderName, set);
  }

  const next: FolderOptions = {};
  const sortedFolders = Array.from(map.keys()).sort((a, b) => a.localeCompare(b));
  for (const folderName of sortedFolders) {
    next[folderName] = Array.from(map.get(folderName) ?? []).sort((a, b) => a.localeCompare(b));
  }
  return next;
}

/** Body shape of the 409 duplicate-upload response (see UploadError). */
export type DuplicateUploadBody = {
  detail: string;
  duplicate_of: string;
  existing_version: number;
};

/**
 * Thrown by {@link sendFormDataWithProgress} for a non-2xx response. `body`
 * is the parsed JSON error body (or null if unparsable) — callers that need
 * to react to a specific status (e.g. 409 duplicate upload) can narrow it
 * themselves, e.g. `error.body as Partial<DuplicateUploadBody>`.
 */
export class UploadError extends Error {
  status: number;
  body: unknown;

  constructor(status: number, message: string, body: unknown) {
    super(message);
    this.name = 'UploadError';
    this.status = status;
    this.body = body;
  }
}

/**
 * POSTs a FormData payload via XHR so upload progress events can be
 * reported. Resolves with the parsed JSON response body (or null if the
 * body is empty/unparsable) on a 2xx response. Rejects with
 * {@link UploadError} on a non-2xx response, carrying the status and parsed
 * body so callers can read fields like `duplicate_of`/`existing_version`.
 */
export function sendFormDataWithProgress(
  url: string,
  formData: FormData,
  onProgress?: (loaded: number, total: number) => void,
  locale: Locale = DEFAULT_LOCALE,
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.withCredentials = true;
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) {
        onProgress?.(event.loaded, event.total);
      }
    };
    xhr.onload = () => {
      let body: unknown = null;
      try {
        body = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        body = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(body);
        return;
      }
      if (xhr.status === 401 && typeof window !== 'undefined') {
        window.location.assign(loginUrl());
      }
      const detail =
        body && typeof body === 'object' && typeof (body as Record<string, unknown>).detail === 'string'
          ? ((body as Record<string, unknown>).detail as string)
          : translate(locale, 'portal.dashboardShared.uploadFailedStatus', { status: xhr.status });
      reject(new UploadError(xhr.status, detail, body));
    };
    xhr.onerror = () => reject(new Error(translate(locale, 'portal.dashboardShared.networkError')));
    xhr.send(formData);
  });
}

/**
 * Types + tiny helpers for the Confluence import surface.
 * Field names mirror backend/app/schemas/import_.py exactly.
 */

import { DEFAULT_LOCALE, type Locale } from '@/i18n/config';
import { translate } from '@/i18n/messages';
import { backendText } from '@/i18n/backend';

/** Confluence: cloud_basic | pat_bearer. Website / intranet: none | http_basic | bearer
 * (form logins, SSO/OAuth and Kerberos/NTLM are not supported by the backend).
 * API sources: additionally api_key | token_login (username/password → session token) |
 * oauth2_client (client-credentials grant; the username is the client id). */
export type ImportAuthType = 'cloud_basic' | 'pat_bearer' | 'none' | 'http_basic' | 'bearer' | 'api_key' | 'token_login' | 'oauth2_client';

export type ImportSourceKind = 'confluence' | 'website' | 'api';

/** Website crawl scope: the start page only, its section (sub-path) or the whole host. */
export type CrawlScope = 'page' | 'prefix' | 'host';

export type ImportRunStatus = 'pending' | 'running' | 'finished' | 'failed' | 'cancelled';

export type ImportJobStatus = 'PENDING' | 'RUNNING' | 'FINISHED' | 'FAILED';

export type ImportSource = {
  id: string;
  name: string;
  // Missing on older backends: treat as 'confluence'.
  kind?: ImportSourceKind;
  base_url: string;
  server_kind: string;
  auth_type: ImportAuthType;
  auth_username: string;
  has_credential: boolean;
  // Website / API connections an admin released for an internal (private-network) host.
  allow_private_target?: boolean;
  // API connections only: non-secret auth details, test request and preset id.
  api_config?: ApiConnectionConfig | null;
  last_validated_at: string | null;
  created_at: string;
  // Number of configured imports (syncs) on this connection.
  sync_count?: number;
};

/** One configured Confluence import: scope + target space + options + schedule (GET /api/v1/import/syncs). */
export type ImportSync = {
  id: string;
  source_id: string;
  source_name: string;
  source_kind?: ImportSourceKind;
  scope_type: string;
  scope_value: string;
  root_page_title: string;
  collection_id: string | null;
  collection_name: string | null;
  options: ImportRunOptions;
  enabled: boolean;
  interval_seconds: number | null;
  last_success_at: string | null;
  last_error: string | null;
  next_refresh_at: string | null;
  last_run: ImportSyncLastRun | null;
  created_at: string;
};

export type ImportSyncLastRun = {
  id: string;
  status: ImportRunStatus;
  is_refresh: boolean;
  created_at: string;
  finished_at: string | null;
  pages_imported: number;
  pages_failed: number;
};

/** Options stored on runs and syncs (backend ImportRunOptions). */
export type ImportRunOptions = {
  collection_id?: string | null;
  max_pages: number | null;
  max_depth: number | null;
  include_attachments: boolean;
  ocr_attachments: boolean;
  ocr_profile_id: string | null;
  folder?: string;
  subfolder?: string;
  tags: string[];
  email: string;
  path_tags: boolean;
  auto_release?: boolean;
  webhook_connection_id: string | null;
  // Website sources only.
  crawl_scope?: CrawlScope;
  legal_source?: boolean;
  catalog_entry_id?: string | null;
  // API sources only: which records to import and how to map them.
  api?: ApiEndpointConfig;
};

export type ImportSyncListResponse = { items: ImportSync[] };

/** Auto-sync part of POST /api/v1/import/runs and PATCH /api/v1/import/syncs/{id}. */
export type ImportSyncSchedule = { enabled: boolean; interval_seconds?: number | null };

/** PATCH /api/v1/import/sources/{id} body -- all fields optional, only refresh_* used by the Sources UI so far. */
export type ImportSourceUpdateRequest = {
  name?: string;
  base_url?: string;
  auth_type?: ImportAuthType;
  auth_username?: string;
  credential?: string;
  allow_private_target?: boolean;
  api_config?: ApiConnectionConfig;
};

/** The connection's kind; only a missing kind (older backends) means Confluence, so a kind
 * this client does not know never shows up as a Confluence connection. */
export function sourceKind(source: Pick<ImportSource, 'kind'>): ImportSourceKind {
  return source.kind ?? 'confluence';
}

// --- API sources (backend schemas/import_.py: ApiEndpointConfig, ApiConnectionConfig) ---
// Paths are dotted JSON paths over the decoded response: `data.result`, `items[0]`,
// `fragments[*].content`, `data["x-y"]`, `$` for the root. Request paths are relative to the
// connection's base URL and may contain the placeholder `{id}`.

export type ApiHttpMethod = 'GET' | 'POST';

/** One HTTP call template. Never holds secrets: header names and query keys that look like
 * credentials are rejected by the backend; the secret lives only in the encrypted credential. */
export type ApiRequest = {
  method: ApiHttpMethod;
  path: string;
  query?: Record<string, string>;
  body?: unknown;
  headers?: Record<string, string>;
};

export type ApiPaginationType = 'none' | 'offset' | 'page' | 'cursor' | 'next_url';

export type ApiPagination = {
  type: ApiPaginationType;
  location?: 'query' | 'body';
  offset_param?: string;
  page_param?: string;
  first_page?: number;
  size_param?: string | null;
  page_size?: number;
  total_path?: string | null;
  cursor_param?: string;
  cursor_path?: string | null;
  next_url_path?: string | null;
  next_url_source?: 'body' | 'link_header';
};

export type ApiListConfig = {
  request: ApiRequest;
  pagination?: ApiPagination;
  items_path?: string;
  id_path?: string;
  title_path?: string | null;
  version_path?: string | null;
};

export type ApiDetailConfig = {
  request: ApiRequest;
  // Detail statuses that mark a record unavailable (skipped, not failed); default [404, 410].
  skip_statuses?: number[];
};

export type ApiMetadataField = { key: string; path: string };

export type ApiItemFilter = { path: string; values: string[] };

/** Per-record attachment lookup, e.g. the relations of each fragment. */
export type ApiAttachmentLookup = {
  ids_path: string;
  request: ApiRequest;
  items_path: string;
  filters?: ApiItemFilter[];
  max_requests?: number;
};

export type ApiAttachmentsConfig = {
  enabled: boolean;
  items_path?: string | null;
  id_path?: string;
  filename_path?: string | null;
  media_type_path?: string | null;
  size_path?: string | null;
  url_path?: string | null;
  html_attribute?: string | null;
  lookup?: ApiAttachmentLookup | null;
  metadata?: ApiRequest | null;
  metadata_filename_path?: string | null;
  metadata_media_type_path?: string | null;
  metadata_size_path?: string | null;
  download?: ApiRequest | null;
  download_url_path?: string | null;
  download_url_base?: 'base_url' | 'origin';
  max_per_record?: number;
};

/** options.api of an API source: which records to import and how to map them. */
export type ApiEndpointConfig = {
  preset?: string | null;
  list: ApiListConfig;
  // Required by the backend (one detail call per record).
  detail: ApiDetailConfig;
  record_path?: string;
  title_path?: string | null;
  content_paths: string[];
  content_format?: 'html' | 'markdown' | 'text';
  updated_path?: string | null;
  tags_path?: string | null;
  metadata?: ApiMetadataField[];
  link_template?: string | null;
  success_path?: string | null;
  attachments?: ApiAttachmentsConfig;
  max_items?: number | null;
};

export type ApiKeyAuthConfig = { location: 'header' | 'query'; name: string; prefix?: string };

/** Username/password login that returns a session token; `{username}`/`{password}` in the
 * request body or query are filled in by the server at run time. */
export type TokenLoginAuthConfig = {
  request: ApiRequest;
  token_path: string;
  header_name?: string;
  header_prefix?: string;
};

export type OAuth2ClientConfig = { token_url: string; scope?: string | null };

/** import_sources.api_config: non-secret connection details (owner-only). */
export type ApiConnectionConfig = {
  preset?: string | null;
  api_key?: ApiKeyAuthConfig | null;
  token_login?: TokenLoginAuthConfig | null;
  oauth2?: OAuth2ClientConfig | null;
  test_request?: ApiRequest | null;
};

/** GET /api/v1/import/api-presets entry. */
export type ApiPreset = {
  id: string;
  label: string;
  description: string | null;
  docs_url: string | null;
  base_url_hint: string | null;
  auth_types: ImportAuthType[];
  default_auth_type: ImportAuthType;
  connection: ApiConnectionConfig;
  endpoint: ApiEndpointConfig;
};

export type ApiPreviewSample = {
  id: string;
  title: string;
  version: string | null;
  source_url: string | null;
  markdown: string;
  metadata: Record<string, unknown>;
  tags: string[];
  attachments: { id: string; filename: string | null; media_type: string | null }[];
  error: string | null;
};

/** POST /api/v1/import/sources/{id}/api-preview response (failures come back as ok=false). */
export type ApiPreviewResponse = {
  ok: boolean;
  detail: string | null;
  total: number | null;
  items_on_first_page: number | null;
  samples: ApiPreviewSample[];
};

/** The list endpoint an API scope stands for: the stored scope value is
 * "METHOD /path #hash"; the hash only tells different list queries apart. */
export function apiEndpointLabel(scopeValue: string): string {
  return scopeValue.replace(/\s+#[0-9a-f]{6,64}$/i, '');
}

/** "METHOD /path?query" of a request template, for labels. */
export function apiRequestLabel(request: Pick<ApiRequest, 'method' | 'path' | 'query'>): string {
  const query = new URLSearchParams(request.query ?? {}).toString();
  return `${request.method} ${request.path}${query ? `${request.path.includes('?') ? '&' : '?'}${query}` : ''}`;
}

/** Host of an http(s) URL, lower-cased; '' when unparsable. */
export function hostOf(url: string): string {
  try { return new URL(url).hostname.toLowerCase(); } catch { return ''; }
}

/** Origin (scheme://host[:port]) of a URL, lower-cased; '' when unparsable. */
export function originOf(url: string): string {
  try { return new URL(url).origin.toLowerCase(); } catch { return ''; }
}

/**
 * Readable version of a sync's last_error (the backend reports English
 * technical text). Known patterns get a plain-language line; anything else
 * is shown as reported so nothing is hidden.
 */
export function friendlySyncError(error: string, locale: Locale = DEFAULT_LOCALE): string {
  const text = error.toLowerCase();
  const key = /http 40[137]\b|authentication|credential rejected|access denied/.test(text) ? 'portal.importSync.error.auth'
    : /http 404|http 410|page not found/.test(text) ? 'portal.importSync.error.notFound'
      : /robots\.txt/.test(text) ? 'portal.importSync.error.robots'
        : /private|loopback|link-local|blocked address/.test(text) ? 'portal.importSync.error.private'
          : /stalled|worker lost|worker was lost/.test(text) ? 'portal.importSync.error.stalled'
            : /http 429|rate limit/.test(text) ? 'portal.importSync.error.rateLimited'
              : /collection no longer|no longer controllable|collection assignment/.test(text) ? 'portal.importSync.error.space'
                : null;
  return key ? `${translate(locale, key)} (${backendText(error, locale)})` : backendText(error, locale);
}

export const DEFAULT_REFRESH_INTERVAL_SECONDS = 86400;

/**
 * Auto-refresh cadence choices surfaced in the Sources UI, in seconds. The
 * server clamps below its configured minimum
 * (confluence_refresh_min_interval_seconds, default 900s) rather than
 * rejecting the request.
 */
export function refreshIntervalOptions(locale: Locale = DEFAULT_LOCALE): { value: number; label: string }[] {
  return [
    { value: 3600, label: translate(locale, 'portal.imports.refreshHourly') },
    { value: 21600, label: translate(locale, 'portal.imports.refreshEvery6Hours') },
    { value: 86400, label: translate(locale, 'portal.imports.refreshDaily') },
    { value: 604800, label: translate(locale, 'portal.imports.refreshWeekly') },
  ];
}

/**
 * Label for a refresh_interval_seconds value not covered by
 * REFRESH_INTERVAL_OPTIONS -- notably the server's own floor default
 * (confluence_refresh_min_interval_seconds, 900s) that PATCH /import/sources
 * applies when a source is enabled without an interval. Without this, the Sources select
 * would carry a `value` matching none of its `<option>`s and render blank.
 */
export function formatRefreshInterval(seconds: number, locale: Locale = DEFAULT_LOCALE): string {
  const preset = refreshIntervalOptions(locale).find(option => option.value === seconds);
  if (preset) return preset.label;
  if (seconds % 3600 === 0) return translate(locale, 'portal.imports.everyHours', { count: seconds / 3600 });
  if (seconds % 60 === 0) return translate(locale, 'portal.imports.everyMinutes', { count: seconds / 60 });
  return translate(locale, 'portal.imports.everySeconds', { count: seconds });
}

export type ImportSourceListResponse = {
  items: ImportSource[];
};

export type ImportSourceTestResponse = {
  ok: boolean;
  detail: string | null;
  server_kind: string | null;
  // Machine-readable failure reason (backend schemas/import_.py); localized by
  // testFailureDetail in use-import-source-test.ts instead of showing `detail`.
  code?: 'private_target_blocked' | null;
};

export type ImportRun = {
  id: string;
  sync_id?: string | null;
  kind: string;
  status: ImportRunStatus;
  scope_type: string;
  scope_value: string;
  root_page_title: string;
  can_sync?: boolean;
  // Optional while older API deployments are rolling forward. A missing
  // value preserves the existing terminal-run edit affordance.
  can_edit?: boolean;
  missing_page_count?: number;
  pages_discovered: number;
  pages_imported: number;
  pages_failed: number;
  attachments_saved: number;
  artifact_bytes: number;
  content_bytes: number;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  finished_at: string | null;
  owner: { id: string; username: string } | null;
};

export type ImportRunListResponse = {
  items: ImportRun[];
  total: number;
};

export type ImportRunError = {
  page_id: string;
  title: string;
  error: string;
};

export type ImportRunJobSummary = {
  id: string;
  title: string;
  status: ImportJobStatus;
};

export type ImportRunDetail = ImportRun & {
  missing_pages?: MissingConfluencePage[];
  can_remove_missing?: boolean;
  current_page_title: string;
  error_message: string | null;
  cancel_requested: boolean;
  errors: ImportRunError[];
  jobs: ImportRunJobSummary[];
};

export type MissingConfluencePage = {
  page_id: string;
  title: string;
  job_id: string | null;
  url: string;
  withdrawal_status?: 'pending' | 'sent';
  withdrawal_error?: string | null;
};

export type ImportRunCancelResponse = {
  id: string;
  status: ImportRunStatus;
  cancel_requested: boolean;
};

export const RUN_ACTIVE_STATUSES: ImportRunStatus[] = ['pending', 'running'];

export function isRunActive(status: ImportRunStatus): boolean {
  return RUN_ACTIVE_STATUSES.includes(status);
}

/** "Edit & run again" opens the wizard on the run's source and sync, which
 * are owner-private (non-owners, admins included, get a 404 there and the
 * wizard would silently start a new import), so only the run's owner sees
 * it. "Sync now" (`can_sync`) is separate and stays available to admins. */
export function canEditRun(run: ImportRun, userId: string | null | undefined): boolean {
  return !isRunActive(run.status) && run.can_edit !== false && Boolean(userId) && run.owner?.id === userId;
}

/** Status chip classes, matching the job-status badge visual language. */
export const runStatusChip: Record<ImportRunStatus, string> = {
  pending: 'bg-slate-100 text-slate-700',
  running: 'bg-sky-100 text-sky-800',
  finished: 'bg-emerald-100 text-emerald-800',
  failed: 'bg-red-100 text-red-700',
  cancelled: 'bg-amber-100 text-amber-800',
};

export const importJobStatusChip: Record<ImportJobStatus, string> = {
  PENDING: 'bg-slate-100 text-slate-700',
  RUNNING: 'bg-sky-100 text-sky-800',
  FINISHED: 'bg-emerald-100 text-emerald-800',
  FAILED: 'bg-red-100 text-red-700',
};

export function runScopeLabel(run: Pick<ImportRun, 'scope_type' | 'scope_value'>, locale: Locale = DEFAULT_LOCALE): string {
  if (run.scope_type === 'url') return translate(locale, 'portal.imports.scopeUrl', { value: run.scope_value });
  if (run.scope_type === 'api') return translate(locale, 'portal.imports.scopeApi', { value: apiEndpointLabel(run.scope_value) });
  return run.scope_type === 'space'
    ? translate(locale, 'portal.imports.scopeSpace', { value: run.scope_value })
    : translate(locale, 'portal.imports.scopePage', { value: run.scope_value });
}

export function runTitle(run: Pick<ImportRun, 'root_page_title' | 'scope_type' | 'scope_value'>, locale: Locale = DEFAULT_LOCALE): string {
  return run.root_page_title.trim() || runScopeLabel(run, locale);
}

/**
 * Matches import_test_cooldown_seconds' documented default: the 429 from
 * POST /import/sources/{id}/test carries no Retry-After header, so the
 * client falls back to this window before re-enabling the button.
 */
export const TEST_COOLDOWN_FALLBACK_MS = 10_000;

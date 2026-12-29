import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { DEFAULT_LOCALE, INTL_LOCALE, type Locale } from '@/i18n/config';
import { translate } from '@/i18n/messages';
import { currentReleaseStatus, isIndexReady, publicationState, type IndexingItem } from './indexing-status';
import type { Classification, DocumentClassification, DocumentReview, DocumentTags } from './document-freshness';
import { backendText } from '@/i18n/backend';

/** Roles on a knowledge space (ADR 0008): owner > member > reader. */
export type CollectionRole = 'owner' | 'member' | 'reader';
export type TeamRef = { id: string; name: string };
/** One entry of a space's access list: a person (`user_id`) or a team (`team_id`). */
export type CollectionGrant = {
  user_id: string | null; team_id: string | null; role: CollectionRole; name: string;
  /** A person's primary team, for display. */
  team?: string | null; is_active?: boolean;
};
export type GrantInput = { user_id?: string; team_id?: string; role: CollectionRole };
export type KnowledgeSpace = {
  collection_id: string; slug: string; name: string;
  /** The space's purpose ("Zweck"); required for new spaces, may be empty on older ones. */
  description: string | null;
  can_manage: boolean; can_upload: boolean; role: CollectionRole | null;
  visibility: 'public' | 'restricted'; grants: CollectionGrant[];
  created_by: { id: string; username: string } | null; responsible_team: TeamRef | null;
  /** Periodic content review in days; null = no periodic review. Only owners and admins may change it. */
  review_interval_days?: number | null;
  /** Knowledge question/answer cards ("Wissenskarten") for this space; off by default. Only owners and admins may change it. */
  memory_cards_enabled?: boolean;
  /** "Nur im Chat": content is answered only in the Weave chat, never via search API, OpenAI API, MCP or tool REST. Off by default; only owners and admins may change it. */
  chat_only?: boolean;
  /** Who the content may be told to ('public' = customers); unrelated to `visibility`. Only owners and admins may change it. */
  classification?: Classification;
  /** Size of the space, only in the GET /collections list (also for readers): current versions of all states, and the sum of their upload sizes. */
  document_count?: number | null;
  total_upload_bytes?: number | null;
};
export type Publication = { id: string; created_at: string; status: 'pending' | 'sent' | 'failed'; error_message: string | null; released_by: string | null };
export type PortalSource = {
  kind: 'upload' | 'confluence' | 'website' | 'api' | 'mail' | 'unknown'; label: string; path: string | null; url: string | null;
  /** Uploader (for imports: who ran the import) and when; kept by an edited version. */
  uploaded_by?: string | null; uploaded_at?: string | null;
  /** Last change made in the portal editor. */
  edited_by?: string | null; edited_at?: string | null;
};
export type PortalDocument = {
  id: string; original_filename: string; status: 'PENDING' | 'RUNNING' | 'FINISHED' | 'FAILED';
  collection_id: string; collection_name: string; created_at: string;
  quality_grade: string | null; quality_recommendation: string | null; can_release: boolean; release: Publication | null;
  source: PortalSource; review_decision: string | null;
  /** Why processing stopped, only for a FAILED document (shortened; the full text is on /jobs/{id}). */
  error_message?: string | null;
};
export type DocumentPage = { items: PortalDocument[]; total: number };
/** One entry of GET /api/v1/portal/collections/{id}/import-scopes -- a distinct Confluence import scope among the space's visible documents. `edit_run_id` is the caller's own newest run of the scope (set only when can_edit), which may differ from the scope's newest run. */
export type ImportScope = { value: string; scope_type: string; scope_value: string; label: string; count: number; latest_run_id: string; edit_run_id: string | null; can_edit: boolean };
export type ImportScopesResponse = { items: ImportScope[]; other_count: number };
/** One entry of GET /api/v1/portal/collections/{id}/tags -- a tag of the newest version of the space's documents and how many documents carry it. */
export type CollectionTag = { name: string; count: number };
/** 'failed': processing or delivery to the chat failed; 'in_chat': released and delivered to the chat. */
export type ReviewStateFilter = 'review' | 'all' | 'skipped' | 'parked' | 'failed' | 'in_chat';
export type DocumentSourceFilter = '' | 'upload' | 'confluence' | 'mail';
/** Server-side filters of GET /api/v1/portal/documents beyond space, review state and grade. */
export type DocumentFilters = { q?: string; source?: DocumentSourceFilter; releasedByMe?: boolean };
export type BulkAction = 'release' | 'skip' | 'park' | 'unskip' | 'delete' | 'retry';
export type BulkActionResult = { done: number; errors: { job_id: string; reason: string }[] };
export type QualityGradeFilter = '' | 'A' | 'B' | 'C' | 'none';
export type QualitySignals = {
  ocr_confidence: number | null; confidence_sample_size: number;
  structure_quality: number; noise_penalty: number; text_quality: number;
  field_validation: Record<string, number> | null;
};
export type QualityDetail = {
  grade: string | null; score: number | null; recommendation: string | null;
  thresholds: { A: number; B: number }; signals: QualitySignals; issues: string[];
  /** Weak spots located in the markdown (line numbers refer to the raw job markdown, so match by text). */
  findings?: QualityFinding[];
};
export type QualityFindingKind = 'gibberish' | 'repeated_line' | 'symbol_heavy' | 'field_validation';
export type QualityFinding = { line: number; column: number; kind: QualityFindingKind; text: string };
export type QualityMissingReason = 'not_finished' | 'failed' | 'legacy' | 'import_without_gate' | 'unknown';
export type DocumentPreview = PortalDocument & {
  markdown: string; markdown_sha256: string; profile_id: string | null; can_reprocess: boolean;
  quality: QualityDetail | null; quality_missing_reason: QualityMissingReason | null;
  /** The portal editor may change this document (and releases the change). */
  can_edit?: boolean;
  /** 'Profile vergleichen' is offered (same preconditions as can_reprocess). */
  can_benchmark?: boolean;
  /** 'Prüfung & Aktualität' (lib/document-freshness.ts); null when the version has neither a due date nor a recorded review. */
  review?: DocumentReview | null;
  /** The document's exception to its space's classification. */
  classification?: DocumentClassification | null;
  /** The tags of the document (all its versions); absent from older backends. */
  tags?: DocumentTags | null;
};
export type PortalEditResult = { document_id: string; document_version: number; release: Publication };
export type PortalConfig = { publication_configured: boolean; analysis_configured?: boolean; team_name: string | null; team_names: string[]; teams: TeamRef[] };
export type AnalysisRecommendation = { severity: 'info' | 'warning' | 'critical'; action: 'release' | 'edit' | 'reprocess' | 'skip' | 'check'; title: string; detail: string };
export type DocumentAnalysis = { markdown_sha256: string; generated_at: string; cached: boolean; summary: string; recommendations: AnalysisRecommendation[] };
export const jsonBody = (body: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

export function portalError(error: unknown, locale: Locale = DEFAULT_LOCALE): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return translate(locale, 'portal.error.unauthorized');
    if (error.status === 403) return translate(locale, 'portal.error.forbidden');
    if (error.status === 404) return translate(locale, 'portal.error.notFound');
    if (error.status === 409) return translate(locale, 'portal.error.conflict');
    if (error.status === 413) return translate(locale, 'portal.error.payloadTooLarge');
    if (error.status === 422) return error.detail || translate(locale, 'portal.error.validation');
    if (error.status === 429) return translate(locale, 'portal.error.rateLimited');
    if (error.status === 503) return translate(locale, 'portal.error.serviceUnavailable');
  }
  return translate(locale, 'portal.error.generic');
}

export function portalDownloadError(error: unknown, locale: Locale = DEFAULT_LOCALE): string {
  if (error instanceof ApiError && error.status === 404) {
    return translate(locale, 'portal.error.downloadMissing');
  }
  return portalError(error, locale);
}

/* -------------------------------------------------------------------------
 * Zugriffsdialog (AccessDialog, src/components/portal/access-dialog.tsx) --
 * the person-picker/team-chip directory search and the access-only PATCH.
 * ---------------------------------------------------------------------- */

/** One row of GET /api/v1/directory/users -- the access dialog's person-picker search result. */
export type DirectoryUser = { id: string; username: string; display_name: string | null; team: string | null };
/** One row of GET /api/v1/directory/teams -- every team plus its member_count, for the access dialog's team chips. */
export type DirectoryTeam = { id: string; name: string; member_count: number };

/** Person-picker search behind the access dialog -- 403 unless the caller is an admin or owns at least one collection. */
export function searchDirectoryUsers(query: string, signal?: AbortSignal): Promise<{ items: DirectoryUser[] }> {
  return apiJson(`/api/v1/directory/users?${new URLSearchParams({ q: query, limit: '20' })}`, { signal });
}

/** Knowledge spaces the caller may add sources to (upload or import into). */
export async function loadWritableSpaces(): Promise<KnowledgeSpace[]> {
  const data = await apiJson<{ items: KnowledgeSpace[] }>('/api/v1/collections');
  return data.items.filter(space => space.can_upload ?? space.can_manage);
}

/** Team-chip listing behind the access dialog -- same authorization gate as {@link searchDirectoryUsers}. */
export function loadDirectoryTeams(signal?: AbortSignal): Promise<{ items: DirectoryTeam[] }> {
  return apiJson('/api/v1/directory/teams', { signal });
}

/** PATCH /api/v1/collections/{id} scoped to the access dialog's fields -- `grants` replaces the whole list and needs an owner; 409 when the stored list no longer equals `expected_grants`; 422 on an unknown team/user id, 403 unless the caller owns the collection. */
export function updateCollectionAccess(collectionId: string, access: { visibility?: 'public' | 'restricted'; grants?: GrantInput[]; expected_grants?: GrantInput[] }): Promise<KnowledgeSpace> {
  return apiJson(`/api/v1/collections/${encodeURIComponent(collectionId)}`, { ...jsonBody(access), method: 'PATCH' });
}

export function documentState(document: PortalDocument, live?: IndexingItem, locale: Locale = DEFAULT_LOCALE): { label: string; tone: 'neutral' | 'working' | 'warning' | 'success' | 'error'; hint?: string } {
  if (document.release) {
    const { delivery, indexing } = currentReleaseStatus(document.release, live);
    return publicationState(delivery, indexing, locale);
  }
  if (document.review_decision === 'skipped') return { label: translate(locale, 'portal.documents.state.skipped'), tone: 'neutral' };
  if (document.review_decision === 'parked') return { label: translate(locale, 'portal.documents.state.parked'), tone: 'neutral' };
  if (document.status === 'FAILED') return { label: translate(locale, 'portal.documents.state.failed'), tone: 'error', hint: document.error_message ? backendText(document.error_message, locale) : undefined };
  if (document.status === 'RUNNING') return { label: translate(locale, 'portal.documents.state.running'), tone: 'working' };
  if (document.status === 'PENDING') return { label: translate(locale, 'portal.documents.state.pending'), tone: 'neutral' };
  if (document.quality_grade?.toUpperCase() === 'C') return { label: translate(locale, 'portal.documents.state.qualityC'), tone: 'warning' };
  if (document.quality_recommendation?.trim().toLowerCase() === 'block') return { label: translate(locale, 'portal.documents.state.qualityBlocked'), tone: 'error' };
  return { label: translate(locale, 'portal.documents.state.readyForReview'), tone: 'warning' };
}
export const documentUrl = (document: PortalDocument) => document.status === 'FINISHED' ? `/reviews/${document.id}` : `/jobs/${document.id}`;
export const dateLabel = (value: string, locale: Locale = DEFAULT_LOCALE) => new Intl.DateTimeFormat(INTL_LOCALE[locale], { day: '2-digit', month: 'short', year: 'numeric' }).format(new Date(value));
export function loadDocuments(collectionId?: string, offset = 0, reviewState: ReviewStateFilter = 'all', qualityGrade?: QualityGradeFilter, limit = 20, importScope?: string, filters: DocumentFilters = {}): Promise<DocumentPage> {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit), review_state: reviewState });
  if (collectionId) params.set('collection_id', collectionId);
  if (qualityGrade) params.set('quality_grade', qualityGrade);
  if (importScope) params.set('import_scope', importScope);
  if (filters.q?.trim()) params.set('q', filters.q.trim());
  if (filters.source) params.set('source', filters.source);
  if (filters.releasedByMe) params.set('released_by_me', 'true');
  return apiJson(`/api/v1/portal/documents?${params}`);
}

/** GET /api/v1/portal/stats -- the Übersicht metrics over every document the caller can see. */
export type PortalSpaceStats = { collection_id: string; name: string; slug: string; total: number; in_chat: number; review: number; failed: number };
export type PortalStats = {
  spaces: PortalSpaceStats[];
  review_waiting: number; review_wait_median_hours: number | null; review_oldest_since: string | null;
  /** Oldest week first, the current week last. */
  releases_per_week: { week_start: string; count: number }[];
};
export function loadPortalStats(): Promise<PortalStats> {
  return apiJson('/api/v1/portal/stats');
}

/** Distinct Confluence import scopes among a space's visible documents -- backs the "Confluence-Bereich" filter on /knowledge/[id]. */
export function loadImportScopes(collectionId: string): Promise<ImportScopesResponse> {
  return apiJson(`/api/v1/portal/collections/${encodeURIComponent(collectionId)}/import-scopes`);
}

/** The tags already used in a space, most used first -- suggestions for the upload form and the document's tags. */
export async function loadCollectionTags(collectionId: string, signal?: AbortSignal): Promise<CollectionTag[]> {
  const data = await apiJson<{ items?: CollectionTag[] }>(`/api/v1/portal/collections/${encodeURIComponent(collectionId)}/tags`, { signal });
  return Array.isArray(data?.items) ? data.items : [];
}

/** Longest tag the backend stores (tags.name); longer ones are cut. */
export const TAG_MAX_LENGTH = 64;

/**
 * Tags as the backend stores them (normalize_tags / _parse_tags): split at
 * commas and line breaks, trimmed, lower case, cut to TAG_MAX_LENGTH
 * characters, empty ones and duplicates dropped (first occurrence wins).
 */
export function normalizeTags(values: Iterable<string>): string[] {
  const tags: string[] = [];
  for (const value of values) {
    for (const token of value.split(/[,\n]/)) {
      const tag = Array.from(token.trim().toLowerCase()).slice(0, TAG_MAX_LENGTH).join('').trim();
      if (tag && !tags.includes(tag)) tags.push(tag);
    }
  }
  return tags;
}

/**
 * The four automatic/manual stops a document's journey to the chat can be
 * in, plus a cross-cutting 'error' bucket — mirrors the "Dokumentweg" the
 * 06-loom-rc design prototype (docs/design-proposals/06-loom-rc) shows as a
 * numbered pipeline: 1 Verarbeitung -> 2 Prüfung -> 3 Indexierung -> 4 Im
 * Chat, with Fehler called out separately rather than as a fifth step.
 */
export type PipelineStage = 'processing' | 'review' | 'indexing' | 'ready' | 'error' | 'decided' | 'superseded';

/** Numbered steps only — 'error' is shown as a separate, unnumbered chip (see the design reference above); 'decided' (parked/skipped) and 'superseded' (replaced by a newer release) are in no step. */
export function pipelineSteps(locale: Locale = DEFAULT_LOCALE): { value: Exclude<PipelineStage, 'error' | 'decided' | 'superseded'>; step: number; label: string; hint: string }[] {
  const automatic = translate(locale, 'portal.pipeline.hint.automatic');
  return [
    { value: 'processing', step: 1, label: translate(locale, 'portal.pipeline.processing.label'), hint: automatic },
    { value: 'review', step: 2, label: translate(locale, 'portal.pipeline.review.label'), hint: translate(locale, 'portal.pipeline.review.hint') },
    { value: 'indexing', step: 3, label: translate(locale, 'portal.pipeline.indexing.label'), hint: automatic },
    { value: 'ready', step: 4, label: translate(locale, 'portal.pipeline.ready.label'), hint: translate(locale, 'portal.pipeline.ready.hint') },
  ];
}

/**
 * Buckets one document into the pipeline stage a person actually cares
 * about, independent of the more granular {@link documentState} label.
 * Without a `live` indexing snapshot a released document can only be
 * placed in 'indexing' (not 'ready') — the caller can pass one from
 * {@link useIndexingStatus} for an accurate 'ready' vs 'indexing' split.
 * An unreleased document the reviewer parked or skipped is 'decided': it no
 * longer waits for a review. A release Knowledge reports as replaced by a
 * newer release of the same document is 'superseded': it is done, not
 * still indexing.
 */
export function pipelineStage(document: PortalDocument, live?: IndexingItem): PipelineStage {
  if (document.status === 'PENDING' || document.status === 'RUNNING') return 'processing';
  if (document.status === 'FAILED') return 'error';
  if (!document.release) return document.review_decision === 'skipped' || document.review_decision === 'parked' ? 'decided' : 'review';
  const { delivery, indexing } = currentReleaseStatus(document.release, live);
  if (isIndexReady(indexing)) return 'ready';
  if (indexing?.state === 'superseded') return 'superseded';
  if (delivery === 'failed' || indexing?.state === 'failed' || indexing?.state === 'blocked' || indexing?.state === 'incomplete' || indexing?.state === 'mismatch') return 'error';
  return 'indexing';
}

/** Tallies documents per {@link PipelineStage} — shared by the Übersicht stat tiles, the Wissensbereiche cards and the Dokumente filter bar. */
export function summarizePipeline(documents: PortalDocument[], live: Record<string, IndexingItem> = {}): Record<PipelineStage, number> {
  const counts: Record<PipelineStage, number> = { processing: 0, review: 0, indexing: 0, ready: 0, error: 0, decided: 0, superseded: 0 };
  for (const document of documents) counts[pipelineStage(document, live[document.id])] += 1;
  return counts;
}

/** The bulk endpoint takes at most this many job ids per request. */
const BULK_CHUNK_SIZE = 100;

/** `withdrawReleased` (delete only): released documents are withdrawn from the knowledge index and deleted too. Larger selections go out in sequential chunks; the results are summed. A chunk failing after earlier ones succeeded returns the partial result, with every id of the failed and the remaining chunks as errors, so callers still reload; a failing first chunk throws. */
export async function bulkPortalAction(jobIds: string[], action: BulkAction, acceptQualityWarnings = false, withdrawReleased = false): Promise<BulkActionResult> {
  const total: BulkActionResult = { done: 0, errors: [] };
  for (let start = 0; start < jobIds.length; start += BULK_CHUNK_SIZE) {
    try {
      const result = await apiJson<BulkActionResult>('/api/v1/portal/documents/bulk', jsonBody({ job_ids: jobIds.slice(start, start + BULK_CHUNK_SIZE), action, accept_quality_warnings: acceptQualityWarnings, withdraw_released: withdrawReleased }));
      total.done += result.done;
      total.errors.push(...result.errors);
    } catch (err) {
      if (start === 0) throw err;
      const reason = err instanceof Error ? err.message : String(err);
      total.errors.push(...jobIds.slice(start).map(job_id => ({ job_id, reason })));
      break;
    }
  }
  return total;
}

export function skipPortalDocument(jobId: string): Promise<PortalDocument> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(jobId)}/skip`, { method: 'POST' });
}

export function parkPortalDocument(jobId: string): Promise<PortalDocument> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(jobId)}/park`, { method: 'POST' });
}

/** Clears either review decision (skipped or parked). */
export function unskipPortalDocument(jobId: string): Promise<PortalDocument> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(jobId)}/unskip`, { method: 'POST' });
}

/**
 * Save an edited Markdown and release it at once. A released document gets a
 * new version (``document_id`` differs); the change applies until a changed
 * source (new upload or sync) is released.
 */
export function editPortalDocument(jobId: string, markdown: string, markdownSha256: string, acceptQualityWarning = false): Promise<PortalEditResult> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(jobId)}/edit`, jsonBody({
    markdown, markdown_sha256: markdownSha256, ...(acceptQualityWarning ? { accept_quality_warning: true } : {}),
  }));
}

export function reindexPortalDocument(jobId: string): Promise<Publication> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(jobId)}/reindex`, { method: 'POST' });
}

export function reindexKnowledgeSpace(collectionId: string): Promise<{ requeued: number }> {
  return apiJson(`/api/v1/portal/collections/${encodeURIComponent(collectionId)}/reindex`, { method: 'POST' });
}

export function markdownDownloadName(originalFilename: string): string {
  const basename = originalFilename.replaceAll('\\', '/').split('/').at(-1) || 'dokument';
  const dot = basename.lastIndexOf('.');
  const stem = (dot > 0 ? basename.slice(0, dot) : basename)
    .replace(/[^\p{L}\p{N} .()_-]+/gu, '_')
    .replace(/^[ .]+|[ .]+$/g, '') || 'dokument';
  return `${stem}.md`;
}

export function collectionDownloadName(space: Pick<KnowledgeSpace, 'name' | 'slug'>): string {
  return `${markdownDownloadName(`${space.name || space.slug}.md`).slice(0, -3)}-markdown.zip`;
}

export async function downloadPortalFile(path: string, filename: string, locale: Locale = DEFAULT_LOCALE): Promise<void> {
  const response = await apiFetch(path);
  if (!response.ok) {
    let detail = translate(locale, 'portal.error.downloadFailed', { status: response.status });
    try {
      const body = await response.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch {
      // Keep the stable user-facing fallback for non-JSON error bodies.
    }
    throw new ApiError(response.status, detail);
  }
  const blob = await response.blob();
  const href = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(href);
}

/** AI recommendation for one document; costs a model call, so only on explicit user action. */
export function requestDocumentAnalysis(id: string, locale: Locale, refresh: boolean): Promise<DocumentAnalysis> {
  return apiJson(`/api/v1/portal/documents/${encodeURIComponent(id)}/analysis`, jsonBody({ locale, refresh }));
}

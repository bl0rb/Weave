import { apiJson } from '@/lib/api';
import { jsonBody } from '@/lib/portal';
import { portalProfiles, type PortalProfile, type ProcessingProfile } from '@/lib/portal-profiles';
import { DEFAULT_LOCALE, type Locale } from '@/i18n/config';

/** 'Profile vergleichen' (app/api/portal_benchmark.py): three profiles, one document. */
export const BENCHMARK_PROFILE_COUNT = 3;

export type BenchmarkVariant = {
  job_id: string; profile_id: string; label: string; kind: 'ocr' | 'vl'; status: string;
  error_message: string | null; quality_grade: string | null; duration_seconds: number | null;
  page_count: number | null; used_fallback: boolean | null; output_chars: number | null;
  /** FAILED because someone cancelled it, not because it failed (absent from older servers). */
  cancelled?: boolean;
};
export type BenchmarkCell = { present: boolean; lines: string[] };
export type BenchmarkSection = { heading_path: string[]; differs: boolean; cells: BenchmarkCell[] };
export type BenchmarkRun = {
  id: string; document_id: string; status: 'pending' | 'running' | 'completed' | 'failed'; created_at: string;
  /** The document changed after the start: this comparison can no longer be adopted. */
  stale: boolean;
  adopted_job_id: string | null; adopted_at: string | null; adopted_by: string | null;
  variants: BenchmarkVariant[];
  /** null until the first variant is FINISHED; cells of variants still processing are not present. */
  sections: BenchmarkSection[] | null;
};

const benchmarkPath = (documentId: string) => `/api/v1/portal/documents/${encodeURIComponent(documentId)}/benchmark`;

/** The document's latest comparison, or null when it has none. */
export function loadBenchmark(documentId: string, signal?: AbortSignal): Promise<BenchmarkRun | null> {
  return apiJson(benchmarkPath(documentId), { cache: 'no-store', signal });
}

export function startBenchmark(documentId: string, profileIds: string[], markdownSha256: string): Promise<BenchmarkRun> {
  return apiJson(benchmarkPath(documentId), jsonBody({ profile_ids: profileIds, markdown_sha256: markdownSha256 }));
}

export function adoptBenchmark(documentId: string, variantJobId: string, markdownSha256: string): Promise<BenchmarkRun> {
  return apiJson(`${benchmarkPath(documentId)}/adopt`, jsonBody({ variant_job_id: variantJobId, markdown_sha256: markdownSha256 }));
}

/** Stop one variant that is still queued or running; returns the updated comparison. */
export function cancelBenchmarkVariant(documentId: string, variantJobId: string): Promise<BenchmarkRun> {
  return apiJson(`${benchmarkPath(documentId)}/variants/${encodeURIComponent(variantJobId)}/cancel`, { method: 'POST' });
}

export const isTerminalVariant = (variant: BenchmarkVariant) => variant.status === 'FINISHED' || variant.status === 'FAILED';

/**
 * The options of the three profile selects and their preselection. `available`
 * is /paddle/capabilities (everything the server accepts from this user);
 * the options are the user's visible profiles (portalProfiles, with the
 * advanced setting). Preselected are three distinct ones: Standard, Gründlich,
 * then the next visible one. With fewer than three visible profiles the
 * remaining server-permitted ones fill the preselection and join the options,
 * so a comparison always starts with three when the server offers three.
 */
export function benchmarkProfiles(available: ProcessingProfile[], locale: Locale = DEFAULT_LOCALE, { advanced = false }: { advanced?: boolean } = {}): { options: PortalProfile[]; selection: string[] } {
  const options = portalProfiles(available, locale, { advanced });
  if (options.length < BENCHMARK_PROFILE_COUNT) {
    const extra = portalProfiles(available, locale, { advanced: true })
      .filter(profile => !options.some(option => option.value === profile.value))
      .slice(0, BENCHMARK_PROFILE_COUNT - options.length);
    options.push(...extra);
  }
  return { options, selection: options.slice(0, BENCHMARK_PROFILE_COUNT).map(profile => profile.value) };
}

/** A variant's profile as the portal names it (curated label, VL connection name), else the server label. */
export function variantLabel(variant: BenchmarkVariant, locale: Locale = DEFAULT_LOCALE): string {
  const [profile] = portalProfiles([{ value: variant.profile_id, label: variant.label, description: '', kind: variant.kind }], locale, { advanced: true });
  return profile?.label || variant.label || variant.profile_id;
}

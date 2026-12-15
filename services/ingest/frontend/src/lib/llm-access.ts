import { apiJson } from '@/lib/api';
import { jsonBody } from '@/lib/portal';

export type LlmAccessMode = 'own' | 'global' | 'none';
export type GlobalLlmStatus = 'none' | 'requested' | 'approved' | 'denied' | 'revoked';

export type OwnLlmAccess = {
  configured: boolean;
  enabled: boolean;
  base_url: string | null;
  model: string | null;
  has_api_key: boolean;
  timeout_seconds: number;
  temperature: number | null;
  /** Why the stored access cannot be used (backend text); it then counts as no access. */
  problem: string | null;
};

/** The LLM access of one knowledge space; people are user names. */
export type SpaceLlmAccess = {
  collection_id: string;
  effective: LlmAccessMode;
  own: OwnLlmAccess;
  global_status: GlobalLlmStatus;
  requested_by: string | null;
  requested_at: string | null;
  request_note: string | null;
  decided_by: string | null;
  decided_at: string | null;
  decision_note: string | null;
};

/** Admin view: the own access shows address and model only, never the key. */
export type AdminSpaceLlmAccess = Omit<SpaceLlmAccess, 'own'> & {
  slug: string;
  name: string;
  own: Pick<OwnLlmAccess, 'configured' | 'enabled' | 'base_url' | 'model' | 'problem'>;
};

export type SpaceLlmAccessInput = {
  enabled: boolean;
  base_url: string;
  model: string;
  /** Left out to keep the stored key. */
  api_key?: string;
  clear_api_key?: boolean;
  timeout_seconds: number;
  temperature: number | null;
};

export type LlmAccessTestResult = { ok: boolean; detail: string; latency_ms: number | null };

export const ADMIN_LLM_ACCESS_PATH = '/api/v1/auth/admin/llm-access';
const base = (collectionId: string) => `/api/v1/collections/${encodeURIComponent(collectionId)}/llm-access`;

export const loadSpaceLlmAccess = (collectionId: string) => apiJson<SpaceLlmAccess>(base(collectionId), { cache: 'no-store' });
export const saveSpaceLlmAccess = (collectionId: string, input: SpaceLlmAccessInput) =>
  apiJson<SpaceLlmAccess>(base(collectionId), { ...jsonBody(input), method: 'PUT' });
export const removeSpaceLlmAccess = (collectionId: string) => apiJson<SpaceLlmAccess>(base(collectionId), { method: 'DELETE' });
export const testSpaceLlmAccess = (collectionId: string) => apiJson<LlmAccessTestResult>(`${base(collectionId)}/test`, { method: 'POST' });
export const requestGlobalLlmAccess = (collectionId: string, note?: string) =>
  apiJson<SpaceLlmAccess>(`${base(collectionId)}/global-request`, jsonBody(note ? { note } : {}));
export const withdrawGlobalLlmAccess = (collectionId: string) =>
  apiJson<SpaceLlmAccess>(`${base(collectionId)}/global-request`, { method: 'DELETE' });

/** Spaces per decision request, below the backend's limit (schemas/llm_access.py `GlobalAccessDecision`). */
const DECISION_CHUNK = 500;

/** Decides a large selection in several requests; when one fails, the earlier ones stay decided. */
export async function decideGlobalLlmAccess(collectionIds: string[], approved: boolean, note?: string): Promise<{ items: AdminSpaceLlmAccess[] }> {
  const items: AdminSpaceLlmAccess[] = [];
  for (let start = 0; start < collectionIds.length; start += DECISION_CHUNK) {
    const collection_ids = collectionIds.slice(start, start + DECISION_CHUNK);
    const result = await apiJson<{ items: AdminSpaceLlmAccess[] }>(`${ADMIN_LLM_ACCESS_PATH}/decision`, jsonBody({ collection_ids, approved, ...(note ? { note } : {}) }));
    items.push(...result.items);
  }
  return { items };
}

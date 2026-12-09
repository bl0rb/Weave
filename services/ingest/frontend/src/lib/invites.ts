import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { jsonBody, type CollectionRole } from '@/lib/portal';

/** Roles a link may hand out — never 'owner' (the backend refuses it too). */
export type InviteRole = 'member' | 'reader';
export const INVITE_ROLES: InviteRole[] = ['reader', 'member'];
/** Offered lifetimes in days; null = until revoked. The backend accepts 1–365. */
export const INVITE_EXPIRY_DAYS: (number | null)[] = [7, 30, 90, null];

export type Invite = {
  id: string;
  collection_id: string;
  role: InviteRole;
  created_at: string;
  expires_at: string | null;
  expired: boolean;
  created_by: string | null;
  pending_count: number;
};

export type JoinRequestStatus = 'pending' | 'approved' | 'rejected';

export type JoinRequest = {
  id: string;
  collection_id: string;
  collection_name: string;
  user_id: string;
  username: string;
  team: string | null;
  account_type: 'local' | 'sso';
  registered_via_invite: boolean;
  role: InviteRole;
  status: JoinRequestStatus;
  created_at: string;
  decided_at: string | null;
  decided_by: string | null;
};

export type OwnJoinRequest = {
  id: string;
  collection_name: string;
  role: InviteRole;
  status: JoinRequestStatus;
  created_at: string;
  decided_at: string | null;
};

export type InvitePreview = {
  collection_name: string;
  collection_description: string | null;
  role: CollectionRole;
  expires_at: string | null;
};

export type JoinResult = { status: 'pending' | 'active'; request: OwnJoinRequest | null };

const spacePath = (collectionId: string) => `/api/v1/collections/${encodeURIComponent(collectionId)}`;

/** The link to hand out. The token lives in the URL fragment, which browsers never send to a server. */
export function inviteUrl(token: string, origin: string = window.location.origin): string {
  return `${origin}/join#${token}`;
}

/** Session storage key keeping the token across a sign-in round trip (never put into the returnTo URL). */
export const PENDING_INVITE_KEY = 'weave_pending_invite';

export function loadInvites(collectionId: string): Promise<{ items: Invite[] }> {
  return apiJson(`${spacePath(collectionId)}/invites`, { cache: 'no-store' });
}

export function createInvite(collectionId: string, role: InviteRole, expiresInDays: number | null): Promise<{ invite: Invite; token: string }> {
  return apiJson(`${spacePath(collectionId)}/invites`, jsonBody({ role, expires_in_days: expiresInDays }));
}

/** DELETE answers 204 without a body, so not through apiJson. */
export async function revokeInvite(collectionId: string, inviteId: string): Promise<void> {
  const res = await apiFetch(`${spacePath(collectionId)}/invites/${encodeURIComponent(inviteId)}`, { method: 'DELETE' });
  if (!res.ok) throw new ApiError(res.status, `Request failed with status ${res.status}`);
}

export function loadSpaceJoinRequests(collectionId: string): Promise<{ items: JoinRequest[] }> {
  return apiJson(`${spacePath(collectionId)}/join-requests`, { cache: 'no-store' });
}

/** Every pending request on a space the caller owns (admins: all). */
export function loadPendingJoinRequests(): Promise<{ items: JoinRequest[] }> {
  return apiJson('/api/v1/join-requests', { cache: 'no-store' });
}

/** Approval names the role the owner saw; the backend refuses (409) a request that changed meanwhile. */
export function decideJoinRequest(request: JoinRequest, decision: 'approve' | 'reject'): Promise<JoinRequest> {
  const path = `${spacePath(request.collection_id)}/join-requests/${encodeURIComponent(request.id)}/${decision}`;
  return apiJson(path, decision === 'approve' ? jsonBody({ role: request.role }) : { method: 'POST' });
}

export function inspectInvite(token: string): Promise<InvitePreview> {
  return apiJson('/api/v1/auth/invites/inspect', { ...jsonBody({ token }), skipAuthRedirect: true });
}

/** Username and password only: an unverified email could block a colleague's first SSO sign-in. */
export function registerWithInvite(token: string, account: { username: string; password: string }): Promise<JoinResult> {
  return apiJson('/api/v1/auth/invites/register', { ...jsonBody({ token, ...account }), skipAuthRedirect: true });
}

export function joinWithInvite(token: string): Promise<JoinResult> {
  return apiJson('/api/v1/auth/invites/join', { ...jsonBody({ token }), skipAuthRedirect: true });
}

/** The caller's own requests; an empty list when the probe fails (the screen just shows none). */
export async function loadOwnJoinRequests(): Promise<OwnJoinRequest[]> {
  try {
    const res = await apiFetch('/api/v1/auth/join-requests', { cache: 'no-store', skipAuthRedirect: true });
    if (!res.ok) return [];
    return ((await res.json()) as { items: OwnJoinRequest[] }).items;
  } catch {
    return [];
  }
}

/**
 * TypeScript mirrors of the backend auth API schemas
 * (backend/app/api/v1/auth — see /api/v1/auth and /api/v1/auth/admin).
 */

import type { Locale } from '@/i18n/config';

export type UserRole = 'admin' | 'bot_admin' | 'user';

/** UserResponse from the backend. `locale` is `null` until this user has
 * ever chosen one explicitly (see PATCH /api/v1/auth/me and
 * lib/auth-context.tsx, which syncs it into the UI on load). */
export interface AuthUser {
  id: string;
  username: string;
  email: string;
  role: UserRole;
  team_id: string | null;
  team_ids?: string[];
  team_roles?: Record<string, 'member' | 'reader'>;
  is_active: boolean;
  oidc_provider_id: string | null;
  oidc_provider_missing?: boolean;
  oidc_assignment_pending?: boolean;
  /** The role comes from the login provider's admin/bot-admin group. */
  role_from_oidc?: boolean;
  created_at: string;
  locale: Locale | null;
  /** Personal "Enable advanced options" (PATCH /auth/me): profile selectors
   * list every profile the server offers, not just the curated ones. */
  advanced_options_enabled?: boolean;
  /** Only on GET/PATCH /auth/me: false for a non-admin without any explicit
   * knowledge-space grant -- the backend then answers 403 on every portal
   * route and app-chrome.tsx shows the "no access" screen instead. */
  knowledge_access?: boolean | null;
  /** Only on GET /auth/me: the account has a local password, so backup
   * export/restore must re-send it as `current_password`. */
  has_password?: boolean;
}

/** TeamResponse from the backend. */
export interface Team {
  id: string;
  name: string;
  created_at: string;
  /** Set for teams synced from an OIDC groups claim. */
  oidc_provider_id?: string | null;
  oidc_group?: string | null;
}

/** Public provider entry from GET /api/v1/auth/providers. */
export interface PublicProvider {
  slug: string;
  display_name: string;
  /** Shown on the login page after this provider's access group turned someone away (`?denied=<slug>`); null = default wording. */
  access_denied_message?: string | null;
}

/** Admin provider entry from /api/v1/auth/admin/providers. */
export interface AdminProvider {
  id: string;
  slug: string;
  display_name: string;
  issuer_url: string;
  client_id: string;
  /** Write-only secret: responses only report whether one is stored. */
  client_secret_set: boolean;
  enabled: boolean;
  scopes: string;
  use_email_as_username: boolean;
  sync_groups: boolean;
  groups_claim: string;
  access_group: string | null;
  access_denied_message: string | null;
  admin_group: string | null;
  bot_admin_group: string | null;
  created_at: string;
}

/** POST /api/v1/auth/login */
export interface LoginRequest {
  identifier: string;
  password: string;
}

/** Generic list wrapper used by all list endpoints. */
export interface ListResponse<T> {
  items: T[];
}

/** POST /api/v1/auth/admin/users */
export interface AdminUserCreateRequest {
  username: string;
  email: string;
  /** Omit for OIDC-only accounts. */
  password?: string;
  role: UserRole;
  team_id?: string | null;
  team_ids?: string[];
  team_roles?: Record<string, 'member' | 'reader'>;
  is_active: boolean;
}

/** PATCH /api/v1/auth/admin/users/{id} */
export interface AdminUserUpdateRequest {
  email?: string;
  password?: string;
  role?: UserRole;
  team_id?: string | null;
  team_ids?: string[];
  team_roles?: Record<string, 'member' | 'reader'>;
  /** Explicit team removal (distinct from "leave unchanged"). */
  clear_team?: boolean;
  is_active?: boolean;
  oidc_provider_id?: string;
}

/** POST/PATCH /api/v1/auth/admin/teams */
export interface TeamRequest {
  name: string;
}

/** POST /api/v1/auth/admin/providers */
export interface ProviderCreateRequest {
  slug: string;
  display_name: string;
  issuer_url: string;
  client_id: string;
  client_secret: string;
  enabled?: boolean;
  scopes?: string;
  use_email_as_username?: boolean;
  sync_groups?: boolean;
  groups_claim?: string;
  /** Empty string clears the group. */
  access_group?: string;
  access_denied_message?: string;
  admin_group?: string;
  bot_admin_group?: string;
}

/** PATCH /api/v1/auth/admin/providers/{id} — client_secret is write-only; omit to keep the stored secret. */
export interface ProviderUpdateRequest {
  slug?: string;
  display_name?: string;
  issuer_url?: string;
  client_id?: string;
  client_secret?: string;
  enabled?: boolean;
  scopes?: string;
  use_email_as_username?: boolean;
  sync_groups?: boolean;
  groups_claim?: string;
  /** Empty string clears the group. */
  access_group?: string;
  access_denied_message?: string;
  admin_group?: string;
  bot_admin_group?: string;
}

/** POST /api/v1/auth/admin/providers/{id}/test */
export interface ProviderTestResponse {
  ok: boolean;
  detail?: string;
  issuer?: string;
  authorization_endpoint?: string;
  token_endpoint?: string;
}

/** POST /api/v1/auth/admin/jobs/claim-ownerless */
export interface ClaimOwnerlessRequest {
  owner_id: string;
}

export interface ClaimOwnerlessResponse {
  claimed: number;
}

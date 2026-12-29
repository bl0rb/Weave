'use client';

import { useEffect, useRef, useState } from 'react';
import { ApiError, apiJson } from '@/lib/api';
import { sourceKind, TEST_COOLDOWN_FALLBACK_MS, type ImportSource, type ImportSourceTestResponse } from '@/lib/imports';
import { backendText } from '@/i18n/backend';
import type { MessageKey, MessageVars } from '@/i18n/messages';

export type ImportSourceTestOutcome =
  | { kind: 'result'; result: ImportSourceTestResponse }
  | { kind: 'error'; error: unknown; rateLimited: boolean };

type Translate = (key: MessageKey, vars?: MessageVars) => string;

/** Website and API connections carry a per-connection private-target release (admin only);
 * Confluence connections are released through IMPORT_PRIVATE_HOST_ALLOWLIST alone. */
export function canReleasePrivateTarget(source: Pick<ImportSource, 'kind'>): boolean {
  const kind = sourceKind(source);
  return kind === 'website' || kind === 'api';
}

/**
 * The detail line of a failed connection test. A blocked internal target
 * (code 'private_target_blocked', backend app/services/safe_fetch.py) gets a
 * localized explanation for the viewer's role instead of the backend's
 * English operator text: a released connection that is still blocked
 * redirects to another internal host or port; an admin can release this
 * connection or allowlist the host; everyone else has to ask the
 * administration (a release on another user's connection does not exist).
 * Any other result keeps the backend detail, in the UI language.
 */
export function testFailureDetail(
  result: ImportSourceTestResponse,
  { isAdmin, source }: { isAdmin: boolean; source: Pick<ImportSource, 'kind' | 'allow_private_target'> },
  t: Translate,
): string | null {
  if (result.code !== 'private_target_blocked') return result.detail && backendText(result.detail);
  // Operator wording (allowlist, redirects) is for admins only.
  if (!isAdmin) return t('portal.connections.privateTarget.blockedUser');
  if (source.allow_private_target) return t('portal.connections.privateTarget.blockedReleased');
  return t(canReleasePrivateTarget(source) ? 'portal.connections.privateTarget.blockedAdmin' : 'portal.connections.privateTarget.blockedAdminGlobal');
}

/** "Verbindung fehlgeschlagen: …" for the setup dialogs' error notice (see testFailureDetail). */
export function testFailureMessage(...args: Parameters<typeof testFailureDetail>): string {
  const detail = testFailureDetail(...args);
  const t = args[2];
  return `${t('portal.connections.confluence.testFailed')}${detail ? `: ${detail}` : ''}`;
}

/** PATCH that releases the internal target on an admin's own website/API connection
 * (import_routes.py update_import_source; owner-private, so never someone else's). */
export function releasePrivateTarget(id: string): Promise<ImportSource> {
  return apiJson<ImportSource>(`/api/v1/import/sources/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ allow_private_target: true }),
  });
}

/**
 * POST /api/v1/import/sources/{id}/test plus the client-side cooldown every
 * call site needs: the backend anchors its per-source cooldown on EVERY
 * attempt (import_routes.py), a 429 included, so the button re-enables in
 * step with the server instead of inviting a second attempt that can only
 * fail. One hook instance per surface (setup dialog, source form); each
 * tracks its own cooldowns by source id.
 */
export function useImportSourceTest() {
  const [testingId, setTestingId] = useState<string | null>(null);
  const [cooldowns, setCooldowns] = useState<Record<string, number>>({});
  const [nowTick, setNowTick] = useState(() => Date.now());

  useEffect(() => {
    if (!Object.values(cooldowns).some((until) => until > Date.now())) return;
    const timer = window.setInterval(() => {
      const now = Date.now();
      setNowTick(now);
      if (!Object.values(cooldowns).some((until) => until > now)) window.clearInterval(timer);
    }, 250);
    return () => window.clearInterval(timer);
  }, [cooldowns]);

  const cooldownSecondsFor = (id: string): number => Math.max(0, Math.ceil(((cooldowns[id] ?? 0) - nowTick) / 1000));

  async function test(id: string): Promise<ImportSourceTestOutcome> {
    setTestingId(id);
    try {
      const result = await apiJson<ImportSourceTestResponse>(`/api/v1/import/sources/${encodeURIComponent(id)}/test`, { method: 'POST' });
      return { kind: 'result', result };
    } catch (error) {
      return { kind: 'error', error, rateLimited: error instanceof ApiError && error.status === 429 };
    } finally {
      const now = Date.now();
      setNowTick(now);
      setCooldowns((current) => ({ ...current, [id]: now + TEST_COOLDOWN_FALLBACK_MS }));
      setTestingId(null);
    }
  }

  return { test, testingId, cooldownSecondsFor };
}

export function useHandOver(onCreated: (source: ImportSource) => void | Promise<void>) {
  const done = useRef(false);
  return async (source: ImportSource) => {
    if (done.current) return;
    done.current = true;
    await onCreated(source);
  };
}

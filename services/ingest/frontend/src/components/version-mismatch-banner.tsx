'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { AlertTriangle } from 'lucide-react';

import { useI18n } from '@/i18n/provider';
import { useVisiblePolling } from '@/lib/data-cache';
import { loadAdminSystemStatus, versionWarning, type VersionWarning } from '@/lib/system-status';

const POLL_MS = 60_000;
const STATUS_PAGE = '/admin/status';

/**
 * Admin-only banner below the topbar when the components of this installation
 * do not run the same version (e.g. a new worker against an old backend
 * without migration). Not rendered on /admin/status, which shows the details.
 */
export function VersionMismatchBanner() {
  const pathname = usePathname();
  // Unmounted there, so the status page's own polling is not doubled.
  return pathname === STATUS_PAGE ? null : <VersionMismatchNotice />;
}

function VersionMismatchNotice() {
  const { t } = useI18n();
  const [warning, setWarning] = useState<VersionWarning | null>(null);
  const controllerRef = useRef<AbortController | null>(null);

  const load = useCallback(() => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    loadAdminSystemStatus(false, controller.signal)
      .then((value) => {
        // An unexpected body (proxy error page) hides the banner instead of crashing.
        if (!Array.isArray(value?.components)) throw new Error('unexpected system status');
        setWarning(versionWarning(value, value.frontendVersion));
      })
      // Status unreadable: say nothing here, the sidebar indicator covers that.
      .catch(() => { if (!controller.signal.aborted) setWarning(null); });
  }, []);

  useEffect(() => {
    load();
    return () => controllerRef.current?.abort();
  }, [load]);
  // Paused while the tab is hidden, refreshed at once when it is shown again.
  useVisiblePolling(load, POLL_MS);

  if (!warning) return null;
  const text = warning.kind === 'backendUnversioned'
    ? t('admin.system.versions.banner.backendUnversioned', { version: warning.frontendVersion })
    : t('admin.system.versions.banner.mismatch');
  return (
    <div className="px-4 pt-4 sm:px-8">
      <div role="alert" className="mx-auto flex max-w-[1240px] flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-[var(--warn)] bg-[var(--warn-bg)] px-4 py-3 text-sm text-[var(--ink)]">
        <AlertTriangle className="h-4 w-4 flex-shrink-0 text-[var(--warn)]" aria-hidden="true" />
        <span className="min-w-0 flex-1 font-medium">{text}</span>
        <Link href={STATUS_PAGE} className="font-semibold text-[var(--accent)] underline-offset-2 hover:underline">
          {t('admin.system.versions.banner.link')}
        </Link>
      </div>
    </div>
  );
}

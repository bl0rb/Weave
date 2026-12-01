import { useEffect, useState } from 'react';

import { apiJson } from '@/lib/api';
import { REVIEW_TASKS_CHANGED_EVENT } from '@/lib/review-tasks';
import { CHANGES_CHANGED_EVENT } from '@/lib/document-freshness';

/** GET /api/v1/portal/sidebar-summary -- the sidebar's badges and activity
 * count in one request; each value equals what its own endpoint reports
 * (documents waiting for review, active Prüfaufgaben, unread changes, and
 * jobs queued or running plus import runs still crawling). */
export type SidebarSummary = {
  review_documents: number;
  review_tasks_open: number;
  changes_unread: number;
  active_work: number;
};

/** `skipAuthRedirect`: a backup restore wipes sessions, and a background
 * sidebar poll must not throw the user onto the login page for that. */
export function loadSidebarSummary(signal?: AbortSignal): Promise<SidebarSummary> {
  return apiJson('/api/v1/portal/sidebar-summary', { signal, cache: 'no-store', skipAuthRedirect: true });
}

const POLL_MS = 20_000;

/**
 * The sidebar summary, refreshed every 20 s while the tab is visible, at
 * once on navigation (`refreshKey`, so a freshly started upload or import
 * shows up promptly) and right after the Prüfaufgaben inbox or the change
 * feed announce a change. `counts` is null until the first answer and after
 * a failed request (badges hide); `active` keeps its last known state on
 * failure. A sidebar must never block on this.
 */
export function useSidebarSummary(enabled: boolean, refreshKey?: string): { counts: SidebarSummary | null; active: boolean } {
  const [counts, setCounts] = useState<SidebarSummary | null>(null);
  const [active, setActive] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let controller: AbortController | null = null;
    const load = () => {
      controller?.abort();
      controller = new AbortController();
      loadSidebarSummary(controller.signal)
        .then((summary) => {
          if (cancelled) return;
          setCounts(summary);
          setActive(summary.active_work > 0);
        })
        .catch((error: unknown) => {
          if (cancelled || (error instanceof DOMException && error.name === 'AbortError')) return;
          setCounts(null);
        });
    };
    const poll = () => { if (document.visibilityState === 'visible') load(); };
    poll();
    const timer = window.setInterval(poll, POLL_MS);
    document.addEventListener('visibilitychange', poll);
    window.addEventListener(REVIEW_TASKS_CHANGED_EVENT, load);
    window.addEventListener(CHANGES_CHANGED_EVENT, load);
    return () => {
      cancelled = true;
      controller?.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', poll);
      window.removeEventListener(REVIEW_TASKS_CHANGED_EVENT, load);
      window.removeEventListener(CHANGES_CHANGED_EVENT, load);
    };
  }, [enabled, refreshKey]);
  return { counts, active };
}

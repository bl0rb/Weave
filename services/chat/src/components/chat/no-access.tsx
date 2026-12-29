'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { Lock, LogOut, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useI18n } from '@/i18n/provider';

/** Shown instead of the chat when Weave-API answers 403 "No knowledge space
 * access": a non-admin without any knowledge-space grant may not use the chat
 * (backend/app/core/auth.py's has_knowledge_access). A grant can arrive (or a
 * short permission-sync gap end) while this shows, so `onRetry` re-runs the
 * chat's initial load (chat-app.tsx's retryAccess); logging out is the other
 * way out. */
export function NoAccess({ onRetry }: { onRetry?: () => Promise<void> } = {}) {
  const { t } = useI18n();
  const router = useRouter();
  const [retrying, setRetrying] = useState(false);
  const [logoutFailed, setLogoutFailed] = useState(false);

  async function retry() {
    if (!onRetry) return;
    setRetrying(true);
    try {
      await onRetry();
    } finally {
      setRetrying(false);
    }
  }

  async function logout() {
    setLogoutFailed(false);
    const response = await fetch('/api/session/logout', { method: 'POST' }).catch(() => null);
    if (!response?.ok) {
      setLogoutFailed(true);
      return;
    }
    router.replace('/login');
    router.refresh();
  }

  return (
    <main className="flex min-h-[100dvh] items-center justify-center bg-[var(--bg)] px-4">
      <div
        role="alert"
        className="w-full max-w-md rounded-[var(--radius-card)] border border-[var(--line)] bg-[var(--surface)] p-8 text-center shadow-sm"
      >
        <Lock className="mx-auto h-8 w-8 text-[var(--muted)]" aria-hidden="true" />
        <h1 className="mt-4 text-lg font-semibold text-[var(--ink)]">{t('chat.noAccess.title')}</h1>
        <p className="mt-2 text-sm leading-relaxed text-[var(--muted)]">{t('chat.noAccess.text')}</p>
        <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
          {onRetry ? (
            <Button type="button" className="gap-2" disabled={retrying} onClick={() => void retry()}>
              <RefreshCw className={retrying ? 'h-4 w-4 animate-spin' : 'h-4 w-4'} aria-hidden="true" />
              {t('chat.noAccess.retry')}
            </Button>
          ) : null}
          <Button type="button" variant="outline" className="gap-2" onClick={() => void logout()}>
            <LogOut className="h-4 w-4" aria-hidden="true" />
            {t('chat.noAccess.logout')}
          </Button>
        </div>
        {logoutFailed ? <p className="mt-3 text-sm text-[var(--err)]">{t('chat.logoutFailed')}</p> : null}
      </div>
    </main>
  );
}

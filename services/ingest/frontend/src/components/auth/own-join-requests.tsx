'use client';

import { useEffect, useState } from 'react';
import { useI18n } from '@/i18n/provider';
import { loadOwnJoinRequests, type OwnJoinRequest } from '@/lib/invites';

/** The signed-in person's own join requests, for the "no access" screen; nothing when there are none. */
export function OwnJoinRequests() {
  const { t } = useI18n();
  const [requests, setRequests] = useState<OwnJoinRequest[]>([]);
  useEffect(() => {
    let cancelled = false;
    void loadOwnJoinRequests().then(items => { if (!cancelled) setRequests(items); });
    return () => { cancelled = true; };
  }, []);
  if (!requests.length) return null;
  return <div className="mt-6 text-left">
    <h2 className="text-sm font-semibold text-[var(--ink)]">{t('invites.own.title')}</h2>
    <ul className="mt-2 grid gap-1 text-sm text-[var(--muted)]">
      {requests.map(request => <li key={request.id}>
        <span className="font-medium text-[var(--ink-2)]">{request.collection_name}</span>
        {` (${t(`portal.access.role.${request.role}`)}) – ${t(`invites.own.${request.status}`)}`}
      </li>)}
    </ul>
  </div>;
}

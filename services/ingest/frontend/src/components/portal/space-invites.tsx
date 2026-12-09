'use client';

import { useCallback, useEffect, useState, type FormEvent } from 'react';
import Link from 'next/link';
import { Check, Copy, Link2, Trash2, UserCheck, UserX } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ConfirmDialog, inputClass } from '@/components/admin/admin-shared';
import { useI18n } from '@/i18n/provider';
import { ApiError } from '@/lib/api';
import { portalError } from '@/lib/portal';
import {
  createInvite,
  decideJoinRequest,
  INVITE_EXPIRY_DAYS,
  INVITE_ROLES,
  inviteUrl,
  loadInvites,
  loadPendingJoinRequests,
  loadSpaceJoinRequests,
  revokeInvite,
  type Invite,
  type InviteRole,
  type JoinRequest,
} from '@/lib/invites';
import { Notice } from './shared';

/** One pending request with approve/reject. Shared by the space page and the overview. */
function JoinRequestRow({ request, showSpace, onDecided }: { request: JoinRequest; showSpace: boolean; onDecided: (request: JoinRequest, message: string) => void }) {
  const { t, locale, formatDate } = useI18n();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const role = t(`portal.access.role.${request.role}`);
  const decide = async (decision: 'approve' | 'reject') => {
    setBusy(true);
    setError('');
    try {
      const decided = await decideJoinRequest(request, decision);
      onDecided(decided, decision === 'approve'
        ? t('invites.requests.approved', { name: decided.username, role: t(`portal.access.role.${decided.role}`) })
        : t('invites.requests.rejected', { name: decided.username }));
    } catch (err) {
      // 409: decided by someone else, or reopened with another role -- this row is stale, so it stays disabled.
      if (err instanceof ApiError && err.status === 409) {
        setError(t('invites.requests.stale'));
        return;
      }
      setError(portalError(err, locale));
      setBusy(false);
    }
  };
  return <li className="grid gap-2 rounded-lg border border-[var(--line)] p-3 text-sm">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0">
        <p className="font-semibold text-[var(--ink)]">{t('invites.requests.line', { name: request.username, role })}</p>
        <p className="text-xs text-[var(--muted)]">
          {[
            showSpace ? t('invites.requests.space', { name: request.collection_name }) : null,
            request.account_type === 'sso' ? t('invites.requests.sso') : t('invites.requests.local'),
            request.registered_via_invite ? t('invites.requests.registered') : null,
            request.team,
            t('invites.requests.since', { date: formatDate(request.created_at) }),
          ].filter(Boolean).join(' · ')}
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy} aria-label={t('invites.requests.approveAria', { name: request.username })} onClick={() => void decide('approve')}><UserCheck size={15} aria-hidden="true" />{t('invites.requests.approve')}</Button>
        <Button size="sm" variant="outline" disabled={busy} aria-label={t('invites.requests.rejectAria', { name: request.username })} onClick={() => void decide('reject')}><UserX size={15} aria-hidden="true" />{t('invites.requests.reject')}</Button>
      </div>
    </div>
    {error && <p role="alert" className="text-xs text-[var(--err)]">{error}</p>}
  </li>;
}

/**
 * Owner section on /knowledge/[id]: create, list and revoke invitation
 * links, and decide the space's pending join requests. Rendered for owners
 * only; every action is checked again by the backend.
 */
export function SpaceInvites({ collectionId, onAccessChanged }: { collectionId: string; onAccessChanged?: () => void }) {
  const { t, locale, formatDate } = useI18n();
  const [invites, setInvites] = useState<Invite[] | null>(null);
  const [requests, setRequests] = useState<JoinRequest[]>([]);
  const [role, setRole] = useState<InviteRole>('reader');
  const [expiry, setExpiry] = useState<string>('30');
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [revoking, setRevoking] = useState<Invite | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(() => Promise.all([loadInvites(collectionId), loadSpaceJoinRequests(collectionId)])
    .then(([links, pending]) => { setInvites(links.items); setRequests(pending.items); setError(''); })
    .catch(err => setError(portalError(err, locale))), [collectionId, locale]);
  useEffect(() => { void load(); }, [load]);

  async function create(event: FormEvent) {
    event.preventDefault();
    setCreating(true);
    setError('');
    setNotice('');
    setCopied(false);
    try {
      const result = await createInvite(collectionId, role, expiry ? Number(expiry) : null);
      setCreated(inviteUrl(result.token));
      await load();
    } catch (err) {
      setError(portalError(err, locale));
    } finally {
      setCreating(false);
    }
  }

  async function copy() {
    if (!created) return;
    try {
      await navigator.clipboard.writeText(created);
      setCopied(true);
    } catch {
      // Clipboard API unavailable — the link stays visible and selectable.
    }
  }

  return <section className="portal-panel" aria-labelledby="space-invites-title">
    <header className="portal-section-heading"><h2 id="space-invites-title">{t('invites.section.title')}</h2></header>
    <div className="grid gap-4 px-5 pb-5 text-sm">
      <p className="text-[var(--muted)]">{t('invites.section.hint')}</p>
      {error && <Notice error action={load}>{error}</Notice>}
      {notice && <Notice>{notice}</Notice>}
      <form className="flex flex-wrap items-end gap-3" onSubmit={create}>
        <label className="block text-sm font-medium text-[var(--ink-2)]">{t('invites.create.role')}
          <select className={inputClass} value={role} onChange={event => setRole(event.target.value as InviteRole)}>
            {INVITE_ROLES.map(option => <option key={option} value={option}>{t(`portal.access.role.${option}`)}</option>)}
          </select>
        </label>
        <label className="block text-sm font-medium text-[var(--ink-2)]">{t('invites.create.expiry')}
          <select className={inputClass} value={expiry} onChange={event => setExpiry(event.target.value)}>
            {INVITE_EXPIRY_DAYS.map(days => <option key={days ?? 'none'} value={days ?? ''}>{days ? t('invites.create.expiry.days', { count: days }) : t('invites.create.expiry.none')}</option>)}
          </select>
        </label>
        <Button type="submit" size="sm" disabled={creating}><Link2 size={15} aria-hidden="true" />{t('invites.create.submit')}</Button>
      </form>
      {created && <div className="grid gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-2,transparent)] p-3">
        <label className="block text-sm font-medium text-[var(--ink-2)]">{t('invites.created.label')}
          <input readOnly className={`${inputClass} font-mono text-xs`} value={created} onFocus={event => event.currentTarget.select()} />
        </label>
        <div className="flex flex-wrap items-center gap-3">
          <Button type="button" size="sm" variant="outline" onClick={() => void copy()}>{copied ? <Check size={15} aria-hidden="true" /> : <Copy size={15} aria-hidden="true" />}{copied ? t('invites.created.copied') : t('invites.created.copy')}</Button>
          <span className="text-xs text-[var(--muted)]">{t('invites.created.hint')}</span>
        </div>
      </div>}
      {invites !== null && (invites.length
        ? <ul className="grid gap-2" aria-label={t('invites.list.label')}>{invites.map(invite => <li key={invite.id} className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--line)] p-3">
          <div className="min-w-0">
            <p className="font-semibold text-[var(--ink)]">{t(`portal.access.role.${invite.role}`)}{invite.expired && <span className="ml-2 text-xs font-normal text-[var(--err)]">{t('invites.list.expired')}</span>}</p>
            <p className="text-xs text-[var(--muted)]">{[
              t('invites.list.created', { date: formatDate(invite.created_at), name: invite.created_by ?? '–' }),
              invite.expires_at ? t('invites.list.expires', { date: formatDate(invite.expires_at) }) : t('invites.list.noExpiry'),
              invite.pending_count ? t('invites.list.pending', { count: invite.pending_count }) : null,
            ].filter(Boolean).join(' · ')}</p>
          </div>
          <Button size="sm" variant="ghost" aria-label={t('invites.list.revokeAria', { role: t(`portal.access.role.${invite.role}`) })} onClick={() => { setRevoking(invite); setNotice(''); }}><Trash2 size={14} aria-hidden="true" />{t('invites.list.revoke')}</Button>
        </li>)}</ul>
        : <p className="text-[var(--muted)]">{t('invites.list.empty')}</p>)}
      <div>
        <h3 className="text-sm font-semibold text-[var(--ink-2)]">{t('invites.requests.title')}</h3>
        {requests.length
          ? <ul className="mt-2 grid gap-2">{requests.map(request => <JoinRequestRow key={request.id} request={request} showSpace={false} onDecided={(decided, message) => {
            setRequests(current => current.filter(item => item.id !== decided.id));
            setNotice(message);
            if (decided.status === 'approved') onAccessChanged?.();
            void load();
          }} />)}</ul>
          : <p className="mt-2 text-[var(--muted)]">{t('invites.requests.empty')}</p>}
      </div>
    </div>
    {revoking && <ConfirmDialog title={t('invites.revoke.title')} body={<p>{t('invites.revoke.body')}</p>} confirmLabel={t('invites.list.revoke')} onClose={() => setRevoking(null)} onConfirm={async () => {
      await revokeInvite(collectionId, revoking.id);
      setRevoking(null);
      setNotice(t('invites.revoked'));
      await load();
    }} />}
  </section>;
}

/**
 * Overview on /knowledge: every pending join request on a space the
 * caller owns. Renders nothing while there is none (or for non-owners,
 * whose list is always empty).
 */
export function PendingJoinRequests({ onAccessChanged }: { onAccessChanged?: () => void }) {
  const { t } = useI18n();
  const [requests, setRequests] = useState<JoinRequest[]>([]);
  const [notice, setNotice] = useState('');
  useEffect(() => {
    loadPendingJoinRequests().then(data => setRequests(data.items)).catch(() => setRequests([]));
  }, []);
  if (!requests.length && !notice) return null;
  return <section className="portal-panel mb-5" aria-labelledby="pending-join-requests-title">
    <header className="portal-section-heading"><h2 id="pending-join-requests-title">{t('invites.overview.title')}</h2></header>
    <div className="grid gap-3 px-5 pb-5">
      {notice && <Notice>{notice}</Notice>}
      {requests.length > 0 && <ul className="grid gap-2">{requests.map(request => <JoinRequestRow key={request.id} request={request} showSpace onDecided={(decided, message) => {
        setRequests(current => current.filter(item => item.id !== decided.id));
        setNotice(message);
        if (decided.status === 'approved') onAccessChanged?.();
      }} />)}</ul>}
      {requests.length > 0 && <p className="text-xs text-[var(--muted)]">{Array.from(new Set(requests.map(request => request.collection_id))).map((id, index) => <span key={id}>{index > 0 && ' · '}<Link className="portal-inline-link text-xs" href={`/knowledge/${encodeURIComponent(id)}`}>{requests.find(request => request.collection_id === id)?.collection_name}</Link></span>)}</p>}
    </div>
  </section>;
}

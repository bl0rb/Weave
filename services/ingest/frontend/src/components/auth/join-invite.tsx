'use client';

import { useEffect, useRef, useState, type FormEvent } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { ApiError, apiFetch } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import type { AuthUser } from '@/lib/auth-types';
import { inspectInvite, joinWithInvite, PENDING_INVITE_KEY, registerWithInvite, type InvitePreview, type JoinResult } from '@/lib/invites';
import { Button, buttonVariants } from '@/components/ui/button';
import { AuthField, AuthPageSpinner, AuthShell, FormError } from '@/components/auth/auth-card';
import { useI18n } from '@/i18n/provider';

type State =
  | { kind: 'checking' }
  | { kind: 'invalid' }
  | { kind: 'unavailable'; token: string }
  | { kind: 'offer'; token: string; preview: InvitePreview; me: AuthUser | null }
  | { kind: 'done'; preview: InvitePreview; result: JoinResult };

/**
 * The token, from the URL fragment (`/join#wsi_…`) or -- after a sign-in
 * round trip -- from session storage. The fragment is removed from the
 * address bar right away, and the token never goes into a returnTo URL.
 */
function takeToken(): string | null {
  // Tokens are URL-safe base64: taken verbatim, never percent-decoded.
  const fromHash = window.location.hash.slice(1).trim();
  if (fromHash) {
    try { window.sessionStorage.setItem(PENDING_INVITE_KEY, fromHash); } catch { /* storage unavailable */ }
    window.history.replaceState(null, '', window.location.pathname);
    return fromHash;
  }
  try { return window.sessionStorage.getItem(PENDING_INVITE_KEY); } catch { return null; }
}

function forgetToken() {
  try { window.sessionStorage.removeItem(PENDING_INVITE_KEY); } catch { /* storage unavailable */ }
}

async function currentUser(): Promise<AuthUser | null> {
  try {
    const res = await apiFetch('/api/v1/auth/me', { skipAuthRedirect: true });
    return res.ok ? ((await res.json()) as AuthUser) : null;
  } catch {
    return null;
  }
}

/** /join — accept an invitation link: sign in or register, then the request waits for an owner. */
export function JoinInvite() {
  const { t, formatDate } = useI18n();
  const { refresh } = useAuth();
  const router = useRouter();
  const [state, setState] = useState<State>({ kind: 'checking' });
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [attempt, setAttempt] = useState(0);
  const activeToken = useRef<string | null>(null);

  useEffect(() => {
    const onHashChange = () => {
      if (!window.location.hash.slice(1).trim()) return;
      setState({ kind: 'checking' });
      setError(null);
      setPending(false);
      setAttempt(value => value + 1);
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const token = takeToken();
      activeToken.current = token;
      if (!token) { if (!cancelled) setState({ kind: 'invalid' }); return; }
      try {
        const [preview, me] = await Promise.all([inspectInvite(token), currentUser()]);
        if (!cancelled) setState({ kind: 'offer', token, preview, me });
      } catch (err) {
        // Only a 404 means the link is unusable; rate limits and outages keep the token for a retry.
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          forgetToken();
          setState({ kind: 'invalid' });
        } else {
          setState({ kind: 'unavailable', token });
        }
      }
    })();
    return () => { cancelled = true; };
  }, [attempt]);

  function failure(err: unknown, conflict: string = t('invites.join.error')): string {
    if (err instanceof ApiError) {
      if (err.status === 409) return conflict;
      if (err.status === 429) return t('invites.join.rateLimited');
      if (err.status === 422 && err.detail) return err.detail;
    }
    return t('invites.join.error');
  }

  async function submit(action: () => Promise<JoinResult>, conflict?: string) {
    if (state.kind !== 'offer') return;
    setPending(true);
    setError(null);
    try {
      const result = await action();
      if (activeToken.current !== state.token) return;
      forgetToken();
      setState({ kind: 'done', preview: state.preview, result });
    } catch (err) {
      if (activeToken.current !== state.token) return;
      if (err instanceof ApiError && err.status === 404) {
        forgetToken();
        setState({ kind: 'invalid' });
      } else {
        setError(failure(err, conflict));
      }
      setPending(false);
    }
  }

  if (state.kind === 'checking') return <AuthPageSpinner />;

  if (state.kind === 'unavailable') {
    return <AuthShell title={t('invites.join.title')}>
      <FormError message={t('invites.join.unavailable')} />
      <Button type="button" variant="outline" className="mt-4 w-full rounded-xl" onClick={() => { setState({ kind: 'checking' }); setAttempt(value => value + 1); }}>{t('common.retry')}</Button>
    </AuthShell>;
  }

  if (state.kind === 'invalid') {
    return <AuthShell title={t('invites.join.title')}>
      <FormError message={t('invites.join.invalid')} />
      <Link className={`${buttonVariants({ variant: 'outline' })} mt-4 w-full rounded-xl`} href="/login">{t('portal.login.title')}</Link>
    </AuthShell>;
  }

  const role = t(`portal.access.role.${state.preview.role === 'member' ? 'member' : 'reader'}`);

  if (state.kind === 'done') {
    return <AuthShell title={state.result.status === 'pending' ? t('invites.join.pending.title') : t('invites.join.title')}>
      <p role="status" className="text-sm leading-6 text-slate-700">
        {state.result.status === 'pending' ? t('invites.join.pending.text', { name: state.preview.collection_name }) : t('invites.join.active.text')}
      </p>
      {/* The app shell still holds the state from before sign-up: read the session afresh, then show the portal (its "waiting" screen). */}
      <Button type="button" className="mt-6 w-full rounded-xl" onClick={() => void refresh().then(() => router.push('/'))}>{t('invites.join.toPortal')}</Button>
    </AuthShell>;
  }

  const { preview, me, token } = state;
  return <AuthShell title={t('invites.join.title')}>
    <div className="space-y-2 text-sm leading-6 text-slate-700">
      <p className="font-medium text-slate-950">{t('invites.join.offer', { name: preview.collection_name, role })}</p>
      {preview.collection_description && <p>{preview.collection_description}</p>}
      {preview.expires_at && <p className="text-xs text-slate-500">{t('invites.join.expires', { date: formatDate(preview.expires_at) })}</p>}
      <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-amber-900">{t('invites.join.approvalNote')}</p>
    </div>
    <div className="mt-6">
      {me ? <div className="space-y-4">
        <p className="text-sm text-slate-700">{t('invites.join.signedInAs', { name: me.username })}</p>
        <FormError message={error} />
        <Button type="button" className="w-full rounded-xl" disabled={pending} onClick={() => void submit(() => joinWithInvite(token))}>{t('invites.join.request')}</Button>
      </div> : <div className="space-y-6">
        <div>
          <p className="mb-2 text-sm text-slate-700">{t('invites.join.haveAccount')}</p>
          {/* The token waits in session storage; the login page brings the person back here. */}
          <Link className={`${buttonVariants({ variant: 'outline' })} w-full rounded-xl`} href={`/login?${new URLSearchParams({ returnTo: '/join' })}`}>{t('invites.join.login')}</Link>
        </div>
        <div className="h-px bg-slate-200" aria-hidden="true" />
        <form className="flex flex-col gap-4" onSubmit={(event: FormEvent) => {
          event.preventDefault();
          void submit(() => registerWithInvite(token, { username: username.trim(), password }), t('invites.join.register.taken'));
        }}>
          <h2 className="text-sm font-semibold text-slate-950">{t('invites.join.register.title')}</h2>
          <div>
            <AuthField id="join-username" label={t('invites.join.register.username')} name="username" autoComplete="username" required minLength={3} maxLength={64} pattern="[A-Za-z0-9][A-Za-z0-9._\-]*" aria-describedby="join-username-hint" value={username} onChange={event => setUsername(event.target.value)} />
            <p id="join-username-hint" className="mt-1 text-xs text-slate-500">{t('invites.join.register.usernameHint')}</p>
          </div>
          <div>
            <AuthField id="join-password" label={t('invites.join.register.password')} name="password" type="password" autoComplete="new-password" required minLength={8} maxLength={200} aria-describedby="join-password-hint" value={password} onChange={event => setPassword(event.target.value)} />
            <p id="join-password-hint" className="mt-1 text-xs text-slate-500">{t('invites.join.register.passwordHint')}</p>
          </div>
          <FormError message={error} />
          <Button type="submit" className="w-full rounded-xl" disabled={pending}>{t('invites.join.register.submit')}</Button>
        </form>
      </div>}
    </div>
  </AuthShell>;
}

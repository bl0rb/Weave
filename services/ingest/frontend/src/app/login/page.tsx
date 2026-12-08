'use client';

import { useEffect, useState } from 'react';
import { ExternalLink } from 'lucide-react';
import { ApiError, apiJson } from '@/lib/api';
import { resolveApiBaseUrl } from '@/lib/api-base';
import { safeReturnTo } from '@/lib/return-to';
import type { ListResponse, PublicProvider } from '@/lib/auth-types';
import { Button } from '@/components/ui/button';
import { AuthField, AuthPageSpinner, AuthShell, FormError } from '@/components/auth/auth-card';
import { useI18n } from '@/i18n/provider';

/**
 * Where a completed sign-in continues when another Weave service sent the
 * user here (`?handoff=1`): the backend mints a one-time code and redirects
 * the browser onward to the one callback URL it is configured with. `state`
 * is opaque to us — it belongs to the service that started the flow, which
 * compares it against its own signed cookie.
 */
function handoffStartUrl(state: string | null): string {
  const query = state ? `?${new URLSearchParams({ state }).toString()}` : '';
  return `${resolveApiBaseUrl()}/api/v1/auth/handoff/start${query}`;
}

interface Handoff {
  state: string | null;
}

export default function LoginPage() {
  const { t } = useI18n();
  const [checking, setChecking] = useState(true);
  const [providers, setProviders] = useState<PublicProvider[]>([]);
  // Read from window.location rather than useSearchParams() on purpose:
  // this is one client component with no Suspense boundary around it, and
  // useSearchParams() would force one (it opts the route out of static
  // prerendering). The value is only ever needed after mount anyway.
  const [handoff, setHandoff] = useState<Handoff | null>(null);
  const [returnTo, setReturnTo] = useState<string | null>(null);
  // `?denied=<slug>`: the OIDC callback sent the person back because the
  // provider's access group keeps them out (see the backend's
  // _deny_oidc_access). Shown as that provider's own wording, or a default.
  const [deniedBy, setDeniedBy] = useState<string | null>(null);

  const [identifier, setIdentifier] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  // A flag, not the translated message: `t` changes with the locale, and the
  // provider check must not re-run (and re-layout the page) on a language switch.
  const [checkTimedOut, setCheckTimedOut] = useState(false);
  const [retry, setRetry] = useState(0);
  const [showLocal, setShowLocal] = useState(false);

  // The enabled OIDC providers decide the layout (provider sign-in on top,
  // local form collapsed), so they load before the spinner goes away;
  // otherwise the local form would flash open and then collapse.
  useEffect(() => {
    let cancelled = false;
    let timedOut = false;

    (async () => {
      const params = new URLSearchParams(window.location.search);
      const requestedHandoff =
        params.get('handoff') === '1' ? { state: params.get('handoff_state') } : null;
      if (!cancelled) setReturnTo(safeReturnTo(params.get('returnTo')));
      if (!cancelled) setHandoff(requestedHandoff);
      if (!cancelled) setDeniedBy(params.get('denied'));
      const timeout = window.setTimeout(() => {
        timedOut = true;
        if (!cancelled) {
          setChecking(false);
          setCheckTimedOut(true);
        }
      }, 10000);

      if (requestedHandoff) {
        // Already signed in here? Then there is nothing to ask: continue
        // straight back to whoever sent us. This is what makes a second
        // Weave app feel like part of the same session rather than a
        // second login.
        try {
          await apiJson('/api/v1/auth/me', { skipAuthRedirect: true });
          window.location.assign(handoffStartUrl(requestedHandoff.state));
          return;
        } catch {
          // Not signed in (or backend unreachable) — show the form.
        }
      }

      let items: PublicProvider[] = [];
      try {
        const list = await apiJson<ListResponse<PublicProvider>>('/api/v1/auth/providers', {
          skipAuthRedirect: true,
        });
        items = list.items;
      } catch {
        // Providers are optional — the local form shows and still works.
      }

      window.clearTimeout(timeout);
      if (cancelled) return;
      if (timedOut) {
        // The local form is already showing after the timeout. A late
        // provider list still puts the organisation sign-in on top, but the
        // local form stays open so nothing collapses under the cursor.
        if (items.length > 0) {
          setShowLocal(true);
          setProviders(items);
          setCheckTimedOut(false);
        }
        return;
      }
      setProviders(items);
      setChecking(false);
    })();

    return () => {
      cancelled = true;
    };
  }, [retry]);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (pending) return;
    setError(null);
    setPending(true);

    try {
      await apiJson('/api/v1/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ identifier, password }),
        skipAuthRedirect: true,
      });
      // Session cookie is set by the response — enter the app, or hand the
      // freshly authenticated session back to whoever sent us here.
      window.location.assign(handoff ? handoffStartUrl(handoff.state) : returnTo || '/');
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError(t('portal.login.invalidCredentials'));
      } else if (err instanceof ApiError && err.status === 429) {
        setError(t('portal.login.tooManyAttempts'));
      } else if (err instanceof ApiError) {
        setError(err.detail);
      } else {
        setError(t('portal.login.serviceUnreachable'));
      }
      setPending(false);
    }
  }

  /** OIDC must be a full-page navigation so the IdP redirect chain works.
   * The handoff request rides along, so a person sent here by another
   * Weave app can sign in with ANY configured provider and still end up
   * back there — that is the whole point of routing every login through
   * this one page. */
  function loginWithProvider(slug: string) {
    const params = new URLSearchParams();
    if (handoff) {
      params.set('handoff', '1');
      if (handoff.state) params.set('handoff_state', handoff.state);
    } else if (returnTo) {
      // Already sanitised by safeReturnTo; the backend validates it again.
      params.set('return_to', returnTo);
    }
    const query = params.toString();
    window.location.assign(
      `${resolveApiBaseUrl()}/api/v1/auth/oidc/${encodeURIComponent(slug)}/authorize${query ? `?${query}` : ''}`,
    );
  }

  if (checking) return <AuthPageSpinner />;

  const deniedMessage = deniedBy
    ? providers.find((provider) => provider.slug === deniedBy)?.access_denied_message?.trim() || t('portal.login.accessDeniedDefault')
    : null;
  // Any enabled OIDC provider (Entra ID among them) is the primary sign-in:
  // the public provider list deliberately does not say which IdP is which.
  const ssoPrimary = providers.length > 0;
  const localVisible = !ssoPrimary || showLocal;

  return (
    <AuthShell
      title={t('portal.login.title')}
      subtitle={handoff ? t('portal.login.subtitleHandoff') : t('portal.login.subtitleDefault')}
    >
      {deniedMessage && (
        <p role="status" className="mb-4 whitespace-pre-line rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm leading-6 text-amber-900">
          {deniedMessage}
        </p>
      )}
      {checkTimedOut && (
        <div className="mb-4 space-y-2">
          <FormError message={t('portal.login.checkTimeout')} />
          <Button type="button" variant="outline" onClick={() => { setCheckTimedOut(false); setChecking(true); setRetry((value) => value + 1); }}>
            {t('portal.login.retryCheck')}
          </Button>
        </div>
      )}
      {ssoPrimary && (
        <div>
          <div className="flex flex-col gap-2">
            {providers.map((provider) => (
              <Button
                key={provider.slug}
                type="button"
                onClick={() => loginWithProvider(provider.slug)}
                className="w-full rounded-xl"
              >
                <ExternalLink className="h-4 w-4" aria-hidden="true" />
                {provider.display_name}
              </Button>
            ))}
          </div>
          <div className="my-6 h-px bg-slate-200" aria-hidden="true" />
          {!showLocal && (
            <Button
              type="button"
              variant="outline"
              aria-expanded={false}
              aria-controls="local-login-form"
              onClick={() => setShowLocal(true)}
              className="w-full rounded-xl"
            >
              {t('portal.login.localToggle')}
            </Button>
          )}
        </div>
      )}
      {localVisible && (
        <form id="local-login-form" onSubmit={onSubmit} className="flex flex-col gap-4">
          <AuthField
            id="identifier"
            label={t('portal.login.identifierLabel')}
            name="username"
            autoComplete="username"
            required
            // Mounts with the page when no provider is enabled, otherwise on
            // the "Lokal anmelden" click, so focus lands in the first field.
            autoFocus
            value={identifier}
            onChange={(e) => setIdentifier(e.target.value)}
          />
          <AuthField
            id="password"
            label={t('common.password')}
            name="password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />

          <FormError message={error} />

          <Button type="submit" disabled={pending} className="mt-1 w-full rounded-xl">
            {pending ? t('portal.login.signingIn') : t('portal.login.title')}
          </Button>
        </form>
      )}
    </AuthShell>
  );
}

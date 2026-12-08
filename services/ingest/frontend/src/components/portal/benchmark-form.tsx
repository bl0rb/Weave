'use client';

import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { apiJson } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { portalError } from '@/lib/portal';
import { BENCHMARK_PROFILE_COUNT, benchmarkProfiles } from '@/lib/portal-benchmark';
import type { PortalProfile, ProcessingProfile } from '@/lib/portal-profiles';
import { Button } from '@/components/ui/button';
import { ProfileChoices } from '@/components/ui/profile-choices';
import { useI18n } from '@/i18n/provider';
import { Notice, RequiredMark } from './shared';

/** The profile cards of 'Profile vergleichen': three distinct profiles, preselected. */
export function BenchmarkForm({ busy, onSubmit, onCancel }: {
  busy: boolean;
  onSubmit: (profileIds: string[]) => Promise<void>;
  onCancel?: () => void;
}) {
  const { t, locale } = useI18n();
  const advanced = Boolean(useAuth().user?.advanced_options_enabled);
  const [options, setOptions] = useState<PortalProfile[] | null>(null);
  const [selection, setSelection] = useState<string[]>([]);
  const [error, setError] = useState('');
  const load = useCallback(() => apiJson<{ profiles: ProcessingProfile[] }>('/api/v1/paddle/capabilities')
    .then(capabilities => {
      const result = benchmarkProfiles(capabilities.profiles, locale, { advanced });
      setOptions(result.options); setSelection(result.selection); setError('');
    })
    .catch(err => setError(portalError(err, locale))), [locale, advanced]);
  useEffect(() => { void load(); }, [load]);
  const complete = selection.length === BENCHMARK_PROFILE_COUNT;

  // Unchecking frees a slot; once three are checked the other cards are locked.
  function toggle(value: string) {
    setSelection(current => current.includes(value) ? current.filter(item => item !== value)
      : current.length < BENCHMARK_PROFILE_COUNT ? [...current, value] : current);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!busy && complete) void onSubmit(selection);
  }

  return <form className="portal-form portal-benchmark-form" aria-label={t('portal.benchmark.formAria')} onSubmit={submit}>
    <p>{t('portal.benchmark.intro')}</p>
    {error && <Notice error action={load}>{error}</Notice>}
    {!options && !error && <Notice>{t('portal.reprocess.loading')}</Notice>}
    {options && options.length < BENCHMARK_PROFILE_COUNT && <Notice>{t('portal.benchmark.notEnoughProfiles')}</Notice>}
    {options && options.length >= BENCHMARK_PROFILE_COUNT && <ProfileChoices multiple name="benchmark-profile" max={BENCHMARK_PROFILE_COUNT} disabled={busy}
      profiles={options} selected={selection} onToggle={toggle}
      label={<>{t('portal.benchmark.chooseLabel', { selected: selection.length, count: BENCHMARK_PROFILE_COUNT })}<RequiredMark /></>} />}
    <p className="portal-field-hint">{t('portal.benchmark.effectHint')}</p>
    <div className="portal-form-actions">
      <Button type="submit" disabled={busy || !complete}>{busy ? t('common.starting') : t('portal.benchmark.start')}</Button>
      {onCancel && <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{t('common.cancel')}</Button>}
    </div>
  </form>;
}

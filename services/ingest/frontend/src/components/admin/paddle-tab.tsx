'use client';

import { useEffect, useState } from 'react';

import { Button } from '@/components/ui/button';
import { ProfileChoices } from '@/components/ui/profile-choices';
import { apiJson } from '@/lib/api';
import { setCached } from '@/lib/data-cache';
import { useI18n } from '@/i18n/provider';
import type { PaddleCapabilities, PaddleSettings } from '@/components/dashboard/shared';
import {
  ErrorNotice,
  errorMessage,
  Field,
  inputClass,
  LoadingState,
  SectionCard,
} from '@/components/admin/admin-shared';

const SETTINGS_PATH = '/api/v1/paddle/settings';
const CAPABILITIES_PATH = '/api/v1/paddle/capabilities';

export function PaddleTab() {
  const { t } = useI18n();
  const [settings, setSettings] = useState<PaddleSettings | null>(null);
  const [capabilities, setCapabilities] = useState<PaddleCapabilities>({ profiles: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  // Initial load — mirrors useAdminList's mount effect (admin-shared.tsx):
  // the effect body's first statement must be the `await` itself (not a
  // synchronous setState) for react-hooks/set-state-in-effect.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [settingsData, capabilitiesData] = await Promise.all([
          apiJson<PaddleSettings>(SETTINGS_PATH),
          apiJson<PaddleCapabilities>(CAPABILITIES_PATH),
        ]);
        if (cancelled) return;
        setSettings(settingsData);
        setCapabilities(capabilitiesData);
        setError(null);
      } catch (err) {
        if (cancelled) return;
        setError(errorMessage(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function saveSettings() {
    if (!settings) return;
    setSaving(true);
    setSaveError(null);
    setSaveMessage(null);
    const requestedProfile = settings.default_profile;
    try {
      const payload = await apiJson<PaddleSettings>(SETTINGS_PATH, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(settings),
      });
      const nextSettings: PaddleSettings = {
        default_profile: payload.default_profile,
        timeout_seconds: payload.timeout_seconds,
      };
      setSettings(nextSettings);
      // The PUT response is already the authoritative value — push it into
      // the shared cache so any other mounted view (e.g. the processing
      // page's step 1, or Home) reflects the change immediately instead of
      // showing the pre-save value until its own TTL expires.
      setCached(SETTINGS_PATH, nextSettings);
      if (payload.default_profile !== requestedProfile) {
        setSaveMessage(
          t('admin.paddle.profileFallback', { requested: requestedProfile, saved: payload.default_profile }),
        );
      } else {
        setSaveMessage(t('admin.paddle.settingsSaved'));
      }
    } catch (err) {
      setSaveError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <SectionCard
      title={t('admin.paddle.title')}
      description={t('admin.paddle.description')}
    >
      <ErrorNotice message={error} />
      {loading || !settings ? (
        <LoadingState label={t('admin.paddle.loading')} />
      ) : (
        <div className="space-y-4">
          <ProfileChoices name="default-profile" profiles={capabilities.profiles} selected={[settings.default_profile]}
            onToggle={(value) => setSettings((prev) => (prev ? { ...prev, default_profile: value } : prev))}
            label={t('admin.paddle.defaultProfileLabel')} />
          <div className="grid gap-4 md:grid-cols-2">
            <Field label={t('admin.paddle.timeoutLabel')}>
              <input
                type="number"
                min={1}
                className={inputClass}
                value={settings.timeout_seconds}
                onChange={(event) =>
                  setSettings((prev) =>
                    prev ? { ...prev, timeout_seconds: Number(event.target.value) || 1 } : prev,
                  )
                }
              />
            </Field>
          </div>
          <div className="flex items-center gap-3">
            <Button size="sm" onClick={saveSettings} disabled={saving}>
              {saving ? t('admin.paddle.saving') : t('admin.paddle.saveSettings')}
            </Button>
            <span aria-live="polite">
              {saveMessage && <span className="text-sm text-slate-600">{saveMessage}</span>}
            </span>
            {saveError && (
              <span role="alert" className="text-sm text-red-600">
                {saveError}
              </span>
            )}
          </div>
        </div>
      )}
    </SectionCard>
  );
}

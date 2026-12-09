import { DEFAULT_LOCALE, type Locale } from '@/i18n/config';
import { translate } from '@/i18n/messages';

export type ProcessingProfile = { value: string; label: string; description: string; kind?: string };
/** 'advanced': a server profile outside the curated choices, listed only with
 * the user's "Enable advanced options" setting and shown with its server label. */
export type PortalProfile = ProcessingProfile & { kind: 'ocr' | 'vl' | 'advanced' };

// Keep the business-facing choices small, using only real server capabilities.
function presets(locale: Locale) {
  return [
    {
      value: 'ppocrv6_tiny_structurev3',
      label: translate(locale, 'portal.profiles.standard.label'),
      description: translate(locale, 'portal.profiles.standard.description'),
    },
    {
      value: 'ppocrv6_medium_structurev3',
      label: translate(locale, 'portal.profiles.thorough.label'),
      description: translate(locale, 'portal.profiles.thorough.description'),
    },
  ];
}

const isConfiguredVl = (profile: ProcessingProfile) => profile.kind === 'vl' && profile.value.startsWith('vl:');

/** The profiles a portal selector offers. `available` is /paddle/capabilities,
 * i.e. everything the server accepts from this user; `advanced` (the user's own
 * setting) adds the non-curated ones. Only visibility changes, not access. */
export function portalProfiles(available: ProcessingProfile[], locale: Locale = DEFAULT_LOCALE, { advanced = false }: { advanced?: boolean } = {}): PortalProfile[] {
  const curated = presets(locale);
  const local: PortalProfile[] = curated.filter(preset => available.some(profile => profile.value === preset.value))
    .map(preset => ({ ...preset, kind: 'ocr' }));
  const configured: PortalProfile[] = available.filter(isConfiguredVl)
    .map(profile => ({
      ...profile,
      kind: 'vl',
      label: profile.label.replace(/^VL:\s*/, ''),
      description: `${profile.description.replace(/ — vision-language connection$/, '')}${translate(locale, 'portal.profiles.vlDescriptionSuffix')}`,
    }));
  const extra: PortalProfile[] = advanced
    ? available.filter(profile => !isConfiguredVl(profile) && !curated.some(preset => preset.value === profile.value))
      .map(profile => ({ ...profile, kind: 'advanced' }))
    : [];
  return [...local, ...configured, ...extra];
}

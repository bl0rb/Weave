// Locale settings shared by the server layout and the client provider.

export const LOCALES = ['de', 'en'] as const;
export type Locale = (typeof LOCALES)[number];

/** An explicit locale, or 'auto' to follow the browser (no cookie/account choice stored). */
export type LocalePreference = Locale | 'auto';

export const DEFAULT_LOCALE: Locale = 'de';
// Own name, not the chat's 'weave_lang': cookies are scoped by
// host, not port, so a shared name let either app overwrite the other's
// value on one host. The old name is not read; browsers fall back to Auto
// once.
export const LOCALE_COOKIE = 'weave_ingest_lang';

/** BCP 47 tags for Intl date/number formatting. */
export const INTL_LOCALE: Record<Locale, string> = { de: 'de-DE', en: 'en-GB' };

export function isLocale(value: unknown): value is Locale {
  return typeof value === 'string' && (LOCALES as readonly string[]).includes(value);
}

/** The active UI locale for code outside React (no `useI18n()`): the
 * `<html lang>` the server layout renders and the provider updates on every
 * switch; `DEFAULT_LOCALE` on the server or for an unknown value. */
export function activeLocale(): Locale {
  if (typeof document === 'undefined') return DEFAULT_LOCALE;
  const lang = document.documentElement.lang.slice(0, 2).toLowerCase();
  return isLocale(lang) ? lang : DEFAULT_LOCALE;
}

/** Explicit cookie choice first, then the browser's Accept-Language, else German. */
export function resolveLocale(cookieValue?: string | null, acceptLanguage?: string | null): Locale {
  if (isLocale(cookieValue)) return cookieValue;
  const preferred = (acceptLanguage ?? '')
    .split(',')
    .map((part) => part.split(';')[0].trim().slice(0, 2).toLowerCase());
  return preferred.find(isLocale) ?? DEFAULT_LOCALE;
}

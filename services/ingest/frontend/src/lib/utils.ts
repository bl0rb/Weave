import { type ClassValue, clsx } from 'clsx';
import { twMerge } from 'tailwind-merge';

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** "mathias.werk@example.com" / "mathias_werk" -> "Mathias": long logins
 * don't fit the sidebar or the greeting, the first name does. A lone initial
 * ("m.werk@firma.de") is no name: the local part is kept as is ("m.werk"). */
export function firstName(username: string): string {
  const local = username.split('@')[0];
  const first = local.split(/[._\-\s]+/).find(Boolean) ?? username;
  if (first.length === 1 && local.length > 1) return local;
  return first.charAt(0).toLocaleUpperCase() + first.slice(1);
}

/** `value` if it is an absolute http(s) URL, else null: an origin or catalog
 * link from the server is only rendered as `<a href>` when it cannot run
 * script (javascript:, data:, vbscript:) or point somewhere relative. */
export function safeExternalUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const { protocol } = new URL(value);
    return protocol === 'http:' || protocol === 'https:' ? value : null;
  } catch {
    return null;
  }
}

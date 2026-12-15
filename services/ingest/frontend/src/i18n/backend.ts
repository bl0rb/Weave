// Texts the backends deliver ready-made: error details, stored titles and run
// messages. Most exist in one language only, so they are translated here for
// display instead of on the server -- that also covers rows already stored and
// keeps the API's texts stable for other clients.
//
// A text the catalog does not know is returned unchanged.

import { activeLocale, type Locale } from './config';
import { backendMessages } from './messages/backend';

type Rule = { pattern: RegExp; nested: boolean[]; names: string[]; target: string };
type Table = { exact: Map<string, string>; rules: Rule[] };

// Longer texts are document content, not messages.
const MAX_LENGTH = 4000;
const PLACEHOLDER = /\{(\d+)(\*?)\}/g;
const tables: Partial<Record<Locale, Table>> = {};

/** The catalog towards `locale`: every text of the other language, exact ones
 * first, then patterns from the most to the least specific. */
function tableFor(locale: Locale): Table {
  const known = tables[locale];
  if (known) return known;
  const exact = new Map<string, string>();
  const rules: (Rule & { literal: number })[] = [];
  for (const [de, en] of backendMessages) {
    const [source, target] = locale === 'de' ? [en, de] : [de, en];
    const names: string[] = [];
    const nested: boolean[] = [];
    let pattern = '';
    let last = 0;
    for (const match of source.matchAll(PLACEHOLDER)) {
      pattern += `${escape(source.slice(last, match.index))}(.+?)`;
      names.push(match[1]);
      nested.push(match[2] === '*');
      last = match.index + match[0].length;
    }
    if (!names.length) {
      if (!exact.has(source)) exact.set(source, target);
      continue;
    }
    pattern += escape(source.slice(last));
    rules.push({ pattern: new RegExp(`^${pattern}$`, 's'), names, nested, target, literal: source.replace(PLACEHOLDER, '').length });
  }
  rules.sort((a, b) => b.literal - a.literal);
  return (tables[locale] = { exact, rules });
}

function escape(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** A backend text in the UI language. `{1*}` in the catalog marks a value that
 * is itself a message (a cause, a list of parts) and is translated, too. */
export function backendText(text: string, locale: Locale = activeLocale()): string {
  if (!text || text.length > MAX_LENGTH) return text;
  const { exact, rules } = tableFor(locale);
  const direct = exact.get(text);
  if (direct !== undefined) return direct;
  for (const { pattern, names, nested, target } of rules) {
    const match = pattern.exec(text);
    if (!match) continue;
    return target.replace(PLACEHOLDER, (_, name: string) => {
      const index = names.indexOf(name);
      const value = match[index + 1];
      return nested[index] ? value.split(', ').map((part) => backendText(part, locale)).join(', ') : value;
    });
  }
  return text;
}

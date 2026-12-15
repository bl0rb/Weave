import type { Locale } from '@/i18n/config';

// Weave-Runtime writes its fixed replies, notes and progress lines in German.
// They are translated here for an English UI; generated answers and texts an
// admin configured never match and stay as they are.

const FIXED: Record<string, string> = {
  'Ich habe dazu keine belegten Informationen gefunden.': 'I found no documented information on this.',
  'Ich bin mir nicht sicher, worauf sich deine Frage bezieht. Meinst du eines dieser Dokumente?':
    'I am not sure what your question refers to. Do you mean one of these documents?',
  'Zu diesem Thema kann ich keine Auskunft geben.': 'I cannot provide information on this topic.',
  'Diese Art von Anfrage kann ich in dieser Version noch nicht bearbeiten (Dokumentverarbeitung, Aktionen und mehrstufige Anfragen sind für eine spätere Version vorgesehen). Bitte stelle mir stattdessen eine einfache Frage.':
    'I cannot handle this kind of request in this version yet (document processing, actions and multi-step requests are planned for a later version). Please ask me a simple question instead.',
  'Hallo! Für Fragen mit Datensuche oder für Aktionen nutze ich einen Automatisierungs-Workflow -- stell mir dazu gerne eine konkrete Frage oder Aufgabe.':
    'Hello! For questions that need a data search and for actions I use an automation workflow -- just give me a specific question or task.',
  'Deine Collections-Auswahl für diese Anfrage enthält keine Collection, auf die du bei diesem Bot Zugriff hast -- passe deine Auswahl an und versuche es erneut.':
    'Your selection for this request contains no knowledge space you can access with this bot -- adjust it and try again.',
  'Anfrage wird geplant': 'Planning the request',
  'Ergebnisse werden zusammengeführt': 'Combining the results',
  'Antwort wird formuliert': 'Writing the answer',
};

/** Fixed sentences with a name in them; the first three occur inside an answer. */
const PATTERNS: readonly (readonly [RegExp, string])[] = [
  [/Für den Bereich (.+?) liegen keine Ergebnisse vor; die Recherche war unvollständig\./g, 'There are no results for $1; the research was incomplete.'],
  [/Nicht durchsucht, weil kein LLM-Zugang freigegeben ist: (.+?)\. Besitzer können im Portal einen eigenen Zugang eintragen oder den globalen beantragen\./g,
    'Not searched because no LLM access is approved: $1. Owners can enter their own access in the portal or request the global one.'],
  [/Für diesen Bereich konnte keine Antwort erzeugt werden\./g, 'No answer could be generated for this space.'],
  [/^Deine Frage passt zu mehreren Dokumenten: (.+)\. Welches meinst du\?$/g, 'Your question matches several documents: $1. Which one do you mean?'],
  [/^(.+) wird durchsucht$/g, 'Searching $1'],
];

/** A text Weave-Runtime delivered, in the UI language. */
export function serverText(text: string, locale: Locale): string {
  if (locale === 'de') return text;
  const result = PATTERNS.reduce((value, [pattern, target]) => value.replace(pattern, target), text);
  const fixed = FIXED[result.trim()];
  if (fixed) return fixed;
  // A fixed reply followed by the note about spaces without LLM access.
  const note = result.indexOf(' Not searched because ');
  const reply = note > 0 ? FIXED[result.slice(0, note)] : undefined;
  return reply ? `${reply}${result.slice(note)}` : result;
}

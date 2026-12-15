/**
 * Markdown fixes for LLM answers, applied before/while ReactMarkdown parses
 * them (components/chat/message-bubble.tsx):
 *
 * - a single line break the model wrote is kept as a line break (address
 *   lines, "Schritt 1: … / Schritt 2: …") instead of collapsing into one line;
 * - an HTML `<br>` (common inside table cells) becomes a line break instead
 *   of being dropped -- raw HTML is otherwise not rendered at all;
 * - "•"-style bullets become Markdown list items.
 */

interface MdastNode {
  type: string;
  value?: string;
  children?: MdastNode[];
}

const BREAK: MdastNode = { type: 'break' };
const HTML_BREAK = /^<br\s*\/?>$/i;

function withBreaks(node: MdastNode) {
  if (!node.children) return;
  node.children = node.children.flatMap((child): MdastNode[] => {
    if (child.type === 'text' && child.value?.includes('\n')) {
      return child.value.split('\n').flatMap((part, index) => [
        ...(index > 0 ? [{ ...BREAK }] : []),
        ...(part ? [{ type: 'text', value: part }] : []),
      ]);
    }
    if (child.type === 'html' && HTML_BREAK.test((child.value ?? '').trim())) return [{ ...BREAK }];
    withBreaks(child);
    return [child];
  });
}

/** Remark plugin: soft line breaks and inline `<br>` become hard breaks. */
export function remarkChatBreaks() {
  return (tree: MdastNode) => withBreaks(tree);
}

// A line that is only a sources heading: "Quellen", "**Quellen:**", "### Sources" …
// Matched against the trimmed line. Every inner `\s*` is followed by a
// mandatory token, so no two whitespace quantifiers compete for the same run:
// the former chain of optional `\s*` groups backtracked polynomially on
// "Quellen" + a long run of spaces + one character and froze the tab.
const SOURCES_HEADING =
  /^(?:#{1,6}\s+)?(?:(?:\*\*|__)\s*)?(Quellen(?:angaben)?|Belege|Referenzen|Sources|References)(?:\s*:)?(?:\s*(?:\*\*|__))?(?:\s*:)?$/i;

export interface AnswerSourcesSplit {
  body: string;
  /** The heading as the model wrote it ("Quellen"), or null without a sources section. */
  sourcesLabel: string | null;
  sources: string;
}

// Ends a source list: an answer written in sections (`### <knowledge space>`)
// goes on after the list of one of them.
const SECTION_HEADING = /^#{1,3}\s+\S/;
// So does what Weave-Runtime adds below it (see server-texts.ts, both languages).
const RUNTIME_NOTICE =
  /^(?:Nicht berücksichtigt, weil eine Antwort höchstens|Not included because an answer has at most|Für diesen Bereich konnte keine Antwort|No answer could be generated for this space|Für den Bereich .+ liegen keine Ergebnisse vor|There are no results for .+; the research was incomplete)/;

/**
 * Splits a source list the model appended to its answer ("Quellen" heading
 * plus everything up to the next section) off the answer body, so the chat can
 * show it collapsed. Only the last such heading outside code fences counts,
 * and only when there is answer text before it and list text after it.
 */
export function splitAnswerSources(content: string): AnswerSourcesSplit {
  const lines = content.split('\n');
  let fenced = false;
  let headingIndex = -1;
  let endIndex = lines.length;
  let label: string | null = null;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (/^\s*(```|~~~)/.test(line)) fenced = !fenced;
    if (fenced) continue;
    const match = SOURCES_HEADING.exec(line.trim());
    if (match) {
      headingIndex = index;
      endIndex = lines.length;
      label = match[1];
    } else if (headingIndex >= 0 && endIndex === lines.length && (SECTION_HEADING.test(line) || RUNTIME_NOTICE.test(line))) {
      endIndex = index;
    }
  }
  if (headingIndex < 0 || label === null) return { body: content, sourcesLabel: null, sources: '' };
  const body = lines.slice(0, headingIndex).join('\n').trimEnd();
  const sources = lines.slice(headingIndex + 1, endIndex).join('\n').trim();
  if (!body || !sources) return { body: content, sourcesLabel: null, sources: '' };
  const rest = lines.slice(endIndex).join('\n').trimEnd();
  return { body: rest ? `${body}\n\n${rest}` : body, sourcesLabel: label, sources };
}

/** "• Punkt" (and ◦ ▪ ‣ ·) at the start of a line becomes "- Punkt", outside code fences. */
export function normalizeAnswerMarkdown(content: string): string {
  let fenced = false;
  return content
    .split('\n')
    .map((line) => {
      if (/^\s*(```|~~~)/.test(line)) fenced = !fenced;
      return fenced ? line : line.replace(/^(\s*)[•◦▪‣·]\s+/, '$1- ');
    })
    .join('\n');
}

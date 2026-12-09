'use client';

import { createContext, useContext, useMemo, useState, type CSSProperties, type HTMLAttributes, type ReactNode } from 'react';
import { ShieldAlert } from 'lucide-react';
import { CITATION_RE, citationNumbers, type AnswerSpace } from '@/lib/knowledge-spaces';
import { useI18n } from '@/i18n/provider';
import { canOpenPassage, usePassageDialog } from '@/components/chat/passage-dialog';
import type { Source } from '@/types/weave-api';

// --- shared hover state ------------------------------------------------------

/**
 * The sources (by their `[N]`) a reader points at, within one answer: one
 * for a marker or source card, all of a passage's markers for its text, all
 * of a knowledge space's citations for its legend entry.
 */
export interface CitationHighlight {
  messageId: string;
  refs: readonly number[];
}

interface CitationHighlightState {
  highlight: CitationHighlight | null;
  setHighlight: (highlight: CitationHighlight | null) => void;
  /** Knowledge-space display names by slug (GET /api/collections). */
  spaceNames: ReadonlyMap<string, string>;
}

const HighlightContext = createContext<CitationHighlightState | null>(null);
const NO_NAMES: ReadonlyMap<string, string> = new Map();

/**
 * Shares which source is hovered between an answer's text and its source
 * lists (inline cards and the right-hand panel). Nested providers defer to
 * the outermost one, so a bubble rendered on its own (tests) still works.
 */
export function CitationHighlightProvider({ spaceNames, children }: { spaceNames?: ReadonlyMap<string, string>; children: ReactNode }) {
  const parent = useContext(HighlightContext);
  const [highlight, setHighlight] = useState<CitationHighlight | null>(null);
  const value = useMemo(() => ({ highlight, setHighlight, spaceNames: spaceNames ?? NO_NAMES }), [highlight, spaceNames]);
  return <HighlightContext.Provider value={parent ?? value}>{children}</HighlightContext.Provider>;
}

export function useCitationHighlight(): CitationHighlightState {
  return useContext(HighlightContext) ?? { highlight: null, setHighlight: () => {}, spaceNames: NO_NAMES };
}

/** Hover/focus handlers that mark these sources' passages in their answer. */
export function highlightHandlers(
  state: CitationHighlightState,
  messageId: string | undefined,
  ref: number | readonly number[] | null | undefined
) {
  const refs = typeof ref === 'number' ? [ref] : (ref ?? []);
  if (!messageId || refs.length === 0) return {};
  const on = () => state.setHighlight({ messageId, refs });
  const off = () => state.setHighlight(null);
  return { onMouseEnter: on, onMouseLeave: off, onFocus: on, onBlur: off };
}

/** Whether any of these sources is pointed at in this answer. */
export function isHighlighted(
  state: CitationHighlightState,
  messageId: string | undefined,
  ref: number | readonly number[] | null | undefined
): boolean {
  if (!messageId || state.highlight?.messageId !== messageId) return false;
  const refs = typeof ref === 'number' ? [ref] : (ref ?? []);
  return refs.some((one) => state.highlight!.refs.includes(one));
}

/** `--space` for an element coloured by its knowledge space (globals.css). */
export function spaceStyle(color: number | undefined): CSSProperties | undefined {
  return color ? ({ '--space': `var(--space-${color})` } as CSSProperties) : undefined;
}

export function spaceName(state: CitationHighlightState, collection: string | null, fallback: string): string {
  return collection ? (state.spaceNames.get(collection) ?? collection) : fallback;
}

// --- answer text: [N] markers and the passages they back --------------------

interface HastNode {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
}

const INLINE_TAGS = new Set(['a', 'abbr', 'b', 'br', 'code', 'del', 'em', 'i', 'img', 'input', 'kbd', 'mark', 'q', 's', 'small', 'span', 'strong', 'sub', 'sup', 'u']);

const textNode = (value: string): HastNode => ({ type: 'text', value });
const markerNode = (ref: number): HastNode => ({ type: 'element', tagName: 'span', properties: { dataCiteRef: String(ref) }, children: [textNode(String(ref))] });

/** Splits a text node at its known `[N]` markers: text pieces and marker groups. */
function splitMarkers(value: string, refs: ReadonlySet<number>): Array<string | number[]> {
  const pieces: Array<string | number[]> = [];
  let last = 0;
  for (const match of value.matchAll(CITATION_RE)) {
    const known = citationNumbers(match[1]).filter((ref) => refs.has(ref));
    if (known.length === 0) continue;
    if (match.index > last) pieces.push(value.slice(last, match.index));
    pieces.push(known);
    last = match.index + match[0].length;
  }
  if (last < value.length) pieces.push(value.slice(last));
  return pieces;
}

/** A single known marker group in `value` and nothing else (but whitespace). */
function soleMarkers(value: string, refs: ReadonlySet<number>): number[] | null {
  const pieces = splitMarkers(value, refs).filter((piece) => typeof piece !== 'string' || piece.trim());
  return pieces.length === 1 && Array.isArray(pieces[0]) ? pieces[0] : null;
}

/**
 * The refs of a link that is really a citation: `[1](url)`, or `[1]` turned
 * into a link by a `[1]: url` definition the model added — remark drops the
 * brackets, so the link text is just "1" (or "Quelle 1", "[1]"). Never a
 * footnote (`[^1]`, numbered by GFM in its own order), an in-page anchor or
 * a mail/phone link.
 */
function linkMarkers(node: HastNode, refs: ReadonlySet<number>): number[] | null {
  if (node.type !== 'element' || node.tagName !== 'a' || node.children?.length !== 1 || node.children[0].type !== 'text') return null;
  const href = String(node.properties?.href ?? '');
  if (node.properties?.dataFootnoteRef !== undefined || /^(?:#|mailto:|tel:)/i.test(href)) return null;
  const text = (node.children[0].value ?? '').trim();
  return soleMarkers(text, refs) ?? soleMarkers(`[${text}]`, refs);
}

function markersOnly(node: HastNode, refs: ReadonlySet<number>) {
  if (!node.children || node.tagName === 'code' || node.tagName === 'pre') return;
  node.children = node.children.flatMap((child) => {
    if (child.type !== 'text') {
      const linked = linkMarkers(child, refs);
      if (linked) return linked.map(markerNode);
      markersOnly(child, refs);
      return [child];
    }
    return splitMarkers(child.value ?? '', refs).flatMap((piece) => (typeof piece === 'string' ? [textNode(piece)] : piece.map(markerNode)));
  });
}

/**
 * Splits an inline element at the known markers inside it: `**A [1] B**`
 * becomes `<strong>A</strong>`, marker group [1], `<strong>B</strong>`, so
 * the marker can end the passage its text belongs to. An element without a
 * known marker comes back unchanged.
 */
function splitInline(node: HastNode, refs: ReadonlySet<number>): Array<HastNode | number[]> {
  const linked = linkMarkers(node, refs);
  if (linked) return [linked];
  if (!node.children || node.tagName === 'code') return [node];
  const pieces: Array<HastNode | number[]> = [];
  let current: HastNode[] = [];
  let split = false;
  const close = () => {
    if (current.length) pieces.push({ ...node, properties: { ...node.properties }, children: current });
    current = [];
  };
  for (const child of node.children) {
    const parts: Array<HastNode | number[]> =
      child.type === 'text'
        ? splitMarkers(child.value ?? '', refs).map((piece) => (typeof piece === 'string' ? textNode(piece) : piece))
        : child.type === 'element' && INLINE_TAGS.has(child.tagName ?? '')
          ? splitInline(child, refs)
          : [child];
    for (const part of parts) {
      if (Array.isArray(part)) {
        split = true;
        close();
        pieces.push(part);
      } else current.push(part);
    }
  }
  if (!split) return [node];
  close();
  return pieces;
}

/**
 * Wraps each run of inline content that ends in a `[N]` marker into a
 * passage span carrying those refs (`data-cite-refs`), and the markers into
 * badges (`data-cite-ref`). A passage runs from the previous marker (or the
 * start of its block) to its marker; block elements are boundaries.
 */
function segment(parent: HastNode, refs: ReadonlySet<number>) {
  if (!parent.children) return;
  const out: HastNode[] = [];
  let run: HastNode[] = [];
  let lastPassage: HastNode | null = null;
  const hasContent = () => run.some((node) => node.type !== 'text' || (node.value ?? '').trim());
  const flush = (cited?: number[]) => {
    if (cited && hasContent()) {
      lastPassage = { type: 'element', tagName: 'span', properties: { dataCiteRefs: cited.join(' ') }, children: run };
      out.push(lastPassage);
    } else {
      // "[1][2]" or "[1] [2]": the second group backs the same passage.
      if (cited && lastPassage) {
        const properties = lastPassage.properties ?? {};
        properties.dataCiteRefs = `${String(properties.dataCiteRefs ?? '')} ${cited.join(' ')}`.trim();
      } else if (hasContent()) lastPassage = null;
      out.push(...run);
    }
    run = [];
  };
  for (const child of parent.children) {
    if (child.type === 'text') {
      for (const piece of splitMarkers(child.value ?? '', refs)) {
        if (typeof piece === 'string') run.push(textNode(piece));
        else {
          flush(piece);
          out.push(...piece.map(markerNode));
        }
      }
    } else if (child.type === 'element' && INLINE_TAGS.has(child.tagName ?? '')) {
      // A marker inside bold text or a link ends its passage like any other.
      for (const piece of splitInline(child, refs)) {
        if (Array.isArray(piece)) {
          flush(piece);
          out.push(...piece.map(markerNode));
        } else run.push(piece);
      }
    } else {
      flush();
      lastPassage = null;
      if (child.type === 'element' && child.tagName !== 'pre') segment(child, refs);
      out.push(child);
    }
  }
  flush();
  parent.children = out;
}

/**
 * Rehype plugin (after rehype-sanitize): marks the answer's known `[N]`
 * citations. `passages: false` marks the badges only — for a source list
 * the model wrote, where the text before a marker is a file name, not a
 * passage the source backs.
 */
export function rehypeCitations(options: { refs: ReadonlySet<number>; passages?: boolean }) {
  return (tree: HastNode) => {
    if (options.refs.size === 0) return;
    if (options.passages === false) markersOnly(tree, options.refs);
    else segment(tree, options.refs);
  };
}

interface AnswerCitations {
  messageId: string;
  /** Source by its `[N]`. */
  byRef: ReadonlyMap<number, Source>;
  /** Colour slot by `[N]`, only for an answer mixing knowledge spaces. */
  colorByRef: ReadonlyMap<number, number>;
  mixed: boolean;
  /** The bot's `show_sources`: when off, a marker does not name its document. */
  showSources: boolean;
}

export const AnswerCitationsContext = createContext<AnswerCitations | null>(null);

/** ReactMarkdown's `span`: renders the passages and markers `rehypeCitations` made. */
export function CitationSpan(props: HTMLAttributes<HTMLSpanElement> & { node?: unknown }) {
  const rest = { ...props };
  delete rest.node;
  const attributes = rest as Record<string, unknown>;
  const answer = useContext(AnswerCitationsContext);
  const state = useCitationHighlight();
  const openPassage = usePassageDialog();
  const { t } = useI18n();
  const passageRefs = typeof attributes['data-cite-refs'] === 'string' ? (attributes['data-cite-refs'] as string).split(' ').map(Number) : null;
  const markerRef = typeof attributes['data-cite-ref'] === 'string' ? Number(attributes['data-cite-ref']) : null;
  if (!answer || (!passageRefs && markerRef === null)) return <span {...rest} />;

  if (markerRef !== null) {
    const source = answer.byRef.get(markerRef);
    // „Textstelle öffnen“ from the marker itself — only when the bot shows
    // its sources (a hidden source must not be revealed this way).
    if (answer.showSources && openPassage && canOpenPassage(source)) {
      return (
        <button
          {...(rest as HTMLAttributes<HTMLButtonElement>)}
          type="button"
          className="cite-marker"
          data-active={isHighlighted(state, answer.messageId, markerRef)}
          style={spaceStyle(answer.colorByRef.get(markerRef))}
          title={source.original_filename ?? undefined}
          aria-label={t('chat.passage.openRef', { ref: markerRef })}
          onClick={() => openPassage(source)}
          {...highlightHandlers(state, answer.messageId, markerRef)}
        />
      );
    }
    return (
      <span
        {...rest}
        className="cite-marker"
        data-active={isHighlighted(state, answer.messageId, markerRef)}
        style={spaceStyle(answer.colorByRef.get(markerRef))}
        title={answer.showSources ? (source?.original_filename ?? undefined) : undefined}
        {...highlightHandlers(state, answer.messageId, markerRef)}
      />
    );
  }
  const refs = passageRefs ?? [];
  // Pointing at the text itself lights up its sources and their knowledge
  // spaces (AnswerSpacesFooter) — several, when its markers span spaces.
  // Hover only: a passage is no control, so it takes no focus.
  const { onMouseEnter, onMouseLeave } = highlightHandlers(state, answer.messageId, refs);
  return (
    <span
      {...rest}
      className="cite-passage"
      data-mixed={answer.mixed}
      data-active={isHighlighted(state, answer.messageId, refs)}
      style={spaceStyle(answer.colorByRef.get(refs[0]))}
      onMouseEnter={onMouseEnter}
      onMouseLeave={onMouseLeave}
    />
  );
}

// --- end of the answer: knowledge spaces and their notices -------------------

/**
 * Below the answer: the knowledge spaces it draws on — for an answer mixing
 * spaces with the colour of each — then the spaces' notices (e.g. "Nur
 * intern"), each with its space's colour when mixed. Shown even when the bot
 * hides its sources. A space lights up while the reader points at a passage,
 * marker or source card it backs; pointing at the space marks its passages.
 */
export function AnswerSpacesFooter({
  spaces,
  messageId,
  uncited = false,
}: {
  spaces: AnswerSpace[];
  messageId?: string;
  /** The answer cites none of its sources: their spaces are not what it
   * draws on, so they are not named (their notices still show). */
  uncited?: boolean;
}) {
  const { t } = useI18n();
  const state = useCitationHighlight();
  const mixed = spaces.length > 1;
  // A single space is named too, so pointing at the text has something to
  // light up — unless it is only the legacy "no collection" bucket.
  const listed = !uncited && (mixed || (spaces.length === 1 && spaces[0].collection !== null && spaces[0].refs.length > 0));
  const notices = new Map<string, AnswerSpace[]>();
  for (const space of spaces) {
    if (space.notice) notices.set(space.notice, [...(notices.get(space.notice) ?? []), space]);
  }
  if (!listed && notices.size === 0) return null;
  return (
    <div className="mt-3 flex flex-col gap-2">
      {listed ? (
        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-[var(--muted)]" data-testid="answer-spaces">
          <span className="mr-1 text-[11px] font-semibold uppercase tracking-wide">
            {t(mixed ? 'chat.messageBubble.spacesLabel' : 'chat.messageBubble.spaceLabel')}
          </span>
          {spaces.map((space) => (
            <span
              key={space.collection ?? ''}
              className="space-chip"
              data-active={isHighlighted(state, messageId, space.refs)}
              style={spaceStyle(mixed ? space.color : undefined)}
              {...highlightHandlers(state, messageId, space.refs)}
            >
              <span className="space-dot" aria-hidden="true" />
              {spaceName(state, space.collection, t('chat.sources.noCollection'))}
            </span>
          ))}
        </div>
      ) : null}
      {notices.size > 0 ? (
        <div
          role="note"
          aria-label={t('chat.messageBubble.noticeLabel')}
          data-testid="answer-notices"
          className="flex items-start gap-2 rounded-[var(--radius-control)] bg-[var(--warn-bg)] px-3 py-1.5 text-xs font-semibold text-[var(--warn)]"
        >
          <ShieldAlert className="mt-px h-3.5 w-3.5 flex-none" aria-hidden="true" />
          <span>
            {[...notices].map(([notice, noticeSpaces], index) => (
              <span key={notice}>
                {index > 0 ? ' · ' : null}
                {mixed
                  ? noticeSpaces.map((space) => (
                      <span key={space.collection ?? ''} className="space-dot mr-1 align-middle" style={spaceStyle(space.color)} aria-hidden="true" />
                    ))
                  : null}
                {notice}
              </span>
            ))}
          </span>
        </div>
      ) : null}
    </div>
  );
}

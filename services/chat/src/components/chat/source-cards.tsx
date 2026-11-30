'use client';

import { useState } from 'react';
import { ChevronDown, FileText } from 'lucide-react';
import type { Source } from '@/types/weave-api';
import { toProxiedImageUrl } from '@/lib/portal-artifact-url';
import { translateDefault } from '@/i18n/messages';
import type { MessageKey, MessageVars } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';
import { answerSpaces, spaceColor } from '@/lib/knowledge-spaces';
import { highlightHandlers, isHighlighted, spaceStyle, useCitationHighlight } from '@/components/chat/citations';
import { OpenPassageButton } from '@/components/chat/passage-dialog';

type Translator = (key: MessageKey, vars?: MessageVars) => string;

// Exported so sources-panel.tsx's own richer per-source layout can reuse
// the exact same formatting rather than re-deriving it — the right-hand
// sources panel and this component's inline collapsible list render the
// same underlying `Source` fields, just laid out differently.
//
// `t` is optional on all three: plain functions, not components, so they
// have no React context of their own — SourceCards/SourcesPanel pass
// their own `useI18n().t` through, and the German default is what this
// component's existing tests (which call SourceCards with no provider)
// assert.
export function formatPages(source: Source, t: Translator = translateDefault): string {
  if (source.page_start == null) return t('chat.sources.none');
  if (source.page_end == null || source.page_end === source.page_start) return t('chat.sources.page', { page: source.page_start });
  return t('chat.sources.pageRange', { start: source.page_start, end: source.page_end });
}

export function formatVersion(source: Source, t: Translator = translateDefault): string {
  return source.document_version != null ? `v${source.document_version}` : t('chat.sources.none');
}

/** Never omitted, even for `null` — see this component's own docstring for
 * why `null` (a pre-Collections legacy document) must read as an honest,
 * explicit "ohne Collection" rather than silently dropping the field. */
export function formatCollection(source: Source, t: Translator = translateDefault): string {
  return source.collection ?? t('chat.sources.noCollection');
}

/**
 * A rerank score (0..1, the cross-encoder's sigmoid output) reads
 * honestly as a percentage; an RRF rank-fusion score does not (~0.01–0.03,
 * not "1–3 %") — so this is shown only for `score_kind === 'rerank'`, and
 * `null` otherwise, including for an n8n source whose score semantics are
 * unknown (`score_kind` absent). See Source.score_kind's own docstring
 * (Weave-Runtime backend/app/schemas/chat.py).
 */
export function formatScore(source: Source, t: Translator = translateDefault): string | null {
  if (source.score_kind !== 'rerank' || typeof source.score !== 'number' || !Number.isFinite(source.score) || source.score < 0 || source.score > 1) {
    return null;
  }
  return t('chat.sources.score', { value: Math.round(source.score * 100) });
}

/**
 * Marks a knowledge-memory source (ADR-0009) so a reader can tell a
 * condensed summary or space overview apart from a quoted passage.
 * Renders nothing for an ordinary chunk source.
 */
export function MemoryBadge({ source }: { source: Source }) {
  const { t } = useI18n();
  if (source.memory_kind !== 'document' && source.memory_kind !== 'collection') return null;
  return (
    <span className="inline-flex items-center rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-semibold text-[var(--accent)]">
      {t(source.memory_kind === 'collection' ? 'chat.sources.memory.collection' : 'chat.sources.memory.document')}
    </span>
  );
}

const isWebLink = (value: string | null | undefined): value is string => typeof value === 'string' && /^https?:\/\//.test(value);

/** The exact page a source links to (http(s) only), with its link label, or `null`. */
export function getSourceLink(source: Source, t: Translator = translateDefault): { href: string; label: string } | null {
  const href = isWebLink(source.source_url) ? source.source_url : !source.source_kind && isWebLink(source.source) ? source.source : null;
  if (!href) return null;
  return { href, label: source.source_kind === 'confluence' || !source.source_kind ? t('chat.sources.openWikiPage') : t('chat.sources.openSource') };
}

/**
 * Where a source came from: the exact wiki page as a link, or who uploaded
 * the document and when. An API record without a human-facing link (no link
 * template on its source) shows when it was fetched instead of its raw
 * `source` (the connection name, not a reader-facing locator). Documents
 * released before provenance existed fall back to the raw `source` label (a
 * link if it is one).
 */
export function SourceOrigin({ source }: { source: Source }) {
  const { t, locale } = useI18n();
  const formatDate = (value: string | null | undefined) => value && !Number.isNaN(Date.parse(value))
    ? new Date(value).toLocaleDateString(locale === 'en' ? 'en-GB' : 'de-DE')
    : null;
  const date = formatDate(source.uploaded_at);
  const link = getSourceLink(source, t);
  if (link) {
    const fetched = formatDate(source.fetched_at);
    return <span>
      <a href={link.href} target="_blank" rel="noopener noreferrer" className="font-medium text-[var(--accent)] underline-offset-2 hover:underline">
        {link.label}
      </a>
      {fetched && <> · {t('chat.sources.fetchedOn', { date: fetched })}</>}
      {source.legal_status && <> · {t('chat.sources.legalStatus', { value: source.legal_status })}</>}
    </span>;
  }
  if (source.source_kind === 'mail') {
    return <span>{date ? t('chat.sources.mailOn', { date }) : t('chat.sources.mail')}</span>;
  }
  if (source.source_kind === 'api') {
    const fetched = formatDate(source.fetched_at);
    return <span>{fetched ? t('chat.sources.apiFetchedOn', { date: fetched }) : t('chat.sources.api')}</span>;
  }
  if (source.source_kind === 'upload') {
    const name = source.uploaded_by;
    return <span>{name && date ? t('chat.sources.uploadedByOn', { name, date })
      : name ? t('chat.sources.uploadedBy', { name })
        : date ? t('chat.sources.uploadedOn', { date }) : t('chat.sources.uploaded')}</span>;
  }
  return source.source ? <span>{t('chat.sourceCards.sourceLabel', { value: source.source })}</span> : null;
}

/**
 * Renders the chunks that actually backed one answer, clearly as evidence
 * cards — not folded into the answer's own running text — so a reader
 * always knows which parts of the reply are grounded in a document vs.
 * the model's own words.
 *
 * Shows each source's `collection` (Weave-Runtime's own `Source.collection`,
 * backend/app/schemas/chat.py, verified directly against that module, not
 * guessed) honestly, including the `null` case ("ohne Collection") rather
 * than omitting the field for those sources — see that field's own
 * docstring for why `null` is a legitimate, expected value (a
 * pre-Collections legacy document) and not a sign of missing data.
 */
export function SourceCards({ sources, messageId }: { sources: Source[]; /** Enables hover-to-highlight in its answer. */ messageId?: string }) {
  const { t } = useI18n();
  const highlight = useCitationHighlight();
  const [expanded, setExpanded] = useState(false);
  if (sources.length === 0) return null;
  // An answer mixing knowledge spaces colours each source by its space.
  const spaces = answerSpaces(sources);
  const mixed = spaces.length > 1;

  const images = Array.from(new Set(sources.flatMap((source) => source.images ?? [])));

  return (
    <div className="mt-3">
      {images.length > 0 ? (
        <div className="mb-2">
          <p className="mb-1 text-xs font-medium uppercase tracking-wide text-[var(--muted)]">
            {t('chat.sources.imagesLabel')}
          </p>
          <div className="flex flex-wrap gap-2">
            {images.map((image) => (
              // eslint-disable-next-line @next/next/no-img-element -- proxied, per-message remote image, not a static asset
              <img
                key={image}
                src={toProxiedImageUrl(image)}
                alt=""
                className="h-20 w-20 rounded-[var(--radius-control)] border border-[var(--line)] object-cover"
              />
            ))}
          </div>
        </div>
      ) : null}
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((current) => !current)}
        className="mb-1.5 flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-[var(--muted)] hover:text-[var(--ink)]"
      >
        <FileText className="h-3.5 w-3.5" aria-hidden="true" />
        {t('chat.sourceCards.toggle', { count: sources.length })}
        <ChevronDown className={`h-3.5 w-3.5 transition-transform ${expanded ? 'rotate-180' : ''}`} aria-hidden="true" />
      </button>
      {expanded ? <ul className="flex flex-col gap-1.5">
        {sources.map((source) => {
          const scoreText = formatScore(source, t);
          return (
            <li
              key={`${source.document_id}-${source.chunk_id}`}
              className="source-card rounded-[var(--radius-card)] border border-[var(--line)] bg-[var(--surface-2)] p-4 text-xs"
              style={mixed ? spaceStyle(spaceColor(spaces, source)) : undefined}
              data-mixed={mixed}
              data-active={isHighlighted(highlight, messageId, source.ref)}
              tabIndex={messageId && typeof source.ref === 'number' ? 0 : undefined}
              {...highlightHandlers(highlight, messageId, source.ref)}
            >
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                <span className="flex items-baseline gap-2 font-medium text-[var(--ink)]">
                  {typeof source.ref === 'number' ? <span className="source-ref">{source.ref}</span> : null}
                  {source.original_filename ?? t('chat.sources.documentFallback', { id: source.document_id })}
                  <MemoryBadge source={source} />
                </span>
                {source.memory_kind ? (
                  source.document_version != null ? <span className="text-[var(--muted)]">{formatVersion(source, t)}</span> : null
                ) : (
                  <span className="text-[var(--muted)]">
                    {formatPages(source, t)} · {formatVersion(source, t)}
                    {scoreText ? ` · ${scoreText}` : ''}
                  </span>
                )}
              </div>
              <div className="mt-0.5 flex flex-wrap gap-x-3 text-[var(--muted)]">
                <SourceOrigin source={source} />
                <span>{t('chat.sources.collectionLabel', { collection: formatCollection(source, t) })}</span>
                <OpenPassageButton source={source} />
              </div>
            </li>
          );
        })}
      </ul> : null}
    </div>
  );
}

'use client';

import { useEffect, useState, type KeyboardEvent } from 'react';
import { Tags, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { setDocumentTags, type DocumentTags } from '@/lib/document-freshness';
import { loadCollectionTags, normalizeTags, portalError, TAG_MAX_LENGTH } from '@/lib/portal';
import { useI18n } from '@/i18n/provider';
import { Notice } from './shared';

const sameTags = (a: string[], b: string[]) => a.length === b.length && a.every(tag => b.includes(tag));
const withTyped = (tags: string[], text: string, suggestions: string[]) => [
  ...tags, ...(suggestions.includes(text) ? [text] : normalizeTags([text])).filter(tag => !tags.some(other => other.toLowerCase() === tag.toLowerCase())),
];

/**
 * The tags of a document, part of DocumentReviewPanel: shared by all its
 * versions and searchable once released. Everybody who sees the document
 * reads them; `can_edit` (whoever may edit the document, decided by the
 * backend) may add and remove them (PUT /api/v1/portal/documents/{id}/tags).
 * Suggestions come from the tags already used in the space, when its id is
 * known; without them the field takes free text.
 */
export function DocumentTagsSection({ jobId, value: initialValue, readOnly = false, collectionId, superseded, onSuperseded, onSaved }: {
  jobId: string;
  value: DocumentTags;
  readOnly?: boolean;
  /** The document's space, for suggestions (GET /api/v1/portal/collections/{id}/tags). */
  collectionId?: string | null;
  /** A newer version has been released: the tags are kept there (the writer answers 409). */
  superseded: boolean;
  onSuperseded: () => void;
  /** The tags are part of the document's snapshot (canonical_snapshot): its markdown and hash changed. */
  onSaved?: () => void;
}) {
  const { t, locale } = useI18n();
  const [value, setValue] = useState(initialValue);
  const [draft, setDraft] = useState(initialValue.tags);
  const [input, setInput] = useState('');
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const editable = value.can_edit && !superseded && !readOnly;
  // What a save sends: the chips plus text typed but not yet added.
  const pending = withTyped(draft, input, suggestions);

  // Optional extra: an older backend or a failed request leaves the field without suggestions.
  useEffect(() => {
    if (!editable || !collectionId) return;
    const controller = new AbortController();
    loadCollectionTags(collectionId, controller.signal)
      .then(items => { if (!controller.signal.aborted) setSuggestions(items.map(item => item.name)); })
      .catch(() => undefined);
    return () => controller.abort();
  }, [editable, collectionId]);

  function add(text: string) {
    if (normalizeTags([text]).length) { setDraft(current => withTyped(current, text, suggestions)); setSaved(false); }
  }

  function change(text: string) {
    if (text.includes(',') && suggestions.includes(text)) { add(text); setInput(''); return; }
    // A comma completes the tags before it; the rest stays in the field.
    const cut = text.lastIndexOf(',');
    if (cut >= 0) { add(text.slice(0, cut)); setInput(text.slice(cut + 1).trimStart()); } else setInput(text);
  }

  function keyDown(event: KeyboardEvent<HTMLInputElement>) {
    // Enter while an input method is still composing confirms the composition, not the tag.
    if (event.key !== 'Enter' || event.nativeEvent.isComposing) return;
    event.preventDefault();
    add(input); setInput('');
  }

  function remove(tag: string) {
    setDraft(current => current.filter(other => other !== tag)); setSaved(false);
  }

  async function save() {
    setSaving(true); setError(''); setSaved(false);
    try {
      const updated = await setDocumentTags(jobId, pending);
      setValue(updated);
      setDraft(updated.tags);
      setInput('');
      setSaved(true);
      onSaved?.();
    } catch (err) {
      // The only 409 of this writer: a newer version has been released meanwhile.
      if (err instanceof ApiError && err.status === 409) onSuperseded();
      else setError(portalError(err, locale));
    } finally {
      setSaving(false);
    }
  }

  const shown = editable ? draft : value.tags;
  const datalistId = `tags-suggestions-${jobId}`;
  return <section className="portal-freshness" aria-labelledby={`tags-${jobId}`}>
    <h3 id={`tags-${jobId}`}><Tags size={17} aria-hidden="true" />{t('portal.tags.heading')}</h3>
    {shown.length
      ? <ul className="flex flex-wrap gap-2" aria-label={t('portal.tags.listLabel')}>{shown.map(tag => <li key={tag} className="portal-chip bg-[var(--line)]">
        {tag}
        {editable && <button type="button" disabled={saving} aria-label={t('portal.tags.remove', { name: tag })} onClick={() => remove(tag)}><X aria-hidden="true" /></button>}
      </li>)}</ul>
      : <p className="text-sm text-[var(--muted)]">{t('portal.tags.none')}</p>}
    {error && <Notice error>{error}</Notice>}
    {saved && <Notice>{t('portal.tags.savedNotice')}</Notice>}
    {editable && <div className="portal-freshness-actions">
      <label className="block text-sm font-medium">{t('portal.tags.addLabel')}<input value={input} disabled={saving} list={suggestions.length ? datalistId : undefined}
        aria-describedby={`tags-hint-${jobId}`} placeholder={t('portal.tags.addPlaceholder')} onChange={event => change(event.target.value)} onKeyDown={keyDown} /></label>
      {suggestions.length > 0 && <datalist id={datalistId}>{suggestions.filter(tag => !draft.includes(tag)).map(tag => <option key={tag} value={tag} />)}</datalist>}
      <p id={`tags-hint-${jobId}`} className="portal-field-hint">{t('portal.tags.hint', { max: TAG_MAX_LENGTH })}</p>
      <div><Button variant="outline" size="sm" disabled={saving || sameTags(pending, value.tags)} onClick={() => void save()}>{saving ? t('portal.tags.saving') : t('portal.tags.save')}</Button></div>
    </div>}
  </section>;
}

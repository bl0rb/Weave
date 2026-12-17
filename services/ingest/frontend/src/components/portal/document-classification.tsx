'use client';

import { useState } from 'react';
import { Megaphone } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { CLASSIFICATIONS, setDocumentClassification, type Classification, type DocumentClassification } from '@/lib/document-freshness';
import { portalError } from '@/lib/portal';
import { useI18n } from '@/i18n/provider';
import { Notice } from './shared';

/**
 * Who this document may be told to, part of DocumentReviewPanel: the space's
 * value or the document's own exception. Everybody who sees the document
 * reads it; `can_edit` (space owners and admins, decided by the backend) may
 * change it (PUT /api/v1/portal/documents/{id}/classification).
 */
export function DocumentClassificationSection({ jobId, value: initialValue, superseded, onSuperseded }: {
  jobId: string;
  value: DocumentClassification;
  /** A newer version has been released: the exception is kept there (the writer answers 409). */
  superseded: boolean;
  onSuperseded: () => void;
}) {
  const { t, locale } = useI18n();
  const [value, setValue] = useState(initialValue);
  // '' = inherit from the space.
  const [choice, setChoice] = useState<Classification | ''>(initialValue.classification ?? '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const label = (classification: Classification) => t(`portal.classification.value.${classification}`);

  async function save() {
    setSaving(true); setError(''); setSaved(false);
    try {
      const updated = await setDocumentClassification(jobId, choice || null);
      setValue(updated);
      setChoice(updated.classification ?? '');
      setSaved(true);
    } catch (err) {
      // The only 409 of this writer: a newer version has been released meanwhile.
      if (err instanceof ApiError && err.status === 409) onSuperseded();
      else setError(portalError(err, locale));
    } finally {
      setSaving(false);
    }
  }

  return <section className="portal-freshness" aria-labelledby={`classification-${jobId}`}>
    <h3 id={`classification-${jobId}`}><Megaphone size={17} aria-hidden="true" />{t('portal.classification.heading')}</h3>
    <dl>
      <dt>{t('portal.classification.currentLabel')}</dt>
      <dd>{label(value.classification ?? value.space_classification)}<span className="block text-[13px] text-[var(--muted)]">{value.classification ? t('portal.classification.ownValue') : t('portal.classification.fromSpace')}</span></dd>
    </dl>
    {error && <Notice error>{error}</Notice>}
    {saved && <Notice>{t('portal.classification.savedNotice')}</Notice>}
    {value.can_edit && !superseded && <div className="portal-freshness-actions">
      <label className="block text-sm font-medium">{t('portal.classification.documentLabel')}<select value={choice} disabled={saving} aria-describedby={`classification-hint-${jobId}`} onChange={event => { setChoice(event.target.value as Classification | ''); setSaved(false); }}>
        <option value="">{t('portal.classification.inherit', { value: label(value.space_classification) })}</option>
        {CLASSIFICATIONS.map(option => <option key={option} value={option}>{label(option)}</option>)}
      </select></label>
      <p id={`classification-hint-${jobId}`} className="portal-field-hint">{t('portal.classification.documentHint')}</p>
      <div><Button variant="outline" size="sm" disabled={saving || choice === (value.classification ?? '')} onClick={() => void save()}>{saving ? t('portal.classification.saving') : t('portal.classification.save')}</Button></div>
    </div>}
  </section>;
}

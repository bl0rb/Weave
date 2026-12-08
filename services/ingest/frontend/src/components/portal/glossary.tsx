'use client';

import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import Link from 'next/link';
import { Check, ListChecks, Pencil, Plus, Trash2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { apiSend, ConfirmDialog, Modal, inputClass } from '@/components/admin/admin-shared';
import { ApiError } from '@/lib/api';
import {
  loadGlossary, loadSpaceGlossary, reviewGlossaryEntry, saveGlossaryEntry, saveSpaceGlossary,
  type GlossaryEntry, type GlossaryEntryInput, type GlossaryStatus, type SpaceGlossaryResponse,
} from '@/lib/glossary';
import { portalError } from '@/lib/portal';
import type { MessageKey } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';
import { EmptyState, Notice, RequiredMark } from './shared';

function matches(entry: { term: string; meaning: string; note?: string }, needle: string): boolean {
  return !needle || `${entry.term} ${entry.meaning} ${entry.note ?? ''}`.toLocaleLowerCase('de').includes(needle);
}

function StatusChip({ status }: { status: GlossaryStatus }) {
  const { t } = useI18n();
  return <span className="portal-chip">{t(`portal.glossary.status.${status}` as MessageKey)}</span>;
}

/**
 * Quellenkatalog › Glossar: the installation-wide list of internal
 * abbreviations. Everyone looks up approved entries and proposes new ones
 * (their own proposals show their status); admins review the proposals and
 * maintain the entries. Knowledge spaces pick entries in SpaceGlossary.
 */
export function CatalogGlossary() {
  const { t, locale } = useI18n();
  const [entries, setEntries] = useState<GlossaryEntry[] | null>(null);
  const [canReview, setCanReview] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [search, setSearch] = useState('');
  const [editing, setEditing] = useState<GlossaryEntry | 'new' | null>(null);
  const [rejecting, setRejecting] = useState<GlossaryEntry | null>(null);
  const [deleting, setDeleting] = useState<GlossaryEntry | null>(null);
  const load = useCallback(() => loadGlossary()
    .then(data => { setEntries(data.items); setCanReview(data.can_review); setError(''); })
    .catch(err => setError(portalError(err, locale))), [locale]);
  useEffect(() => { void load(); }, [load]);
  const needle = search.trim().toLocaleLowerCase('de');
  const approved = useMemo(() => entries?.filter(entry => entry.status === 'approved') ?? [], [entries]);
  const visible = useMemo(() => approved.filter(entry => matches(entry, needle)), [approved, needle]);
  const queue = useMemo(() => canReview ? entries?.filter(entry => entry.status === 'proposed') ?? [] : [], [entries, canReview]);
  const rejected = useMemo(() => canReview ? entries?.filter(entry => entry.status === 'rejected') ?? [] : [], [entries, canReview]);
  const ownOpen = useMemo(() => canReview ? [] : entries?.filter(entry => entry.own && entry.status !== 'approved') ?? [], [entries, canReview]);
  async function approve(entry: GlossaryEntry) {
    setNotice(''); setError('');
    try {
      await reviewGlossaryEntry(entry.id, 'approve');
      setNotice(t('portal.glossary.approvedNotice'));
      await load();
    } catch (err) { setError(portalError(err, locale)); }
  }
  const startEdit = (entry: GlossaryEntry | 'new') => { setEditing(entry); setNotice(''); };
  const manageButtons = (entry: GlossaryEntry) => <>
    <Button variant="ghost" size="sm" onClick={() => startEdit(entry)} aria-label={t('portal.glossary.editAria', { term: entry.term })}><Pencil size={14} aria-hidden="true" />{t('portal.glossary.edit')}</Button>
    <Button variant="ghost" size="sm" onClick={() => { setDeleting(entry); setNotice(''); }} aria-label={t('portal.glossary.deleteAria', { term: entry.term })}><Trash2 size={14} aria-hidden="true" />{t('portal.glossary.delete')}</Button>
  </>;
  return <section id="glossar" className="portal-panel mt-8" aria-labelledby="catalog-glossary-title">
    <header className="portal-section-heading">
      <div>
        <h2 id="catalog-glossary-title">{t('portal.glossary.title')}</h2>
        <p className="mt-1 text-sm text-[var(--muted)]">{t('portal.glossary.description')} {!canReview && t('portal.glossary.reviewHint')}</p>
      </div>
      <Button size="sm" onClick={() => startEdit('new')}><Plus size={15} aria-hidden="true" />{canReview ? t('portal.glossary.add') : t('portal.glossary.propose')}</Button>
    </header>
    <div className="grid gap-5 px-5 py-5">
      {notice && <Notice>{notice}</Notice>}
      {error && <Notice error action={load}>{error}</Notice>}
      {canReview && entries !== null && <div>
        <h3 className="text-sm font-semibold text-[var(--ink-2)]">{t('portal.glossary.queueTitle')}</h3>
        {queue.length ? <ul className="mt-2 grid gap-3" aria-label={t('portal.glossary.queueTitle')}>{queue.map(entry => <li key={entry.id} className="grid gap-1 rounded-lg border border-[var(--line)] p-3 text-sm">
          <p><strong>{entry.term}</strong> – {entry.meaning}</p>
          {entry.note && <p className="text-xs text-[var(--muted)]">{entry.note}</p>}
          {entry.proposed_by_name && <p className="text-xs text-[var(--muted)]">{t('portal.glossary.proposedBy', { name: entry.proposed_by_name })}</p>}
          <div className="flex flex-wrap gap-2">
            <Button size="sm" onClick={() => void approve(entry)} aria-label={t('portal.glossary.approveAria', { term: entry.term })}><Check size={14} aria-hidden="true" />{t('portal.glossary.approve')}</Button>
            <Button variant="outline" size="sm" onClick={() => { setRejecting(entry); setNotice(''); }} aria-label={t('portal.glossary.rejectAria', { term: entry.term })}><X size={14} aria-hidden="true" />{t('portal.glossary.reject')}</Button>
            {manageButtons(entry)}
          </div>
        </li>)}</ul> : <p className="mt-2 text-sm text-[var(--muted)]">{t('portal.glossary.queueEmpty')}</p>}
      </div>}
      {rejected.length > 0 && <details>
        <summary className="cursor-pointer text-sm font-semibold text-[var(--ink-2)]">{t('portal.glossary.rejectedTitle', { count: rejected.length })}</summary>
        <ul className="mt-2 grid gap-3" aria-label={t('portal.glossary.rejectedListLabel')}>{rejected.map(entry => <li key={entry.id} className="grid gap-1 rounded-lg border border-[var(--line)] p-3 text-sm">
          <p><strong>{entry.term}</strong> – {entry.meaning}</p>
          {entry.proposed_by_name && <p className="text-xs text-[var(--muted)]">{t('portal.glossary.proposedBy', { name: entry.proposed_by_name })}</p>}
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="sm" onClick={() => void approve(entry)} aria-label={t('portal.glossary.approveAria', { term: entry.term })}><Check size={14} aria-hidden="true" />{t('portal.glossary.approve')}</Button>
            {manageButtons(entry)}
          </div>
        </li>)}</ul>
      </details>}
      {ownOpen.length > 0 && <div>
        <h3 className="text-sm font-semibold text-[var(--ink-2)]">{t('portal.glossary.ownTitle')}</h3>
        <ul className="mt-2 grid gap-2 text-sm" aria-label={t('portal.glossary.ownTitle')}>{ownOpen.map(entry => <li key={entry.id} className="flex flex-wrap items-center gap-2">
          <StatusChip status={entry.status} /><span><strong>{entry.term}</strong> – {entry.meaning}</span>
        </li>)}</ul>
      </div>}
      {entries === null && !error ? <Notice>{t('portal.glossary.loading')}</Notice> : approved.length ? <>
        <label className="portal-search">{t('portal.glossary.searchLabel')}<input type="search" value={search} onChange={event => setSearch(event.target.value)} placeholder={t('portal.glossary.searchPlaceholder')} /></label>
        {visible.length ? <dl className="grid gap-3 text-sm">{visible.map(entry => <div key={entry.id} className="grid gap-1 border-b border-[var(--line)] pb-3 last:border-b-0">
          <dt className="font-semibold">{entry.term}</dt>
          <dd>{entry.meaning}{entry.note && <span className="block text-xs text-[var(--muted)]">{entry.note}</span>}</dd>
          {canReview && <dd className="flex flex-wrap gap-2">{manageButtons(entry)}</dd>}
        </div>)}</dl> : <p className="text-sm text-[var(--muted)]">{t('portal.glossary.noMatch')}</p>}
      </> : !error && <EmptyState title={t('portal.glossary.emptyTitle')}>{t('portal.glossary.emptyBody')}</EmptyState>}
    </div>
    {editing && <GlossaryEntryEditor entry={editing === 'new' ? null : editing} approve={canReview} onClose={() => setEditing(null)} onSaved={async message => { setEditing(null); setNotice(message); await load(); }} />}
    {rejecting && <ConfirmDialog title={t('portal.glossary.rejectDialogTitle')} confirmLabel={t('portal.glossary.rejectConfirm')}
      body={<p><strong className="text-slate-950">{rejecting.term}</strong> – {t('portal.glossary.rejectDialogBody')}</p>}
      onClose={() => setRejecting(null)}
      onConfirm={async () => { await reviewGlossaryEntry(rejecting.id, 'reject'); setRejecting(null); setNotice(t('portal.glossary.rejectedNotice')); await load(); }} />}
    {deleting && <ConfirmDialog title={t('portal.glossary.deleteDialogTitle')} confirmLabel={t('portal.glossary.deleteConfirm')}
      body={<p><strong className="text-slate-950">{deleting.term}</strong> – {t('portal.glossary.deleteDialogBody')}</p>}
      onClose={() => setDeleting(null)}
      onConfirm={async () => { await apiSend(`/api/v1/glossary/${encodeURIComponent(deleting.id)}`, { method: 'DELETE' }); setDeleting(null); setNotice(t('portal.glossary.deletedNotice')); await load(); }} />}
  </section>;
}

function GlossaryEntryEditor({ entry, approve, onClose, onSaved }: {
  entry: GlossaryEntry | null;
  /** Admins add entries approved right away instead of proposing them. */
  approve: boolean;
  onClose: () => void;
  onSaved: (message: string) => Promise<void>;
}) {
  const { t, locale } = useI18n();
  const [form, setForm] = useState<GlossaryEntryInput>({ term: entry?.term ?? '', meaning: entry?.meaning ?? '', note: entry?.note ?? '' });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const set = (key: keyof GlossaryEntryInput, value: string) => setForm(current => ({ ...current, [key]: value }));
  const valid = Boolean(form.term.trim() && form.meaning.trim());
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!valid) return;
    setSaving(true); setError('');
    try {
      if (entry) await saveGlossaryEntry(form, entry.id);
      else await saveGlossaryEntry({ ...form, approve });
      await onSaved(entry || approve ? t('portal.glossary.savedNotice') : t('portal.glossary.proposedNotice'));
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409 ? t('portal.glossary.duplicate') : portalError(err, locale));
      setSaving(false);
    }
  }
  const title = entry ? t('portal.glossary.form.editTitle') : approve ? t('portal.glossary.form.addTitle') : t('portal.glossary.form.proposeTitle');
  return <Modal title={title} onClose={onClose}>
    {error && <Notice error>{error}</Notice>}
    <form className="space-y-4" onSubmit={save}>
      <label className="block text-sm font-medium text-slate-700">{t('portal.glossary.form.term')}<RequiredMark /><input autoFocus required maxLength={64} className={inputClass} value={form.term} onChange={event => set('term', event.target.value)} placeholder="KV" /></label>
      <label className="block text-sm font-medium text-slate-700">{t('portal.glossary.form.meaning')}<RequiredMark /><textarea required rows={2} maxLength={300} className={inputClass} value={form.meaning} onChange={event => set('meaning', event.target.value)} /></label>
      <label className="block text-sm font-medium text-slate-700">{t('portal.glossary.form.note')}<textarea rows={2} maxLength={4000} className={inputClass} value={form.note} onChange={event => set('note', event.target.value)} /></label>
      {entry && <p className="portal-field-hint">{t('portal.glossary.form.editHint')}</p>}
      <div className="flex flex-wrap justify-end gap-2"><Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button><Button type="submit" disabled={saving || !valid}>{saving ? t('portal.glossary.form.saving') : entry || approve ? t('common.save') : t('portal.glossary.form.submitProposal')}</Button></div>
    </form>
  </Modal>;
}

/**
 * The glossary section of a knowledge space: the entries its bot takes into
 * account, with the space's own meaning where set. Everyone who can see the
 * space reads it; owners (can_edit) choose the entries.
 */
export function SpaceGlossary({ collectionId }: { collectionId: string }) {
  const { t, locale } = useI18n();
  const [glossary, setGlossary] = useState<SpaceGlossaryResponse | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [selecting, setSelecting] = useState(false);
  const load = useCallback(() => loadSpaceGlossary(collectionId)
    .then(data => { setGlossary(data); setError(''); })
    .catch(err => setError(portalError(err, locale))), [collectionId, locale]);
  useEffect(() => { void load(); }, [load]);
  return <section className="portal-panel" aria-labelledby="space-glossary-title">
    <header className="portal-section-heading">
      <h2 id="space-glossary-title">{t('portal.spaces.glossaryTitle')}</h2>
      {glossary?.can_edit && <Button variant="outline" size="sm" onClick={() => { setSelecting(true); setNotice(''); }}><ListChecks size={15} aria-hidden="true" />{t('portal.spaces.glossarySelect')}</Button>}
    </header>
    <div className="grid gap-3 px-5 pb-5 pt-4 text-sm">
      {notice && <Notice>{notice}</Notice>}
      {error && <Notice error action={load}>{error}</Notice>}
      <p className="text-xs text-[var(--muted)]">{t('portal.spaces.glossaryHint')} <Link className="portal-inline-link text-xs" href="/knowledge/catalog#glossar">{t('portal.spaces.glossaryCatalogLink')}</Link></p>
      {glossary === null && !error ? <p className="text-[var(--muted)]">{t('portal.spaces.glossaryLoading')}</p>
        : glossary?.items.length ? <dl className="grid gap-3">{glossary.items.map(item => <div key={item.entry_id} className="grid gap-1">
          <dt className="flex flex-wrap items-center gap-2 font-semibold">{item.term}<span className="portal-chip">{item.override_meaning ? t('portal.spaces.glossaryOwn') : t('portal.spaces.glossaryCustomer')}</span></dt>
          <dd>{item.effective_meaning}</dd>
          {item.override_meaning && <dd className="text-xs text-[var(--muted)]">{t('portal.spaces.glossaryCatalogMeaning', { meaning: item.meaning })}</dd>}
        </div>)}</dl>
        : !error && <p className="text-[var(--muted)]">{t('portal.spaces.glossaryEmpty')}</p>}
    </div>
    {selecting && glossary && <SpaceGlossaryEditor collectionId={collectionId} current={glossary} onClose={() => setSelecting(false)} onSaved={updated => {
      setGlossary(updated);
      setSelecting(false);
      setNotice(t('portal.spaces.glossarySavedNotice'));
    }} />}
  </section>;
}

function SpaceGlossaryEditor({ collectionId, current, onClose, onSaved }: {
  collectionId: string;
  current: SpaceGlossaryResponse;
  onClose: () => void;
  onSaved: (updated: SpaceGlossaryResponse) => void;
}) {
  const { t, locale } = useI18n();
  const [catalog, setCatalog] = useState<GlossaryEntry[] | null>(null);
  // entry id -> override text ('' = the customer-wide meaning applies).
  const [selected, setSelected] = useState<Map<string, string>>(() => new Map(current.items.map(item => [item.entry_id, item.override_meaning ?? ''])));
  const [search, setSearch] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    loadGlossary({ status: 'approved' }, controller.signal)
      .then(data => setCatalog(data.items.filter(entry => entry.status === 'approved')))
      .catch(err => { if (!controller.signal.aborted) setError(portalError(err, locale)); });
    return () => controller.abort();
  }, [locale]);
  const needle = search.trim().toLocaleLowerCase('de');
  const toggle = (id: string, on: boolean) => setSelected(previous => {
    const next = new Map(previous);
    if (on) next.set(id, next.get(id) ?? ''); else next.delete(id);
    return next;
  });
  const setOverride = (id: string, value: string) => setSelected(previous => new Map(previous).set(id, value));
  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true); setError('');
    try {
      const items = [...selected].map(([entry_id, override]) => ({ entry_id, override_meaning: override.trim() || null }));
      onSaved(await saveSpaceGlossary(collectionId, items));
    } catch (err) { setError(portalError(err, locale)); setSaving(false); }
  }
  return <Modal title={t('portal.spaces.glossaryDialogTitle')} onClose={onClose} size="lg">
    {error && <Notice error>{error}</Notice>}
    <form className="space-y-4" onSubmit={save}>
      <p className="portal-field-hint">{t('portal.spaces.glossaryDialogHint')}</p>
      {catalog === null && !error ? <p className="text-sm text-[var(--muted)]">{t('portal.spaces.glossaryLoading')}</p> : catalog?.length ? <>
        <label className="portal-search text-sm font-medium text-slate-700">{t('portal.glossary.searchLabel')}<input type="search" className={inputClass} value={search} onChange={event => setSearch(event.target.value)} placeholder={t('portal.glossary.searchPlaceholder')} /></label>
        <ul className="grid max-h-[50vh] gap-3 overflow-y-auto">{catalog.filter(entry => selected.has(entry.id) || matches(entry, needle)).map(entry => <li key={entry.id} className="grid gap-2 rounded-lg border border-[var(--line)] p-3 text-sm">
          <label className="flex items-start gap-2"><input type="checkbox" className="mt-1" checked={selected.has(entry.id)} onChange={event => toggle(entry.id, event.target.checked)} /><span><strong>{entry.term}</strong> – {entry.meaning}</span></label>
          {selected.has(entry.id) && <label className="block text-xs font-medium text-slate-700">{t('portal.spaces.glossaryOverrideLabel', { term: entry.term })}<textarea rows={2} maxLength={300} className={inputClass} value={selected.get(entry.id) ?? ''} placeholder={entry.meaning} onChange={event => setOverride(entry.id, event.target.value)} /></label>}
        </li>)}</ul>
      </> : !error && <p className="text-sm text-[var(--muted)]">{t('portal.spaces.glossaryNoEntries')}</p>}
      <div className="flex flex-wrap justify-end gap-2"><Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button><Button type="submit" disabled={saving || catalog === null}>{saving ? t('portal.glossary.form.saving') : t('common.save')}</Button></div>
    </form>
  </Modal>;
}

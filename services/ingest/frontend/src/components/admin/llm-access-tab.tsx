'use client';

import { useMemo, useState } from 'react';
import { Check, ShieldOff, X } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { backendText } from '@/i18n/backend';
import { useI18n } from '@/i18n/provider';
import { ADMIN_LLM_ACCESS_PATH, decideGlobalLlmAccess, type AdminSpaceLlmAccess } from '@/lib/llm-access';
import { Badge, ConfirmDialog, ErrorNotice, Field, LoadingState, SectionCard, errorMessage, inputClass, useAdminList } from './admin-shared';

type Filter = 'all' | 'requested' | 'none';
const FILTERS: Filter[] = ['all', 'requested', 'none'];
const EFFECTIVE_TONE = { own: 'emerald', global: 'emerald', none: 'amber' } as const;

export function LlmAccessTab() {
  const { t, locale, formatDate } = useI18n();
  const list = useAdminList<AdminSpaceLlmAccess>(ADMIN_LLM_ACCESS_PATH);
  const [filter, setFilter] = useState<Filter>('all');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [denying, setDenying] = useState<AdminSpaceLlmAccess | null>(null);
  const [denyNote, setDenyNote] = useState('');
  const [revoking, setRevoking] = useState<AdminSpaceLlmAccess | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const withoutAccess = list.items.filter(item => item.effective === 'none').length;
  const rows = useMemo(() => list.items.filter(item =>
    filter === 'all' || (filter === 'requested' ? item.global_status === 'requested' : item.effective === 'none')), [list.items, filter]);
  const selectable = rows.filter(item => item.global_status !== 'approved');
  const selectedRows = selectable.filter(item => selected.has(item.collection_id));
  const day = (value: string | null) => value ? formatDate(value, { dateStyle: 'medium' }) : '–';

  async function decide(ids: string[], approved: boolean, note?: string) {
    setActionError(null);
    try {
      await decideGlobalLlmAccess(ids, approved, note);
      setSelected(new Set());
    } finally {
      // Part of a large selection may be decided although the call failed.
      await list.reload();
    }
  }
  async function run(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); } catch (err) { setActionError(errorMessage(err)); } finally { setBusy(false); }
  }
  const toggle = (id: string) => setSelected(current => { const next = new Set(current); if (!next.delete(id)) next.add(id); return next; });
  const allSelected = selectable.length > 0 && selectedRows.length === selectable.length;

  function globalText(item: AdminSpaceLlmAccess): string {
    const status = t(`admin.llmAccess.global.${item.global_status}`);
    const person = item.global_status === 'requested' ? item.requested_by : item.decided_by;
    const date = item.global_status === 'requested' ? item.requested_at : item.decided_at;
    const note = item.global_status === 'requested' ? item.request_note : item.decision_note;
    return [status, person && t('admin.llmAccess.by', { name: person }), item.global_status !== 'none' && date && day(date), note && t('admin.llmAccess.note', { note })].filter(Boolean).join(' · ');
  }

  return <div className="space-y-6">
    <SectionCard title={t('admin.llmAccess.title')} description={t('admin.llmAccess.description')}
      actions={<Button size="sm" disabled={busy || selectedRows.length === 0} onClick={() => void run(() => decide(selectedRows.map(item => item.collection_id), true))}><Check size={15} />{t('admin.llmAccess.approveSelected')}</Button>}>
      <ErrorNotice message={list.error} />
      <ErrorNotice message={actionError} />
      {list.loading ? <LoadingState label={t('admin.llmAccess.loading')} /> : <>
        {withoutAccess > 0 && <p role="status" className="mb-4 rounded-xl bg-amber-50 px-4 py-3 text-sm text-amber-900">{t('admin.llmAccess.withoutAccessNotice', { count: withoutAccess })}</p>}
        <div className="mb-4 max-w-xs">
          <Field label={t('admin.llmAccess.filter')}>
            <select className={inputClass} value={filter} onChange={event => setFilter(event.target.value as Filter)}>
              {FILTERS.map(value => <option key={value} value={value}>{t(`admin.llmAccess.filter.${value}`)}</option>)}
            </select>
          </Field>
        </div>
        {rows.length === 0 ? <p className="py-6 text-center text-sm text-slate-500">{t('admin.llmAccess.empty')}</p> : <div className="overflow-x-auto"><table className="w-full text-left text-sm">
          <thead className="text-xs uppercase tracking-wide text-slate-500"><tr>
            <th className="w-8 py-2 pr-2"><input type="checkbox" aria-label={t('admin.llmAccess.selectAll')} checked={allSelected} disabled={selectable.length === 0}
              onChange={() => setSelected(allSelected ? new Set() : new Set(selectable.map(item => item.collection_id)))} /></th>
            <th className="py-2 pr-4">{t('admin.llmAccess.col.space')}</th>
            <th className="py-2 pr-4">{t('admin.llmAccess.col.effective')}</th>
            <th className="py-2 pr-4">{t('admin.llmAccess.col.own')}</th>
            <th className="py-2 pr-4">{t('admin.llmAccess.col.global')}</th>
            <th className="py-2"><span className="sr-only">{t('admin.llmAccess.col.actions')}</span></th>
          </tr></thead>
          <tbody className="divide-y divide-slate-100 align-top">{rows.map(item => <tr key={item.collection_id}>
            <td className="py-3 pr-2">{item.global_status !== 'approved' && <input type="checkbox" aria-label={t('admin.llmAccess.selectAria', { name: item.name })} checked={selected.has(item.collection_id)} onChange={() => toggle(item.collection_id)} />}</td>
            <td className="py-3 pr-4 font-medium text-slate-900">{item.name}</td>
            <td className="py-3 pr-4"><Badge tone={EFFECTIVE_TONE[item.effective]}>{t(`admin.llmAccess.effective.${item.effective}`)}</Badge></td>
            <td className="py-3 pr-4 text-slate-600">{item.own.configured ? <>{item.own.base_url}<br />{item.own.model}{!item.own.enabled && ` (${t('admin.llmAccess.ownOff')})`}{item.own.enabled && item.own.problem && <><br /><span className="text-amber-800">{backendText(item.own.problem, locale)}</span></>}</> : '–'}</td>
            <td className="py-3 pr-4 text-slate-600">{globalText(item)}</td>
            <td className="py-3"><div className="flex flex-wrap justify-end gap-1">
              {item.global_status !== 'approved' && <Button variant="ghost" size="sm" disabled={busy} aria-label={t('admin.llmAccess.approveAria', { name: item.name })} onClick={() => void run(() => decide([item.collection_id], true))}><Check size={15} />{t('admin.llmAccess.approve')}</Button>}
              {item.global_status === 'requested' && <Button variant="ghost" size="sm" disabled={busy} aria-label={t('admin.llmAccess.denyAria', { name: item.name })} onClick={() => { setDenyNote(''); setDenying(item); }}><X size={15} />{t('admin.llmAccess.deny')}</Button>}
              {item.global_status === 'approved' && <Button variant="ghost" size="sm" disabled={busy} aria-label={t('admin.llmAccess.revokeAria', { name: item.name })} onClick={() => setRevoking(item)}><ShieldOff size={15} />{t('admin.llmAccess.revoke')}</Button>}
            </div></td>
          </tr>)}</tbody>
        </table></div>}
      </>}
    </SectionCard>
    {denying && <ConfirmDialog title={t('admin.llmAccess.denyTitle', { name: denying.name })} confirmLabel={t('admin.llmAccess.deny')} onClose={() => setDenying(null)}
      body={<Field label={t('admin.llmAccess.noteLabel')} hint={t('admin.llmAccess.noteHint')}>
        <input className={inputClass} maxLength={500} value={denyNote} onChange={event => setDenyNote(event.target.value)} />
      </Field>}
      onConfirm={async () => { await decide([denying.collection_id], false, denyNote.trim() || undefined); setDenying(null); }} />}
    {revoking && <ConfirmDialog title={t('admin.llmAccess.revokeTitle', { name: revoking.name })} body={<p>{t('admin.llmAccess.revokeBody')}</p>} confirmLabel={t('admin.llmAccess.revoke')} onClose={() => setRevoking(null)}
      onConfirm={async () => { await decide([revoking.collection_id], false); setRevoking(null); }} />}
  </div>;
}

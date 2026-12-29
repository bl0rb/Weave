'use client';

import { useState } from 'react';

import { apiSend, ConfirmDialog } from '@/components/admin/admin-shared';
import type { ImportSource, ImportSync } from '@/lib/imports';
import { useI18n } from '@/i18n/provider';

export function DeleteConnectionDialog({ title, source, syncs, onClose, onDeleted }: {
  title: string; source: ImportSource; syncs: ImportSync[]; onClose: () => void; onDeleted: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [confirmed, setConfirmed] = useState(false);
  const affected = syncs.filter(sync => sync.source_id === source.id);
  return (
    <ConfirmDialog
      title={title}
      body={
        <div className="space-y-3">
          <p><span className="font-semibold text-slate-950">{source.name}</span>{t('portal.connections.confluence.deleteDialogSuffix')}</p>
          {affected.length > 0 && (
            <>
              <p>{t('portal.connections.confluence.deleteDialogSyncs', { count: affected.length, automatic: affected.filter(sync => sync.enabled).length })}</p>
              <p>{t('portal.connections.confluence.deleteDialogDocuments')}</p>
              <label className="flex items-start gap-2">
                <input type="checkbox" className="mt-1" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
                <span>{t('portal.connections.confluence.deleteDialogConfirmSyncs')}</span>
              </label>
            </>
          )}
        </div>
      }
      confirmLabel={t('portal.connections.confluence.deleteConfirm')}
      confirmDisabled={affected.length > 0 && !confirmed}
      onClose={onClose}
      onConfirm={async () => {
        await apiSend(`/api/v1/import/sources/${source.id}`, { method: 'DELETE' });
        await onDeleted();
      }}
    />
  );
}

'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { LoaderCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { ErrorNotice, errorMessage, Field, inputClass, LoadingState, Modal } from '@/components/admin/admin-shared';
import {
  type WebhookConnection,
  type WebhookDelivery,
  listWebhookConnections,
  sendWebhook,
  webhookDeliveryStatusChip,
} from '@/lib/webhooks';
import { useI18n } from '@/i18n/provider';
import { backendText } from '@/i18n/backend';

export type WebhookSendDialogJob = { id: string; label: string };

type WebhookSendDialogProps = {
  /** The job to send -- always a FINISHED job by the time this opens. */
  job: WebhookSendDialogJob;
  onClose: () => void;
  /** Called once right after a delivery is created (terminal already -- POST /send is synchronous). */
  onSent?: () => void;
};

/**
 * Modal manual-send flow: pick an enabled webhook connection, POST /send.
 * POST /webhooks/send takes exactly one connection_id + job_id and returns the
 * finished delivery directly -- no polling needed.
 */
export function WebhookSendDialog({ job, onClose, onSent }: WebhookSendDialogProps) {
  const { t } = useI18n();
  const [connections, setConnections] = useState<WebhookConnection[]>([]);
  const [connectionsLoading, setConnectionsLoading] = useState(true);
  const [connectionsError, setConnectionsError] = useState<string | null>(null);
  // 404 means the backend hasn't shipped this endpoint yet, not a real
  // failure; the dialog then hides unavailable controls.
  const [connectionsUnavailable, setConnectionsUnavailable] = useState(false);
  const [selectedConnectionId, setSelectedConnectionId] = useState('');

  const [sendBusy, setSendBusy] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [delivery, setDelivery] = useState<WebhookDelivery | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await listWebhookConnections();
        if (cancelled) return;
        const enabled = data.items.filter((c) => c.enabled);
        setConnections(enabled);
        if (enabled.length > 0) setSelectedConnectionId(enabled[0].id);
        setConnectionsUnavailable(false);
        setConnectionsError(null);
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setConnectionsUnavailable(true);
        } else {
          setConnectionsError(errorMessage(err));
        }
      } finally {
        if (!cancelled) setConnectionsLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleSend = async () => {
    if (!selectedConnectionId) return;
    setSendBusy(true);
    setSendError(null);
    try {
      const result = await sendWebhook({ connection_id: selectedConnectionId, job_id: job.id });
      setDelivery(result);
      onSent?.();
    } catch (err) {
      setSendError(errorMessage(err));
    } finally {
      setSendBusy(false);
    }
  };

  const canSend = !connectionsUnavailable && connections.length > 0 && delivery === null;

  return (
    <Modal title={t('portal.webhookSend.title')} onClose={onClose}>
      <div className="space-y-4">
        <p className="text-sm text-slate-600">{job.label}</p>

        {connectionsUnavailable ? (
          <div className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            {t('portal.webhookSend.notAvailable')}
          </div>
        ) : connectionsLoading ? (
          <LoadingState label={t('portal.webhookSend.loadingConnections')} />
        ) : connectionsError ? (
          <ErrorNotice message={connectionsError} />
        ) : connections.length === 0 ? (
          <p className="text-sm text-slate-600">
            {t('portal.webhookSend.noneEnabled')}{' '}
            <Link href="/connections?tab=webhooks" className="text-emerald-700 hover:text-emerald-800">
              {t('portal.webhookSend.addOne')}
            </Link>{' '}
            {t('portal.webhookSend.first')}
          </p>
        ) : delivery ? (
          <div aria-live="polite" className="rounded-xl border border-slate-200 px-4 py-3">
            <div className="flex items-center justify-between gap-3">
              <span className="text-sm font-medium text-slate-950">
                {connections.find((c) => c.id === delivery.connection_id)?.name ?? delivery.connection_name}
              </span>
              <span className={`shrink-0 rounded px-2 py-1 text-xs ${webhookDeliveryStatusChip[delivery.status]}`}>
                {delivery.status}
              </span>
            </div>
            {delivery.http_status !== null && (
              <p className="mt-1 text-xs text-slate-500">{t('portal.webhookSend.httpStatus', { status: delivery.http_status })}</p>
            )}
            {delivery.error_message && <p className="mt-2 text-xs text-red-600">{backendText(delivery.error_message)}</p>}
          </div>
        ) : (
          <Field label={t('portal.webhookSend.connectionLabel')}>
            <select
              value={selectedConnectionId}
              onChange={(event) => setSelectedConnectionId(event.target.value)}
              className={inputClass}
            >
              {connections.map((connection) => (
                <option key={connection.id} value={connection.id}>
                  {connection.name}
                </option>
              ))}
            </select>
          </Field>
        )}

        <div aria-live="polite">
          <ErrorNotice message={sendError} />
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
            {delivery ? t('common.close') : t('common.cancel')}
          </Button>
          {canSend && (
            <Button
              type="button"
              size="sm"
              onClick={() => void handleSend()}
              disabled={sendBusy || !selectedConnectionId}
            >
              {sendBusy && <LoaderCircle className="h-4 w-4 animate-spin" />}
              {sendBusy ? t('portal.webhookSend.sending') : t('portal.webhookSend.send')}
            </Button>
          )}
        </div>
      </div>
    </Modal>
  );
}

import { AlertTriangle } from 'lucide-react';
import type { MappedError } from '@/lib/errors';
import { useI18n } from '@/i18n/provider';

/** A finished-but-failed (or interrupted) turn's error — always the
 * mapped sentence in the UI language, with the raw upstream `detail` (if any)
 * available underneath for debugging, never as the headline message. */
export function ErrorBanner({ error }: { error: MappedError }) {
  const { t } = useI18n();
  return (
    <div
      role="alert"
      className="flex flex-col gap-1 rounded-[var(--radius-control)] border border-[var(--err)]/30 bg-[var(--err-bg)] px-3 py-2 text-xs text-[var(--err)]"
    >
      <span className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />
        <span className="font-medium">{t(`chat.error.${error.kind}`)}</span>
      </span>
      {error.detail ? <span className="pl-6 opacity-80">{error.detail}</span> : null}
    </div>
  );
}

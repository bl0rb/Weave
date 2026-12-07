import type { ImgHTMLAttributes } from 'react';
import { ImageOff } from 'lucide-react';
import { useI18n } from '@/i18n/provider';
import { externalImageHref, toProxiedImageUrl } from '@/lib/portal-artifact-url';

/**
 * ReactMarkdown's `img` for answers and passages: a release
 * artifact renders through this app's own proxy route; any other image —
 * which an answer can carry by prompt injection, its URL holding
 * conversation data — is never loaded but shown as a link the reader may
 * open deliberately (no referrer), or as its alt text.
 */
export function MarkdownImage({ src, alt }: ImgHTMLAttributes<HTMLImageElement>) {
  const { t } = useI18n();
  if (!src || typeof src !== 'string') return null;
  const proxied = toProxiedImageUrl(src);
  if (proxied) {
    // eslint-disable-next-line @next/next/no-img-element -- same-origin proxied release artifact, not a static asset
    return <img src={proxied} alt={alt ?? ''} className="max-w-full rounded-lg" />;
  }
  const href = externalImageHref(src);
  const label = alt || (href ? t('chat.image.external', { host: new URL(href).host }) : '');
  if (!href) return label ? <span>{label}</span> : null;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" title={href} className="inline-flex items-center gap-1 underline">
      <ImageOff className="h-3.5 w-3.5 flex-none" aria-hidden="true" />
      {label}
    </a>
  );
}

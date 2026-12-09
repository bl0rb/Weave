type FormatNumber = (value: number, options?: Intl.NumberFormatOptions) => string;

const MB = 1024 * 1024;

/**
 * Size of a knowledge space for the overview cards: always MB (binary steps,
 * like formatBytes in admin-statistics.tsx), so neighbouring cards compare at
 * a glance. Below 10 MB one decimal, from 1024 MB on GB with one decimal.
 * Only an empty space reads "0 MB"; any content shows at least "0,1 MB".
 */
export function formatSpaceSize(bytes: number, formatNumber: FormatNumber): string {
  if (!(bytes > 0)) return `${formatNumber(0)} MB`;
  const oneDecimal = { minimumFractionDigits: 1, maximumFractionDigits: 1 };
  const megabytes = bytes / MB;
  // Compare the value as it will be displayed, so 9.96 MB reads "10 MB" and 1023.6 MB "1,0 GB".
  if (Math.round(megabytes * 10) / 10 < 10) return `${formatNumber(Math.max(megabytes, 0.1), oneDecimal)} MB`;
  if (Math.round(megabytes) < 1024) return `${formatNumber(megabytes, { maximumFractionDigits: 0 })} MB`;
  return `${formatNumber(megabytes / 1024, oneDecimal)} GB`;
}

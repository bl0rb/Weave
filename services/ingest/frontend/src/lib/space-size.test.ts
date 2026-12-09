import { describe, expect, it } from 'vitest';
import { formatSpaceSize } from './space-size';

const de = (value: number, options?: Intl.NumberFormatOptions) => new Intl.NumberFormat('de-DE', options).format(value);
const en = (value: number, options?: Intl.NumberFormatOptions) => new Intl.NumberFormat('en-US', options).format(value);
const MB = 1024 * 1024;

describe('formatSpaceSize', () => {
  it('shows an empty space as 0 MB', () => {
    expect(formatSpaceSize(0, de)).toBe('0 MB');
  });

  it('shows one decimal below 10 MB, never rounding content down to 0', () => {
    expect(formatSpaceSize(0.4 * MB, de)).toBe('0,4 MB');
    expect(formatSpaceSize(0.4 * MB, en)).toBe('0.4 MB');
    expect(formatSpaceSize(2048, de)).toBe('0,1 MB');
    expect(formatSpaceSize(5 * MB, de)).toBe('5,0 MB');
    expect(formatSpaceSize(9.94 * MB, de)).toBe('9,9 MB');
  });

  it('shows whole MB from 10 MB on', () => {
    expect(formatSpaceSize(9.96 * MB, de)).toBe('10 MB');
    expect(formatSpaceSize(240 * MB, de)).toBe('240 MB');
    expect(formatSpaceSize(1023.4 * MB, de)).toBe('1.023 MB');
  });

  it('switches to GB with one decimal at 1024 MB', () => {
    expect(formatSpaceSize(1023.6 * MB, de)).toBe('1,0 GB');
    expect(formatSpaceSize(1536 * MB, de)).toBe('1,5 GB');
    expect(formatSpaceSize(1536 * MB, en)).toBe('1.5 GB');
  });
});

import { describe, expect, it } from 'vitest';
import { benchmarkProfiles, variantLabel, type BenchmarkVariant } from './portal-benchmark';
import type { ProcessingProfile } from './portal-profiles';

// Server order, as /paddle/capabilities returns it.
const ocr: ProcessingProfile[] = [
  { value: 'ppocrv6_tiny', label: 'PP-OCRv6 tiny', description: 'tiny', kind: 'ocr' },
  { value: 'ppocrv6_tiny_structurev3', label: 'Tiny structure', description: 'server', kind: 'ocr' },
  { value: 'ppocrv6_small', label: 'PP-OCRv6 small', description: 'small', kind: 'ocr' },
  { value: 'ppocrv6_medium_structurev3', label: 'Medium structure', description: 'server', kind: 'ocr' },
];
const vl: ProcessingProfile[] = [
  { value: 'vl:team', label: 'VL: Team model', description: 'qwen — vision-language connection', kind: 'vl' },
  { value: 'vl:other', label: 'VL: Other model', description: 'other — vision-language connection', kind: 'vl' },
];

describe('benchmarkProfiles', () => {
  it('preselects Standard, Gründlich and the next visible profile', () => {
    const { options, selection } = benchmarkProfiles([...ocr, ...vl], 'de');
    expect(selection).toEqual(['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'vl:team']);
    expect(new Set(selection).size).toBe(3);
    // The selects offer the visible list only (no advanced profiles without the setting).
    expect(options.map(option => option.value)).toEqual(['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'vl:team', 'vl:other']);
    expect(options[0].label).toBe('Standard – schnell');
  });

  it('offers every permitted profile with the advanced setting, keeping the same preselection', () => {
    const { options, selection } = benchmarkProfiles([...ocr, ...vl], 'en', { advanced: true });
    expect(selection).toEqual(['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'vl:team']);
    expect(options.map(option => option.value)).toEqual([
      'ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'vl:team', 'vl:other', 'ppocrv6_tiny', 'ppocrv6_small',
    ]);
  });

  it('fills a short visible list from the remaining server profiles and offers them as options', () => {
    // No VL connection, advanced off: only Standard and Gründlich are visible.
    const { options, selection } = benchmarkProfiles(ocr, 'de');
    expect(selection).toEqual(['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'ppocrv6_tiny']);
    expect(options.map(option => [option.value, option.kind])).toEqual([
      ['ppocrv6_tiny_structurev3', 'ocr'], ['ppocrv6_medium_structurev3', 'ocr'], ['ppocrv6_tiny', 'advanced'],
    ]);
  });

  it('preselects fewer than three only when the server offers fewer', () => {
    const { options, selection } = benchmarkProfiles(ocr.slice(1, 2), 'de');
    expect(selection).toEqual(['ppocrv6_tiny_structurev3']);
    expect(options).toHaveLength(1);
  });
});

describe('variantLabel', () => {
  const variant = (profile_id: string, label: string, kind: 'ocr' | 'vl' = 'ocr'): BenchmarkVariant => ({
    job_id: 'j', profile_id, label, kind, status: 'FINISHED', error_message: null, quality_grade: null,
    duration_seconds: null, page_count: null, used_fallback: null, output_chars: null,
  });
  it('uses the curated portal names, the VL connection name, else the server label', () => {
    expect(variantLabel(variant('ppocrv6_medium_structurev3', 'Medium structure'), 'de')).toBe('Gründlich – komplexe Dokumente');
    expect(variantLabel(variant('vl:team', 'VL: Team model', 'vl'), 'de')).toBe('Team model');
    expect(variantLabel(variant('ppocrv6_small', 'PP-OCRv6 small'), 'de')).toBe('PP-OCRv6 small');
  });
});

import { describe, expect, it } from 'vitest';
import { portalProfiles, type ProcessingProfile } from './portal-profiles';

// Server order, as /paddle/capabilities returns it.
const available: ProcessingProfile[] = [
  { value: 'ppocrv6_tiny', label: 'PP-OCRv6 tiny', description: 'tiny', kind: 'ocr' },
  { value: 'ppocrv6_tiny_structurev3', label: 'Tiny structure', description: 'server', kind: 'ocr' },
  { value: 'ppocrv6_small', label: 'PP-OCRv6 small', description: 'small', kind: 'ocr' },
  { value: 'ppocrv6_medium_structurev3', label: 'Medium structure', description: 'server', kind: 'ocr' },
  { value: 'openai_vision', label: 'OpenAI vision', description: 'openai', kind: 'ocr' },
  { value: 'vl:team', label: 'VL: Team model', description: 'qwen — vision-language connection', kind: 'vl' },
];

describe('portalProfiles', () => {
  it('keeps the curated presets and configured VL connections by default', () => {
    const profiles = portalProfiles(available, 'en');
    expect(profiles.map(profile => [profile.value, profile.kind, profile.label])).toEqual([
      ['ppocrv6_tiny_structurev3', 'ocr', 'Standard – fast'],
      ['ppocrv6_medium_structurev3', 'ocr', 'Thorough – complex documents'],
      ['vl:team', 'vl', 'Team model'],
    ]);
    expect(portalProfiles(available, 'en', { advanced: false })).toEqual(profiles);
  });

  it('adds every other server profile, in server order and with server labels, in advanced mode', () => {
    const profiles = portalProfiles(available, 'de', { advanced: true });
    expect(profiles.map(profile => [profile.value, profile.kind, profile.label])).toEqual([
      ['ppocrv6_tiny_structurev3', 'ocr', 'Standard – schnell'],
      ['ppocrv6_medium_structurev3', 'ocr', 'Gründlich – komplexe Dokumente'],
      ['vl:team', 'vl', 'Team model'],
      ['ppocrv6_tiny', 'advanced', 'PP-OCRv6 tiny'],
      ['ppocrv6_small', 'advanced', 'PP-OCRv6 small'],
      ['openai_vision', 'advanced', 'OpenAI vision'],
    ]);
    expect(profiles.find(profile => profile.value === 'ppocrv6_small')?.description).toBe('small');
    expect(profiles.find(profile => profile.value === 'vl:team')?.description)
      .toBe('qwen. Verarbeitet die Datei über die von der Administration eingerichtete KI-Verbindung.');
  });

  it('never offers a profile the server did not return', () => {
    const profiles = portalProfiles([available[2]], 'en', { advanced: true });
    expect(profiles.map(profile => profile.value)).toEqual(['ppocrv6_small']);
  });
});

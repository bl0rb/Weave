// Regression: every semver 7.x in the lockfile must be >= 7.8.6 (fixed
// release); the top-level semver 6.x is unaffected and left alone.
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const MIN_SEMVER_7 = [7, 8, 6];

function parseVersion(version: string): number[] {
  return version.split('-')[0].split('.').map(Number);
}

function isAtLeast(version: number[], minimum: number[]): boolean {
  for (let i = 0; i < minimum.length; i += 1) {
    if (version[i] !== minimum[i]) return version[i] > minimum[i];
  }
  return true;
}

describe('package-lock.json semver', () => {
  it('has no semver 7.x older than 7.8.6', () => {
    const lock = JSON.parse(readFileSync(path.resolve(__dirname, '../package-lock.json'), 'utf8')) as {
      packages: Record<string, { version?: string }>;
    };
    const entries = Object.entries(lock.packages).filter(([key]) => key.endsWith('node_modules/semver'));
    const v7 = entries.filter(([, entry]) => parseVersion(entry.version ?? '')[0] === 7);
    expect(v7.length).toBeGreaterThan(0);
    for (const [key, entry] of v7) {
      expect(isAtLeast(parseVersion(entry.version!), MIN_SEMVER_7), `${key} ${entry.version}`).toBe(true);
    }
  });
});

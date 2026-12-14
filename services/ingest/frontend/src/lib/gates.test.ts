import { describe, expect, it } from 'vitest';

import { percentile, queueAges } from './gates';

describe('percentile', () => {
  it('takes the nearest rank, like the awk one-liners in docs/betrieb.md', () => {
    expect(percentile([], 0.95)).toBeNull();
    expect(percentile([7], 0.95)).toBe(7);
    expect(percentile(Array.from({ length: 20 }, (_, i) => i + 1), 0.95)).toBe(19);
    expect(percentile(Array.from({ length: 120 }, (_, i) => 120 - i), 0.95)).toBe(114);
  });
});

describe('queueAges', () => {
  it('reads empty, unreadable and missing queues apart', () => {
    expect(queueAges({ queues: [
      { name: 'weave.ingest.default', depth: 0, oldest_age_seconds: null },
      { name: 'weave.knowledge.index', depth: 3, oldest_age_seconds: null },
      { name: 'weave.ingest.ocr', depth: 9, oldest_age_seconds: 99 },
    ] })).toEqual({ 'weave.ingest.default': 0, 'weave.knowledge.index': null });
    expect(queueAges({ queues: [{ name: 'weave.ingest.default', depth: null, oldest_age_seconds: null },
      { name: 'weave.knowledge.index', depth: 2, oldest_age_seconds: 41 }] }))
      .toEqual({ 'weave.ingest.default': null, 'weave.knowledge.index': 41 });
    expect(queueAges({})).toEqual({});
  });
});

// Responses must not advertise the framework (X-Powered-By: Next.js).
import { expect, it } from 'vitest';
import nextConfig from '../next.config';

it('disables the X-Powered-By header', () => {
  expect(nextConfig.poweredByHeader).toBe(false);
});

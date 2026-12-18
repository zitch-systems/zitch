import type { AddressInfo } from 'node:net';
import type { Server } from 'node:http';

import express from 'express';
import { afterEach, describe, expect, it } from 'vitest';

import { clientIp, installClientIp } from '../src/clientIp.js';
import { RateLimiter, ipRateLimitMiddleware } from '../src/rateLimit.js';

const RENDER_PROXY = '10.198.115.76';
const CALLER = '41.58.10.20';
const OTHER_CALLER = '102.89.3.4';
const CLOUDFLARE_EDGE = '162.158.90.12';

describe('clientIp', () => {
  it('finds the caller behind Render, not the platform proxy every caller shares', () => {
    expect(clientIp({ 'x-forwarded-for': `${CALLER}, 10.30.1.250` }, RENDER_PROXY)).toBe(CALLER);
    expect(clientIp({ 'x-forwarded-for': CALLER }, `::ffff:${RENDER_PROXY}`)).toBe(CALLER);
  });

  it('ignores addresses the caller prepends to X-Forwarded-For', () => {
    for (const spoof of ['1.1.1.1', '8.8.8.8, 9.9.9.9', 'not-an-address']) {
      expect(
        clientIp({ 'x-forwarded-for': `${spoof}, ${CALLER}, 10.30.1.250` }, RENDER_PROXY),
      ).toBe(CALLER);
    }
  });

  it('takes the caller Cloudflare names when the adjacent public hop is a Cloudflare edge', () => {
    const headers = {
      'x-forwarded-for': `${CALLER}, ${CLOUDFLARE_EDGE}`,
      'cf-connecting-ip': CALLER,
    };
    expect(clientIp(headers, RENDER_PROXY)).toBe(CALLER);
    // Without the header, the edge is the best that can be said.
    expect(clientIp({ 'x-forwarded-for': CLOUDFLARE_EDGE }, RENDER_PROXY)).toBe(CLOUDFLARE_EDGE);
    // A private or malformed CF-Connecting-IP is not believed.
    expect(
      clientIp({ 'x-forwarded-for': CLOUDFLARE_EDGE, 'cf-connecting-ip': '10.0.0.1' }, RENDER_PROXY),
    ).toBe(CLOUDFLARE_EDGE);
  });

  it('does not believe CF-Connecting-IP when the adjacent hop is not Cloudflare', () => {
    const headers = { 'x-forwarded-for': CALLER, 'cf-connecting-ip': '9.9.9.9' };
    expect(clientIp(headers, RENDER_PROXY)).toBe(CALLER);
  });

  it('counts a caller that connects directly by its own address, whatever it sends', () => {
    const headers = { 'x-forwarded-for': '9.9.9.9', 'cf-connecting-ip': '9.9.9.9' };
    expect(clientIp(headers, CALLER)).toBe(CALLER);
    expect(clientIp(headers, `::ffff:${CALLER}`)).toBe(CALLER);
  });

  it('falls back to the connection address when no public hop is forwarded', () => {
    expect(clientIp({}, RENDER_PROXY)).toBe(RENDER_PROXY);
    expect(clientIp({ 'x-forwarded-for': '10.0.0.1, 192.168.1.2' }, RENDER_PROXY)).toBe(RENDER_PROXY);
    expect(clientIp({}, undefined)).toBe('unknown');
  });

  it('handles IPv6 callers and skips entries that are not addresses', () => {
    expect(clientIp({ 'x-forwarded-for': '2c0f:f5c0::1, fd00::1' }, RENDER_PROXY)).toBe('2c0f:f5c0::1');
    expect(
      clientIp({ 'x-forwarded-for': `${OTHER_CALLER}, ${CALLER}:443, garbage` }, RENDER_PROXY),
    ).toBe(OTHER_CALLER);
  });

  it('reads a repeated X-Forwarded-For header in order', () => {
    expect(clientIp({ 'x-forwarded-for': ['1.1.1.1', CALLER] as unknown as string }, RENDER_PROXY)).toBe(
      CALLER,
    );
  });
});

describe('installClientIp with the per-IP rate limit', () => {
  let server: Server | undefined;

  afterEach(async () => {
    await new Promise<void>((resolve) => (server ? server.close(() => resolve()) : resolve()));
    server = undefined;
  });

  async function start(): Promise<string> {
    const app = express();
    installClientIp(app);
    app.use(ipRateLimitMiddleware(new RateLimiter(60_000, 1)));
    app.get('/whoami', (req, res) => {
      res.json({ ip: req.ip });
    });
    await new Promise<void>((resolve) => {
      server = app.listen(0, '127.0.0.1', () => resolve());
    });
    const { port } = server!.address() as AddressInfo;
    return `http://127.0.0.1:${port}/whoami`;
  }

  it('gives each caller behind the platform proxy its own budget', async () => {
    const url = await start();
    const as = (forwarded: string) => fetch(url, { headers: { 'x-forwarded-for': forwarded } });

    const first = await as(`${CALLER}, 10.30.1.250`);
    expect(first.status).toBe(200);
    expect(await first.json()).toEqual({ ip: CALLER });

    // Same caller again: over budget, even with a fresh address prepended.
    expect((await as(`${CALLER}, 10.30.1.250`)).status).toBe(429);
    expect((await as(`7.7.7.7, ${CALLER}, 10.30.1.250`)).status).toBe(429);

    // A different caller through the same proxy is not affected.
    const other = await as(`${OTHER_CALLER}, 10.30.1.250`);
    expect(other.status).toBe(200);
    expect(await other.json()).toEqual({ ip: OTHER_CALLER });
  });
});

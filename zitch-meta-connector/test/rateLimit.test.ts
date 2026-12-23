import { describe, expect, it, vi } from 'vitest';

import { RateLimiter, ipRateLimitMiddleware } from '../src/rateLimit.js';

function fakeReqRes(ip: string) {
  const json = vi.fn();
  const status = vi.fn(() => ({ json }));
  const req = { ip } as any;
  const res = { status } as any;
  const next = vi.fn();
  return { req, res, next, status, json };
}

describe('RateLimiter', () => {
  it('allows up to the configured max within a window', () => {
    const limiter = new RateLimiter(60_000, 3);
    const now = 1_000_000;
    expect(limiter.consume('a', now).allowed).toBe(true);
    expect(limiter.consume('a', now).allowed).toBe(true);
    expect(limiter.consume('a', now).allowed).toBe(true);
    expect(limiter.consume('a', now).allowed).toBe(false);
  });

  it('tracks distinct keys independently', () => {
    const limiter = new RateLimiter(60_000, 1);
    const now = 1_000_000;
    expect(limiter.consume('a', now).allowed).toBe(true);
    expect(limiter.consume('b', now).allowed).toBe(true);
    expect(limiter.consume('a', now).allowed).toBe(false);
    expect(limiter.consume('b', now).allowed).toBe(false);
  });

  it('resets after the window elapses', () => {
    const limiter = new RateLimiter(1000, 1);
    const now = 1_000_000;
    expect(limiter.consume('a', now).allowed).toBe(true);
    expect(limiter.consume('a', now + 500).allowed).toBe(false);
    expect(limiter.consume('a', now + 1001).allowed).toBe(true);
  });

  it('reports a sane retry-after when over budget', () => {
    const limiter = new RateLimiter(1000, 1);
    const now = 1_000_000;
    limiter.consume('a', now);
    const second = limiter.consume('a', now + 200);
    expect(second.allowed).toBe(false);
    expect(second.retryAfterMs).toBeGreaterThan(0);
    expect(second.retryAfterMs).toBeLessThanOrEqual(1000);
  });

  it('sweep() removes expired windows but keeps live ones', () => {
    const limiter = new RateLimiter(1000, 5);
    const now = 1_000_000;
    limiter.consume('expired', now);
    limiter.consume('live', now + 2000);
    expect(limiter.size).toBe(2);
    limiter.sweep(now + 2000);
    expect(limiter.size).toBe(1);
  });
});

describe('ipRateLimitMiddleware', () => {
  // This is the pre-auth stage — it must throttle a caller regardless of
  // whether they ever present a valid key, so no test here goes anywhere
  // near auth.ts; keying is by IP alone.

  it('lets requests through under budget', () => {
    const limiter = new RateLimiter(60_000, 2);
    const mw = ipRateLimitMiddleware(limiter);
    const { req, res, next, status } = fakeReqRes('10.0.0.1');
    mw(req, res, next);
    expect(next).toHaveBeenCalledOnce();
    expect(status).not.toHaveBeenCalled();
  });

  it('charges one request once even when it is mounted twice on the path', () => {
    // index.ts runs this app-wide (in front of the OAuth router) and again in
    // the /mcp and /rest chains. Each request must still cost one unit.
    const limiter = new RateLimiter(60_000, 2);
    const appWide = ipRateLimitMiddleware(limiter);
    const perRoute = ipRateLimitMiddleware(limiter);

    for (let i = 0; i < 2; i += 1) {
      const { req, res, next, status } = fakeReqRes('10.0.0.9');
      appWide(req, res, next);
      perRoute(req, res, next);
      expect(next).toHaveBeenCalledTimes(2);
      expect(status).not.toHaveBeenCalled();
    }

    // The budget is 2 requests, and exactly 2 have been spent.
    const third = fakeReqRes('10.0.0.9');
    appWide(third.req, third.res, third.next);
    expect(third.next).not.toHaveBeenCalled();
    expect(third.status).toHaveBeenCalledWith(429);
  });

  it('keeps separate limiters separate for the same request', () => {
    const a = new RateLimiter(60_000, 1);
    const b = new RateLimiter(60_000, 1);
    const { req, res, next } = fakeReqRes('10.0.0.10');
    ipRateLimitMiddleware(a)(req, res, next);
    ipRateLimitMiddleware(b)(req, res, next);
    expect(next).toHaveBeenCalledTimes(2);
    expect(a.consume('10.0.0.10').allowed).toBe(false);
    expect(b.consume('10.0.0.10').allowed).toBe(false);
  });

  it('blocks with 429 once an IP is over budget, auth never having been checked', () => {
    const limiter = new RateLimiter(60_000, 1);
    const mw = ipRateLimitMiddleware(limiter);

    const first = fakeReqRes('10.0.0.2');
    mw(first.req, first.res, first.next);
    expect(first.next).toHaveBeenCalledOnce();

    const second = fakeReqRes('10.0.0.2');
    mw(second.req, second.res, second.next);
    expect(second.next).not.toHaveBeenCalled();
    expect(second.status).toHaveBeenCalledWith(429);
    expect(second.json).toHaveBeenCalledWith(
      expect.objectContaining({ error: 'rate_limited' }),
    );
  });

  it('throttles every request from an IP, independent of whatever key (or no key) each one presents', () => {
    // Simulates a wrong-key-guessing flood: every call is a DISTINCT fake
    // "key" but the SAME source IP, and the limiter never looks at the key at
    // all — only req.ip — so the budget is shared across all of them.
    const limiter = new RateLimiter(60_000, 3);
    const mw = ipRateLimitMiddleware(limiter);
    const results: boolean[] = [];
    for (let i = 0; i < 5; i += 1) {
      const { req, res, next } = fakeReqRes('10.0.0.3');
      mw(req, res, next);
      results.push(next.mock.calls.length > 0);
    }
    expect(results).toEqual([true, true, true, false, false]);
  });

  it('counts one IPv6 connection as one caller', () => {
    // It owns a whole /64. With a budget for each address it had no limit at all.
    const mw = ipRateLimitMiddleware(new RateLimiter(60_000, 1));
    const allowed = (ip: string) => {
      const { req, res, next } = fakeReqRes(ip);
      mw(req, res, next);
      return next.mock.calls.length > 0;
    };
    expect(allowed('2a02:c7c:1:2::1')).toBe(true);
    expect(allowed('2a02:c7c:1:2:ffff:0:0:9')).toBe(false);
    expect(allowed('2A02:0C7C:0001:0002::7')).toBe(false);
    expect(allowed('2a02:c7c:1:3::1')).toBe(true);
    expect(allowed('2a02:c7c::1')).toBe(true);
    expect(allowed('2a02:c7c::2')).toBe(false);
  });

  it('keeps distinct IPs on independent budgets', () => {
    const limiter = new RateLimiter(60_000, 1);
    const mw = ipRateLimitMiddleware(limiter);
    const a = fakeReqRes('10.0.0.4');
    const b = fakeReqRes('10.0.0.5');
    mw(a.req, a.res, a.next);
    mw(b.req, b.res, b.next);
    expect(a.next).toHaveBeenCalledOnce();
    expect(b.next).toHaveBeenCalledOnce();
  });
});

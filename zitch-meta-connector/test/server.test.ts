/** The whole service, started the way it runs. */
import { spawn, type ChildProcess } from 'node:child_process';
import { createServer, type AddressInfo } from 'node:net';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';

describe('the running service', () => {
  let service: ChildProcess;
  let base = '';

  beforeAll(async () => {
    const port = await new Promise<number>((resolve) => {
      const probe = createServer().listen(0, '127.0.0.1', () => {
        const { port: free } = probe.address() as AddressInfo;
        probe.close(() => resolve(free));
      });
    });
    base = `http://127.0.0.1:${port}`;
    service = spawn(process.execPath, ['--import', 'tsx', 'src/index.ts'], {
      env: {
        PATH: process.env.PATH,
        PORT: String(port),
        META_ACCESS_TOKEN: 'token-for-the-test',
        META_WABA_ID: '1',
        META_PHONE_NUMBER_ID: '2',
        CONNECTOR_API_KEY: 'k'.repeat(32),
        RATE_LIMIT_MAX_REQUESTS: '4',
        IP_RATE_LIMIT_MAX_REQUESTS: '4',
      },
      stdio: ['ignore', 'pipe', 'inherit'],
    });
    await new Promise<void>((resolve, reject) => {
      service.stdout!.once('data', () => resolve());
      service.once('exit', (code) => reject(new Error(`stopped with ${code}`)));
    });
  }, 30_000);

  afterAll(() => {
    service.kill();
  });

  it('lists its tools to a caller with the key', async () => {
    const res = await fetch(`${base}/mcp`, {
      method: 'POST',
      headers: {
        authorization: `Bearer ${'k'.repeat(32)}`,
        'content-type': 'application/json',
        accept: 'application/json, text/event-stream',
      },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' }),
    });
    expect(res.status).toBe(200);
    expect(await res.text()).toContain('list_whatsapp_flows');
  });

  it('counts a caller before it reads what they sent, and never counts a health check', async () => {
    // Reading a one-megabyte body costs far more than counting it, so an
    // uncounted caller could keep the process busy without any key.
    const send = async () =>
      (await fetch(`${base}/mcp`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: '{"not json',
      })).status;
    for (let i = 0; i < 5; i += 1) expect((await fetch(`${base}/healthz`)).status).toBe(200);
    expect([await send(), await send(), await send()]).toEqual([400, 400, 400]);
    expect(await send()).toBe(429);
    expect((await fetch(`${base}/healthz`)).status).toBe(200);
  });
});

import { afterEach, describe, expect, it, vi } from 'vitest';
import { z } from 'zod';

import type { Config } from '../src/config.js';
import { callTool } from '../src/mcpServer.js';
import { MetaApiError } from '../src/metaClient.js';
import type { ToolDefinition } from '../src/tools/registry.js';

const config = { readOnly: false } as Config;
const meta = { keyFingerprint: 'fp', authMethod: 'oauth', ip: '10.0.0.1' };

function tool(handler: ToolDefinition['handler'], write = true): ToolDefinition {
  return {
    name: 'deprecate_whatsapp_flow',
    title: 'Deprecate a Flow',
    description: 'test tool',
    schema: z.object({ flowId: z.string().regex(/^\d+$/) }),
    write,
    handler,
  } as ToolDefinition;
}

function auditLines(spy: ReturnType<typeof vi.spyOn>): Record<string, unknown>[] {
  return spy.mock.calls
    .map(([chunk]) => String(chunk))
    .filter((line) => line.includes('"level":"audit"'))
    .map((line) => JSON.parse(line) as Record<string, unknown>);
}

describe('MCP tool calls in the audit log', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('records a successful write as success', async () => {
    const out = vi.spyOn(process.stdout, 'write').mockImplementation(() => true);
    const result = await callTool(config, tool(async () => ({ ok: true })), { flowId: '123' }, meta);

    expect(result).not.toHaveProperty('isError');
    const [line] = auditLines(out);
    expect(line).toMatchObject({
      tool: 'deprecate_whatsapp_flow',
      write: true,
      target: 'flowId=123',
      outcome: 'success',
    });
  });

  it('records a write Meta rejected as an error, not a success', async () => {
    const out = vi.spyOn(process.stdout, 'write').mockImplementation(() => true);
    const failing = tool(async () => {
      throw new MetaApiError('Flow cannot be deprecated in its current state', 400, 100, 'OAuthException');
    });
    const result = await callTool(config, failing, { flowId: '123' }, meta);

    // The client still gets a clean MCP error result, never a thrown exception.
    expect(result).toMatchObject({ isError: true });
    const lines = auditLines(out);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatchObject({ write: true, target: 'flowId=123', outcome: 'error' });
    expect(String(lines[0].errorMessage)).toContain('cannot be deprecated');
  });

  it('records invalid input as an error and never reaches the handler', async () => {
    const out = vi.spyOn(process.stdout, 'write').mockImplementation(() => true);
    const handler = vi.fn(async () => ({ ok: true }));
    const result = await callTool(config, tool(handler), { flowId: 'not-a-number' }, meta);

    expect(result).toMatchObject({ isError: true });
    expect(handler).not.toHaveBeenCalled();
    expect(auditLines(out)[0]).toMatchObject({ outcome: 'error' });
  });
});

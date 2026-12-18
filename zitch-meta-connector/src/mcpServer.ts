/**
 * Builds one McpServer instance per HTTP request (stateless mode — no
 * sessionIdGenerator), registering every read-only tool from the shared
 * registry. Stateless is deliberate: every request is independently
 * authenticated (see auth.ts) and every tool call is a fresh, idempotent
 * Graph API read, so there is no session state worth keeping between
 * requests, and no session store to secure or leak.
 */
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { ZodError } from 'zod';

import type { Config } from './config.js';
import { withAudit } from './audit.js';
import { MetaApiError } from './metaClient.js';
import { redactDeep } from './redact.js';
import { targetOf, toolsForCaller, type ToolDefinition } from './tools/registry.js';
import { ConfirmationError } from './tools/writes.js';

export interface RequestMeta {
  keyFingerprint: string;
  authMethod?: string;
  ip: string | undefined;
  /** Whether this caller's credential may use write tools (see auth.ts). Kept
   * out of the audit line: it describes the credential, not the call. */
  canWrite?: boolean;
}

export function buildMcpServer(config: Config, requestMeta: RequestMeta): McpServer {
  const { canWrite, ...auditMeta } = requestMeta;
  const tools = toolsForCaller(config, canWrite);
  const writable = tools.some((t) => t.write);
  const server = new McpServer(
    { name: 'zitch-meta-connector', version: '1.0.0' },
    {
      capabilities: { tools: {} },
      // Bound validation work as well as the existing HTTP body-size limit.
      maxToolInputElements: 10_000,
      instructions:
        'Maintenance and configuration tools for the Zitch WhatsApp Cloud API and Meta ' +
        'Business API. No customer data (PINs, biometrics, balances, transactions, personal ' +
        "data) is ever reachable through this server — it only talks to Meta's Graph API. " +
        'Messages can never be sent from here, webhook subscriptions can never be changed, ' +
        'and no token-rotation or payment tools exist. ' +
        (!writable
          ? 'This instance is READ-ONLY: every tool below only reads.'
          : 'This instance has CONFIG WRITES enabled: tools named create_/update_/delete_/' +
            'publish_/deprecate_ change live Meta configuration for a production banking ' +
            'channel. Each requires a `confirm` argument restating the exact resource being ' +
            'changed. Never guess that value — if the user has not named the resource ' +
            'unambiguously, ask before calling.'),
    },
  );

  for (const tool of tools) {
    server.registerTool(
      tool.name,
      {
        title: tool.title,
        description: tool.description,
        inputSchema: tool.schema.shape,
      },
      (rawArgs: unknown) => callTool(config, tool, rawArgs, auditMeta),
    );
  }

  return server;
}

/** Runs one tool call and shapes the MCP result.
 *
 * The catch sits OUTSIDE withAudit on purpose. withAudit decides the logged
 * outcome from whether its callback throws, so an error caught inside it was
 * recorded as `outcome: "success"`: a write Meta rejected, a refused
 * confirmation and an expired Meta token all read in the audit log as changes
 * that happened. rest.ts has always let the error escape first; this matches it. */
export async function callTool(
  config: Config,
  tool: ToolDefinition,
  rawArgs: unknown,
  requestMeta: Omit<RequestMeta, 'canWrite'>,
) {
  const rawInput = (rawArgs ?? {}) as Record<string, unknown>;
  try {
    const result = await withAudit(
      {
        tool: tool.name,
        ...requestMeta,
        ...(tool.write ? { write: true, target: targetOf(rawInput) } : {}),
      },
      async () => {
        const input = tool.schema.parse(rawArgs ?? {});
        return tool.handler(config, input);
      },
    );
    return {
      content: [{ type: 'text' as const, text: JSON.stringify(redactDeep(result), null, 2) }],
    };
  } catch (err) {
    return {
      isError: true,
      content: [{ type: 'text' as const, text: safeErrorMessage(err) }],
    };
  }
}

/** Never lets a raw exception (which could include stack traces, internal
 * paths, or — in a worst case someone missed — a header value) reach a
 * client. MetaApiError messages are already safe (Meta's own error text);
 * everything else collapses to a generic message. */
function safeErrorMessage(err: unknown): string {
  if (err instanceof MetaApiError) {
    return `Meta API error: ${err.message}`;
  }
  if (err instanceof ZodError) {
    // A zod validation error — its messages are all about the caller's input
    // shape, so safe to return as-is.
    return `Invalid input: ${err.message}`;
  }
  // The confirmation interlock is meant to be acted on, so the model calling
  // the tool has to see what to correct. Contains Meta object identifiers
  // only, never a secret.
  if (err instanceof ConfirmationError) {
    return err.message;
  }
  return 'Internal error handling this tool call.';
}

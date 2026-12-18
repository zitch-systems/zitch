/**
 * Write access is a property of the credential, not just of the instance.
 *
 * Before this, the only gate on write tools was the process-wide readOnly
 * flag: every OAuth token ever approved under the "read-only" consent screen
 * (and renewable for as long as its refresh token kept being used) could
 * delete templates and deprecate Flows the moment an operator enabled writes.
 */
import { describe, expect, it } from 'vitest';

import { checkAuth } from '../src/auth.js';
import type { Config } from '../src/config.js';
import { renderConsentPage } from '../src/oauth/consent.js';
import {
  OAUTH_SCOPE,
  OAUTH_WRITE_SCOPE,
  grantedScope,
  scopeAllowsWrites,
} from '../src/oauth/router.js';
import { issueAccessToken } from '../src/oauth/tokens.js';
import { toolsFor, toolsForCaller } from '../src/tools/registry.js';

const KEY = 'test-signing-key-0000000000000000';

function config(overrides: Partial<Config> = {}): Config {
  return {
    metaAccessToken: 'meta-token',
    metaWabaId: '111',
    metaPhoneNumberId: '222',
    metaAppId: undefined,
    metaAppSecret: undefined,
    metaFlowEndpointUri: undefined,
    connectorApiKey: 'a'.repeat(32),
    port: 0,
    graphApiVersion: 'v21.0',
    graphApiBaseUrl: 'https://graph.facebook.com',
    graphTimeoutMs: 1000,
    rateLimitWindowMs: 60_000,
    rateLimitMaxRequests: 100,
    ipRateLimitMaxRequests: 100,
    readOnly: false,
    requireWriteConfirmation: true,
    publicBaseUrl: undefined,
    oauthSigningKey: KEY,
    oauthLoginPassword: 'p'.repeat(32),
    oauthAllowedRedirectHosts: ['claude.ai'],
    oauthStaticClient: undefined,
    ...overrides,
  } as Config;
}

const req = (headers: Record<string, string>) =>
  ({
    header: (n: string) => headers[n.toLowerCase()],
    protocol: 'https',
    get: () => 'connector.test',
  }) as never;

describe('scope granted at consent', () => {
  it('is read-only on a read-only instance whatever the client asks for', () => {
    const ro = config({ readOnly: true });
    expect(grantedScope(ro, undefined)).toBe(OAUTH_SCOPE);
    expect(grantedScope(ro, 'mcp:read mcp:write')).toBe(OAUTH_SCOPE);
    expect(grantedScope(ro, 'admin everything')).toBe(OAUTH_SCOPE);
  });

  it('offers write only while writes are enabled', () => {
    const rw = config({ readOnly: false });
    expect(grantedScope(rw, undefined)).toBe(`${OAUTH_SCOPE} ${OAUTH_WRITE_SCOPE}`);
    expect(grantedScope(rw, 'mcp:read mcp:write')).toBe(`${OAUTH_SCOPE} ${OAUTH_WRITE_SCOPE}`);
  });

  it('keeps a client that asked for read alone at read', () => {
    expect(grantedScope(config({ readOnly: false }), 'mcp:read')).toBe(OAUTH_SCOPE);
  });

  it('never signs a client-invented scope string into the grant', () => {
    expect(grantedScope(config({ readOnly: false }), 'root')).toBe(OAUTH_SCOPE);
  });

  it('recognises the write scope only as a whole word', () => {
    expect(scopeAllowsWrites('mcp:read mcp:write')).toBe(true);
    expect(scopeAllowsWrites('mcp:read')).toBe(false);
    expect(scopeAllowsWrites('mcp:write-not')).toBe(false);
    expect(scopeAllowsWrites(undefined)).toBe(false);
  });
});

describe('consent page wording', () => {
  const base = { clientName: 'Claude', redirectUri: 'https://claude.ai/cb', request: 'blob' };

  it('says read-only for a read grant', () => {
    const html = renderConsentPage({ ...base, scope: OAUTH_SCOPE });
    expect(html).toContain('read-only');
    expect(html).not.toContain('CHANGE');
  });

  it('spells out write access for a write grant', () => {
    const html = renderConsentPage({ ...base, scope: `${OAUTH_SCOPE} ${OAUTH_WRITE_SCOPE}` });
    expect(html).toContain('read AND CHANGE');
    expect(html).toContain('cannot be undone');
    expect(html).not.toContain('This grants read-only access');
  });
});

describe('what a credential may do once writes are enabled', () => {
  const rw = config({ readOnly: false });

  it('a token approved as read-only cannot write after writes are switched on', () => {
    // Issued while the instance was read-only, presented after the flip.
    const token = issueAccessToken({ clientId: 'c1', scope: OAUTH_SCOPE, audience: undefined }, KEY);
    const result = checkAuth(req({ authorization: `Bearer ${token}` }), rw);
    expect(result.ok).toBe(true);
    expect(result.method).toBe('oauth');
    expect(result.canWrite).toBe(false);
    expect(toolsForCaller(rw, result.canWrite).some((t) => t.write)).toBe(false);
  });

  it('a token whose consent granted write can', () => {
    const token = issueAccessToken(
      { clientId: 'c1', scope: `${OAUTH_SCOPE} ${OAUTH_WRITE_SCOPE}`, audience: undefined },
      KEY,
    );
    const result = checkAuth(req({ authorization: `Bearer ${token}` }), rw);
    expect(result.canWrite).toBe(true);
    expect(toolsForCaller(rw, result.canWrite).some((t) => t.write)).toBe(true);
  });

  it("the operator's API key can", () => {
    const result = checkAuth(req({ authorization: `Bearer ${'a'.repeat(32)}` }), rw);
    expect(result.method).toBe('api_key');
    expect(result.canWrite).toBe(true);
  });

  it('nobody can on a read-only instance, write scope or not', () => {
    const ro = config({ readOnly: true });
    expect(toolsForCaller(ro, true).some((t) => t.write)).toBe(false);
    expect(toolsForCaller(ro, true)).toEqual(toolsFor(ro));
  });

  it('an unauthenticated caller is never write-capable', () => {
    expect(checkAuth(req({}), rw).canWrite).toBe(false);
    expect(checkAuth(req({ authorization: 'Bearer nonsense' }), rw).canWrite).toBe(false);
    expect(toolsForCaller(rw, undefined).some((t) => t.write)).toBe(false);
  });
});

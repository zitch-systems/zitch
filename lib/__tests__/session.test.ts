// In-memory AsyncStorage + a mockable getToken, so we can drive the idle/
// background lock state machine deterministically.
const mem: Record<string, string> = {};
jest.mock('@react-native-async-storage/async-storage', () => ({
  __esModule: true,
  default: {
    getItem: (k: string) => Promise.resolve(mem[k] ?? null),
    setItem: (k: string, v: string) => { mem[k] = v; return Promise.resolve(); },
    removeItem: (k: string) => { delete mem[k]; return Promise.resolve(); },
    multiRemove: (ks: string[]) => { ks.forEach((k) => delete mem[k]); return Promise.resolve(); },
  },
}));

const mockGetToken = jest.fn<Promise<string | null>, []>();
const mockClearSession = jest.fn();
let mockGeneration = 0;
jest.mock('@/lib/secureStore', () => ({ getToken: () => mockGetToken(), getSessionGeneration: () => mockGeneration, clearSession: () => mockClearSession() }));

import {
  IDLE_LIMIT_MS,
  HARD_EXPIRE_MS, enforceHardExpiry,
  LOCK_AFTER_BACKGROUND_MS,
  touchActivity,
  isSessionIdleExpired,
  enforceIdleTimeout,
  isSessionLocked,
  unlockSession,
  markBackgrounded,
  lockIfAwayTooLong,
  beginExternalActivity,
  endExternalActivity,
} from '@/lib/session';

beforeEach(() => {
  for (const k of Object.keys(mem)) delete mem[k];
  mockGetToken.mockReset();
  mockClearSession.mockReset();
  mockGeneration = 0;
});

describe('idle expiry', () => {
  it('is false when there is no session', async () => {
    mockGetToken.mockResolvedValue(null);
    expect(await isSessionIdleExpired()).toBe(false);
  });

  it('is false right after activity is stamped', async () => {
    mockGetToken.mockResolvedValue('tok');
    await touchActivity();
    expect(await isSessionIdleExpired()).toBe(false);
  });

  it('is true once activity is older than the idle limit', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem['lastActiveAt'] = String(Date.now() - IDLE_LIMIT_MS - 1000);
    expect(await isSessionIdleExpired()).toBe(true);
  });

  it('does not force out when there is no activity stamp yet', async () => {
    mockGetToken.mockResolvedValue('tok'); // e.g. just signed in
    expect(await isSessionIdleExpired()).toBe(false);
  });
});

describe('enforceIdleTimeout', () => {
  it('locks the session when idle-expired and reports it', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem['lastActiveAt'] = String(Date.now() - IDLE_LIMIT_MS - 1000);
    expect(await enforceIdleTimeout()).toBe(true);
    expect(await isSessionLocked()).toBe(true);
  });

  it('is a no-op when already locked', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem['z-locked'] = '1';
    expect(await enforceIdleTimeout()).toBe(false);
  });

  it('unlockSession clears the lock and stamps activity', async () => {
    mem['z-locked'] = '1';
    await unlockSession();
    expect(await isSessionLocked()).toBe(false);
    expect(mem['lastActiveAt']).toBeDefined();
  });
});

describe('cold start', () => {
  // A fresh JS process: the module-level unlock marker starts empty, exactly as
  // it does when a link or the app icon launches a killed app.
  const coldProcess = (): typeof import('@/lib/session') => {
    let fresh!: typeof import('@/lib/session');
    jest.isolateModules(() => { fresh = require('@/lib/session'); });
    return fresh;
  };

  it('asks to unlock a stored session even with no activity or background stamps', async () => {
    // An iOS reinstall keeps the Keychain session but wipes AsyncStorage.
    mockGetToken.mockResolvedValue('tok');
    const s = coldProcess();
    expect(await s.enforceHardExpiry()).toBe(false);
    expect(await s.lockIfAwayTooLong()).toBe(false);
    expect(await s.enforceIdleTimeout()).toBe(false);
    expect(await s.isSessionLocked()).toBe(true);
    // Nothing is purged: the stored session is kept for the normal unlock.
    expect(mockClearSession).not.toHaveBeenCalled();
  });

  it('asks to unlock even when the last activity stamp is recent', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem.lastActiveAt = String(Date.now());
    expect(await coldProcess().isSessionLocked()).toBe(true);
  });

  it('opens once this process unlocks it, and a fresh sign-in with no stamp yet stays open', async () => {
    mockGetToken.mockResolvedValue('tok');
    const s = coldProcess();
    await s.unlockSession();
    expect(await s.isSessionLocked()).toBe(false);
    delete mem.lastActiveAt; // "just signed in, no stamp yet"
    expect(await s.isSessionIdleExpired()).toBe(false);
    expect(await s.enforceIdleTimeout()).toBe(false);
    expect(await s.isSessionLocked()).toBe(false);
  });

  it('keeps a later idle lock in force after an earlier unlock', async () => {
    mockGetToken.mockResolvedValue('tok');
    const s = coldProcess();
    await s.unlockSession();
    mem.lastActiveAt = String(Date.now() - IDLE_LIMIT_MS - 1000);
    expect(await s.enforceIdleTimeout()).toBe(true);
    expect(await s.isSessionLocked()).toBe(true);
  });

  it('does not carry an unlock over to a replaced or signed-out session', async () => {
    mockGetToken.mockResolvedValue('tok');
    const s = coldProcess();
    await s.unlockSession();
    mockGeneration += 1; // sign-out / another account stored without an unlock
    expect(await s.isSessionLocked()).toBe(true);
  });

  it('has nothing to unlock without a stored session, so onboarding is not redirected', async () => {
    mockGetToken.mockResolvedValue(null);
    expect(await coldProcess().isSessionLocked()).toBe(false);
  });

  it('lets an unlock that lands during the keychain read win', async () => {
    const s = coldProcess();
    mockGetToken.mockImplementationOnce(async () => { await s.unlockSession(); return 'tok'; });
    expect(await s.isSessionLocked()).toBe(false);
  });
});

describe('lockIfAwayTooLong', () => {
  it('does not lock for a brief background excursion', async () => {
    mockGetToken.mockResolvedValue('tok');
    await markBackgrounded();
    expect(await lockIfAwayTooLong()).toBe(false);
  });

  it('locks when away beyond the threshold with a live session', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem['z-bg-at'] = String(Date.now() - LOCK_AFTER_BACKGROUND_MS - 1000);
    expect(await lockIfAwayTooLong()).toBe(true);
    expect(await isSessionLocked()).toBe(true);
  });

  it('never locks during an external activity (camera/picker)', async () => {
    mockGetToken.mockResolvedValue('tok');
    mem['z-bg-at'] = String(Date.now() - LOCK_AFTER_BACKGROUND_MS - 1000);
    beginExternalActivity();
    expect(await lockIfAwayTooLong()).toBe(false);
    endExternalActivity();
  });
});


describe('hard expiry account isolation', () => {
  it('clears an abandoned session after seven days', async () => {
    mockGetToken.mockResolvedValue('old-token');
    mem.lastActiveAt = String(Date.now() - HARD_EXPIRE_MS - 1000);
    expect(await enforceHardExpiry()).toBe(true);
    expect(mockClearSession).toHaveBeenCalledTimes(1);
  });

  it('does not clear a new session after an old expiry check crosses an account switch', async () => {
    mem.lastActiveAt = String(Date.now() - HARD_EXPIRE_MS - 1000);
    mockGetToken.mockImplementationOnce(async () => { mockGeneration += 1; return 'old-token'; });
    expect(await enforceHardExpiry()).toBe(false);
    expect(mockClearSession).not.toHaveBeenCalled();
  });
});

import React from 'react';
import { Text } from 'react-native';
import renderer, { act } from 'react-test-renderer';
import AuthGuard from '@/components/AuthGuard';
import { enterAccount } from '@/lib/enterAccount';

// The real guard and the real session module: only storage, the keychain and
// navigation are stand-ins, so this is the decision a launch actually makes.
const mem: Record<string, string> = {};
jest.mock('@react-native-async-storage/async-storage', () => ({
  __esModule: true,
  default: {
    getItem: (k: string) => Promise.resolve(mem[k] ?? null),
    setItem: (k: string, v: string) => { mem[k] = v; return Promise.resolve(); },
    removeItem: (k: string) => { delete mem[k]; return Promise.resolve(); },
  },
}));
const mockGetToken = jest.fn<Promise<string | null>, []>();
let mockGeneration = 0;
jest.mock('@/lib/secureStore', () => ({
  getToken: () => mockGetToken(),
  getSessionGeneration: () => mockGeneration,
  clearSession: jest.fn(),
}));
const mockRedirect = jest.fn();
const mockReplace = jest.fn();
jest.mock('expo-router', () => ({
  Redirect: (props: unknown) => { mockRedirect(props); return null; },
  router: { replace: (...args: unknown[]) => mockReplace(...args) },
}));
const mockPendingApproval = jest.fn<Promise<string>, []>();
jest.mock('@/lib/pendingApproval', () => ({ pendingWhatsAppApproval: () => mockPendingApproval() }));
jest.mock('@/lib/notifications', () => ({
  registerForPushNotifications: async () => null,
  takePendingNotificationOpen: async () => false,
}));
jest.mock('@/components/design/Loading', () => ({ Loading: () => null }));
jest.mock('@/lib/theme', () => ({ useTheme: () => ({ c: { bg: '#fff' } }) }));

const trees: renderer.ReactTestRenderer[] = [];
async function mountGuarded() {
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<AuthGuard><Text>Balance ₦250,000.00</Text></AuthGuard>); });
  trees.push(tree);
  return tree;
}
const shows = (tree: renderer.ReactTestRenderer) => tree.root.findAllByType(Text).length > 0;

beforeEach(() => {
  for (const k of Object.keys(mem)) delete mem[k];
  jest.clearAllMocks();
  // A new generation per test: nothing this process unlocked earlier counts,
  // which is the state a cold start (a launch by link) begins in.
  mockGeneration += 1;
  mockGetToken.mockResolvedValue('stored-session');
  mockPendingApproval.mockResolvedValue('');
});

afterEach(() => {
  while (trees.length) { const tree = trees.pop(); act(() => tree?.unmount()); }
});

it('asks a cold start opened straight into an account screen to unlock, with no activity stamps', async () => {
  const tree = await mountGuarded();
  expect(mockRedirect).toHaveBeenCalledWith({ href: '/signin' });
  expect(shows(tree)).toBe(false);
});

it('asks to unlock even when the stored session was active a moment ago', async () => {
  mem.lastActiveAt = String(Date.now());
  const tree = await mountGuarded();
  expect(mockRedirect).toHaveBeenCalledWith({ href: '/signin' });
  expect(shows(tree)).toBe(false);
});

it('opens the account after a sign-in in this process, before any activity stamp exists', async () => {
  await enterAccount(() => true);
  delete mem.lastActiveAt;
  const tree = await mountGuarded();
  expect(mockRedirect).not.toHaveBeenCalled();
  expect(shows(tree)).toBe(true);
});

it('lands a WhatsApp approval link on the approval once the customer unlocks', async () => {
  mockPendingApproval.mockResolvedValue('ap1.signed');
  const before = await mountGuarded();
  expect(mockRedirect).toHaveBeenCalledWith({ href: '/signin' });
  expect(shows(before)).toBe(false);

  // /signin's fingerprint or password step ends here.
  await enterAccount(() => true);
  expect(mockReplace).toHaveBeenCalledWith({ pathname: '/waapprove', params: { token: 'ap1.signed' } });

  mockRedirect.mockClear();
  const after = await mountGuarded();
  expect(mockRedirect).not.toHaveBeenCalled();
  expect(shows(after)).toBe(true);
});

it('still sends a signed-out device to sign in', async () => {
  mockGetToken.mockResolvedValue(null);
  const tree = await mountGuarded();
  expect(mockRedirect).toHaveBeenCalledWith({ href: '/signin' });
  expect(shows(tree)).toBe(false);
});

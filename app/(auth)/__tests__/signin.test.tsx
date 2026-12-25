import React, { type ReactNode } from 'react';
import renderer, { act } from 'react-test-renderer';
import Signin from '@/app/(auth)/signin';

const mockPublicPost = jest.fn();
const mockStoreSession = jest.fn();
const mockRegisterPush = jest.fn();
const mockTakeNotification = jest.fn();
const mockReplace = jest.fn();
const mockGetToken = jest.fn();
const mockBioEnabled = jest.fn();
const mockAuthenticate = jest.fn();
let mockGeneration = 0;
const calls: string[] = [];

jest.mock('expo-router', () => ({
  router: { replace: (...args: unknown[]) => mockReplace(...args), push: jest.fn() },
  Link: ({ children }: { children: ReactNode }) => children,
}));
jest.mock('@react-native-async-storage/async-storage', () => ({
  __esModule: true, default: { setItem: jest.fn(async () => {}), getItem: jest.fn(async () => null) },
}));
jest.mock('@/lib/api', () => ({ publicPost: (...args: unknown[]) => mockPublicPost(...args) }));
jest.mock('@/lib/secureStore', () => ({
  storeSession: (...args: unknown[]) => { calls.push('storeSession'); return mockStoreSession(...args); },
  getToken: () => mockGetToken(),
  getRememberedIdentifier: async () => '',
  rememberIdentifier: async () => {},
  getSessionGeneration: () => mockGeneration,
}));
jest.mock('@/lib/session', () => ({
  enforceHardExpiry: async () => false,
  unlockSession: async () => { calls.push('unlockSession'); },
}));
jest.mock('@/lib/pendingApproval', () => ({ pendingWhatsAppApproval: async () => '' }));
jest.mock('@/lib/notifications', () => ({
  registerForPushNotifications: (...args: unknown[]) => { calls.push('registerPush'); return mockRegisterPush(...args); },
  takePendingNotificationOpen: () => mockTakeNotification(),
}));
jest.mock('@/lib/biometrics', () => ({
  isBiometricAvailable: async () => true,
  isBiometricEnabled: () => mockBioEnabled(),
  authenticate: (...args: unknown[]) => mockAuthenticate(...args),
}));
jest.mock('@/components/design/Notify', () => ({ notify: jest.fn() }));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/Brand', () => ({ ZLockup: () => null }));
jest.mock('@/components/design/Loading', () => ({ Loading: () => null }));
jest.mock('@/components/design/widgets', () => ({ Hero: ({ children }: { children: ReactNode }) => children }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: { ink1: '#111', ink3: '#333', brand: '#090', line: '#ddd' } }),
  font: { extrabold: 'x', regular: 'r', semibold: 's', bold: 'b' },
}));
jest.mock('@/components/design/ui', () => {
  const R = jest.requireActual<typeof import('react')>('react');
  const { View, TextInput, Pressable } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: ReactNode }) => R.createElement(View, null, children),
    Field: (props: any) => R.createElement(TextInput, { ...props, accessibilityLabel: props.label }),
    Btn: (props: any) => R.createElement(Pressable, { onPress: props.onPress, accessibilityLabel: props.label }),
  };
});

const field = (tree: renderer.ReactTestRenderer, label: string) => tree.root.findByProps({ accessibilityLabel: label });

beforeEach(() => {
  jest.clearAllMocks();
  calls.length = 0;
  mockGeneration = 0;
  mockGetToken.mockResolvedValue(null);
  mockBioEnabled.mockResolvedValue(false);
  mockRegisterPush.mockResolvedValue('registered');
  mockTakeNotification.mockResolvedValue(false);
  mockPublicPost.mockResolvedValue({ ok: true, json: async () => ({ access_token: 'access', refresh_token: 'refresh' }) });
});

it('does not replace a newer session with a delayed password sign-in response', async () => {
  let finish!: (value: unknown) => void;
  mockPublicPost.mockReturnValue(new Promise(resolve => { finish = resolve; }));
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('old@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
  let signingIn!: Promise<void>;
  act(() => { signingIn = field(tree, 'Sign in').props.onPress(); });
  mockGeneration += 1;
  await act(async () => {
    finish({ ok: true, json: async () => ({ access_token: 'old-access' }) });
    await signingIn;
  });
  expect(mockStoreSession).not.toHaveBeenCalled();
  expect(mockReplace).not.toHaveBeenCalled();
  act(() => tree.unmount());
});

it('discards a password response after its sign-in screen was closed', async () => {
  let finish!: (value: unknown) => void;
  mockPublicPost.mockReturnValue(new Promise(resolve => { finish = resolve; }));
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('old@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
  let signingIn!: Promise<void>;
  act(() => { signingIn = field(tree, 'Sign in').props.onPress(); });
  act(() => tree.unmount());
  await act(async () => {
    finish({ ok: true, json: async () => ({ access_token: 'old-access' }) });
    await signingIn;
  });
  expect(mockStoreSession).not.toHaveBeenCalled();
  expect(mockReplace).not.toHaveBeenCalled();
});

it('does not unlock a replacement session when an earlier biometric prompt succeeds', async () => {
  mockGetToken.mockResolvedValue('old-access');
  mockBioEnabled.mockResolvedValue(true);
  let finish!: (value: boolean) => void;
  mockAuthenticate.mockReturnValue(new Promise(resolve => { finish = resolve; }));
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  expect(mockAuthenticate).toHaveBeenCalledTimes(1);
  mockGeneration += 1;
  await act(async () => { finish(true); });
  expect(calls).not.toContain('unlockSession');
  expect(mockReplace).not.toHaveBeenCalled();
  act(() => tree.unmount());
});

it('binds the push token to the account that just signed in, without prompting', async () => {
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('b@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
  await act(async () => { await field(tree, 'Sign in').props.onPress(); });
  expect(mockRegisterPush).toHaveBeenCalledWith(false);
  // Only once the new session is stored and unlocked, so the token binds to it.
  expect(calls.indexOf('registerPush')).toBeGreaterThan(calls.indexOf('storeSession'));
  expect(calls.indexOf('registerPush')).toBeGreaterThan(calls.indexOf('unlockSession'));
  expect(mockReplace).toHaveBeenCalledWith('/home');
});

it('still signs in when push registration fails', async () => {
  mockRegisterPush.mockRejectedValue(new Error('no network'));
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('b@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
  await act(async () => { await field(tree, 'Sign in').props.onPress(); });
  expect(mockReplace).toHaveBeenCalledWith('/home');
});

it('does not register for a failed sign-in', async () => {
  mockPublicPost.mockResolvedValue({ ok: false, json: async () => ({ message: 'Incorrect Details' }) });
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('b@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('wrong-pass'); });
  await act(async () => { await field(tree, 'Sign in').props.onPress(); });
  expect(mockRegisterPush).not.toHaveBeenCalled();
});


it('resumes a notification tap only after successful account authentication', async () => {
  mockTakeNotification.mockResolvedValue(true);
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('b@zitch.test'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
  await act(async () => { await field(tree, 'Sign in').props.onPress(); });
  expect(mockReplace).toHaveBeenCalledWith('/notifications');
  act(() => tree.unmount());
});

describe('sign-in failure messages', () => {
  const { notify } = jest.requireMock<{ notify: jest.Mock }>('@/components/design/Notify');
  const attempt = async () => {
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Signin />); });
    await act(async () => { field(tree, 'Email or phone').props.onChangeText('b@zitch.test'); });
    await act(async () => { field(tree, 'Password').props.onChangeText('secret-pass'); });
    await act(async () => { await field(tree, 'Sign in').props.onPress(); });
    act(() => tree.unmount());
  };

  it('keeps the server message for wrong credentials', async () => {
    mockPublicPost.mockResolvedValue({ ok: false, status: 401, json: async () => ({ message: 'Incorrect details' }) });
    await attempt();
    expect(notify).toHaveBeenCalledWith('Error', 'Incorrect details');
    expect(mockStoreSession).not.toHaveBeenCalled();
  });

  it.each([
    ['an HTML gateway page', 502, async () => { throw new SyntaxError('Unexpected token <'); }],
    ['a structured server fault', 500, async () => ({ message: 'Internal error' })],
    ['an empty gateway timeout', 504, async () => { throw new SyntaxError('Unexpected end of JSON input'); }],
    ['an unparseable 4xx body', 400, async () => { throw new SyntaxError('Unexpected token <'); }],
  ])('does not call %s a wrong password', async (_label, status, json) => {
    mockPublicPost.mockResolvedValue({ ok: false, status, json });
    await attempt();
    expect(notify).toHaveBeenCalledWith('Error', 'Zitch is temporarily unavailable. Please try again shortly.');
    expect(notify).not.toHaveBeenCalledWith('Error', 'Incorrect Details');
  });

  it('maps a WAF block to the same message the API layer uses', async () => {
    mockPublicPost.mockResolvedValue({
      ok: false, status: 403, json: async () => ({ message: 'You are not allowed to access this resource' }),
    });
    await attempt();
    expect(notify).toHaveBeenCalledWith('Error', 'A network security check blocked this request. Please try again in a moment.');
  });
});

it('sends a new-device sign-in to the face check without storing any session', async () => {
  const push = jest.requireMock('expo-router').router.push as jest.Mock;
  mockPublicPost.mockResolvedValue({ ok: true, status: 200, json: async () => ({ success: false, code: 'new_device_face_required', challenge: 'one-time' }) });
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Signin />); });
  await act(async () => { field(tree, 'Email or phone').props.onChangeText('08011112222'); });
  await act(async () => { field(tree, 'Password').props.onChangeText('pw'); });
  await act(async () => { await tree.root.findByProps({ accessibilityLabel: 'Sign in' }).props.onPress(); });
  expect(push).toHaveBeenCalledWith({ pathname: '/newdevice', params: { challenge: 'one-time', id: '08011112222' } });
  expect(mockStoreSession).not.toHaveBeenCalled();
  act(() => tree.unmount());
});

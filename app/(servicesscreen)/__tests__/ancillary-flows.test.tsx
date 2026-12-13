import React, { type ReactNode } from 'react';
import renderer, { act } from 'react-test-renderer';
import { Alert, AppState, Linking, Pressable, Share } from 'react-native';
import { Btn, Field, PinSheet, PillTabs, PickerSheet } from '@/components/design/ui';
import { notify } from '@/components/design/Notify';
import LinkWhatsApp from '@/app/(servicesscreen)/linkwhatsapp';
import Statement from '@/app/(servicesscreen)/statement';
import Limits from '@/app/(servicesscreen)/limits';
import Invite from '@/app/(servicesscreen)/invite';
import Support from '@/app/(servicesscreen)/support';
import Settings from '@/app/(servicesscreen)/settings';
import Insurance from '@/app/(servicesscreen)/insurance';
import Junior from '@/app/(servicesscreen)/junior';
import Movies from '@/app/(servicesscreen)/movies';
import Ussd from '@/app/(servicesscreen)/ussd';
import Water from '@/app/(servicesscreen)/water';
import Bnpl from '@/app/(servicesscreen)/bnpl';
import SafetyTips from '@/app/(servicesscreen)/safetytips';
import { router } from 'expo-router';
import { BANK_WHATSAPP } from '@/components/configFiles/links';
import { clearSession } from '@/lib/secureStore';

jest.mock('react-native/Libraries/Components/Pressable/Pressable', () => {
  const ReactActual = jest.requireActual('react');
  return { default: function MockPressable({ children, ...props }: any) {
    return ReactActual.createElement('View', props,
      typeof children === 'function' ? children({ pressed: false }) : children);
  } };
});

const mockApiJson = jest.fn();
const mockApiPost = jest.fn();
const mockRegisterNotifications = jest.fn();
const mockPushAvailability = jest.fn(() => 'available');
let mockSessionGeneration = 1;
const mockGetRefreshToken = jest.fn();
jest.mock('@/lib/notifications', () => ({
  registerForPushNotifications: (...args: unknown[]) => mockRegisterNotifications(...args),
  getPushAvailability: () => mockPushAvailability(),
}));
jest.mock('@/lib/api', () => ({ apiJson: (...args: unknown[]) => mockApiJson(...args), apiPost: (...args: unknown[]) => mockApiPost(...args) }));
jest.mock('@/lib/biometrics', () => ({ isBiometricAvailable: jest.fn(async () => true), isBiometricEnabled: jest.fn(async () => false), setBiometricEnabled: jest.fn(async () => {}), authenticate: jest.fn(async () => true) }));
jest.mock('@/lib/secureStore', () => ({ clearSession: jest.fn(async () => { mockSessionGeneration += 1; }), getSessionGeneration: () => mockSessionGeneration, getRefreshToken: () => mockGetRefreshToken() }));
jest.mock('expo-router', () => ({
  router: { back: jest.fn(), push: jest.fn(), replace: jest.fn() },
  useFocusEffect: (callback: () => void) => {
    const ReactActual = jest.requireActual<typeof import('react')>('react');
    ReactActual.useEffect(callback, [callback]);
  },
}));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn(async () => {}) }));
jest.mock('expo-linear-gradient', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { View } = jest.requireActual<typeof import('react-native')>('react-native');
  return { LinearGradient: ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children) };
});
jest.mock('@/components/design/Notify', () => ({ notify: jest.fn() }));
jest.mock('@/components/design/ZIcon', () => () => null);
// The WhatsApp screen shows the animated coil while it loads. Rendering the real one
// loads React Native's Animated stack inside the first test (2.5 s locally, past
// the 5 s budget on CI runners); like the other screen tests, stub the loader.
jest.mock('@/components/design/Loading', () => ({ Loading: () => null, LoadingMark: () => null, ZCoil: () => null }));
jest.mock('@/components/design/WhatsAppGlyph', () => ({ WhatsAppGlyph: () => null }));
jest.mock('@/components/design/widgets', () => ({ Hero: ({ children }: { children: ReactNode }) => children }));
jest.mock('@/components/AuthGuard', () => ({ children }: { children: ReactNode }) => children);
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: { brand: '#0FA295', ink1: '#111', ink2: '#222', ink3: '#333', line: '#ddd', surface: '#fff', heroGradient: ['#111', '#222'] }, theme: 'light' }),
  font: { bold: 'bold', extrabold: 'extrabold', regular: 'regular', semibold: 'semibold' },
  radius: { md: 12, lg: 20 }, iconTint: () => '#eee',
}));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Text, View, Pressable, TextInput } = jest.requireActual<typeof import('react-native')>('react-native');
  const Container = ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children);
  return {
    Screen: Container, Card: Container, NText: Text, Header: () => null, HeaderLink: () => null,
    Sheet: ({ children, open }: { children: ReactNode; open: boolean }) => open ? ReactActual.createElement(View, null, children) : null,
    money: (value: number) => `₦${value}`,
    Toggle: ({ on, onChange, disabled, accessibilityLabel }: { on: boolean; onChange: (value: boolean) => void; disabled?: boolean; accessibilityLabel?: string }) => ReactActual.createElement(Pressable, {
      accessibilityRole: 'switch', accessibilityLabel, accessibilityState: { checked: on, disabled: !!disabled },
      'aria-checked': on, 'aria-disabled': !!disabled, disabled, onPress: disabled ? undefined : () => onChange(!on),
    }),
    SelectRow: () => null, PinSheet: () => null, PillTabs: () => null, PickerSheet: () => null,
    Field: (props: object) => ReactActual.createElement(TextInput, props),
    ZItem: ({ title, sub, onPress, right }: { title: string; sub?: string; onPress: () => void; right?: ReactNode }) => ReactActual.createElement(View, null, ReactActual.createElement(Pressable, { accessibilityLabel: title, onPress }, ReactActual.createElement(Text, null, title), ReactActual.createElement(Text, null, sub)), right),
    Btn: ({ label, onPress, disabled }: { label: string; onPress: () => void; disabled?: boolean }) => ReactActual.createElement(Pressable, { accessibilityLabel: label, onPress, disabled }, ReactActual.createElement(Text, null, label)),
  };
});

let tree: renderer.ReactTestRenderer | undefined;
const render = async (element: React.ReactElement) => { await act(async () => { tree = renderer.create(element); }); return tree!; };
const button = (label: string) => tree!.root.findAllByType(Btn).find((b) => b.props.label === label)!;
const press = async (label: string) => { await act(async () => { await button(label).props.onPress(); }); };
const output = () => JSON.stringify(tree!.toJSON());
const limitState = { success: true, tier: 1, tier_transaction_limit: '50000', transaction_limit: '50000', daily_transfer_limit: '50000', daily_bill_limit: '35000', self_txn_limit: null };

beforeEach(() => {
  mockApiJson.mockReset();
  mockApiPost.mockReset();
  jest.clearAllMocks();
  mockPushAvailability.mockReturnValue('available');
  mockSessionGeneration = 1;
  mockGetRefreshToken.mockReset().mockResolvedValue('refresh-1');
  (clearSession as jest.Mock).mockReset().mockImplementation(async () => { mockSessionGeneration += 1; });
  AppState.currentState = 'active';
});
afterEach(() => { if (tree) act(() => tree!.unmount()); tree = undefined; jest.useRealTimers(); jest.restoreAllMocks(); });

it('requires a PIN before generating a WhatsApp link and sends the backend transaction_pin contract', async () => {
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/start/')
    ? { success: true, code: 'A'.repeat(32), wa_link: 'javascript:alert(1)', expires_in: 600 }
    : { success: true, linked: false });
  const open = jest.spyOn(Linking, 'openURL').mockResolvedValue(undefined);
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  expect(mockApiJson).toHaveBeenCalledTimes(1);
  expect(tree!.root.findByType(PinSheet).props.open).toBe(true);
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(mockApiJson).toHaveBeenCalledWith('/api/whatsapp/link/start/', { transaction_pin: '246810' }, 15000);
  expect(output()).toContain('A'.repeat(32));
  await press('Open WhatsApp');
  expect(open.mock.calls[0][0]).toMatch(/^https:\/\/wa\.me\/\d+\?text=LINK%20A+$/);
});

it('keeps a private WhatsApp link code bound to the official banking recipient', async () => {
  const code = 'A'.repeat(64);
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/start/')
    ? { success: true, code, wa_link: `https://wa.me/2348000000000?text=LINK%20${code}`, expires_in: 600 }
    : { success: true, linked: false });
  const open = jest.spyOn(Linking, 'openURL').mockResolvedValue(undefined);
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  await press('Open WhatsApp');
  expect(open).toHaveBeenCalledWith(`https://wa.me/${BANK_WHATSAPP}?text=LINK%20${code}`);
});

it('does not let an older status response replace a newly generated WhatsApp code', async () => {
  let resolveOldStatus!: (value: unknown) => void;
  let generated = 0;
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/start/')
    ? { success: true, code: (++generated === 1 ? 'A' : 'B').repeat(64), expires_in: 600 }
    : { success: true, linked: false });
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  mockApiJson.mockImplementation((path: string) => path.endsWith('/status/')
    ? new Promise((resolve) => { resolveOldStatus = resolve; })
    : Promise.resolve({ success: true, code: 'B'.repeat(64), expires_in: 600 }));
  await act(async () => { button("I've sent it — check now").props.onPress(); });
  await press('Generate a new code');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  await act(async () => { resolveOldStatus({ success: true, linked: true, masked_number: '••••1234' }); });
  expect(output()).toContain('B'.repeat(64));
  expect(output()).not.toContain('WhatsApp connected');
});

it('expires WhatsApp codes using the server TTL and permits regeneration without using the expired code', async () => {
  jest.useFakeTimers();
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/start/')
    ? { success: true, code: 'A'.repeat(32), expires_in: 30 }
    : { success: true, linked: false });
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  await act(async () => { jest.advanceTimersByTime(15000); });
  expect(mockApiJson.mock.calls.filter(([path]) => path.endsWith('/status/'))).toHaveLength(2);
  await act(async () => { jest.advanceTimersByTime(15000); });
  expect(button('Open WhatsApp').props.disabled).toBe(true);
  expect(output()).toContain('This code has expired');
  expect(output()).not.toContain('A'.repeat(32));
  const count = mockApiJson.mock.calls.length;
  await act(async () => { jest.advanceTimersByTime(60000); });
  expect(mockApiJson).toHaveBeenCalledTimes(count);
  await press('Generate a new code');
  expect(tree!.root.findByType(PinSheet).props.open).toBe(true);
});

it.each(['', 'newer'])('clears a retired or replaced WhatsApp link code (%s)', async (activeId) => {
  const code = 'A'.repeat(64);
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/start/')
    ? { success: true, code, pending_link_id: 'original', expires_in: 1800 }
    : { success: true, linked: false, pending_link_id: activeId });
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(output()).toContain('number registered with Zitch');
  expect(output()).toContain(code);
  await press("I've sent it — check now");
  expect(output()).not.toContain(code);
  expect(output()).toContain('no longer active');
  expect(button('Open WhatsApp').props.disabled).toBe(true);
});

it('discards a link response arriving after a session change', async () => {
  mockApiJson.mockResolvedValueOnce({ success: true, linked: false });
  await render(<LinkWhatsApp />);
  await press('Generate link code');
  mockApiJson.mockImplementationOnce(async () => {
    mockSessionGeneration += 1;
    return { success: true, code: 'B'.repeat(64), expires_in: 1800 };
  });
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(output()).not.toContain('B'.repeat(64));
  expect(button('Open WhatsApp')).toBeUndefined();
});

it('shows a retry after WhatsApp status fails instead of claiming the account is unlinked', async () => {
  mockApiJson.mockResolvedValueOnce({ success: false, message: 'Service unavailable' });
  await render(<LinkWhatsApp />);
  expect(output()).toContain('Service unavailable');
  expect(button('Generate link code')).toBeUndefined();
  mockApiJson.mockResolvedValue({ success: true, linked: true, masked_number: '••••1234' });
  await press('Try again');
  expect(output()).toContain('WhatsApp connected');
});

it('asks before unlinking WhatsApp and unlinks only on confirmation', async () => {
  mockApiJson.mockImplementation(async (path: string) => path.endsWith('/unlink/')
    ? { success: true }
    : { success: true, linked: true, masked_number: '••••1234' });
  const alert = jest.spyOn(Alert, 'alert').mockImplementation(() => {});
  await render(<LinkWhatsApp />);
  await press('Unlink WhatsApp');
  expect(alert).toHaveBeenCalledTimes(1);
  expect(mockApiJson.mock.calls.some(([path]) => path.endsWith('/unlink/'))).toBe(false);
  const buttons = alert.mock.calls[0][2] as { text: string; onPress?: () => void }[];
  buttons.find((b) => b.text === 'Cancel')?.onPress?.();
  expect(mockApiJson.mock.calls.some(([path]) => path.endsWith('/unlink/'))).toBe(false);
  await act(async () => { buttons.find((b) => b.text === 'Unlink')!.onPress!(); });
  expect(mockApiJson).toHaveBeenCalledWith('/api/whatsapp/link/unlink/', {}, 15000);
  expect(output()).toContain('Generate link code');
});

it('rejects impossible statement dates and accepts a real leap day without rollover', async () => {
  mockApiJson.mockResolvedValue({ success: true, email: 'owner@example.com' });
  await render(<Statement />);
  await act(async () => { tree!.root.findByType(PillTabs).props.onChange('custom'); });
  await act(async () => { tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityLabel?.startsWith('Start date,'))!.props.onPress(); });
  await act(async () => { tree!.root.findByType(Field).props.onChangeText('2026-02-31'); });
  await press('Set date');
  expect(notify).toHaveBeenCalledWith('Check the date', "That date doesn't exist.");
  await act(async () => { tree!.root.findByType(Field).props.onChangeText('2024-02-29'); });
  await press('Set date');
  expect(output()).toContain('29 Feb, 2024');
});

it('preserves an edited statement email when account lookup finishes late and excludes address from Excel', async () => {
  let resolveProfile!: (value: unknown) => void;
  mockApiJson.mockImplementation((path: string) => path === '/api/kyc/status/'
    ? new Promise((resolve) => { resolveProfile = resolve; }) : Promise.resolve({ success: true }));
  await render(<Statement />);
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Edit email address' }).props.onPress(); });
  await act(async () => { tree!.root.findByType(Field).props.onChangeText('accountant@example.com'); });
  await press('Save');
  await act(async () => { resolveProfile({ success: true, email: 'owner@example.com' }); });
  await act(async () => { tree!.root.findByType(PickerSheet).props.onPick('excel'); });
  await press('Continue');
  expect(mockApiJson).toHaveBeenCalledWith('/api/wallet/statement/request/', expect.objectContaining({ email: 'accountant@example.com', file_type: 'excel', include_address: false }));
});

it('shows the address on a PDF statement by default, and leaves it off when turned off', async () => {
  mockApiJson.mockResolvedValue({ success: true, email: 'owner@example.com' });
  await render(<Statement />);
  expect(tree!.root.findByProps({ accessibilityLabel: 'Address shown on statement' }).props.on).toBe(true);
  await act(async () => { tree!.root.findByType(PickerSheet).props.onPick('pdf'); });
  await press('Continue');
  expect(mockApiJson).toHaveBeenCalledWith('/api/wallet/statement/request/', expect.objectContaining({ email: 'owner@example.com', file_type: 'pdf', include_address: true }));
  mockApiJson.mockClear();
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Address shown on statement' }).props.onChange(false); });
  await press('Continue');
  expect(mockApiJson).toHaveBeenCalledWith('/api/wallet/statement/request/', expect.objectContaining({ file_type: 'pdf', include_address: false }));
});

it.each(['NaN', 'Infinity', '-1', '1.234', '1.2.3', '1,2', '50001'])('rejects invalid transaction limit %s', async (value) => {
  mockApiJson.mockResolvedValue(limitState);
  await render(<Limits />);
  await act(async () => { tree!.root.findByType(Field).props.onChangeText(value); });
  expect(button('Save limit').props.disabled).toBe(true);
});

it('retains a zero freeze and decimal limits without rounding, and sends a canonical PIN-authorized amount', async () => {
  mockApiJson.mockResolvedValue({ ...limitState, self_txn_limit: '0.00', transaction_limit: '0.00' });
  await render(<Limits />);
  expect(tree!.root.findByType(Field).props.value).toBe('0.00');
  expect(button('Remove my limit')).toBeDefined();
  await act(async () => { tree!.root.findByType(Field).props.onChangeText('1,234.56'); });
  expect(button('Save limit').props.disabled).toBe(false);
  await press('Save limit');
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(mockApiJson).toHaveBeenCalledWith('/api/limits/transaction/', { limit: '1234.56', pin: '246810' });
});

it('keeps the PIN sheet open with the message after a mistyped PIN, then saves on the right one', async () => {
  mockApiJson.mockResolvedValue(limitState);
  await render(<Limits />);
  await act(async () => { tree!.root.findByType(Field).props.onChangeText('20000'); });
  await press('Save limit');
  mockApiJson.mockResolvedValueOnce({ success: false, code: 'pin_incorrect', message: 'Incorrect PIN. 2 attempts left.' });
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('111111'); });
  expect(tree!.root.findByType(PinSheet).props.open).toBe(true);
  expect(tree!.root.findByType(PinSheet).props.error).toBe('Incorrect PIN. 2 attempts left.');
  expect(tree!.root.findByType(PinSheet).props.busy).toBe(false);
  expect(notify).not.toHaveBeenCalled();

  mockApiJson.mockResolvedValueOnce({ success: true, message: 'Transaction limit updated' });
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(mockApiJson).toHaveBeenLastCalledWith('/api/limits/', {}, 10000);
  expect(mockApiJson).toHaveBeenCalledWith('/api/limits/transaction/', { limit: '20000', pin: '246810' });
  expect(tree!.root.findByType(PinSheet).props.open).toBe(false);
  expect(notify).toHaveBeenCalledWith('Saved', 'Transaction limit updated');
});

it('still removes the limit on the retry after a wrong PIN, and opens a fresh sheet without the old error', async () => {
  mockApiJson.mockResolvedValue({ ...limitState, self_txn_limit: '10000.00', transaction_limit: '10000.00' });
  await render(<Limits />);
  await press('Remove my limit');
  mockApiJson.mockResolvedValueOnce({ success: false, code: 'pin_incorrect', message: 'Incorrect PIN' });
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('111111'); });
  expect(tree!.root.findByType(PinSheet).props.subtitle).toContain('remove your own limit');
  mockApiJson.mockResolvedValueOnce({ success: true });
  await act(async () => { await tree!.root.findByType(PinSheet).props.onComplete('246810'); });
  expect(mockApiJson).toHaveBeenCalledWith('/api/limits/transaction/', { limit: 'off', pin: '246810' });

  await press('Remove my limit');
  expect(tree!.root.findByType(PinSheet).props.error).toBe('');
});

it('disables limit edits after a failed fetch and provides a retry', async () => {
  mockApiJson.mockResolvedValueOnce({ success: false, message: 'No connection' });
  await render(<Limits />);
  expect(button('Save limit').props.disabled).toBe(true);
  expect(tree!.root.findByType(Field).props.editable).toBe(false);
  mockApiJson.mockResolvedValue(limitState);
  await press('Try again');
  expect(tree!.root.findByType(Field).props.editable).toBe(true);
});

it.each(['', ' ', false])('does not interpret a missing limit %j as a confirmed zero', async (invalid) => {
  mockApiJson.mockResolvedValue({ ...limitState, transaction_limit: invalid });
  await render(<Limits />);
  expect(output()).toContain('Could not load your current limits');
  expect(button('Save limit').props.disabled).toBe(true);
});

it.each([
  ['Insurance', Insurance], ['Junior', Junior], ['Movies', Movies],
  ['USSD', Ussd], ['Water', Water], ['BNPL', Bnpl],
] as const)('%s offers support without pretending to submit an unavailable product application', async (_name, Component) => {
  await render(<Component />);
  expect(output()).toMatch(/not available (?:in Zitch )?yet/);
  expect(button('Request a quote')).toBeUndefined();
  expect(button('Join the waitlist')).toBeUndefined();
  expect(button('Notify me at launch')).toBeUndefined();
  await press('Contact support');
  expect(router.push).toHaveBeenCalledWith('/support');
  expect(mockApiJson).not.toHaveBeenCalled();
});

it('lets customers report a mistaken transfer directly from the safety guidance', async () => {
  await render(<SafetyTips />);
  expect(output()).toContain('contact support immediately');
  expect(output()).not.toContain('Payments can’t be reversed once sent');
  await press('Contact support');
  expect(router.push).toHaveBeenCalledWith('/support');
});

it('shares the real website without a fabricated referral code, free-money claim or promised reward', async () => {
  const share = jest.spyOn(Share, 'share').mockResolvedValue({ action: Share.sharedAction });
  await render(<Invite />);
  expect(output()).not.toContain('ZITCH-FRIEND');
  expect(output()).not.toContain('earn rewards when');
  expect(output()).toContain('Invitations are not currently tracked for rewards.');
  await press('Share invite');
  expect(share).toHaveBeenCalledWith({ message: 'Explore Zitch: https://zitch.ng' });
});

it('opens support email directly on Android despite package-visibility canOpenURL false negatives', async () => {
  const canOpen = jest.spyOn(Linking, 'canOpenURL').mockResolvedValue(false);
  const open = jest.spyOn(Linking, 'openURL').mockResolvedValue(undefined);
  await render(<Support />);
  await act(async () => { await tree!.root.findByProps({ accessibilityLabel: 'Email support' }).props.onPress(); });
  expect(canOpen).not.toHaveBeenCalled();
  expect(open).toHaveBeenCalledWith('mailto:support@zitch.ng');
});


it('lists each setting once: password, PIN and biometrics live in Security Center', async () => {
  await render(<Settings />);
  // every row's title (switches carry their row's title too, so they're left out)
  const titles = tree!.root.findAll((n) => typeof n.type === 'string' && typeof n.props.accessibilityLabel === 'string' && n.props.accessibilityRole !== 'switch')
    .map((n) => n.props.accessibilityLabel as string);
  expect(new Set(titles).size).toBe(titles.length);
  expect(titles).toContain('Security Center');
  expect(output()).toContain('Password, transaction PIN and biometrics');
  expect(titles).not.toContain('Change Transaction PIN');
  expect(tree!.root.findAll((n) => n.props.accessibilityRole === 'switch' && /biometric/i.test(n.props.accessibilityLabel || ''))).toHaveLength(0);
  expect(titles).toContain('Dark mode');
  await act(async () => { tree!.root.findAll((n) => n.props.accessibilityLabel === 'Security Center' && typeof n.props.onPress === 'function')[0].props.onPress(); });
  expect(router.push).toHaveBeenCalledWith('/securitysetup');
});

it('suppresses a stale notification permission result after an account switch', async () => {
  let finish!: (result: string) => void;
  mockRegisterNotifications.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  const alert = jest.spyOn(Alert, 'alert');
  await render(<Settings />);
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Transaction alerts' }).props.onPress(); });
  mockSessionGeneration += 1;
  await act(async () => { finish('denied'); });
  expect(alert).not.toHaveBeenCalled();
  expect(notify).not.toHaveBeenCalled();
});

it('clears the local session even when logout cannot reach the server, with duplicate taps suppressed', async () => {
  let rejectLogout!: (error: Error) => void;
  mockApiPost.mockImplementation(() => new Promise((_resolve, reject) => { rejectLogout = reject; }));
  await render(<Settings />);
  const logout = tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityRole === 'button' && !p.props.accessibilityLabel)!;
  await act(async () => { logout.props.onPress(); logout.props.onPress(); });
  expect(mockApiPost).toHaveBeenCalledTimes(1);
  expect(mockApiPost).toHaveBeenCalledWith('/api/logout/', { refresh_token: 'refresh-1' }, 5000);
  await act(async () => { rejectLogout(new Error('Network unavailable')); });
  expect(clearSession).toHaveBeenCalledTimes(1);
  expect(router.replace).toHaveBeenCalledWith('/signin');
});

it('still signs out on the server and the device when the refresh token cannot be read', async () => {
  mockGetRefreshToken.mockRejectedValue(new Error('Keychain unavailable'));
  mockApiPost.mockResolvedValue({ ok: true });
  await render(<Settings />);
  const logout = tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityRole === 'button' && !p.props.accessibilityLabel)!;
  await act(async () => { logout.props.onPress(); });
  expect(mockApiPost).toHaveBeenCalledWith('/api/logout/', {}, 5000);
  expect(clearSession).toHaveBeenCalledTimes(1);
  expect(router.replace).toHaveBeenCalledWith('/signin');
});

it.each(['resolve', 'reject'])('does not clear a replacement session when an older logout request will %s', async (outcome) => {
  let resolveLogout!: (value: unknown) => void;
  let rejectLogout!: (error: Error) => void;
  mockApiPost.mockImplementation(() => new Promise((resolve, reject) => { resolveLogout = resolve; rejectLogout = reject; }));
  await render(<Settings />);
  const logout = tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityRole === 'button' && !p.props.accessibilityLabel)!;
  await act(async () => { logout.props.onPress(); });
  mockSessionGeneration += 1;
  await act(async () => {
    if (outcome === 'resolve') resolveLogout({ ok: true });
    else rejectLogout(new Error('The session changed'));
  });
  expect(clearSession).not.toHaveBeenCalled();
  expect(router.replace).not.toHaveBeenCalled();
  expect(notify).not.toHaveBeenCalled();
});

it('does not navigate a newly signed-in session away after old logout cleanup completes', async () => {
  let finishClear!: () => void;
  mockApiPost.mockResolvedValue({ ok: true });
  (clearSession as jest.Mock).mockImplementation(() => {
    mockSessionGeneration += 1;
    return new Promise<void>((resolve) => { finishClear = resolve; });
  });
  await render(<Settings />);
  const logout = tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityRole === 'button' && !p.props.accessibilityLabel)!;
  await act(async () => { logout.props.onPress(); });
  expect(clearSession).toHaveBeenCalledTimes(1);
  mockSessionGeneration += 1;
  await act(async () => { finishClear(); });
  expect(router.replace).not.toHaveBeenCalled();
  expect(notify).not.toHaveBeenCalled();
});

it('does not clear a session after the initiating Settings screen unmounts', async () => {
  let resolveLogout!: (value: unknown) => void;
  mockApiPost.mockImplementation(() => new Promise((resolve) => { resolveLogout = resolve; }));
  await render(<Settings />);
  const logout = tree!.root.findAllByType(Pressable).find((p) => p.props.accessibilityRole === 'button' && !p.props.accessibilityLabel)!;
  await act(async () => { logout.props.onPress(); });
  act(() => { tree!.unmount(); });
  tree = undefined;
  await act(async () => { resolveLogout({ ok: true }); });
  expect(clearSession).not.toHaveBeenCalled();
  expect(router.replace).not.toHaveBeenCalled();
});


it('allows returning customers to enable transaction alerts with an explicit permission request', async () => {
  mockRegisterNotifications.mockResolvedValue('registered');
  await render(<Settings />);
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Transaction alerts' }).props.onPress(); });
  expect(mockRegisterNotifications).toHaveBeenCalledWith(true);
  expect(notify).toHaveBeenCalledWith('Device registered', expect.any(String));
});

it('explains a build without push support before attempting permission or registration', async () => {
  mockPushAvailability.mockReturnValue('not-configured');
  await render(<Settings />);
  expect(output()).toContain('Push alerts unavailable in this build');
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Transaction alerts' }).props.onPress(); });
  expect(mockRegisterNotifications).not.toHaveBeenCalled();
  expect(notify).toHaveBeenCalledWith('Alerts unavailable', expect.stringContaining('not available in this build'));
});

it('offers phone notification settings when permission was denied', async () => {
  mockRegisterNotifications.mockResolvedValue('denied');
  const alert = jest.spyOn(Alert, 'alert');
  await render(<Settings />);
  await act(async () => { tree!.root.findByProps({ accessibilityLabel: 'Transaction alerts' }).props.onPress(); });
  expect(alert).toHaveBeenCalledWith('Notifications are off', expect.any(String), expect.arrayContaining([
    expect.objectContaining({ text: 'Open settings', onPress: expect.any(Function) }),
  ]));
});

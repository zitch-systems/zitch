import React, { type ReactNode } from 'react';
import { Text } from 'react-native';
import renderer, { act } from 'react-test-renderer';
import SendMoney from '@/app/(servicesscreen)/sendmoney';

let mockGeneration = 0;
const mockResolveLegacy = jest.fn();
const mockResolveBank = jest.fn();
const mockNotify = jest.fn();
const mockAcquireSpendAttempt = jest.fn();
const mockClearSpendAttempt = jest.fn();
const mockClassifySpendResponse = jest.fn();
const mockSendLegacy = jest.fn();
const mockSendBank = jest.fn();
const mockCharge = jest.fn();
const mockBiometricAvailable = jest.fn();
const mockAuthenticate = jest.fn();
const mockGetToken = jest.fn();
const mockApiPost = jest.fn();
const mockRouterPush = jest.fn();
const mockReloadWallet = jest.fn();
const originalFetch = global.fetch;
let mockSearchParams: Record<string, string> = {};

// These tests exercise recipient binding, not native scrolling. RN's default
// ScrollView Jest mock imports the full native/Animated implementation lazily
// when beneficiaries first render. Cold CI workers can spend the entire test
// deadline transforming that unrelated graph. Keep this native boundary light
// while preserving its children, props and recipient press handlers.
jest.mock('react-native/Libraries/Components/ScrollView/ScrollView', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { View } = jest.requireActual<typeof import('react-native')>('react-native');
  return { default: function MockScrollView({ children, ...props }: { children?: ReactNode }) {
    return ReactActual.createElement(View, props, children);
  } };
});

jest.mock('expo-router', () => ({
  router: { back: jest.fn(), push: (...args: unknown[]) => mockRouterPush(...args), replace: jest.fn() },
  useLocalSearchParams: () => mockSearchParams,
}));
jest.mock('@/lib/secureStore', () => ({ getSessionGeneration: () => mockGeneration, getToken: (...args: unknown[]) => mockGetToken(...args) }));
jest.mock('@/lib/api', () => ({ publicPost: (path: string, body: unknown) => global.fetch(path, { body: JSON.stringify(body) }), apiPost: (...args: unknown[]) => mockApiPost(...args) }));
jest.mock('@/lib/pendingSpend', () => ({
  acquireSpendAttempt: (...args: unknown[]) => mockAcquireSpendAttempt(...args),
  clearSpendAttempt: (...args: unknown[]) => mockClearSpendAttempt(...args),
}));
jest.mock('@/lib/spendOutcome', () => ({
  classifySpendResponse: (...args: unknown[]) => mockClassifySpendResponse(...args),
  isRecoveredSpendResponse: jest.fn(),
}));
jest.mock('@/lib/services/transfers', () => ({
  transfersService: {
    resolve: (...args: unknown[]) => mockResolveBank(...args),
    resolveLegacy: (...args: unknown[]) => mockResolveLegacy(...args),
    send: (...args: unknown[]) => mockSendBank(...args),
    charge: (...args: unknown[]) => mockCharge(...args),
    sendLegacy: (...args: unknown[]) => mockSendLegacy(...args),
  },
}));
jest.mock('@/lib/biometrics', () => ({
  isBiometricAvailable: (...args: unknown[]) => mockBiometricAvailable(...args),
  authenticate: (...args: unknown[]) => mockAuthenticate(...args),
}));
jest.mock('@/lib/wallet', () => ({
  useWallet: () => ({ balance: 200000, billPaymentsAvailable: true, transfersAvailable: true, reload: (...args: unknown[]) => mockReloadWallet(...args) }),
}));
jest.mock('@/components/design/Notify', () => ({ notify: (...args: unknown[]) => mockNotify(...args) }));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/Receipt', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Text: NativeText, View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    __esModule: true,
    default: ({ title, message, status, footer }: {
      title: string; message: string; status: string; footer?: ReactNode;
    }) => ReactActual.createElement(
      View,
      null,
      ReactActual.createElement(NativeText, null, title),
      ReactActual.createElement(NativeText, null, message),
      ReactActual.createElement(NativeText, null, status),
      footer,
    ),
  };
});
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: {
    brand: '#0FA295', brandDeep: '#08766d', red: '#c00', ink1: '#111', ink2: '#222',
    ink3: '#333', line: '#ddd', surface: '#fff',
  } }),
  font: { bold: 'bold', extrabold: 'extrabold', regular: 'regular', semibold: 'semibold', medium: 'medium' },
}));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const {
    Pressable, Text: NativeText, TextInput, View,
  } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children),
    Header: () => null,
    Field: ({ label, placeholder, value, onChangeText, onFocus, onBlur, suffix, accessibilityLabel }: {
      label?: string; placeholder?: string; value: string; onChangeText?: (value: string) => void;
      onFocus?: () => void; onBlur?: () => void; suffix?: ReactNode; accessibilityLabel?: string;
    }) => ReactActual.createElement(
      View,
      null,
      ReactActual.createElement(TextInput, {
        accessibilityLabel: accessibilityLabel || label || placeholder,
        value,
        onChangeText,
        onFocus,
        onBlur,
      }),
      suffix,
    ),
    Btn: ({ label, onPress, disabled }: { label: string; onPress: () => void; disabled?: boolean }) =>
      ReactActual.createElement(
        Pressable,
        { accessibilityLabel: label, onPress, disabled },
        ReactActual.createElement(NativeText, null, label),
      ),
    Sheet: ({ open, children, header }: { open: boolean; children: ReactNode; header?: ReactNode }) => open
      ? ReactActual.createElement(View, null, header, children)
      : null,
    PinPad: ({ onComplete }: { onComplete: (pin: string) => void }) =>
      ReactActual.createElement(Pressable, {
        accessibilityLabel: 'Submit PIN',
        onPress: () => onComplete('1234'),
      }),
    money: (amount: number) => `₦${amount.toLocaleString()}`,
    Naira: ({ children }: { children?: ReactNode }) => ReactActual.createElement(NativeText, null, children),
  };
});
jest.mock('@/components/design/flowkit', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Pressable, Text: NativeText, View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Label: ({ children }: { children: ReactNode }) => ReactActual.createElement(NativeText, null, children),
    Segmented: ({ options, onChange }: { options: { v: string; label: string }[]; onChange: (v: string) => void }) =>
      ReactActual.createElement(
        View,
        null,
        ...options.map((option) => ReactActual.createElement(
          Pressable,
          { key: option.v, accessibilityLabel: option.label, onPress: () => onChange(option.v) },
          ReactActual.createElement(NativeText, null, option.label),
        )),
      ),
    QuickAmounts: () => null,
    ConfirmSheet: ({ open, onPay, total, rows, quoteState, onRetryQuote }: {
      quoteState?: string; onRetryQuote?: () => void;
      open: boolean; onPay: () => void; total: number; rows: [string, string][];
    }) => open
      // total/rows ride along so tests can read what the sheet would show.
      ? ReactActual.createElement(Pressable, {
        accessibilityLabel: quoteState === 'failed' ? 'Retry fee check' : 'Confirm transfer',
        onPress: quoteState === 'failed' ? onRetryQuote : onPay,
        total,
        rows,
      } as React.ComponentProps<typeof Pressable> & { total: number; rows: [string, string][] })
      : null,
    BalanceHint: () => null,
    Monogram: () => null,
    BankLogo: ({ logo }: { logo?: string }) => ReactActual.createElement(View, { testID: 'bank-logo', logo } as object),
  };
});

const control = (tree: renderer.ReactTestRenderer, label: string) =>
  tree.root.findByProps({ accessibilityLabel: label });

const pressAncestor = (node: renderer.ReactTestInstance) => {
  let current = node.parent;
  while (current && typeof current.props.onPress !== 'function') current = current.parent;
  if (!current) throw new Error('No pressable ancestor found');
  return current.props.onPress();
};

const pressText = (tree: renderer.ReactTestRenderer, label: string) => {
  const node = tree.root.findAllByType(Text).find((candidate) => candidate.props.children === label);
  if (!node) throw new Error(`No text found for ${label}`);
  return pressAncestor(node);
};

const loadBankCatalogue = () => {
  mockGetToken.mockResolvedValue('session-token');
  global.fetch = jest.fn(async () => ({
    json: async () => ({
      banks: [
        { code: 'bank-a', name: 'Bank A', color: '#111111' },
        { code: 'bank-b', name: 'Bank B', color: '#222222' },
      ],
    }),
  })) as any;
  mockApiPost.mockResolvedValue({ json: async () => ({ beneficiaries: [] }) });
};

describe('SendMoney recipient response binding', () => {
  beforeEach(() => {
    mockGeneration = 0;
    mockSearchParams = {};
    mockResolveLegacy.mockReset();
    mockResolveBank.mockReset();
    mockNotify.mockReset();
    mockAcquireSpendAttempt.mockReset();
    mockClearSpendAttempt.mockReset();
    mockClassifySpendResponse.mockReset();
    mockSendLegacy.mockReset();
    mockCharge.mockReset().mockResolvedValue({ success: true, fee: '10.75', total: '0' });
    mockBiometricAvailable.mockReset().mockResolvedValue(false);
    mockAuthenticate.mockReset().mockResolvedValue(false);
    mockGetToken.mockReset().mockResolvedValue(null);
    mockApiPost.mockReset();
    mockRouterPush.mockReset();
    mockReloadWallet.mockReset();
    global.fetch = originalFetch;
  });

  afterEach(() => {
    jest.useRealTimers();
    global.fetch = originalFetch;
  });

  it('keeps a scanned 11-digit phone in Zitch mode without truncating to a bank account', async () => {
    mockSearchParams = { identifier: '08012345678', mode: 'zitch' };
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    expect(control(tree, 'Zitch tag or phone').props.value).toBe('08012345678');
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Account number' })).toHaveLength(0);
    expect(control(tree, 'Continue').props.disabled).toBe(true);
    act(() => tree.unmount());
  });

  it('holds Continue below the server transfer minimum and releases it at the minimum', async () => {
    mockSearchParams = { identifier: '08012345678', mode: 'zitch' };
    mockResolveLegacy.mockResolvedValue({ success: true, name: 'Ada Eze', recipient_key: 'acct-1' });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Enter amount').props.onChangeText('49'); });
    expect(control(tree, 'Continue').props.disabled).toBe(true);
    await act(async () => { control(tree, 'Enter amount').props.onChangeText('50'); });
    expect(control(tree, 'Continue').props.disabled).toBe(false);
    act(() => tree.unmount());
  });

  it('requires saved Zitch aliases to resolve to an immutable recipient before a send', async () => {
    loadBankCatalogue();
    mockApiPost.mockResolvedValue({ json: async () => ({ beneficiaries: [{ id: 1, name: 'Saved Recipient', account_number: '08012345678', bank_name: 'Zitch', initials: 'SR' }] }) });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { pressText(tree, 'Saved Recipient'); });
    await act(async () => { control(tree, 'Enter amount').props.onChangeText('1000'); });
    expect(control(tree, 'Zitch tag or phone').props.value).toBe('08012345678');
    expect(control(tree, 'Continue').props.disabled).toBe(true);
    expect(control(tree, 'Confirm recipient')).toBeTruthy();
    act(() => tree.unmount());
  });

  it('does not apply a late recipient response to an edited identifier', async () => {
    let resolveFirst!: (value: unknown) => void;
    const first = new Promise((resolve) => { resolveFirst = resolve; });
    mockResolveLegacy
      .mockReturnValueOnce(first)
      .mockResolvedValueOnce({
        success: true,
        name: 'Current Recipient',
        phone: '08020000002',
        recipient_key: 'recipient-key-2',
      });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08010000001');
    });

    let firstRequest!: Promise<void>;
    await act(async () => {
      firstRequest = control(tree, 'Confirm recipient').props.onPress();
      await Promise.resolve();
    });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000002');
    });
    await act(async () => {
      resolveFirst({
        success: true,
        name: 'Stale Recipient',
        phone: '08010000001',
        recipient_key: 'recipient-key-1',
      });
      await firstRequest;
    });

    expect(control(tree, 'Continue').props.disabled).toBe(true);
    expect(control(tree, 'Confirm recipient')).toBeTruthy();
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Stale Recipient'))).toBe(false);

    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Enter amount').props.onChangeText('1000'); });

    expect(control(tree, 'Continue').props.disabled).toBe(false);
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Current Recipient'))).toBe(true);
    expect(mockResolveLegacy.mock.calls.map((call) => call[0])).toEqual([
      '08010000001',
      '08020000002',
    ]);
  });

  it('does not enable payment without the backend opaque recipient key', async () => {
    mockResolveLegacy.mockResolvedValueOnce({
      success: true,
      name: 'Legacy Recipient',
      phone: '08020000002',
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000002');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });

    expect(control(tree, 'Continue').props.disabled).toBe(true);
    expect(mockNotify).toHaveBeenCalledWith(
      'Unable to confirm recipient',
      'Refresh the app and confirm this recipient again.',
    );
  });

  it('binds a manual bank-name response to the latest account and bank selection', async () => {
    jest.useFakeTimers();
    loadBankCatalogue();
    let resolveFirst!: (value: unknown) => void;
    const first = new Promise((resolve) => { resolveFirst = resolve; });
    mockResolveBank
      .mockReturnValueOnce(first)
      .mockResolvedValueOnce({ success: true, name: 'Current Holder' });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<SendMoney />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => {
      control(tree, 'Account number').props.onChangeText('0123456789');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });

    let firstRequest!: Promise<void>;
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    await act(async () => {
      firstRequest = pressText(tree, 'Bank A');
      await Promise.resolve();
    });
    expect(control(tree, 'Continue').props.disabled).toBe(true);

    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    await act(async () => { await pressText(tree, 'Bank B'); });
    expect(control(tree, 'Continue').props.disabled).toBe(false);
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Current Holder'))).toBe(true);

    await act(async () => {
      resolveFirst({ success: true, name: 'Stale Holder' });
      await firstRequest;
    });
    expect(control(tree, 'Continue').props.disabled).toBe(false);
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Stale Holder'))).toBe(false);
    expect(mockResolveBank.mock.calls).toEqual([
      ['0123456789', 'bank-a'],
      ['0123456789', 'bank-b'],
    ]);
    act(() => tree.unmount());
  });

  it('lists several bank matches most probable first, tagging only the top one', async () => {
    jest.useFakeTimers();
    loadBankCatalogue();
    mockResolveBank.mockResolvedValue({
      success: true,
      matches: [
        { bank: 'bank-b', bank_name: 'Bank B', name: 'Likely Holder', likely: true },
        { bank: 'bank-a', bank_name: 'Bank A', name: 'Other Holder' },
      ],
    });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<SendMoney />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => { control(tree, 'Account number').props.onChangeText('0123456789'); });
    await act(async () => { jest.advanceTimersByTime(600); await Promise.resolve(); await Promise.resolve(); });
    expect(mockResolveBank).toHaveBeenCalledWith('0123456789');
    const names = tree.root.findAllByType(Text).map((n) => n.props.children)
      .filter((t) => t === 'Bank B' || t === 'Bank A');
    expect(names[0]).toBe('Bank B');
    const tags = tree.root.findAll((n) => n.props.testID === 'bank-match-likely' && typeof n.type === 'string');
    expect(tags).toHaveLength(1);
    await act(async () => { pressText(tree, 'Likely Holder'); });
    expect(tree.root.findAll((n) => n.props.testID === 'bank-match-likely')).toHaveLength(0);
    act(() => tree.unmount());
  });

  it('asks the banks again from Try again after the name check was unavailable', async () => {
    jest.useFakeTimers();
    loadBankCatalogue();
    mockResolveBank
      .mockResolvedValueOnce({ success: false, message: 'The bank could not verify the recipient right now. Try again shortly.' })
      .mockResolvedValueOnce({ success: true, matches: [{ bank: 'bank-a', bank_name: 'Bank A', name: 'Ada Eze' }] });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<SendMoney />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => { control(tree, 'Account number').props.onChangeText('0123456789'); });
    await act(async () => { jest.advanceTimersByTime(600); await Promise.resolve(); await Promise.resolve(); });
    expect(tree.root.findAllByType(Text).some((n) => String(n.props.children).startsWith('The bank could not verify'))).toBe(true);
    await act(async () => { pressText(tree, 'Try again'); });
    await act(async () => { jest.advanceTimersByTime(600); await Promise.resolve(); await Promise.resolve(); });
    expect(mockResolveBank.mock.calls).toEqual([['0123456789'], ['0123456789']]);
    expect(tree.root.findAllByType(Text).some((n) => n.props.children?.[1] === 'Ada Eze' || n.props.children === '✓ Ada Eze')).toBe(true);
    act(() => tree.unmount());
  });

  it('keeps bank transfer disabled when manual holder-name verification fails', async () => {
    jest.useFakeTimers();
    loadBankCatalogue();
    mockResolveBank.mockResolvedValueOnce({ success: false, message: 'Name enquiry unavailable' });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<SendMoney />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => {
      control(tree, 'Account number').props.onChangeText('0123456789');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    await act(async () => { await pressText(tree, 'Bank A'); });

    expect(control(tree, 'Continue').props.disabled).toBe(true);
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Name enquiry unavailable'))).toBe(true);
    act(() => tree.unmount());
  });

  it('retries a missing bank fee before confirming and sends the reviewed total', async () => {
    jest.useFakeTimers();
    mockCharge.mockRejectedValueOnce(new Error('offline'));
    mockAcquireSpendAttempt.mockResolvedValueOnce('bank-attempt');
    mockSendBank.mockResolvedValueOnce({ pending: true });
    mockClassifySpendResponse.mockReturnValueOnce('pending');
    loadBankCatalogue();
    mockResolveBank.mockResolvedValueOnce({ success: true, name: 'Fee Holder' });
    mockCharge.mockResolvedValueOnce({ success: true, fee: '10.75', total: '1010.75' });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<SendMoney />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => {
      control(tree, 'Account number').props.onChangeText('0123456789');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    await act(async () => { await pressText(tree, 'Bank A'); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });

    expect(tree.root.findAllByProps({ accessibilityLabel: 'Submit PIN' })).toHaveLength(0);
    await act(async () => { control(tree, 'Retry fee check').props.onPress(); });
    expect(mockCharge).toHaveBeenCalledTimes(2);
    expect(mockCharge).toHaveBeenCalledWith(1000, 'bank-a');
    const sheet = control(tree, 'Confirm transfer');
    expect(sheet.props.total).toBe(1010.75);
    expect(sheet.props.rows).toEqual(expect.arrayContaining([['Bank fee', '₦10.75']]));
    await act(async () => { sheet.props.onPress(); jest.advanceTimersByTime(320); });
    await act(async () => { await control(tree, 'Submit PIN').props.onPress(); });
    expect(mockSendBank).toHaveBeenCalledWith(expect.objectContaining({ expected_total: '1010.75' }));
    act(() => tree.unmount());
  });

  it('asks for no bank fee on a transfer to another Zitch customer', async () => {
    mockResolveLegacy.mockResolvedValueOnce({
      success: true, name: 'Zitch Friend', recipient_key: 'recipient-key-friend',
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000003');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });

    expect(mockCharge).not.toHaveBeenCalled();
    expect(control(tree, 'Confirm transfer').props.total).toBe(1000);
    act(() => tree.unmount());
  });

  it('does not claim pending or dispatch when biometric authorization fails locally', async () => {
    jest.useFakeTimers();
    mockResolveLegacy.mockResolvedValueOnce({
      success: true,
      name: 'Large Recipient',
      recipient_key: 'recipient-key-large',
    });
    mockBiometricAvailable.mockResolvedValueOnce(true);
    mockAuthenticate.mockRejectedValueOnce(new Error('biometric service unavailable'));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000002');
      control(tree, 'Enter amount').props.onChangeText('100000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });
    await act(async () => {
      control(tree, 'Confirm transfer').props.onPress();
      jest.advanceTimersByTime(320);
    });
    await act(async () => { await control(tree, 'Submit PIN').props.onPress(); });

    // The step-up is a money prompt: the device passcode may not satisfy it.
    expect(mockAuthenticate).toHaveBeenCalledWith(expect.any(String), true);
    expect(mockAcquireSpendAttempt).not.toHaveBeenCalled();
    expect(mockSendLegacy).not.toHaveBeenCalled();
    expect(mockNotify).toHaveBeenCalledWith(
      'Unable to start transfer',
      'Could not safely prepare or authorize this request. Please try again.',
    );
    expect(control(tree, 'Continue')).toBeTruthy();
    act(() => tree.unmount());
  });

  it('keeps an under-review P2P attempt durable and opens live status by reference', async () => {
    jest.useFakeTimers();
    mockResolveLegacy.mockResolvedValueOnce({
      success: true,
      name: 'Review Recipient',
      recipient_key: 'recipient-key-review',
    });
    mockAcquireSpendAttempt.mockResolvedValueOnce('durable-transfer-key');
    mockSendLegacy.mockResolvedValueOnce({
      pending: true,
      under_review: true,
      reference: 'P2P-REVIEW-1',
      message: 'We are confirming the final outcome. Do not send this transfer again.',
    });
    mockClassifySpendResponse.mockReturnValueOnce('pending');

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000002');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });
    await act(async () => {
      control(tree, 'Confirm transfer').props.onPress();
      jest.advanceTimersByTime(320);
    });
    await act(async () => { await control(tree, 'Submit PIN').props.onPress(); });

    expect(mockAcquireSpendAttempt).toHaveBeenCalledWith(
      'zitch-transfer',
      'recipient-key-review|1000',
    );
    expect(mockSendLegacy).toHaveBeenCalledWith(expect.objectContaining({
      recipient_key: 'recipient-key-review',
      idempotency_key: 'durable-transfer-key',
    }));
    expect(mockClearSpendAttempt).not.toHaveBeenCalled();
    expect(mockReloadWallet).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(tree.toJSON())).toContain('Transfer under review');
    expect(JSON.stringify(tree.toJSON())).toContain('Do not send this transfer again');

    await act(async () => { control(tree, 'View transfer status').props.onPress(); });
    expect(mockRouterPush).toHaveBeenCalledWith({
      pathname: '/txndetail',
      params: expect.objectContaining({
        reference: 'P2P-REVIEW-1',
        status: 'Under review',
        underReview: '1',
        spendScope: 'zitch-transfer',
        spendFingerprint: 'recipient-key-review|1000',
        spendKey: 'durable-transfer-key',
      }),
    });
    act(() => tree.unmount());
  });

  it('dispatches only once when the PIN completion callback fires twice', async () => {
    jest.useFakeTimers();
    mockResolveLegacy.mockResolvedValueOnce({
      success: true,
      name: 'One Recipient',
      recipient_key: 'recipient-key-once',
    });
    mockAcquireSpendAttempt.mockResolvedValue('same-durable-key');
    let finishSend!: (value: unknown) => void;
    mockSendLegacy.mockReturnValue(new Promise((resolve) => { finishSend = resolve; }));
    mockClassifySpendResponse.mockReturnValue('pending');

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000002');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });
    await act(async () => {
      control(tree, 'Confirm transfer').props.onPress();
      jest.advanceTimersByTime(320);
    });

    await act(async () => {
      const submit = control(tree, 'Submit PIN');
      void submit.props.onPress();
      void submit.props.onPress();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mockAcquireSpendAttempt).toHaveBeenCalledTimes(1);
    expect(mockSendLegacy).toHaveBeenCalledTimes(1);

    await act(async () => {
      finishSend({ pending: true, reference: 'P2P-PENDING-1' });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mockClearSpendAttempt).not.toHaveBeenCalled();
    act(() => tree.unmount());
  });
  it.each(['resolve', 'reject'])('ignores a late transfer %s after the customer signs into another account', async (completion) => {
    jest.useFakeTimers();
    mockSearchParams = { identifier: '08012345678', mode: 'zitch' };
    mockResolveLegacy.mockResolvedValue({ success: true, name: 'Recipient', recipient_key: 'recipient-key' });
    mockAcquireSpendAttempt.mockResolvedValue('old-account-key');
    let finish!: (value: unknown) => void;
    let fail!: (error: Error) => void;
    mockSendLegacy.mockReturnValue(new Promise((resolve, reject) => { finish = resolve; fail = reject; }));
    mockClassifySpendResponse.mockReturnValue('success');
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Enter amount').props.onChangeText('1,000.50'); });
    expect(control(tree, 'Enter amount').props.value).toBe('1000.50');
    await act(async () => { control(tree, 'Continue').props.onPress(); });
    await act(async () => { control(tree, 'Confirm transfer').props.onPress(); jest.advanceTimersByTime(320); });
    await act(async () => { void control(tree, 'Submit PIN').props.onPress(); });
    expect(mockSendLegacy).toHaveBeenCalledTimes(1);
    mockGeneration += 1;
    await act(async () => {
      if (completion === 'resolve') finish({ success: true, reference: 'old-account-reference' });
      else fail(new Error('Session changed'));
    });
    expect(mockClearSpendAttempt).not.toHaveBeenCalled();
    expect(mockReloadWallet).not.toHaveBeenCalled();
    expect(mockNotify).not.toHaveBeenCalled();
    expect(JSON.stringify(tree.toJSON())).not.toContain('old-account-reference');
    act(() => tree.unmount());
  });

  it('returns to the form with the server message when the recipient changed before the debit', async () => {
    jest.useFakeTimers();
    const { classifySpendResponse } = jest.requireActual<typeof import('@/lib/spendOutcome')>('@/lib/spendOutcome');
    mockClassifySpendResponse.mockImplementation(classifySpendResponse);
    mockResolveLegacy.mockResolvedValueOnce({
      success: true, name: 'Changed Recipient', recipient_key: 'recipient-key-changed',
    });
    mockAcquireSpendAttempt.mockResolvedValueOnce('refused-transfer-key');
    mockSendLegacy.mockResolvedValueOnce({
      success: false,
      code: 'recipient_changed',
      message: 'The recipient detail changed. Resolve the recipient again before sending.',
      _httpOk: false,
      _httpStatus: 409,
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'To Zitch').props.onPress(); });
    await act(async () => {
      control(tree, 'Zitch tag or phone').props.onChangeText('08020000004');
      control(tree, 'Enter amount').props.onChangeText('1000');
    });
    await act(async () => { await control(tree, 'Confirm recipient').props.onPress(); });
    await act(async () => { control(tree, 'Continue').props.onPress(); });
    await act(async () => {
      control(tree, 'Confirm transfer').props.onPress();
      jest.advanceTimersByTime(320);
    });
    await act(async () => { await control(tree, 'Submit PIN').props.onPress(); });

    expect(mockClearSpendAttempt).toHaveBeenCalledWith(
      'zitch-transfer',
      'recipient-key-changed|1000',
      'refused-transfer-key',
    );
    expect(mockNotify).toHaveBeenCalledWith(
      'Error',
      'The recipient detail changed. Resolve the recipient again before sending.',
    );
    expect(JSON.stringify(tree.toJSON())).not.toContain('Transfer processing');
    expect(control(tree, 'Continue')).toBeTruthy();
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Submit PIN' })).toHaveLength(0);
    act(() => tree.unmount());
  });

  it('lets the customer type in the Bank field and pick a suggestion', async () => {
    loadBankCatalogue();
    mockResolveBank.mockResolvedValue({ success: true, name: 'Typed Holder' });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'Account number').props.onChangeText('0123456789'); });
    const bankField = () => control(tree, 'Bank');
    await act(async () => { bankField().props.onFocus(); });
    expect(tree.root.findAllByProps({ testID: 'bank-suggestions' })).toHaveLength(0);
    await act(async () => { bankField().props.onChangeText('bank b'); });
    expect(bankField().props.value).toBe('bank b');
    // The field loses focus before the tap arrives, as it does on the web.
    await act(async () => { bankField().props.onBlur(); });
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Bank A' })).toHaveLength(0);
    await act(async () => { control(tree, 'Bank B').props.onPress(); });
    expect(mockResolveBank).toHaveBeenCalledWith('0123456789', 'bank-b');
    expect(bankField().props.value).toBe('Bank B');
    expect(tree.root.findAllByProps({ testID: 'bank-suggestions' })).toHaveLength(0);
    act(() => tree.unmount());
  });

  it('says so when no bank matches what was typed, and restores the chosen bank on blur', async () => {
    loadBankCatalogue();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    await act(async () => { control(tree, 'Bank A').props.onPress(); });
    await act(async () => { control(tree, 'Bank').props.onFocus(); });
    await act(async () => { control(tree, 'Bank').props.onChangeText('zzz'); });
    expect(JSON.stringify(tree.toJSON())).toContain('No bank matches');
    jest.useFakeTimers();
    try {
      await act(async () => { control(tree, 'Bank').props.onBlur(); });
      // Still open for a moment, so a tap on a suggestion that blurs the field lands.
      expect(control(tree, 'Bank').props.value).toBe('zzz');
      await act(async () => { jest.advanceTimersByTime(300); });
    } finally { jest.useRealTimers(); }
    expect(control(tree, 'Bank').props.value).toBe('Bank A');
    act(() => tree.unmount());
  });

  it('searches the bank list from a box at the top of the sheet and shows each bank logo', async () => {
    mockGetToken.mockResolvedValue('session-token');
    mockApiPost.mockResolvedValue({ json: async () => ({ beneficiaries: [] }) });
    global.fetch = jest.fn(async () => ({
      json: async () => ({
        banks: [
          { code: 'gtb', name: 'GTBank', color: '#111111', logo: 'https://logos.example/gtb.png', aliases: ['guaranty trust'] },
          { code: 'opay', name: 'OPay', color: '#222222', logo: '' },
        ],
      }),
    })) as any;
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    expect(tree.root.findAll((n) => n.props.testID === 'bank-logo' && typeof n.type === 'string').map((n) => n.props.logo)).toEqual(['https://logos.example/gtb.png', '']);
    await act(async () => { control(tree, 'Search banks').props.onChangeText('guaranty'); });
    expect(tree.root.findAllByProps({ accessibilityLabel: 'OPay' })).toHaveLength(0);
    expect(control(tree, 'GTBank')).toBeTruthy();
    await act(async () => { control(tree, 'Search banks').props.onChangeText('zzz'); });
    expect(JSON.stringify(tree.toJSON())).toContain('No bank matches');
    act(() => tree.unmount());
  });

  it('offers a bank-list retry after a network failure', async () => {
    mockGetToken.mockResolvedValue('token');
    mockApiPost.mockResolvedValue({ json: async () => ({ beneficiaries: [] }) });
    global.fetch = jest.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce({ json: async () => ({ banks: [{ code: 'bank-a', name: 'Bank A' }] }) });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    await act(async () => { control(tree, 'Select bank').props.onPress(); });
    expect(control(tree, 'Retry bank list')).toBeTruthy();
    await act(async () => { control(tree, 'Retry bank list').props.onPress(); });
    expect(control(tree, 'Bank A')).toBeTruthy();
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Retry bank list' })).toHaveLength(0);
    act(() => tree.unmount());
  });

  const textShown = (tree: renderer.ReactTestRenderer, fragment: string) =>
    tree.root.findAllByType(Text).some((node) => String(node.props.children).includes(fragment));

  it.each([
    ['the network fails', () => mockApiPost.mockRejectedValueOnce(new Error('offline'))],
    ['the server refuses', () => mockApiPost.mockResolvedValueOnce({ ok: false, status: 503, json: async () => ({ message: 'Down' }) })],
  ])('says recipients could not load, not that there are none, when %s, and retries', async (_case, fail) => {
    loadBankCatalogue();
    fail();
    mockApiPost.mockResolvedValueOnce({ ok: true, json: async () => ({ beneficiaries: [{ id: 1, name: 'Ada Eze', account_number: '0123456789', bank_name: 'Bank A', initials: 'AE', last_sent_at: '2026-12-01T10:00:00Z' }] }) });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    expect(textShown(tree, 'We could not load your recipients')).toBe(true);
    expect(textShown(tree, 'No recent transfers yet')).toBe(false);
    await act(async () => { control(tree, 'Saved beneficiaries').props.onPress(); });
    expect(textShown(tree, 'No saved beneficiaries yet')).toBe(false);

    await act(async () => { control(tree, 'Retry loading recipients').props.onPress(); });
    expect(mockApiPost).toHaveBeenCalledTimes(2);
    await act(async () => { control(tree, 'Recent transfers').props.onPress(); });
    expect(textShown(tree, 'Ada Eze')).toBe(true);
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Retry loading recipients' })).toHaveLength(0);
    act(() => tree.unmount());
  });

  it('still shows the empty state when the address book really is empty', async () => {
    loadBankCatalogue();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<SendMoney />); });
    expect(textShown(tree, 'No recent transfers yet')).toBe(true);
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Retry loading recipients' })).toHaveLength(0);
    act(() => tree.unmount());
  });

});

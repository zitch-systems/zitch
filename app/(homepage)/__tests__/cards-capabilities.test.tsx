import React, { type ReactNode } from 'react';
import { Alert } from 'react-native';
import renderer, { act } from 'react-test-renderer';

import Cards from '@/app/(homepage)/cards';
import { Screen } from '@/components/design/ui';
import type { VirtualCard } from '@/lib/services/cards';

const mockList = jest.fn();
const mockFreeze = jest.fn();
const mockTransactions = jest.fn();
const mockPush = jest.fn();
const mockNotify = jest.fn();

jest.mock('@/lib/services/cards', () => ({
  cardsService: {
    list: (...args: unknown[]) => mockList(...args),
    freeze: (...args: unknown[]) => mockFreeze(...args),
    create: jest.fn(),
    fund: jest.fn(),
    details: jest.fn(),
    transactions: (...args: unknown[]) => mockTransactions(...args),
  },
}));
jest.mock('@/lib/features', () => ({ features: { cards: true } }));
jest.mock('@/lib/secureStore', () => ({ getToken: jest.fn().mockResolvedValue('token') }));
jest.mock('@/lib/pendingSpend', () => ({
  acquireSpendAttempt: jest.fn(),
  clearSpendAttempt: jest.fn(),
}));
jest.mock('@/components/design/Notify', () => ({
  notify: (...args: unknown[]) => mockNotify(...args),
}));
jest.mock('@/lib/wallet', () => ({
  useWallet: () => ({ reload: jest.fn() }),
  mapTxn: (raw: { reference: string; service: string; amount: number }, i: number) => ({ id: raw.reference || String(i), type: raw.service, amount: raw.amount, reference: raw.reference }),
  transactionParams: (t: { reference: string }) => ({ reference: t.reference }),
}));
jest.mock('@/components/design/widgets', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Text } = jest.requireActual<typeof import('react-native')>('react-native');
  return { SectionLabel: ({ children }: { children: string }) => ReactActual.createElement(Text, null, children) };
});
jest.mock('expo-router', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  return {
    useFocusEffect: (effect: () => void | (() => void)) => ReactActual.useEffect(effect, [effect]),
    router: { push: (...args: unknown[]) => mockPush(...args) },
  };
});
jest.mock('expo-linear-gradient', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    LinearGradient: ({ children }: { children: ReactNode }) =>
      ReactActual.createElement(View, null, children),
  };
});
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/flowkit', () => ({ QuickAmounts: () => null }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: {
    brand: '#0FA295', ink1: '#111', ink2: '#222', ink3: '#333', line: '#ddd', surface: '#fff',
  } }),
  font: {
    bold: 'bold', extrabold: 'extrabold', medium: 'medium', regular: 'regular',
    semibold: 'semibold',
  },
}));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Pressable, Text, View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children),
    Btn: ({ label, onPress, disabled }: { label: string; onPress: () => void; disabled?: boolean }) =>
      ReactActual.createElement(
        Pressable,
        { accessibilityLabel: label, disabled, onPress },
        ReactActual.createElement(Text, null, label),
      ),
    Field: () => null,
    Sheet: ({ children, open }: { children: ReactNode; open: boolean }) =>
      open ? ReactActual.createElement(View, null, children) : null,
    PinPad: (props: { onComplete?: (pin: string) => void; error?: string }) =>
      ReactActual.createElement(View, { testID: 'pinpad', pinProps: props } as Record<string, unknown>,
        props.error ? ReactActual.createElement(Text, null, props.error) : null),
    Naira: () => null,
    TxnRow: ({ txn, onPress }: { txn: { type: string; reference: string }; onPress: () => void }) =>
      ReactActual.createElement(Pressable, { accessibilityLabel: `${txn.type} ${txn.reference}`, onPress }, ReactActual.createElement(Text, null, txn.type)),
    money: (amount: number) => `₦${amount}`,
  };
});

const card = (capabilities: VirtualCard['capabilities'], frozen = false): VirtualCard => ({
  id: 7,
  brand: 'Verve',
  last4: '1234',
  masked: '5061 •••• •••• 1234',
  expiry: '12/29',
  holder: 'ADA EZE',
  balance: '0.00',
  status: frozen ? 'frozen' : 'active',
  frozen,
  capabilities,
});

const wemaCapabilities = {
  can_fund: false,
  can_unfreeze: false,
  permanent_block: true,
};

describe('card provider capabilities', () => {
  beforeEach(() => {
    mockList.mockReset();
    mockFreeze.mockReset();
    mockNotify.mockReset();
    mockPush.mockReset();
    mockTransactions.mockReset().mockResolvedValue({ success: true, transactions: [] });
    jest.spyOn(Alert, 'alert').mockImplementation(() => {});
  });

  afterEach(() => {
    jest.restoreAllMocks();
  });

  it('hides Wema funding and confirms that blocking is permanent', async () => {
    const active = card(wemaCapabilities);
    mockList.mockResolvedValue({ success: true, cards: [active] });
    mockFreeze.mockResolvedValue({
      success: true,
      _httpOk: true,
      _httpStatus: 200,
      message: 'Card permanently blocked',
      card: card(wemaCapabilities, true),
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });

    expect(tree.root.findAllByProps({ accessibilityLabel: 'Fund' })).toHaveLength(0);
    expect(tree.root.findByProps({ accessibilityLabel: 'Block' })).toBeTruthy();
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Unfreeze' })).toHaveLength(0);
    expect(JSON.stringify(tree.toJSON())).toContain('Blocking it is permanent');

    act(() => tree.root.findByProps({ accessibilityLabel: 'Block' }).props.onPress());
    expect(Alert.alert).toHaveBeenCalledWith(
      'Permanently block this card?',
      expect.stringContaining('cannot be undone'),
      expect.any(Array),
    );
    const buttons = (Alert.alert as jest.Mock).mock.calls[0][2];
    await act(async () => { await buttons[1].onPress(); });
    // Confirming opens the PIN sheet; nothing is sent until the PIN is entered.
    expect(mockFreeze).not.toHaveBeenCalled();
    await act(async () => { tree.root.findByProps({ testID: 'pinpad' }).props.pinProps.onComplete('1234'); });

    expect(mockFreeze).toHaveBeenCalledWith(7, '1234');
    expect(tree.root.findAllByProps({ testID: 'pinpad' })).toHaveLength(0);
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Unfreeze' })).toHaveLength(0);
    expect(tree.root.findByProps({ accessibilityLabel: 'Blocked' })).toBeTruthy();
    expect(JSON.stringify(tree.toJSON())).toContain('PERMANENTLY BLOCKED');
  });

  it('preserves generic issuer fund and reversible freeze actions', async () => {
    mockList.mockResolvedValue({
      success: true,
      cards: [card({ can_fund: true, can_unfreeze: true, permanent_block: false })],
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });

    expect(tree.root.findByProps({ accessibilityLabel: 'Fund' })).toBeTruthy();
    expect(tree.root.findByProps({ accessibilityLabel: 'Freeze' })).toBeTruthy();
    expect(JSON.stringify(tree.toJSON())).toContain('Fund it from your wallet');
  });

  it('offers reload instead of retry after an ambiguous permanent block', async () => {
    const active = card(wemaCapabilities);
    mockList.mockResolvedValue({ success: true, cards: [active] });
    mockFreeze.mockResolvedValue({
      success: false,
      pending: true,
      _httpOk: false,
      _httpStatus: 409,
      code: 'card_status_pending',
      message: 'Outcome unconfirmed',
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    act(() => tree.root.findByProps({ accessibilityLabel: 'Block' }).props.onPress());
    const buttons = (Alert.alert as jest.Mock).mock.calls[0][2];
    await act(async () => { await buttons[1].onPress(); });
    await act(async () => { tree.root.findByProps({ testID: 'pinpad' }).props.pinProps.onComplete('1234'); });

    expect(tree.root.findByProps({ accessibilityLabel: 'Reload status' })).toBeTruthy();
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Block' })).toHaveLength(0);
    expect(mockNotify).toHaveBeenCalledWith(
      'Card status not confirmed',
      expect.stringContaining('Do not try again'),
      'info',
    );
  });
  it('freezes in one tap without asking for a PIN', async () => {
    const generic = { can_fund: true, can_unfreeze: true, permanent_block: false };
    mockList.mockResolvedValue({ success: true, cards: [card(generic)] });
    mockFreeze.mockResolvedValue({
      success: true, _httpOk: true, _httpStatus: 200, message: 'Card frozen', card: card(generic, true),
    });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Freeze' }).props.onPress(); });
    expect(mockFreeze).toHaveBeenCalledWith(7, undefined);
    expect(tree.root.findAllByProps({ testID: 'pinpad' })).toHaveLength(0);
    expect(tree.root.findByProps({ accessibilityLabel: 'Unfreeze' })).toBeTruthy();
    act(() => tree.unmount());
  });

  it('asks for the PIN to unfreeze and lets a wrong PIN be retried', async () => {
    const generic = { can_fund: true, can_unfreeze: true, permanent_block: false };
    mockList.mockResolvedValue({ success: true, cards: [card(generic, true)] });
    mockFreeze
      .mockResolvedValueOnce({
        success: false, _httpOk: false, _httpStatus: 403,
        code: 'pin_incorrect', message: 'Incorrect transaction PIN. 4 attempt(s) left before lock.',
      })
      .mockResolvedValueOnce({
        success: true, _httpOk: true, _httpStatus: 200, message: 'Card unfrozen', card: card(generic, false),
      });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Unfreeze' }).props.onPress(); });
    expect(mockFreeze).not.toHaveBeenCalled();

    await act(async () => { tree.root.findByProps({ testID: 'pinpad' }).props.pinProps.onComplete('9999'); });
    expect(mockFreeze).toHaveBeenLastCalledWith(7, '9999');
    // Still on the PIN sheet, showing the server's message.
    expect(tree.root.findByProps({ testID: 'pinpad' }).props.pinProps.error).toContain('Incorrect transaction PIN');
    expect(tree.root.findByProps({ accessibilityLabel: 'Unfreeze' })).toBeTruthy();

    await act(async () => { tree.root.findByProps({ testID: 'pinpad' }).props.pinProps.onComplete('1234'); });
    expect(mockFreeze).toHaveBeenLastCalledWith(7, '1234');
    expect(tree.root.findAllByProps({ testID: 'pinpad' })).toHaveLength(0);
    expect(tree.root.findByProps({ accessibilityLabel: 'Freeze' })).toBeTruthy();
    act(() => tree.unmount());
  });

  it('does not offer card creation while the existing-card lookup is unavailable', async () => {
    mockList.mockRejectedValueOnce(new Error('offline'));
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Create a virtual card' })).toHaveLength(0);
    expect(tree.root.findByProps({ accessibilityLabel: 'Retry loading cards' })).toBeTruthy();
    expect(JSON.stringify(tree.toJSON())).toContain('Could not load your cards');
    act(() => tree.unmount());
  });

  it('marks cached cards stale, blocks status changes and recovers after retry', async () => {
    mockList.mockResolvedValueOnce({ success: true, cards: [card(wemaCapabilities)] })
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ success: true, cards: [card(wemaCapabilities)] });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    await act(async () => { tree.root.findByType(Screen).props.onRefresh(); });
    expect(JSON.stringify(tree.toJSON())).toContain('Showing previously loaded card details');
    expect(tree.root.findByProps({ accessibilityLabel: 'Block' }).props.disabled).toBe(true);
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Retry loading cards' }).props.onPress(); });
    expect(tree.root.findByProps({ accessibilityLabel: 'Block' }).props.disabled).toBe(false);
    expect(JSON.stringify(tree.toJSON())).not.toContain('Showing previously loaded card details');
    act(() => tree.unmount());
  });

  // 17 Nov 2026: "transaction history on card should show below".
  it("lists the card's own activity under the card, each row opening its receipt", async () => {
    mockList.mockResolvedValueOnce({ success: true, cards: [card(wemaCapabilities)] });
    mockTransactions.mockResolvedValueOnce({ success: true, transactions: [
      { reference: 'CF-2', service: 'Card funding', amount: 2500 },
      { reference: 'CF-1', service: 'Card funding', amount: 5000 },
    ] });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    expect(mockTransactions).toHaveBeenCalledWith(7);
    expect(JSON.stringify(tree.toJSON())).toContain('Card activity');
    const rows = tree.root.findAll((n) => typeof n.props.accessibilityLabel === 'string' && n.props.accessibilityLabel.startsWith('Card funding') && typeof n.props.onPress === 'function');
    expect(rows.length).toBeGreaterThanOrEqual(2);
    await act(async () => { rows[0].props.onPress(); });
    expect(mockPush).toHaveBeenCalledWith({ pathname: '/txndetail', params: { reference: 'CF-2' } });
    act(() => tree.unmount());
  });

  it('says so when the card has no activity yet, and when it cannot load', async () => {
    mockList.mockResolvedValue({ success: true, cards: [card(wemaCapabilities)] });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    expect(JSON.stringify(tree.toJSON())).toContain('No card activity yet');
    act(() => tree.unmount());
    mockTransactions.mockRejectedValueOnce(new Error('offline'));
    await act(async () => { tree = renderer.create(<Cards />); });
    expect(JSON.stringify(tree.toJSON())).toContain('Could not load card activity');
    act(() => tree.unmount());
  });

});

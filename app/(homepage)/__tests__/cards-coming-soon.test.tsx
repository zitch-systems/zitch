import React from 'react';
import renderer, { act } from 'react-test-renderer';

const mockCard = jest.fn();
jest.mock('@/lib/services/cards', () => ({ cardsService: { card: (...args: unknown[]) => mockCard(...args) } }));
jest.mock('@/lib/secureStore', () => ({ getToken: jest.fn().mockResolvedValue('token') }));
jest.mock('@/lib/pendingSpend', () => ({ acquireSpendAttempt: jest.fn(), clearSpendAttempt: jest.fn() }));
jest.mock('@/lib/wallet', () => ({ useWallet: () => ({ wallet: null, reload: jest.fn() }), mapTxn: jest.fn(), transactionParams: jest.fn() }));
jest.mock('expo-router', () => ({ router: { push: jest.fn() }, useFocusEffect: jest.fn() }));
jest.mock('expo-linear-gradient', () => ({ LinearGradient: () => null }));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/flowkit', () => ({ QuickAmounts: () => null }));
jest.mock('@/components/design/widgets', () => ({ SectionLabel: () => null }));
jest.mock('@/components/design/Loading', () => ({ ZCoil: () => null }));
jest.mock('@/components/design/Notify', () => ({ notify: jest.fn() }));
jest.mock('@/lib/screenCapture', () => ({ usePinScreenProtection: jest.fn() }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: new Proxy({}, { get: () => '#000' }), theme: 'light' }),
  font: new Proxy({}, { get: () => 'font' }),
}));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: React.ReactNode }) => ReactActual.createElement(View, null, children),
    Btn: () => null, Field: () => null, Sheet: () => null, PinPad: () => null, TxnRow: () => null, Naira: () => null,
    money: (n: number) => String(n),
  };
});

import Cards from '../cards';

describe('Cards tab while virtual cards are not open', () => {
  it('shows Coming soon and never asks the server for a card', async () => {
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<Cards />); });
    const text = JSON.stringify(tree.toJSON());
    expect(text).toContain('Coming soon');
    expect(text).not.toContain('Could not load your cards');
    expect(mockCard).not.toHaveBeenCalled();
    act(() => tree.unmount());
  });
});

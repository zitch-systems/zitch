import React, { type ReactNode } from 'react';
import { Text } from 'react-native';
import renderer, { act } from 'react-test-renderer';
import BuyData from '@/app/(servicesscreen)/buydata';
import { PillTabs } from '@/components/design/billkit';

const mockFetch = jest.fn();

jest.mock('@/components/design/billkit');
jest.mock('@/lib/recents');
jest.mock('@/lib/secureStore', () => ({ getSessionGeneration: () => 0, getToken: jest.fn(async () => null) }));
jest.mock('@/lib/api', () => ({ publicPost: (path: string, body: unknown) => global.fetch(path, { body: JSON.stringify(body) }), apiPost: jest.fn() }));
jest.mock('@/lib/pendingSpend', () => ({ acquireSpendAttempt: jest.fn(), clearSpendAttempt: jest.fn() }));
jest.mock('@/lib/spendOutcome', () => ({
  classifySpendResponse: jest.fn(),
  isRecoveredSpendResponse: jest.fn(),
}));
jest.mock('expo-router', () => ({ router: { back: jest.fn(), replace: jest.fn() } }));
jest.mock('@/lib/wallet', () => ({ useWallet: () => ({ balance: 20000, billPaymentsAvailable: true, transfersAvailable: true, reload: jest.fn() }) }));
jest.mock('@/components/design/Notify', () => ({ notify: jest.fn() }));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/Receipt', () => ({ __esModule: true, default: () => null }));
jest.mock('@/components/design/Loading', () => ({ Loading: () => null }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: { ink1: '#111', ink2: '#222', ink3: '#333' } }),
  font: { bold: 'bold', extrabold: 'extrabold', regular: 'regular', semibold: 'semibold' },
}));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const {
    Pressable, Text: NativeText, TextInput, View,
  } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children),
    Header: () => null,
    Field: ({ label, placeholder, value, onChangeText }: {
      label?: string; placeholder?: string; value: string; onChangeText?: (value: string) => void;
    }) => ReactActual.createElement(TextInput, {
      accessibilityLabel: label || placeholder,
      value,
      onChangeText,
    }),
    Btn: ({ label, onPress, disabled }: { label: string; onPress: () => void; disabled?: boolean }) =>
      ReactActual.createElement(
        Pressable,
        { accessibilityLabel: label, onPress, disabled },
        ReactActual.createElement(NativeText, null, label),
      ),
    Sheet: ({ open, children }: { open: boolean; children: ReactNode }) => open
      ? ReactActual.createElement(View, null, children)
      : null,
    PinPad: () => null,
    money: (amount: number) => `₦${amount.toLocaleString()}`,
  };
});
jest.mock('@/components/design/flowkit', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const { Pressable, Text: NativeText, View } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Label: ({ children }: { children: ReactNode }) => ReactActual.createElement(NativeText, null, children),
    ProviderGrid: ({ items, onPick }: { items: { id: string; name: string }[]; onPick: (id: string) => void }) =>
      ReactActual.createElement(View, null, ...items.map((item) => ReactActual.createElement(
        Pressable,
        { key: item.id, accessibilityLabel: item.name, onPress: () => onPick(item.id) },
        ReactActual.createElement(NativeText, null, item.name),
      ))),
    Segmented: () => null,
    PlanList: ({ plans, onPick }: { plans: { id: string; label: string }[]; onPick: (id: string) => void }) =>
      ReactActual.createElement(View, null, ...plans.map((plan) => ReactActual.createElement(
        Pressable,
        { key: plan.id, accessibilityLabel: plan.label, onPress: () => onPick(plan.id) },
        ReactActual.createElement(NativeText, null, plan.label),
      ))),
    ConfirmSheet: () => null,
    BalanceHint: () => null,
  };
});

const control = (tree: renderer.ReactTestRenderer, label: string) =>
  tree.root.findByProps({ accessibilityLabel: label });

describe('BuyData catalogue response binding', () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    mockFetch.mockReset();
    global.fetch = mockFetch as unknown as typeof fetch;
  });

  afterAll(() => { global.fetch = originalFetch; });

  it('ignores late plans and prices from a superseded selection', async () => {
    let resolveMtnPlans!: (value: unknown) => void;
    let resolveFirstPrice!: (value: unknown) => void;
    const mtnPlans = new Promise((resolve) => { resolveMtnPlans = resolve; });
    const firstPrice = new Promise((resolve) => { resolveFirstPrice = resolve; });

    mockFetch.mockImplementation((_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body || '{}'));
      if (body.datanetwork === '1') return mtnPlans;
      if (body.datanetwork === '2') {
        return Promise.resolve({
          json: async () => ({
            data_plans: [
              { plan_code: 'glo-one', name: 'Glo One', price: '1000' },
              { plan_code: 'glo-two', name: 'Glo Two', price: '2000' },
            ],
          }),
        });
      }
      if (body.selectedDataPlan === 'glo-one') return firstPrice;
      if (body.selectedDataPlan === 'glo-two') {
        return Promise.resolve({ json: async () => ({ price: '2200' }) });
      }
      throw new Error(`Unexpected request ${String(init?.body)}`);
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<BuyData />); });
    await act(async () => { control(tree, 'GLO').props.onPress(); });
    await act(async () => { await Promise.resolve(); });

    expect(control(tree, 'Glo One')).toBeTruthy();
    await act(async () => {
      resolveMtnPlans({ json: async () => ({
        data_plans: [{ plan_code: 'mtn-stale', name: 'Stale MTN Plan', price: '900' }],
      }) });
      await Promise.resolve();
    });
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Stale MTN Plan' })).toHaveLength(0);
    expect(control(tree, 'Glo One')).toBeTruthy();

    await act(async () => {
      control(tree, 'Phone number').props.onChangeText('08012345678');
      control(tree, 'Glo One').props.onPress();
      await Promise.resolve();
    });
    expect(control(tree, 'Continue').props.disabled).toBe(true);

    await act(async () => { control(tree, 'Glo Two').props.onPress(); });
    await act(async () => { await Promise.resolve(); });
    expect(control(tree, 'Continue').props.disabled).toBe(false);

    await act(async () => {
      resolveFirstPrice({ json: async () => ({ price: '1100' }) });
      await Promise.resolve();
    });

    expect(control(tree, 'Continue').props.disabled).toBe(false);
    expect(tree.root.findAllByType(Text).some((node) =>
      String(node.props.children).includes('Stale MTN Plan'))).toBe(false);
  });

  it('splits a long list by how long plans last, and drops a plan that goes out of sight', async () => {
    const plan = (n: number, period: string, validity: string) => ({
      plan_code: `${period}-${n}`, name: `${n}GB + 1GB YT Night`, size: `${n}GB`, extras: '1GB YT Night', validity, period, price: '1000',
    });
    const data_plans = [1, 2, 3, 4, 5, 6].map((n) => plan(n, 'monthly', '30 days')).concat([7, 8, 9, 10].map((n) => plan(n, 'weekly', '7 days')));
    mockFetch.mockImplementation((url: string) => Promise.resolve({
      json: async () => (url.includes('price') ? { price: '1000' } : { has_plan_types: false, data_plans }),
    }));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<BuyData />); });
    await act(async () => { await Promise.resolve(); });
    const shown = (label: string) => tree.root.findAllByProps({ accessibilityLabel: label }).length > 0;

    expect(tree.root.findAllByType(PillTabs).map((n) => n.props.options.map((o: { label: string }) => o.label))).toEqual([['Monthly', 'Weekly']]);
    expect([shown('1GB'), shown('7GB')]).toEqual([true, false]);
    await act(async () => {
      control(tree, 'Phone number').props.onChangeText('08012345678');
      control(tree, '1GB').props.onPress();
      await Promise.resolve();
    });
    expect(control(tree, 'Continue').props.disabled).toBe(false);

    await act(async () => { tree.root.findByType(PillTabs).props.onChange('weekly'); await Promise.resolve(); });
    expect([shown('1GB'), shown('7GB')]).toEqual([false, true]);
    expect(control(tree, 'Continue').props.disabled).toBe(true);
  });
});

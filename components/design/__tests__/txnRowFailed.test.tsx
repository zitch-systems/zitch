import React from 'react';
import renderer, { act } from 'react-test-renderer';
import { Text } from 'react-native';
import { TxnRow } from '@/components/design/ui';

jest.mock('@/lib/biometrics', () => ({
  isBiometricTxnEnabled: jest.fn(async () => false),
  isBiometricAvailable: jest.fn(async () => false),
  biometricLabel: jest.fn(async () => null),
}));
jest.mock('@/lib/secureStore', () => ({
  getTransactionPin: jest.fn(async () => null),
  hasTransactionPin: jest.fn(async () => false),
}));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/Loading', () => ({ Loading: () => null, LoadingMark: () => null }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({
    c: { brand: '#090', surface: '#fff', surface3: '#eee', line: '#ddd', ink1: '#111', ink2: '#222', ink3: '#333', red: '#f00', lime: '#0a0', amber: '#fa0' },
    theme: 'light',
  }),
  font: { bold: 'bold', medium: 'medium', regular: 'regular', semibold: 'semibold' },
  radius: { pill: 99 },
  ICON_COLORS: {},
  iconTint: (value: string) => value,
}));

const txn = (status: string, dir: 'in' | 'out' = 'out') => ({
  id: 'r1', reference: 'r1', type: 'Electricity — Ikeja', detail: 'Today', amount: -1000, dir, icon: 'bills', status,
});

const amountText = (tree: renderer.ReactTestRenderer) =>
  tree.root.findAllByType(Text).map((node) => node.props.children).flat().filter((v) => typeof v === 'string' && v.includes('1,000'))[0];

const amountStyle = (tree: renderer.ReactTestRenderer) => {
  const node = tree.root.findAllByType(Text).find((n) => String(n.props.children).includes('1,000'));
  return [node?.props.style].flat().reduce((a: any, s: any) => ({ ...a, ...(s || {}) }), {});
};

describe('TxnRow amount', () => {
  it('shows a failed debit without a minus sign, struck through', () => {
    let tree!: renderer.ReactTestRenderer;
    act(() => { tree = renderer.create(<TxnRow txn={txn('Failed') as any} />); });
    expect(amountText(tree)).not.toMatch(/^-/);
    expect(amountStyle(tree).textDecorationLine).toBe('line-through');
  });

  it('keeps the minus sign on a successful debit', () => {
    let tree!: renderer.ReactTestRenderer;
    act(() => { tree = renderer.create(<TxnRow txn={txn('Successful') as any} />); });
    expect(amountText(tree)).toMatch(/^-/);
    expect(amountStyle(tree).textDecorationLine).toBe('none');
  });

  it('keeps the plus sign on a successful credit', () => {
    let tree!: renderer.ReactTestRenderer;
    act(() => { tree = renderer.create(<TxnRow txn={txn('Successful', 'in') as any} />); });
    expect(amountText(tree)).toMatch(/^\+/);
  });
});

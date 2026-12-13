import { readWalletSnapshot, writeWalletSnapshot } from '../wallet';

// eslint-disable-next-line @typescript-eslint/no-require-imports
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('expo-secure-store', () => ({ getItemAsync: jest.fn(), setItemAsync: jest.fn(), deleteItemAsync: jest.fn() }));

const snap = {
  v: 1 as const,
  balances: { availableBalance: 9963.62 } as never,
  firstName: 'Ada', lastName: 'Eze', accountNumber: '0458386712', accountName: 'ADA EZE', bankName: 'Wema Bank',
  phoneNumber: '08030000000', capabilities: { billPaymentsAvailable: true, transfersAvailable: true }, txns: [],
};
const txn = (i: number) => ({ id: String(i), type: 'Transfer to someone with a fairly long name', detail: '2026-12-05 10:09', amount: 280, status: 'Successful' }) as never;

describe('the wallet snapshot kept between launches', () => {
  it('keeps the newest five transactions when they fit', () => {
    const back = readWalletSnapshot(writeWalletSnapshot(snap, [txn(1), txn(2), txn(3), txn(4), txn(5), txn(6)]));
    expect(back?.txns.map((t: { id: string }) => t.id)).toEqual(['1', '2', '3', '4', '5']);
    expect(back?.firstName).toBe('Ada');
  });

  it('drops transactions, oldest first, until it fits the keychain', () => {
    const big = Array.from({ length: 5 }, (_, i) => ({ ...(txn(i) as object), type: 'x'.repeat(400) })) as never[];
    const json = writeWalletSnapshot(snap, big);
    expect(json.length).toBeLessThanOrEqual(1900);
    expect(readWalletSnapshot(json)?.txns.length).toBeLessThan(5);
  });

  it('waits for live data instead of restoring old test balances', () => {
    for (const fields of [{ accountNumber: '' }, { bankName: 'Wema Bank (Demo)' }]) {
      expect(readWalletSnapshot(writeWalletSnapshot({ ...snap, ...fields }, []))).toBeNull();
    }
  });

  it('ignores anything it did not write', () => {
    expect(readWalletSnapshot(null)).toBeNull();
    expect(readWalletSnapshot('not json')).toBeNull();
    expect(readWalletSnapshot(JSON.stringify({ v: 2, balances: {}, txns: [] }))).toBeNull();
  });
});

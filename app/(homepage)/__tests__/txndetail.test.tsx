import React, { type ReactNode } from 'react';
import renderer, { act } from 'react-test-renderer';
import { Share } from 'react-native';
import * as Clipboard from 'expo-clipboard';
import { notifyError } from '@/components/design/Notify';

import TxnDetail, { receiptWhen } from '@/app/(homepage)/txndetail';

let mockSession = 1;
jest.mock('@/lib/secureStore', () => ({ getSessionGeneration: () => mockSession }));
const mockApiJson = jest.fn();
const mockClearSpendAttempt = jest.fn();
const mockParams = {
  type: 'Transfer',
  amount: '1000',
  status: 'PENDING',
  dir: 'out',
  detail: 'Today',
  reference: 'ZTC-POLL-1',
  underReview: '',
  statusMessage: '',
  reviewKind: '',
  spendScope: 'zitch-transfer',
  spendFingerprint: 'recipient-key|1000',
  spendKey: 'durable-key',
};

jest.mock('@/lib/api', () => ({
  apiJson: (...args: unknown[]) => mockApiJson(...args),
}));
jest.mock('@/lib/endpoints', () => ({
  EP: { wallet: { transactionStatus: '/api/wallet/transaction/status/' } },
}));
jest.mock('@/lib/pendingSpend', () => ({
  clearSpendAttempt: (...args: unknown[]) => mockClearSpendAttempt(...args),
}));
jest.mock('expo-router', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  return {
    router: { back: jest.fn() },
    useLocalSearchParams: () => mockParams,
    useFocusEffect: (effect: () => void | (() => void)) => ReactActual.useEffect(effect, [effect]),
  };
});
jest.mock('@/components/design/Notify', () => ({ notify: jest.fn(), flash: jest.fn(), notifyError: jest.fn() }));
const mockShareReceipt = jest.fn();
jest.mock('@/lib/receipt', () => ({
  ...jest.requireActual('@/lib/receipt'),
  shareReceipt: (...args: unknown[]) => mockShareReceipt(...args),
}));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn().mockResolvedValue(undefined) }));
jest.mock('@react-native-async-storage/async-storage', () => ({ getItem: jest.fn(async () => null), setItem: jest.fn(async () => {}) }));
jest.mock('@/lib/wallet', () => ({ useWallet: () => ({ accountName: 'WILLIAM ADEYEMI', firstName: 'William', accountNumber: '0123456789', bankName: 'Wema Bank' }) }));
jest.mock('@/components/design/Loading', () => ({ LoadingMark: () => null, ZCoil: () => null }));
jest.mock('@/components/design/WhatsAppGlyph', () => ({ WhatsAppGlyph: () => null }));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({ c: {
    amber: '#b9770e', bg: '#fff', brand: '#0FA295', ink1: '#111', ink3: '#333',
    lime: '#128c4a', line: '#ddd', red: '#c0392b', surface: '#fff',
  } }),
  font: { bold: 'bold', extrabold: 'extrabold', regular: 'regular', semibold: 'semibold' },
}));
jest.mock('@/components/design/flowkit', () => ({ Monogram: () => null }));
jest.mock('@/components/design/ui', () => {
  const ReactActual = jest.requireActual<typeof import('react')>('react');
  const {
    Pressable, Text, View,
  } = jest.requireActual<typeof import('react-native')>('react-native');
  return {
    Screen: ({ children }: { children: ReactNode }) => ReactActual.createElement(View, null, children),
    Header: () => null,
    Sheet: ({ open, children }: { open: boolean; children: ReactNode }) => (open ? ReactActual.createElement(View, null, children) : null),
    Btn: ({ label, onPress, disabled }: { label: string; onPress: () => void; disabled?: boolean }) =>
      ReactActual.createElement(
        Pressable,
        { accessibilityLabel: label, disabled, onPress },
        ReactActual.createElement(Text, null, label),
      ),
    money: (amount: number) => `₦${amount.toLocaleString()}`,
  };
});

const transaction = (status: string, reference = 'ZTC-POLL-1') => ({
  success: true,
  transaction: {
    amount: '1000',
    date: 'Today',
    direction: 'out',
    reference,
    service: 'Transfer',
    transaction_status: status,
  },
});

describe('transaction-detail pending refresh', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    mockApiJson.mockReset();
    mockClearSpendAttempt.mockReset();
    mockParams.status = 'PENDING';
    mockParams.amount = '1000';
    mockParams.underReview = '';
    mockParams.statusMessage = '';
    mockParams.reviewKind = '';
  });

  afterEach(() => {
    jest.useRealTimers();
  });

  it.each(['SUCCESSFUL', 'FAILED'])(
    'polls a pending transaction until it becomes %s',
    async (terminalStatus) => {
      mockApiJson
        .mockResolvedValueOnce(transaction('PENDING'))
        .mockResolvedValueOnce(transaction(terminalStatus));

      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<TxnDetail />); });
      expect(mockApiJson).toHaveBeenCalledTimes(1);
      expect(tree.root.findByProps({ accessibilityLabel: 'Refresh status' })).toBeTruthy();

      await act(async () => {
        jest.advanceTimersByTime(4000);
        await Promise.resolve();
      });

      expect(mockApiJson).toHaveBeenCalledTimes(2);
      expect(mockClearSpendAttempt).toHaveBeenCalledWith(
        'zitch-transfer',
        'recipient-key|1000',
        'durable-key',
      );
      // A successful receipt shows its headline, not a status pill (Live UI);
      // a failed one keeps the pill.
      expect(JSON.stringify(tree.toJSON())).toContain(terminalStatus === 'SUCCESSFUL' ? 'Money sent' : terminalStatus);
      act(() => tree.unmount());
      jest.advanceTimersByTime(20000);
      expect(mockApiJson).toHaveBeenCalledTimes(2);
    },
  );

  it('cancels the next pending poll when the screen blurs', async () => {
    mockApiJson.mockResolvedValue(transaction('PENDING'));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(mockApiJson).toHaveBeenCalledTimes(1);
    expect(mockClearSpendAttempt).not.toHaveBeenCalled();

    act(() => tree.unmount());
    jest.advanceTimersByTime(20000);
    await Promise.resolve();

    expect(mockApiJson).toHaveBeenCalledTimes(1);
  });

  it('labels an active provider conflict under review and shows do-not-retry guidance', async () => {
    mockApiJson.mockResolvedValue({
      ...transaction('PENDING'),
      transaction: {
        ...transaction('PENDING').transaction,
        under_review: true,
        review_kind: 'reversal',
        status_message: "We are confirming the bank's final outcome. Do not retry.",
      },
    });

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    const rendered = JSON.stringify(tree.toJSON());
    expect(rendered).toContain('Under review');
    expect(rendered).toContain('Do not retry');
    expect(rendered).not.toContain('₦1,000 sent');
    expect(tree.root.findByProps({ accessibilityLabel: 'Share status' })).toBeTruthy();
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Share' })).toHaveLength(0);
    act(() => tree.unmount());
  });

  it('does not clear an attempt for a terminal response with a different reference', async () => {
    mockApiJson.mockResolvedValue(transaction('SUCCESSFUL', 'ZTC-DIFFERENT'));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });

    expect(mockClearSpendAttempt).not.toHaveBeenCalled();
    expect(JSON.stringify(tree.toJSON())).toContain('PENDING');
    expect(JSON.stringify(tree.toJSON())).not.toContain('SUCCESSFUL');
    act(() => tree.unmount());
  });

  it('does not let an older pending response overwrite a newer terminal refresh', async () => {
    let resolveInitial!: (value: unknown) => void;
    mockApiJson
      .mockReturnValueOnce(new Promise((resolve) => { resolveInitial = resolve; }))
      .mockResolvedValueOnce(transaction('SUCCESSFUL'));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<TxnDetail />);
      await Promise.resolve();
    });
    await act(async () => {
      await tree.root.findByProps({ accessibilityLabel: 'Refresh status' }).props.onPress();
    });
    expect(JSON.stringify(tree.toJSON())).toContain('Money sent');

    await act(async () => {
      resolveInitial(transaction('PENDING'));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(JSON.stringify(tree.toJSON())).toContain('Money sent');
    expect(JSON.stringify(tree.toJSON())).not.toContain('PENDING');
    expect(mockClearSpendAttempt).toHaveBeenCalledTimes(1);
    act(() => tree.unmount());
  });

  it('announces a manual refresh failure inline', async () => {
    mockApiJson
      .mockResolvedValueOnce(transaction('PENDING'))
      .mockRejectedValueOnce(new Error('offline'));

    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    await act(async () => {
      await tree.root.findByProps({ accessibilityLabel: 'Refresh status' }).props.onPress();
    });

    const alert = tree.root.findByProps({ accessibilityRole: 'alert' });
    expect(alert.props.children).toContain('Check your connection');
    act(() => tree.unmount());
  });
  it('keeps a stale successful ledger under review and preserves the retry guard', async () => {
    mockApiJson.mockResolvedValue({ ...transaction('SUCCESSFUL'), transaction: {
      ...transaction('SUCCESSFUL').transaction, under_review: true, token: 'secret-token',
    } });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(mockClearSpendAttempt).not.toHaveBeenCalled();
    expect(JSON.stringify(tree.toJSON())).toContain('Under review');
    expect(JSON.stringify(tree.toJSON())).not.toContain('secret-token');
    act(() => tree.unmount());
  });

  it('keeps postpaid meter details without offering a token', async () => {
    mockApiJson.mockResolvedValue({ success: true, transaction: {
      ...transaction('SUCCESSFUL').transaction, service: 'Electricity', meter_type: 'Postpaid',
      meter: '12345678901', token: 'invalid-token',
    } });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    const content = JSON.stringify(tree.toJSON());
    expect(content).toContain('12345678901');
    expect(content).not.toContain('invalid-token');
    expect(content).not.toContain('Check for token');
    act(() => tree.unmount());
  });

  it('lets a customer refresh a settled prepaid purchase for a late token', async () => {
    const paid = { ...transaction('SUCCESSFUL').transaction, service: 'Electricity', meter_type: 'prepaid' };
    mockApiJson.mockResolvedValueOnce({ success: true, transaction: paid })
      .mockResolvedValueOnce({ success: true, transaction: { ...paid, token: '1234-5678' } });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(JSON.stringify(tree.toJSON())).toContain('Do not pay again');
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Check for token' }).props.onPress(); });
    expect(JSON.stringify(tree.toJSON())).toContain('1234-5678');
    expect(JSON.stringify(tree.toJSON())).not.toContain('Check for token');
    act(() => tree.unmount());
  });

  it('recovers and allows copying a confirmed electricity token from history', async () => {
    mockApiJson.mockResolvedValue({ ...transaction('SUCCESSFUL'), transaction: {
      ...transaction('SUCCESSFUL').transaction, service: 'Electricity', token: '1234-5678-9012-3456-7890',
      meter: '12345678901', electricity_units: '42.5 kWh',
    } });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(JSON.stringify(tree.toJSON())).toContain('1234-5678-9012-3456-7890');
    expect(JSON.stringify(tree.toJSON())).toContain('42.5 kWh');
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Copy electricity token' }).props.onPress(); });
    expect(Clipboard.setStringAsync).toHaveBeenCalledWith('1234-5678-9012-3456-7890');
    act(() => tree.unmount());
  });

  it('does not turn an unknown amount into a zero-value receipt', async () => {
    mockParams.amount = '';
    mockApiJson.mockResolvedValue({ success: false });
    const share = jest.spyOn(Share, 'share').mockResolvedValue({ action: Share.sharedAction });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(JSON.stringify(tree.toJSON())).toContain('Amount unavailable');
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Share status' }).props.onPress(); });
    expect(share).toHaveBeenCalledWith({ message: expect.stringContaining('Amount: Amount unavailable') });
    act(() => tree.unmount()); share.mockRestore();
  });

  // Share opens the same "Share receipt as" sheet as the receipt after a payment.
  const shareAs = async (tree: renderer.ReactTestRenderer, format: 'JPEG image' | 'PDF document') => {
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Share' }).props.onPress(); });
    await act(async () => {
      const pick = tree.root.findByProps({ accessibilityLabel: format }).props.onPress();
      jest.advanceTimersByTime(400);
      await pick;
    });
  };

  it('retrieves purchased PINs only on request and keeps them out of PDF receipts', async () => {
    const row = { ...transaction('Successful').transaction, service: 'Exam PIN · WAEC x1', under_review: false };
    mockApiJson.mockResolvedValueOnce({ success: true, transaction: row })
      .mockResolvedValueOnce({ success: true, transaction: { ...row, pins: ['PIN ABC123'] } });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    expect(mockApiJson.mock.calls[0][1]).toEqual({ reference: row.reference });
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'View exam PINs' }).props.onPress(); });
    expect(mockApiJson.mock.calls[1][1]).toEqual({ reference: row.reference, include_exam_pins: true });
    expect(JSON.stringify(tree.toJSON())).toContain('PIN ABC123');
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Close' }).props.onPress(); });
    expect(JSON.stringify(tree.toJSON())).not.toContain('PIN ABC123');
    mockShareReceipt.mockResolvedValue('shared');
    await shareAs(tree, 'PDF document');
    expect(mockShareReceipt).toHaveBeenLastCalledWith('pdf', expect.objectContaining({ html: expect.not.stringContaining('ABC123') }));
    act(() => tree.unmount());
  });

  it('ignores an exam PIN response that arrives after an account change', async () => {
    const row = { ...transaction('Successful').transaction, service: 'Exam PIN - JAMB x1', under_review: false };
    let finish!: () => void;
    mockApiJson.mockResolvedValueOnce({ success: true, transaction: row })
      .mockReturnValueOnce(new Promise(resolve => { finish = () => resolve({ success: true, transaction: { ...row, pins: ['PIN OTHER'] } }); }));
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'View exam PINs' }).props.onPress(); });
    mockSession++;
    await act(async () => { finish(); });
    expect(JSON.stringify(tree.toJSON())).not.toContain('PIN OTHER');
    act(() => tree.unmount());
  });

  it('reports a receipt sharing error instead of silently ignoring it', async () => {
    mockApiJson.mockResolvedValue(transaction('SUCCESSFUL'));
    mockShareReceipt.mockRejectedValue(new Error('sharing unavailable'));
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    await shareAs(tree, 'JPEG image');
    expect(mockShareReceipt).toHaveBeenCalledWith('jpeg', expect.objectContaining({ reference: 'ZTC-POLL-1' }));
    expect(notifyError).toHaveBeenCalledWith('Receipt', 'Could not prepare the receipt. Please try again.');
    act(() => tree.unmount());
  });

  it('shares a settled receipt as a PDF too', async () => {
    mockApiJson.mockResolvedValue(transaction('SUCCESSFUL'));
    mockShareReceipt.mockResolvedValue('shared');
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    await shareAs(tree, 'PDF document');
    expect(mockShareReceipt).toHaveBeenCalledWith('pdf', expect.objectContaining({ html: expect.stringContaining('ZTC-POLL-1') }));
    act(() => tree.unmount());
  });

});

describe('the receipt from history is the new receipt design', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    mockApiJson.mockReset();
    mockParams.status = 'SUCCESSFUL';
    mockParams.amount = '15000';
    Object.assign(mockParams, { type: 'Bank transfer', recipientName: 'Chidi Eze', recipientBank: 'Kuda Bank', recipientAccount: '2233445566', fee: '10', ts: String(new Date(2026, 10, 14, 17, 40).getTime()) });
  });
  afterEach(() => {
    jest.useRealTimers();
    Object.assign(mockParams, { type: 'Transfer', amount: '1000', status: 'PENDING', recipientName: undefined, recipientBank: undefined, recipientAccount: undefined, fee: undefined, ts: undefined });
  });

  it('shows the Zitch header, amount, status, parties, total, time and reference, with Save, Share and Copy ref', async () => {
    mockApiJson.mockResolvedValue({ success: false });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    const text = JSON.stringify(tree.toJSON());
    for (const part of ['zitch', 'Money sent', '₦15,000', 'Chidi Eze', 'Kuda Bank · 2233445566', 'WILLIAM ADEYEMI', 'Wema Bank · 0123****89',
      'Total debited', '15,010', '14 Nov 2026, 05:40 PM', 'ZTC-POLL-1', 'Bank wherever you chat']) {
      expect(text).toContain(part);
    }
    for (const label of ['Save', 'Share', 'Copy ref']) expect(tree.root.findByProps({ accessibilityLabel: label })).toBeTruthy();
    act(() => tree.unmount());
  });

  it.each(['FAILED', 'REVERSED', 'PENDING'])(
    'shows no fee or total debited on a %s transfer',
    async (status) => {
      mockApiJson.mockResolvedValue({ success: false });
      mockParams.status = status;
      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<TxnDetail />); });
      const text = JSON.stringify(tree.toJSON());
      // Nothing was debited (or not yet): a "Total debited" line would read as
      // proof the money left the wallet.
      expect(text).not.toContain('Total debited');
      expect(text).not.toContain('"Fee"');
      expect(text).not.toContain('15,010');
      act(() => tree.unmount());
      mockParams.status = 'SUCCESSFUL';
    },
  );

  it('copies the reference', async () => {
    mockApiJson.mockResolvedValue({ success: false });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    await act(async () => { await tree.root.findByProps({ accessibilityLabel: 'Copy ref' }).props.onPress(); });
    expect(Clipboard.setStringAsync).toHaveBeenCalledWith('ZTC-POLL-1');
    act(() => tree.unmount());
  });

  it('names no sender on money received', async () => {
    mockApiJson.mockResolvedValue({ success: false });
    Object.assign(mockParams, { dir: 'in', type: 'Wallet funding', recipientName: undefined, fee: undefined });
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<TxnDetail />); });
    const text = JSON.stringify(tree.toJSON());
    expect(text).toContain('Money received');
    expect(text).not.toContain('WILLIAM ADEYEMI');
    act(() => tree.unmount());
    mockParams.dir = 'out';
  });
});

describe('receiptWhen', () => {
  it('formats the server date as day, month, year and a 12-hour time', () => {
    expect(receiptWhen('', '2026-11-14 18:40')).toBe('14 Nov 2026, 6:40 PM');
  });
  it('prefers the row timestamp when it is given', () => {
    expect(receiptWhen(String(new Date(2026, 10, 14, 9, 5).getTime()), 'ignored')).toBe('14 Nov 2026, 9:05 AM');
  });
  it('leaves an unreadable date as it came', () => {
    expect(receiptWhen('', 'Today')).toBe('Today');
  });
});

// Mock the api/secureStore imports so importing lib/wallet doesn't pull the
// real network stack — we only want the pure mapTxn mapper.
jest.mock('@/lib/api', () => ({ apiPost: jest.fn() }));
jest.mock('@/lib/secureStore', () => ({ getToken: jest.fn() }));

import { mapTxn } from '@/lib/wallet';

describe('mapTxn', () => {
  it('honours the backend direction field over the label heuristic', () => {
    // Label says "send" (an outflow word) but the backend marked it `in`.
    const t = mapTxn({ service: 'Send', direction: 'in', amount: 100 }, 0);
    expect(t.dir).toBe('in');
  });

  it('falls back to the label heuristic when direction is absent', () => {
    expect(mapTxn({ service: 'Airtime purchase', amount: 200 }, 0).dir).toBe('out');
    expect(mapTxn({ service: 'Wallet funding', amount: 500 }, 0).dir).toBe('in');
  });

  it('maps service labels to the right icon', () => {
    expect(mapTxn({ service: 'MTN Airtime' }, 0).icon).toBe('airtime');
    expect(mapTxn({ service: 'GLO Data' }, 0).icon).toBe('data');
    expect(mapTxn({ service: 'DSTV subscription' }, 0).icon).toBe('tv');
    expect(mapTxn({ service: 'Electricity token' }, 0).icon).toBe('bills');
    expect(mapTxn({ service: 'Transfer to John' }, 0).icon).toBe('send');
    expect(mapTxn({ service: 'Mystery' }, 0).icon).toBe('wallet');
  });

  it('files savings, loans, betting, exams and Remita under their own categories', () => {
    expect(mapTxn({ service: 'Fixed Save locked', direction: 'out' }, 0).icon).toBe('fixed');
    expect(mapTxn({ service: 'Fixed Save matured', direction: 'in' }, 0).icon).toBe('fixed');
    expect(mapTxn({ service: 'Loan repayment', direction: 'out' }, 0).icon).toBe('loan');
    expect(mapTxn({ service: 'Loan disbursed', direction: 'in' }, 0).icon).toBe('loan');
    // a betting top-up is a spend, not wallet funding, though its label says "funding"
    const bet = mapTxn({ service: 'Betting funding · Bet9ja', direction: 'out' }, 0);
    expect(bet.icon).toBe('dice');
    expect(bet.dir).toBe('out');
    expect(mapTxn({ service: 'Exam PIN · WAEC Result Checker PIN x1', direction: 'out' }, 0).icon).toBe('jamb');
    expect(mapTxn({ service: 'Remita — 123456789012', direction: 'out' }, 0).icon).toBe('remita');
    expect(mapTxn({ service: 'Wallet funding', direction: 'in' }, 0).icon).toBe('deposit');
  });

  it('coerces amount to a number and carries a stable id', () => {
    const t = mapTxn({ service: 'X', amount: '1500', reference: 'REF-1' }, 3);
    expect(t.amount).toBe(1500);
    expect(t.id).toBe('REF-1');
  });

  it('uses the row index as a last-resort id', () => {
    expect(mapTxn({ service: 'X' }, 7).id).toBe('7');
  });

  it('preserves an active review and never exposes its older terminal status', () => {
    const t = mapTxn({
      service: 'Bank transfer',
      transaction_status: 'Successful',
      under_review: true,
      review_kind: 'reversal',
      status_message: "We are confirming the bank's final outcome. Do not retry.",
    }, 0);

    expect(t.status).toBe('Under review');
    expect(t.underReview).toBe(true);
    expect(t.reviewKind).toBe('reversal');
    expect(t.statusMessage).toContain('Do not retry');
  });
  it('preserves ISO timezone offsets and seconds from the server', () => {
    const instant = '2026-10-01T00:15:42+01:00';
    expect(mapTxn({ date: instant }, 0).ts).toBe(Date.parse(instant));
    expect(mapTxn({ date: '2026-10-01T00:15:42.123Z' }, 0).ts).toBe(Date.parse('2026-10-01T00:15:42.123Z'));
  });

  it('rejects invalid date components rather than moving a row into another month', () => {
    expect(mapTxn({ date: '2026-02-31 12:00' }, 0).ts).toBeUndefined();
    expect(mapTxn({ date: '2026-02-01 25:00' }, 0).ts).toBeUndefined();
    expect(mapTxn({ date: '2026-02-01 12:30' }, 0).ts).toBe(new Date(2026, 1, 1, 12, 30).getTime());
  });

});

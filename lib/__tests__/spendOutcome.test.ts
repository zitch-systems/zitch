import { classifySpendResponse, isRecoveredSpendResponse } from '@/lib/spendOutcome';

describe('classifySpendResponse', () => {
  it('gives pending precedence over success and duplicate metadata', () => {
    expect(classifySpendResponse({ success: true, pending: true })).toBe('pending');
    expect(classifySpendResponse({ pending: true, success: false })).toBe('pending');
  });

  it('requires an explicit success outcome', () => {
    expect(classifySpendResponse({ success: true }, true)).toBe('success');
    expect(classifySpendResponse({ success: true }, false)).toBe('failed');
    expect(classifySpendResponse({}, true)).toBe('unknown');
    expect(classifySpendResponse({ _httpOk: true })).toBe('unknown');
  });

  it('keeps transport failures unresolved so callers retain their key', () => {
    expect(classifySpendResponse({ success: false, offline: true })).toBe('unknown');
  });

  it.each([408, 409, 425, 429, 500, 502, 503, 599])(
    'retains the attempt for ambiguous HTTP %s even with structured failure JSON',
    (status) => {
      expect(classifySpendResponse({ success: false }, status)).toBe('unknown');
    },
  );

  it.each([408, 409, 425, 429, 500, 502, 503, 599])(
    'does not let success=true override ambiguous HTTP %s',
    (status) => {
      expect(classifySpendResponse({ success: true }, status)).toBe('unknown');
    },
  );

  it('honours apiJson transport metadata when no explicit status argument is passed', () => {
    expect(classifySpendResponse({ success: true, _httpOk: false, _httpStatus: 503 }))
      .toBe('unknown');
    expect(isRecoveredSpendResponse({
      success: true,
      duplicate: true,
      _httpOk: false,
      _httpStatus: 503,
    })).toBe(false);
  });

  it.each(['pin_locked', 'velocity', 'rate_limited'])(
    'treats known pre-execution rejection %s as failed even on HTTP 429',
    (code) => {
      expect(classifySpendResponse({ success: false, code }, 429)).toBe('failed');
      expect(classifySpendResponse({ success: true, code }, 429)).toBe('failed');
      expect(classifySpendResponse({
        success: false,
        code,
        _httpOk: false,
        _httpStatus: 429,
      })).toBe('failed');
    },
  );

  it.each([408, 425, 500, 502, 503])(
    'does not trust a stale pre-execution code on ambiguous HTTP %s',
    (status) => {
      expect(classifySpendResponse({ success: false, code: 'pin_locked' }, status))
        .toBe('unknown');
    },
  );

  it('treats a definitive non-success response as failed', () => {
    expect(classifySpendResponse({}, false)).toBe('failed');
    expect(classifySpendResponse({})).toBe('failed');
  });

  it('treats a rejected changed quote as terminal without treating other conflicts as failed', () => {
    expect(classifySpendResponse({ success: false, code: 'price_changed' }, 409)).toBe('failed');
    expect(classifySpendResponse({ success: false, message: 'Duplicate request' } as any, 409)).toBe('unknown');
  });

  it('distinguishes a name enquiry outage from an ambiguous payout failure', () => {
    expect(classifySpendResponse({ success: false, code: 'name_enquiry_unavailable' }, 503)).toBe('failed');
    expect(classifySpendResponse({ success: false }, 503)).toBe('unknown');
    expect(classifySpendResponse({ success: false, code: 'name_enquiry_unavailable' }, 502)).toBe('unknown');
  });

  it('treats a switched-off product as refused, and only on HTTP 503', () => {
    expect(classifySpendResponse({ success: false, code: 'product_unavailable' }, 503)).toBe('failed');
    expect(classifySpendResponse({ success: false, code: 'product_unavailable' }, 502)).toBe('unknown');
  });

  it.each(['active_loan', 'bank_account_required'])(
    'treats the pre-disbursement loan refusal %s on HTTP 409 as failed',
    (code) => {
      expect(classifySpendResponse({ success: false, code }, 409)).toBe('failed');
      expect(classifySpendResponse({ success: false, code }, 500)).toBe('unknown');
    },
  );

  it('drops the key for a replayed failed card issuance (HTTP 422)', () => {
    expect(classifySpendResponse({ success: false, code: 'card_issuance_failed', duplicate: true }, 422)).toBe('failed');
  });

  it.each(['account_mismatch', 'recipient_changed', 'rrr_amount_changed'])(
    'treats the pre-debit transfer refusal %s on HTTP 409 as failed',
    (code) => {
      expect(classifySpendResponse({ success: false, code }, 409)).toBe('failed');
      expect(classifySpendResponse({
        success: false,
        code,
        _httpOk: false,
        _httpStatus: 409,
      })).toBe('failed');
    },
  );

  it.each([408, 425, 429, 500, 502])(
    'does not trust a transfer refusal code on ambiguous HTTP %s',
    (status) => {
      expect(classifySpendResponse({ success: false, code: 'account_mismatch' }, status)).toBe('unknown');
      expect(classifySpendResponse({ success: false, code: 'recipient_changed' }, status)).toBe('unknown');
    },
  );

  it.each(['duplicate', 'idempotency_conflict', 'duplicate_unknown', undefined])(
    'keeps any other HTTP 409 (code %s) ambiguous',
    (code) => {
      expect(classifySpendResponse({ success: false, code, duplicate: true }, 409)).toBe('unknown');
    },
  );

  it('distinguishes a confirmed earlier attempt from a new success', () => {
    expect(isRecoveredSpendResponse({ success: true, duplicate: true }, true)).toBe(true);
    expect(isRecoveredSpendResponse({ success: true }, true)).toBe(false);
    expect(isRecoveredSpendResponse({ pending: true, duplicate: true }, true)).toBe(false);
  });
});

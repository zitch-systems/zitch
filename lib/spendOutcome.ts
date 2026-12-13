/**
 * Classify the response to a money-moving request.
 *
 * A duplicate/idempotency flag is deliberately irrelevant here: it says the
 * server reused an earlier attempt, not whether that attempt succeeded. Pending
 * always wins if a malformed or legacy response carries both flags. For callers
 * that still use apiPost, a 2xx body without an explicit outcome is ambiguous,
 * not successful; keeping it `unknown` makes the caller retain the attempt key.
 */
export type SpendOutcome = 'success' | 'pending' | 'failed' | 'unknown';

export type SpendResponse = {
  success?: unknown;
  pending?: unknown;
  duplicate?: unknown;
  offline?: unknown;
  code?: unknown;
  _httpOk?: unknown;
  _httpStatus?: unknown;
};

// These responses are produced before a money handler can debit or call its
// provider. Their HTTP 429 is therefore a definitive refusal, not an ambiguous
// delivery outcome. Keep the list narrow: an unrecognised/gateway 429 still
// retains the durable attempt key below.
const PRE_EXECUTION_FAILURE_CODES = new Set([
  'pin_locked',
  'velocity',
  'rate_limited',
]);

// HTTP 409 refusals the transfer views return after the idempotency replay
// check and before any debit or payout call: a changed quote, a bank
// account whose live holder is not the confirmed name (transfers/views.py), or
// a Zitch alias that no longer resolves to the confirmed account
// (wallet/views.py), or a Remita RRR whose biller amount changed since it was
// validated (utility/views.py). Every other 409, notably `duplicate`, stays
// ambiguous.
const PRE_EXECUTION_CONFLICT_CODES = new Set([
  'price_changed',
  'account_mismatch',
  'recipient_changed',
  'rrr_amount_changed',
  // loans/views.py: refused before any disbursement (an active loan already
  // exists, or no bank account backs the credit; nothing was credited).
  'active_loan',
  'bank_account_required',
]);

export function classifySpendResponse(
  response: SpendResponse | null | undefined,
  transport?: boolean | number,
): SpendOutcome {
  const status = typeof transport === 'number'
    ? transport
    : (typeof response?._httpStatus === 'number' ? response._httpStatus : undefined);
  const transportOk = typeof transport === 'boolean'
    ? transport
    : (typeof status === 'number'
      ? status >= 200 && status < 300
      : (typeof response?._httpOk === 'boolean' ? response._httpOk : undefined));
  const ambiguousStatus = status === 408
    || status === 409
    || status === 425
    || status === 429
    || (typeof status === 'number' && status >= 500);
  if (response?.pending === true) return 'pending';
  // An explicit name-enquiry refusal happens before a payout is submitted.
  if (status === 503 && response?.code === 'name_enquiry_unavailable') return 'failed';
  // A product switched off (common/products.py) is refused after the replay
  // check and before the PIN or any debit.
  if (status === 503 && response?.code === 'product_unavailable') return 'failed';
  // These conflicts are rejected before execution. Other conflicts can represent
  // an in-flight duplicate and must keep their durable retry marker.
  if (status === 409
      && typeof response?.code === 'string'
      && PRE_EXECUTION_CONFLICT_CODES.has(response.code)) return 'failed';
  if ((status === undefined || status === 429)
      && typeof response?.code === 'string'
      && PRE_EXECUTION_FAILURE_CODES.has(response.code)) return 'failed';
  // Transport evidence wins over a contradictory body. A proxy/gateway can
  // return a stale or malformed JSON envelope, and a transient HTTP response is
  // never proof that the money operation committed — even when it says
  // success=true. Retain the durable key so the next attempt can replay it.
  if (response?.offline === true || ambiguousStatus) return 'unknown';
  if (response?.success === true && transportOk !== false) return 'success';
  if (transportOk === true) return 'unknown';
  return 'failed';
}

/** A terminal replay confirms the earlier authorization; it is not a new sale. */
export function isRecoveredSpendResponse(
  response: SpendResponse | null | undefined,
  transport?: boolean | number,
): boolean {
  return response?.duplicate === true
    && classifySpendResponse(response, transport) === 'success';
}

/** A recovered bill can predate the current price and fee. Older servers
 * omit the original amount, so History is the fallback for those receipts. */
export function recoveredBill(response: SpendResponse & { debited_amount?: unknown }, transport?: number) {
  if (!isRecoveredSpendResponse(response, transport)) return null;
  const raw = response.debited_amount;
  const value = typeof raw === 'number' || typeof raw === 'string' ? Number(raw) : NaN;
  return { total: Number.isFinite(value) && value > 0 ? value : null };
}

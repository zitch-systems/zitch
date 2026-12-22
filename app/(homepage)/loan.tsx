import React, { useCallback, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { router, useFocusEffect } from 'expo-router';
import { getToken } from '@/lib/secureStore';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, isRecoveredSpendResponse } from '@/lib/spendOutcome';
import { loansService } from '@/lib/services/loans';
import { Screen, Header, Card, Btn, Sheet, PinPad, money } from '@/components/design/ui';
import { Hero, SectionLabel } from '@/components/design/widgets';
import { notify } from '@/components/design/Notify';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';
import { dateLabel } from '@/lib/format';

type ActiveLoan = {
  reference: string;
  principal: string;
  interest: string;
  tenure_days: number;
  total_repayment: string;
  outstanding: string;
  amount_repaid: string;
  due_date: string;
};

const Loans = () => {
  const { c } = useTheme();
  const { reload: reloadWallet } = useWallet();
  const [limit, setLimit] = useState(0);
  const [available, setAvailable] = useState(0);
  const [active, setActive] = useState<ActiveLoan | null>(null);
  const [pinOpen, setPinOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pinError, setPinError] = useState('');
  // Which loan (reference and outstanding) a repayment is processing for. A plain
  // flag stayed set after the loan was repaid elsewhere or replaced by a new one,
  // and kept the new loan's Repay button disabled until the screen remounted.
  const [pendingFor, setPendingFor] = useState('');
  const [productAvailable, setProductAvailable] = useState(false);
  const [repaymentAvailable, setRepaymentAvailable] = useState(false);
  const [unavailableMessage, setUnavailableMessage] = useState('Loans are not available right now.');
  const repayInFlight = useRef(false);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const t = await getToken();
      if (!t) throw new Error('No session');
      const res = await loansService.getStatus();
      if (res?.success !== true) throw new Error('Loan status unavailable');
      setLoaded(true);
      setLoadError('');
      setProductAvailable(res?.product_available === true);
      setRepaymentAvailable(res?.repayment_available === true);
      setUnavailableMessage(res?.unavailable_message || 'Loans are not available right now.');
      if (res.limit != null) setLimit(Number(res.limit));
      if (res.available != null) setAvailable(Number(res.available));
      setActive(res.active_loan ?? null);
    } catch {
      setLoadError('Could not load your loan details. Please try again.');
    } finally {
      setLoading(false);
    }
  }, []);

  useFocusEffect(useCallback(() => { load(); }, [load]));

  const repaymentPending = !!active && pendingFor === `${active.reference}:${Number(active.outstanding)}`;

  const usedPct = limit > 0 ? Math.min(100, Math.round(((limit - available) / limit) * 100)) : 0;

  const repay = async (pin: string) => {
    if (!active || !repaymentAvailable || loadError || loading || repayInFlight.current) return;
    repayInFlight.current = true;
    // The repayment endpoint binds idempotency to the amount. Persisting the key
    // under the same fingerprint makes an app-restart retry replay that request.
    // The loan reference is part of it: a later loan with the same outstanding
    // must not reuse an unconfirmed key from an earlier, already-repaid loan.
    const fingerprint = `${active.reference}:${Number(active.outstanding)}`;
    let requestKey = '';
    let deliveryStarted = false;
    setBusy(true);
    try {
      requestKey = await acquireSpendAttempt('loan-repay', fingerprint);
      deliveryStarted = true;
      const res = await loansService.repay(active.outstanding, pin, requestKey);
      if (res.code === 'idempotency_conflict') {
        // The server refused before any debit: this key belongs to another loan.
        await clearSpendAttempt('loan-repay', fingerprint, requestKey);
        setPinOpen(false);
        notify('Try again', res.message || 'Authorize this loan repayment again.');
        return;
      }
      const outcome = classifySpendResponse(res);
      if (outcome === 'success') {
        await clearSpendAttempt('loan-repay', fingerprint, requestKey);
        setPinOpen(false);
        setPinError('');
        setPendingFor('');
        if (isRecoveredSpendResponse(res)) {
          notify(
            'Earlier repayment confirmed',
            'This confirms the earlier repayment; no new repayment was made. Authorize a new repayment to pay again.',
            'info',
          );
        } else {
          notify('Success', 'Loan repaid');
        }
        reloadWallet();
        load();
      } else if (outcome === 'pending' || outcome === 'unknown') {
        setPinOpen(false);
        setPinError('');
        setPendingFor(fingerprint);
        notify(
          'Repayment processing',
          outcome === 'pending'
            ? (res.message || 'Its final status will update only after provider confirmation.')
            : 'We could not confirm this repayment. Check History before trying again.',
          'info',
        );
        reloadWallet();
        load();
      } else if (res.code === 'pin_incorrect' || res.code === 'pin_locked') {
        setPinError(res.message || 'Incorrect PIN');
      } else {
        await clearSpendAttempt('loan-repay', fingerprint, requestKey);
        setPinOpen(false);
        notify('Error', res.message || 'Repayment failed');
      }
    } catch {
      if (deliveryStarted) {
        setPinOpen(false);
        setPendingFor(fingerprint);
        notify('Repayment processing', 'We could not confirm this repayment. Check History before trying again.', 'info');
      } else {
        notify('Unable to start repayment', 'Could not safely prepare this request. Please try again.');
      }
    } finally {
      repayInFlight.current = false;
      setBusy(false);
    }
  };

  return (
    <Screen pad={false} tab refreshing={loading && loaded} onRefresh={() => { void load(); }}>
      {/* Opened from the home grid, so it has a way back like every page there. */}
      <View style={{ paddingHorizontal: 20 }}>
        <Header title="Loans" onBack={() => router.back()} />
      </View>

      {!loaded ? <View style={{ marginHorizontal: 20, marginBottom: 16 }}><Text style={{ color: c.ink3, fontFamily: font.regular }}>{loading ? 'Checking loan availability…' : 'Loan availability could not be confirmed.'}</Text></View> : productAvailable ? <Hero style={{ marginHorizontal: 20, marginBottom: 16 }}>
        <Text style={{ fontSize: 13, color: 'rgba(255,255,255,.85)', fontFamily: font.regular }}>Available credit</Text>
        <Text numberOfLines={1} adjustsFontSizeToFit minimumFontScale={0.65} style={{ fontSize: 32, fontFamily: font.extrabold, color: '#fff', marginTop: 4, fontVariant: ['tabular-nums'] }}>{money(available)}</Text>
        <View style={{ height: 6, borderRadius: 4, backgroundColor: 'rgba(255,255,255,.25)', marginTop: 14, overflow: 'hidden' }}>
          <View style={{ width: `${usedPct}%`, height: '100%', backgroundColor: '#fff' }} />
        </View>
        <Text style={{ fontSize: 12, color: 'rgba(255,255,255,.85)', marginTop: 8, fontFamily: font.regular }}>
          {money(limit - available)} of {money(limit)} limit used
        </Text>
      </Hero> : (
        <View style={{ marginHorizontal: 20, marginBottom: 16, borderRadius: 18, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, padding: 18 }}>
          <Text style={{ fontSize: 16, fontFamily: font.bold, color: c.ink1 }}>New loans are unavailable</Text>
          <Text style={{ fontSize: 13.5, color: c.ink3, fontFamily: font.regular, lineHeight: 20, marginTop: 7 }}>{unavailableMessage}</Text>
          {active ? <Text style={{ fontSize: 12.5, color: c.ink2, fontFamily: font.semibold, lineHeight: 18, marginTop: 10 }}>Your existing loan details remain available below.</Text> : null}
        </View>
      )}

      {!active && productAvailable && (
        <View style={{ marginHorizontal: 20 }}>
          <Card>
            <Btn label="Get a new loan" icon="loan" disabled={loading || !!loadError} onPress={() => router.push('/getloan')} />
          </Card>
        </View>
      )}

      <View style={{ paddingHorizontal: 20, paddingTop: 22 }}>
        {loadError ? <View style={{ gap: 10, marginBottom: 16 }}><Text accessibilityRole="alert" style={{ color: c.amber }}>{loaded ? 'Showing previously loaded details. ' : ''}{loadError}</Text><Btn label="Retry loading loans" disabled={loading} onPress={() => { void load(); }} /></View> : null}
        <SectionLabel>Active loans</SectionLabel>
        {active ? (
          <View style={{ borderRadius: 16, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, padding: 16 }}>
            <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 12, justifyContent: 'space-between', alignItems: 'center' }}>
              <View style={{ flexShrink: 1 }}>
                <Text style={{ fontFamily: font.bold, color: c.ink1 }}>Quick loan</Text>
                <Text style={{ fontSize: 12.5, color: c.ink3, marginTop: 2, fontFamily: font.regular }}>Due {dateLabel(active.due_date)} · {active.tenure_days} days</Text>
              </View>
              <Text style={{ fontSize: 18, fontFamily: font.extrabold, color: c.ink1, fontVariant: ['tabular-nums'] }}>{money(Number(active.outstanding))}</Text>
            </View>
            <View style={{ marginTop: 14 }}>
              {!repaymentAvailable && (
                <Text style={{ fontSize: 12.5, color: c.ink3, fontFamily: font.regular, lineHeight: 18, marginBottom: 10 }}>
                  In-app repayment is unavailable. Contact support for help with this loan.
                </Text>
              )}
              <Btn
                label={repaymentPending ? 'Repayment processing' : repaymentAvailable ? `Repay ${money(Number(active.outstanding))}` : 'Repayment unavailable'}
                disabled={repaymentPending || !repaymentAvailable || loading || !!loadError}
                onPress={() => { setPinError(''); setPinOpen(true); }}
              />
              {!repaymentAvailable ? <View style={{ marginTop: 10 }}><Btn label="Contact support" variant="outline" onPress={() => router.push('/support')} /></View> : null}
            </View>
          </View>
        ) : (
          <Text style={{ color: c.ink3, fontFamily: font.regular, paddingVertical: 8 }}>{!loaded ? (loadError ? 'Loan details unavailable' : 'Loading loan details…') : 'No active loans'}</Text>
        )}
      </View>

      <Sheet open={pinOpen} onClose={() => !busy && setPinOpen(false)} title="Enter your PIN" protectScreen>
        <Text style={{ fontSize: 13.5, color: c.ink3, marginBottom: 18, marginTop: -6, fontFamily: font.regular }}>
          {busy ? 'Processing…' : `Repay ${active ? money(Number(active.outstanding)) : ''} from your wallet`}
        </Text>
        <PinPad onComplete={(p) => repay(p)} busy={busy} error={pinError} />
      </Sheet>
    </Screen>
  );
};

export default Loans;

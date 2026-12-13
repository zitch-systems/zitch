import React, { useEffect, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { Loading } from '@/components/design/Loading';
import { router } from 'expo-router';
import { apiPost, publicPost } from '@/lib/api';
import { getSessionGeneration } from '@/lib/secureStore';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, recoveredBill } from '@/lib/spendOutcome';
import { EP } from '@/lib/endpoints';
import { Screen, Header, Btn, Sheet, PinPad, money } from '@/components/design/ui';
import { Label, ProviderGrid, PlanList, ConfirmSheet, BalanceHint } from '@/components/design/flowkit';
import { RecentField } from '@/components/design/billkit';
import { useBillRecents, refreshBillRecents, shortDate } from '@/lib/recents';
import Receipt from '@/components/design/Receipt';
import { notify } from '@/components/design/Notify';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';

const PROVIDERS = [
  { id: '1', name: 'GOtv', color: '#92C020', logo: require('@/assets/images/providers/gotv.png') },
  { id: '2', name: 'DStv', color: '#0A66C2', logo: require('@/assets/images/providers/dstv.png') },
  { id: '3', name: 'StarTimes', color: '#F47B20', logo: require('@/assets/images/providers/startimes.png') },
  // Showmax has no raster logo asset yet; ProviderGrid renders an initials tile
  // in its brand colour as a fallback. id '4' follows the sequential cablenetwork
  // codes used by the backend (1=GoTV, 2=DSTV, 3=StarTimes).
  { id: '4', name: 'Showmax', color: '#1A1A2E' },
];

type Step = null | 'confirm' | 'pin';

const BuyCable = () => {
  const { c } = useTheme();
  const sessionGeneration = useRef(getSessionGeneration());
  const isCurrentSession = () => sessionGeneration.current === getSessionGeneration();
  const { balance, reload, billPaymentsAvailable } = useWallet();
  const [prov, setProv] = useState('1');
  const [iuc, setIuc] = useState('');
  const [plan, setPlan] = useState('');
  const [price, setPrice] = useState('');
  // The bank's charge on the package, debited with it (from the price quote).
  const [fee, setFee] = useState(0);
  const [quoteRevision, setQuoteRevision] = useState(0);
  const [checkingPrice, setCheckingPrice] = useState(false);
  const [priceFor, setPriceFor] = useState('');
  const [plans, setPlans] = useState<{ id: string; label: string; sub?: string; price: number }[]>([]);
  const [plansFor, setPlansFor] = useState('');
  const [loadingPlans, setLoadingPlans] = useState(false);
  const [catalogueRevision, setCatalogueRevision] = useState(0);
  const [validatedName, setValidatedName] = useState('');
  const [validatedFor, setValidatedFor] = useState('');
  const [validating, setValidating] = useState(false);
  const [step, setStep] = useState<Step>(null);
  const [busy, setBusy] = useState(false);
  const purchaseInFlight = useRef(false);
  const reviewedPayment = useRef<string | null>(null);
  const [done, setDone] = useState(false);
  const [pending, setPending] = useState(false);
  const [pendingMessage, setPendingMessage] = useState('');
  const [recovered, setRecovered] = useState<ReturnType<typeof recoveredBill>>(null);
  const [txnRef, setTxnRef] = useState('');
  const [pinError, setPinError] = useState('');
  const validationGeneration = useRef(0);
  // The screen opens on the provider of the last smartcard paid (GoTV when
  // there is none), and the smartcard field with the last one used on it.
  const recents = useBillRecents();
  const iucEdited = useRef(false);
  const providerChosen = useRef(false);
  const cards = recents.smartcards.filter((r) => r.provider === prov);
  useEffect(() => {
    if (iucEdited.current) return;
    if (!providerChosen.current && recents.smartcards.length) {
      providerChosen.current = true;
      const lastProvider = recents.smartcards[0].provider;
      if (lastProvider !== prov && PROVIDERS.some((p) => p.id === lastProvider)) {
        // The effect runs again for the new provider and fills its last card.
        setProv(lastProvider);
        return;
      }
    }
    const last = recents.smartcards.find((r) => r.provider === prov);
    setIuc(last ? last.iuc : '');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recents, prov]);

  // Fetch bouquets for the chosen provider.
  useEffect(() => {
    if (!prov) return;
    const requestedProvider = prov;
    let current = true;
    setLoadingPlans(true);
    setPlan('');
    setPlans([]);
    setPlansFor('');
    publicPost('/api/utility/get_cable_plans/', { cablenetwork: prov }, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => {
        if (current && res?.cable_plans) {
          setPlans(res.cable_plans.map((p: any) => ({
            id: String(p.cable_plan_code),
            label: p.name,
            sub: p.validity,
            price: Number(p.price ?? 0),
          })));
          setPlansFor(requestedProvider);
        }
      })
      .catch(() => {})
      .finally(() => { if (current) setLoadingPlans(false); });
    return () => { current = false; };
  }, [prov, catalogueRevision]);

  // Authoritative price for the chosen bouquet.
  useEffect(() => {
    setPrice('');
    setFee(0);
    setPriceFor('');
    setCheckingPrice(!!plan);
    if (!plan) return;
    const requestedFor = `${prov}|${plan}`;
    let current = true;
    publicPost('/api/utility/get_cable_plans_price/', { cable_plan_code: plan }, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => {
        if (current && res?.cable_plans_price != null) {
          const rawFee = String(res.bank_fee ?? 0);
          if (!/^\d+(?:\.\d{1,2})?$/.test(rawFee) || !Number.isFinite(Number(rawFee))) return;
          setPrice(String(res.cable_plans_price));
          setFee(Number(rawFee));
          setPriceFor(requestedFor);
        }
      })
      .catch(() => {})
      .finally(() => { if (current) setCheckingPrice(false); });
    return () => { current = false; };
  }, [prov, plan, quoteRevision]);

  const provider = PROVIDERS.find((p) => p.id === prov)!;
  const currentPlans = plansFor === prov ? plans : [];
  const planObj = currentPlans.find((p) => p.id === plan);
  const planLabel = [planObj?.label, planObj?.sub].filter(Boolean).join(' · ') || '—';
  const currentPrice = !checkingPrice && priceFor === `${prov}|${plan}` ? price : '';
  const amount = Number(currentPrice || 0);
  const hasAuthoritativePrice = /^\d+(?:\.\d{1,2})?$/.test(currentPrice) && Number.isFinite(amount) && amount > 0;
  const bankFee = currentPrice !== '' ? fee : 0;
  const total = amount + bankFee;
  const validationKey = `${prov}|${iuc.trim()}`;
  const verifiedName = validatedFor === validationKey ? validatedName : '';
  const quotedPlans = hasAuthoritativePrice
    ? currentPlans.map((item) => item.id === plan ? { ...item, price: amount } : item)
    : currentPlans;
  const valid = billPaymentsAvailable === true && iuc.length >= 8 && !!planObj && !!verifiedName && hasAuthoritativePrice && total <= balance;
  const feeRows: [string, string][] = bankFee > 0 ? [['Amount', money(amount)], ['Bank fee', money(bankFee)]] : [];

  // Auto-resolve the customer name once the smartcard reaches a plausible length
  // (most NUBAN-style IUCs are 10-11 digits). The manual button stays as a
  // fallback. attemptedRef stops the effect from re-firing the API on every
  // keystroke or while a request is already in flight.
  const attemptedRef = useRef('');
  useEffect(() => {
    if (iuc.length < 8 || verifiedName || validating || attemptedRef.current === `${prov}:${iuc}`) return undefined;
    // Checked as soon as the number is in: at once from 10 digits, after a short
    // pause for 8-9 (so a longer number is not checked half-typed).
    const run = () => { attemptedRef.current = `${prov}:${iuc}`; validateIuc(); };
    if (iuc.length >= 10) { run(); return undefined; }
    const timer = setTimeout(run, 700);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [iuc, prov, verifiedName, validating]);

  const validateIuc = async () => {
    if (!isCurrentSession()) return;
    if (iuc.trim().length < 8) { notify('Error', 'Enter a valid IUC / smartcard number.'); return; }
    const requestedIuc = iuc.trim();
    const requestedProvider = prov;
    const requestedFor = `${requestedProvider}|${requestedIuc}`;
    const generation = ++validationGeneration.current;
    setValidating(true);
    try {
      const response = await apiPost(EP.utility.validateIuc, {
        iuc: requestedIuc,
        cablenetwork: requestedProvider,
      });
      const result = await response.json();
      if (!isCurrentSession() || generation !== validationGeneration.current) return;
      if (response.ok && result.success === true) {
        setValidatedName(result.customer_name || result.name || 'Verified');
        setValidatedFor(requestedFor);
      } else {
        notify('Error', result.message || 'Could not verify this IUC number.');
      }
    } catch {
      if (isCurrentSession() && generation === validationGeneration.current) {
        notify('Error', 'Something went wrong. Please try again later.');
      }
    } finally {
      if (isCurrentSession() && generation === validationGeneration.current) setValidating(false);
    }
  };

  const changeProvider = (value: string) => {
    providerChosen.current = true;
    validationGeneration.current += 1;
    setValidating(false);
    setValidatedName('');
    setValidatedFor('');
    iucEdited.current = false;
    setProv(value);
  };

  const changeIuc = (value: string) => {
    validationGeneration.current += 1;
    setValidating(false);
    setValidatedName('');
    setValidatedFor('');
    iucEdited.current = true;
    setIuc(value.replace(/\D/g, '').slice(0, 12));
  };

  const purchase = async (enteredPin: string) => {
    if (!isCurrentSession() || !valid || done || purchaseInFlight.current) return;
    const fingerprint = [prov, plan, iuc.trim()].join('|');
    if (reviewedPayment.current !== null && reviewedPayment.current !== JSON.stringify([fingerprint, total])) {
      setStep('confirm');
      notify('Review payment again', 'The payment details changed. Check them before entering your PIN.');
      return;
    }
    purchaseInFlight.current = true;
    let deliveryStarted = false;
    setBusy(true);
    try {
      const requestKey = await acquireSpendAttempt('cable', fingerprint);
      if (!isCurrentSession()) return;
      deliveryStarted = true;
      const response = await apiPost(EP.utility.buyCable, {
        iuc,
        cablenetwork: prov,
        selectedcablePlan: plan,
        expected_amount: currentPrice,
        expected_total: total.toFixed(2),
        transaction_pin: enteredPin,
        idempotency_key: requestKey,
      });
      const result = await response.json();
      if (!isCurrentSession()) return;
      const outcome = classifySpendResponse(result, response.status);
      if (outcome === 'success') {
        await clearSpendAttempt('cable', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setRecovered(recoveredBill(result, response.status));
        setTxnRef(String(result.reference || ''));
        setStep(null);
        setDone(true);
        refreshBillRecents();
        reload();
      } else if (outcome === 'pending' || outcome === 'unknown') {
        setPending(true);
        setPendingMessage(outcome === 'pending'
          ? (result.message || 'Your subscription is processing. Its final status will update only after provider confirmation.')
          : 'We could not confirm this subscription. Check History before trying again.');
        setTxnRef(String(result.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      } else if (result.code === 'pin_incorrect' || result.code === 'pin_locked') {
        setPinError(result.message || 'Incorrect PIN');  // keep key: no debit happened
      } else {
        await clearSpendAttempt('cable', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        if (result.code === 'price_changed') setQuoteRevision((value) => value + 1);
        notify('Error', result.message || 'Transaction failed');
        setStep(null);
      }
    } catch {
      if (!isCurrentSession()) return;
      if (deliveryStarted) {
        setPending(true);
        setPendingMessage('We could not confirm this subscription. Check History before trying again.');
        setStep(null);
        setDone(true);
        reload();
      } else {
        notify('Unable to start subscription', 'Could not safely prepare this request. Please try again.');
      }
    } finally {
      purchaseInFlight.current = false;
      if (isCurrentSession()) setBusy(false);
    }
  };

  if (done) {
    const receiptTotal = recovered ? recovered.total : total;
    return (
      <Screen scroll={false}>
        <Receipt
          title={pending ? 'Subscription processing' : recovered ? 'Earlier attempt confirmed' : 'Subscription active'}
          message={pending
            ? pendingMessage
            : recovered
              ? 'This confirms your earlier subscription. No new subscription was purchased. Start a new purchase to subscribe again.'
            : `${provider.name} ${planObj?.label || ''} on ${iuc} is now active.`}
          rows={[['Customer', verifiedName], ['Provider', provider.name], ['Smartcard / IUC', iuc], ['Plan', planLabel], ...(recovered ? [] : feeRows), ['Total', receiptTotal == null ? 'Check History' : money(receiptTotal), true]]}
          reference={txnRef}
          status={pending ? 'Processing' : 'Successful'}
          footer={pending ? <Btn label="Check transaction history" variant="outline" onPress={() => router.push('/history')} /> : undefined}
          onDone={() => router.replace('/home')}
        />
      </Screen>
    );
  }

  return (
    <Screen>
      <Header title="Cable TV" onBack={() => router.back()} />

      <Label>Select provider</Label>
      <ProviderGrid items={PROVIDERS} value={prov} onPick={changeProvider} cols={4} borderless />

      <RecentField
        label="Smartcard / IUC number"
        value={iuc}
        onChangeText={changeIuc}
        onPick={(it) => changeIuc(it.value)}
        items={cards.slice(0, 5).map((r) => ({ value: r.iuc, sub: [r.name, `Last paid ${shortDate(r.last_used)}`].filter(Boolean).join(' · ') }))}
        menuTitle="Recent smartcard numbers"
        anotherLabel="Use another smartcard number"
        tag={iuc && cards.some((r) => r.iuc === iuc) ? 'Last used' : undefined}
        placeholder="1234 5678 90"
        maxLength={12}
      />
      <View style={{ marginTop: 8, marginBottom: 8 }}>
        {verifiedName ? (
          <Text style={{ color: c.brandDeep, fontFamily: font.semibold, fontSize: 12.5 }}>✓ {verifiedName}</Text>
        ) : validating ? (
          <Text style={{ color: c.ink3, fontFamily: font.regular, fontSize: 12.5 }}>Checking…</Text>
        ) : iuc.length >= 8 && attemptedRef.current === `${prov}:${iuc}` ? (
          // The automatic check ran and found no name: offer a retry.
          <Btn label="Try again" variant="ghost" size="sm" full={false} onPress={validateIuc} style={{ backgroundColor: 'transparent', alignSelf: 'flex-start', paddingHorizontal: 0 }} />
        ) : null}
      </View>

      <Label>Choose a bouquet</Label>
      {loadingPlans ? (
        <Loading full={false} />
      ) : currentPlans.length === 0 ? (
        <View><Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>No bouquets available.</Text><Btn label="Retry plans" variant="outline" onPress={() => setCatalogueRevision((value) => value + 1)} /></View>
      ) : (
        <PlanList plans={quotedPlans} value={plan} onPick={setPlan} borderless />
      )}
      {planObj && !hasAuthoritativePrice ? (
        <View style={{ marginTop: 12, gap: 8 }}>
          <Text accessibilityLiveRegion="polite" style={{ color: c.ink2, fontFamily: font.regular }}>
            {checkingPrice ? 'Checking the price…' : 'We couldn’t confirm this price. Refresh it before paying.'}
          </Text>
          {!checkingPrice && <Btn label="Refresh price" variant="outline" onPress={() => setQuoteRevision((value) => value + 1)} />}
        </View>
      ) : null}
      <View style={{ height: 14 }} />
      {bankFee > 0 && amount > 0 ? (
        <Text style={{ color: c.ink3, fontFamily: font.regular, fontSize: 12.5, marginBottom: 4 }}>
          Bank fee {money(bankFee)} · Total {money(total)}
        </Text>
      ) : null}
      {amount > 0 ? <BalanceHint amount={total} balance={balance} /> : null}
      {billPaymentsAvailable !== true ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Bill payments are currently unavailable. Refresh your wallet or try again later.</Text> : null}

      <Btn label="Continue" disabled={!valid} onPress={() => setStep('confirm')} />

      <ConfirmSheet
        open={step === 'confirm'}
        onClose={() => setStep(null)}
        title="Confirm subscription"
        total={total}
        balance={balance}
        rows={[['Customer', verifiedName], ['Provider', provider.name], ['Smartcard', iuc], ['Plan', planLabel], ...feeRows]}
        onPay={() => { reviewedPayment.current = JSON.stringify([[prov, plan, iuc.trim()].join('|'), total]); setStep(null); setPinError(''); setTimeout(() => setStep('pin'), 320); }}
      />

      <Sheet protectScreen open={step === 'pin'} onClose={() => !busy && setStep(null)} title="Enter your PIN">
        <Text style={{ fontSize: 13.5, lineHeight: 20, color: c.ink3, marginBottom: 16, marginTop: 0, fontFamily: font.regular }}>
          {busy ? 'Authorizing payment…' : `Confirm payment of ${money(total)}`}
        </Text>
        <PinPad onComplete={(p) => purchase(p)} busy={busy} error={pinError} />
      </Sheet>
    </Screen>
  );
};

export default BuyCable;

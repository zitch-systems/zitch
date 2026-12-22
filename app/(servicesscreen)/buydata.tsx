import React, { useEffect, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { pickContactPhone } from '@/lib/contacts';
import { Loading } from '@/components/design/Loading';
import { router } from 'expo-router';
import { apiPost, publicPost } from '@/lib/api';
import { getSessionGeneration } from '@/lib/secureStore';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, recoveredBill } from '@/lib/spendOutcome';
import { EP } from '@/lib/endpoints';
import { Screen, Header, Btn, Sheet, PinPad, money } from '@/components/design/ui';
import { ConfirmSheet, BalanceHint } from '@/components/design/flowkit';
import { NetworkCircles, NetDot, RecentField, PillTabs, PlanGrid, SectionTitle, NETWORK_LABELS, type RecentItem } from '@/components/design/billkit';
import { refreshBillRecents, shortDate, groupPhone } from '@/lib/recents';
import { notify } from '@/components/design/Notify';
import Receipt from '@/components/design/Receipt';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';
import { useTopUpRecipient } from '@/hooks/useTopUpRecipient';

const NETWORKS = [
  { id: '1', name: 'MTN', color: '#FFCC00', logo: require('@/assets/images/providers/mtn.png') },
  { id: '2', name: 'GLO', color: '#2BB24C', logo: require('@/assets/images/providers/glo.png') },
  { id: '3', name: 'Airtel', color: '#E40000', logo: require('@/assets/images/providers/airtel.png') },
  { id: '4', name: '9mobile', color: '#0A8A3D', logo: require('@/assets/images/providers/9mobile.png') },
];
const PLAN_TYPES = [
  { v: '1', label: 'SME' },
  { v: '2', label: 'SME2' },
  { v: '3', label: 'Gifting' },
  { v: '4', label: 'Corporate' },
];

// The bank's list runs to dozens of plans per network, so a long one is split by how
// long the plans last. The server says which group each plan is in.
const PERIODS = [
  { v: 'monthly', label: 'Monthly' },
  { v: 'weekly', label: 'Weekly' },
  { v: 'daily', label: 'Daily' },
  { v: 'longer', label: 'Longer' },
];
const PLANS_BEFORE_TABS = 9;

type Plan = { id: string; label: string; name: string; validity?: string; sub?: string; period: string; price: number };
type Step = null | 'confirm' | 'pin';

const BuyData = () => {
  const { c } = useTheme();
  const sessionGeneration = useRef(getSessionGeneration());
  const isCurrentSession = () => sessionGeneration.current === getSessionGeneration();
  const { balance, reload, billPaymentsAvailable, phoneNumber } = useWallet();
  const [planType, setPlanType] = useState('1');
  const [hasPlanTypes, setHasPlanTypes] = useState(false);
  const [period, setPeriod] = useState('');
  const [plan, setPlan] = useState('');
  const { recents, own, ownNet, phone, net, suggested, changePhone, pickNetwork, lockRecipient } =
    useTopUpRecipient(phoneNumber);
  const phoneItems: RecentItem[] = [
    ...(own ? [{ value: own, title: groupPhone(own), sub: [NETWORK_LABELS[ownNet], 'My number'].filter(Boolean).join(' · '), leading: <NetDot net={ownNet} size={34} /> }] : []),
    ...recents.phones.filter((r) => r.phone !== own).slice(0, 5).map((r) => ({
      value: r.phone, title: groupPhone(r.phone),
      sub: `${NETWORK_LABELS[r.network] || ''} · Last topped up ${shortDate(r.last_used)}`,
      leading: <NetDot net={r.network} size={34} />,
    })),
  ];
  const [price, setPrice] = useState('');
  const [quoteRevision, setQuoteRevision] = useState(0);
  const [checkingPrice, setCheckingPrice] = useState(false);
  const [priceFor, setPriceFor] = useState('');
  const [plans, setPlans] = useState<Plan[]>([]);
  const [plansFor, setPlansFor] = useState('');
  const [loadingPlans, setLoadingPlans] = useState(false);
  const [catalogueRevision, setCatalogueRevision] = useState(0);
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

  // Fetch plans whenever network + plan type are chosen.
  useEffect(() => {
    if (!net || !planType) return;
    const requestedFor = `${net}|${planType}`;
    let current = true;
    setLoadingPlans(true);
    setPlan('');
    setPlans([]);
    setPlansFor('');
    publicPost('/api/utility/get_data_plans/', { datanetwork: net, selectedPlanType: planType }, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => {
        if (current && res?.data_plans) {
          setHasPlanTypes(res.has_plan_types !== false);
          setPlans(res.data_plans.map((p: any) => ({
            id: String(p.plan_code),
            // The tile leads with the main allowance; what comes with it goes underneath.
            label: p.size || p.name,
            name: p.name,
            validity: p.validity,
            sub: [p.validity, p.extras].filter(Boolean).join(' · '),
            period: p.period || '',
            price: Number(p.price ?? 0),
          })));
          setPlansFor(requestedFor);
        }
      })
      .catch(() => {})
      .finally(() => { if (current) setLoadingPlans(false); });
    return () => { current = false; };
  }, [net, planType, catalogueRevision]);

  // Fetch authoritative price for the chosen plan.
  useEffect(() => {
    setPrice('');
    setPriceFor('');
    setCheckingPrice(!!plan);
    if (!plan) return;
    const requestedFor = `${net}|${planType}|${plan}`;
    let current = true;
    publicPost('/api/utility/get_data_plans_price/', { selectedDataPlan: plan }, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => {
        if (current && res?.price != null) {
          setPrice(String(res.price));
          setPriceFor(requestedFor);
        }
      })
      .catch(() => {})
      .finally(() => { if (current) setCheckingPrice(false); });
    return () => { current = false; };
  }, [net, planType, plan, quoteRevision]);

  const network = NETWORKS.find((n) => n.id === net)!;
  const currentPlanContext = `${net}|${planType}`;
  const currentPlans = plansFor === currentPlanContext ? plans : [];
  const planObj = currentPlans.find((p) => p.id === plan);
  const planLabel = [planObj?.name, planObj?.validity].filter(Boolean).join(' · ') || '—';
  const periods = currentPlans.length > PLANS_BEFORE_TABS && currentPlans.every((p) => p.period)
    ? PERIODS.filter((o) => currentPlans.some((p) => p.period === o.v)) : [];
  const shownPeriod = periods.some((o) => o.v === period) ? period : periods[0]?.v;
  const currentPrice = !checkingPrice && priceFor === `${currentPlanContext}|${plan}` ? price : '';
  const amount = Number(currentPrice || 0);
  const hasAuthoritativePrice = /^\d+(?:\.\d{1,2})?$/.test(currentPrice) && Number.isFinite(amount) && amount > 0;
  const quotedPlans = hasAuthoritativePrice
    ? currentPlans.map((item) => item.id === plan ? { ...item, price: amount } : item)
    : currentPlans;
  const shownPlans = periods.length > 1 ? quotedPlans.filter((item) => item.period === shownPeriod) : quotedPlans;
  const valid = billPaymentsAvailable === true && /^0[789]\d{9}$/.test(phone) && !!planObj && hasAuthoritativePrice && amount <= balance;
  const purchase = async (enteredPin: string) => {
    if (!isCurrentSession() || !valid || done || purchaseInFlight.current) return;
    const fingerprint = [net, plan, phone.trim()].join('|');
    if (reviewedPayment.current !== null && reviewedPayment.current !== JSON.stringify([fingerprint, amount])) {
      setStep('confirm');
      notify('Review payment again', 'The payment details changed. Check them before entering your PIN.');
      return;
    }
    purchaseInFlight.current = true;
    let deliveryStarted = false;
    setBusy(true);
    try {
      const requestKey = await acquireSpendAttempt('data', fingerprint);
      if (!isCurrentSession()) return;
      deliveryStarted = true;
      const response = await apiPost(EP.utility.buyData, {
        phone,
        datanetwork: net,
        selectedDataPlan: plan,
        expected_amount: currentPrice,
        transaction_pin: enteredPin,
        idempotency_key: requestKey,
      });
      const result = await response.json();
      if (!isCurrentSession()) return;
      const outcome = classifySpendResponse(result, response.status);
      if (outcome === 'success') {
        await clearSpendAttempt('data', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setRecovered(recoveredBill(result, response.status));
        setTxnRef(String(result.reference || ''));
        setStep(null);
        setDone(true);
        reload();
        refreshBillRecents();
      } else if (outcome === 'pending' || outcome === 'unknown') {
        setPending(true);
        setPendingMessage(outcome === 'pending'
          ? (result.message || 'Your data purchase is processing. Its final status will update only after provider confirmation.')
          : 'We could not confirm this data purchase. Check History before trying again.');
        setTxnRef(String(result.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      } else if (result.code === 'pin_incorrect' || result.code === 'pin_locked') {
        setPinError(result.message || 'Incorrect PIN');  // keep key: no debit happened
      } else {
        await clearSpendAttempt('data', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        if (result.code === 'price_changed') setQuoteRevision((value) => value + 1);
        notify('Error', result.message || 'Transaction failed');
        setStep(null);
      }
    } catch {
      if (!isCurrentSession()) return;
      if (deliveryStarted) {
        setPending(true);
        setPendingMessage('We could not confirm this data purchase. Check History before trying again.');
        setStep(null);
        setDone(true);
        reload();
      } else {
        notify('Unable to start purchase', 'Could not safely prepare this request. Please try again.');
      }
    } finally {
      purchaseInFlight.current = false;
      if (isCurrentSession()) setBusy(false);
    }
  };

  if (done) {
    const receiptTotal = recovered ? recovered.total : amount;
    return (
      <Screen scroll={false}>
        <Receipt
          title={pending ? 'Purchase processing' : recovered ? 'Earlier attempt confirmed' : 'Successful'}
          message={pending
            ? pendingMessage
            : recovered
              ? 'This confirms your earlier data purchase. No new bundle was bought. Start a new purchase to buy again.'
            : `Your ${planObj?.label || 'data'} purchase to ${phone} was successful.`}
          rows={[['Type', 'Data bundle'], ['Network', network.name], ['Phone', phone], ['Plan', planLabel], ['Total', receiptTotal == null ? 'Check History' : money(receiptTotal), true]]}
          reference={txnRef}
          status={pending ? 'Processing' : 'Successful'}
          footer={pending ? <Btn label="Check transaction history" variant="outline" onPress={() => router.push('/history')} /> : undefined}
          onDone={() => router.replace('/home')}
        />
      </Screen>
    );
  }

  // The contacts button on the phone field: asks for permission, then the
  // system picker; only the chosen number is read.
  const pickFromContacts = async () => {
    const res = await pickContactPhone();
    if (res.ok) changePhone(res.contact.phone);
    else if (res.reason === 'no-number') notify('No Nigerian number', 'That contact has no Nigerian mobile number. Pick another contact.');
    else if (res.reason === 'unavailable') notify('Contacts', 'Contacts are not available on this device.');
  };

  return (
    <Screen>
      <Header title="Data" onBack={() => router.back()} />

      <SectionTitle>Select network</SectionTitle>
      <NetworkCircles value={net} onPick={pickNetwork} />

      <RecentField
        label="Phone number"
        value={phone}
        onChangeText={changePhone}
        onContacts={pickFromContacts}
        onPick={(it) => changePhone(it.value)}
        items={phoneItems}
        menuTitle="Numbers you've topped up"
        anotherLabel="Use another number"
        tag={phone && phone === own ? 'My number' : undefined}
        leading={<NetDot net={net} size={30} />}
        below={phone.length === 11 && suggested !== net ? (
          <Text accessibilityLiveRegion="polite" style={{ color: c.ink2, fontFamily: font.regular, marginTop: 6 }}>
            {suggested ? `Check the network. This number suggests ${NETWORK_LABELS[suggested]}. Keep ${network.name} if the number was ported.`
              : `Check that ${network.name} is correct for this number.`}
          </Text>
        ) : undefined}
        format={groupPhone}
        maxLength={15}
        placeholder="0801 234 5678"
        autoComplete="tel"
      />

      {hasPlanTypes && (
        <>
          <SectionTitle top={22}>Plan type</SectionTitle>
          <PillTabs options={PLAN_TYPES} value={planType} onChange={setPlanType} />
        </>
      )}

      <SectionTitle top={20}>Choose a plan</SectionTitle>
      {loadingPlans ? (
        <Loading full={false} />
      ) : currentPlans.length === 0 ? (
        <View><Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>No plans available for this selection.</Text><Btn label="Retry plans" variant="outline" onPress={() => setCatalogueRevision((value) => value + 1)} /></View>
      ) : (
        <View style={{ gap: 12 }}>
          {/* Changing tab drops the chosen plan, or a plan out of sight could be bought. */}
          {periods.length > 1 && <PillTabs options={periods} value={shownPeriod!} onChange={(v) => { setPeriod(v); setPlan(''); }} />}
          <PlanGrid plans={shownPlans} value={plan} onPick={setPlan} />
        </View>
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
      <BalanceHint amount={amount} balance={balance} />
      {billPaymentsAvailable !== true ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Bill payments are currently unavailable. Refresh your wallet or try again later.</Text> : null}

      <Btn label="Continue" disabled={!valid} onPress={() => { lockRecipient(); setStep('confirm'); }} />

      <ConfirmSheet
        open={step === 'confirm'}
        onClose={() => setStep(null)}
        title="Confirm data"
        productIcon={network.logo}
        total={amount}
        balance={balance}
        rows={[['Network', network.name], ['Phone', phone], ['Plan', planLabel]]}
        onPay={() => { reviewedPayment.current = JSON.stringify([[net, plan, phone.trim()].join('|'), amount]); setStep(null); setPinError(''); setTimeout(() => setStep('pin'), 320); }}
      />

      <Sheet protectScreen open={step === 'pin'} onClose={() => !busy && setStep(null)} title="Enter your PIN">
        <Text style={{ fontSize: 13.5, lineHeight: 20, color: c.ink3, marginBottom: 16, marginTop: 0, fontFamily: font.regular }}>
          {busy ? 'Authorizing payment…' : `Confirm payment of ${money(amount)}`}
        </Text>
        <PinPad onComplete={(p) => purchase(p)} busy={busy} error={pinError} />
      </Sheet>
    </Screen>
  );
};

export default BuyData;

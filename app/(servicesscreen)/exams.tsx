import React, { useEffect, useRef, useState } from 'react';
import { View, Text, Pressable } from 'react-native';
import { router } from 'expo-router';
import { publicPost } from '@/lib/api';
import { getSessionGeneration } from '@/lib/secureStore';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, recoveredBill } from '@/lib/spendOutcome';
import { examsService } from '@/lib/services/bills';
import { Screen, Header, Field, Btn, Sheet, PinPad, money, Naira } from '@/components/design/ui';
import { Label, Monogram, ConfirmSheet, BalanceHint } from '@/components/design/flowkit';
import { RecentField, type RecentItem } from '@/components/design/billkit';
import { useBillRecents, refreshBillRecents, shortDate, groupPhone } from '@/lib/recents';
import { notify } from '@/components/design/Notify';
import ExamPins from '@/components/design/ExamPins';
import Receipt from '@/components/design/Receipt';
import ZIcon from '@/components/design/ZIcon';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';
import { purchasablePhoneNumber } from '@/lib/phone';

const EXAM_COLORS: Record<string, string> = {
  waec: '#0B7A3B', neco: '#1E5BB8', jamb: '#7A1FA2', nabteb: '#C0392B',
};

type Exam = { code: string; name: string; description: string; price: string; needs_profile_id?: boolean; max_quantity?: number };
type Step = null | 'confirm' | 'pin';

const Exams = () => {
  const { c } = useTheme();
  const sessionGeneration = useRef(getSessionGeneration());
  const isCurrentSession = () => sessionGeneration.current === getSessionGeneration();
  const { balance, reload, billPaymentsAvailable, phoneNumber } = useWallet();
  const [exams, setExams] = useState<Exam[]>([]);
  const [quoteRevision, setQuoteRevision] = useState(0);
  const [catalogueLoading, setCatalogueLoading] = useState(true);
  const [selected, setSelected] = useState('');
  const [qty, setQty] = useState(1);
  const [phone, setPhone] = useState(() => purchasablePhoneNumber(phoneNumber));
  const phoneEdited = useRef(false);
  useEffect(() => {
    if (!phoneEdited.current) setPhone((current) => current || purchasablePhoneNumber(phoneNumber));
  }, [phoneNumber]);
  // Your own number first, then the numbers PINs went to before.
  const recents = useBillRecents();
  const own = purchasablePhoneNumber(phoneNumber);
  const phoneItems: RecentItem[] = [
    ...(own ? [{ value: own, title: groupPhone(own), sub: 'My number' }] : []),
    ...recents.exam_phones.filter((r) => r.phone !== own).slice(0, 5).map((r) => ({
      value: r.phone, title: groupPhone(r.phone), sub: `Last used ${shortDate(r.last_used)}`,
    })),
  ];
  const changePhone = (v: string) => { phoneEdited.current = true; setPhone(purchasablePhoneNumber(v) || v.replace(/\D/g, '').slice(0, 15)); };
  const [step, setStep] = useState<Step>(null);
  const [busy, setBusy] = useState(false);
  const purchaseInFlight = useRef(false);
  const reviewedPayment = useRef<string | null>(null);
  const [done, setDone] = useState(false);
  const [pending, setPending] = useState(false);
  const [pendingMessage, setPendingMessage] = useState('');
  const [recovered, setRecovered] = useState<ReturnType<typeof recoveredBill>>(null);
  const [txnRef, setTxnRef] = useState('');
  const [purchasedPins, setPurchasedPins] = useState<string[]>([]);
  const [pinError, setPinError] = useState('');
  useEffect(() => {
    let current = true;
    setCatalogueLoading(true);
    publicPost('/api/exams/list/', {}, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => {
        if (!current || !Array.isArray(res.exams)) return;
        const list = res.exams as { code: string }[];
        setExams(res.exams);
        // A reload after a price change keeps the customer's choice. Resetting to
        // the first exam silently swapped, say, NECO for WAEC on the next review.
        setSelected((prev) => (list.some((e) => e.code === prev) ? prev : list[0]?.code ?? ''));
      })
      .catch(() => {})
      .finally(() => { if (current) setCatalogueLoading(false); });
    return () => { current = false; };
  }, [quoteRevision]);

  const exam = exams.find((e) => e.code === selected);
  const maxQty = Math.max(1, Math.min(10, exam?.max_quantity ?? 10));
  const needsProfile = !!exam?.needs_profile_id;
  const [profileId, setProfileId] = useState('');
  const [candidate, setCandidate] = useState<{ product: string; id: string; name: string } | null>(null);
  const [verificationAttempt, retryVerification] = useState(0);
  const [candidateError, setCandidateError] = useState('');
  useEffect(() => { if (qty > maxQty) setQty(maxQty); }, [qty, maxQty]);
  useEffect(() => {
    setCandidate(null);
    setCandidateError('');
    if (!needsProfile || !/^\d{10}$/.test(profileId)) return;
    let current = true;
    examsService.verify(selected, profileId)
      .then((res) => {
        if (!current) return;
        if (res.success === true && typeof res.customer_name === 'string' && res.customer_name.trim()) {
          setCandidate({ product: selected, id: profileId, name: res.customer_name.trim() });
        }
        else setCandidateError(res.message || 'Could not verify this Profile ID');
      })
      .catch(() => { if (current) setCandidateError('Could not verify this Profile ID'); });
    return () => { current = false; };
  }, [needsProfile, profileId, selected, verificationAttempt]);
  const profileReady = !needsProfile || (candidate?.product === selected && candidate.id === profileId);
  const amount = exam ? Number(exam.price) * qty : 0;
  const valid = billPaymentsAvailable === true && !!exam && profileReady && qty <= maxQty && /^0[789]\d{9}$/.test(phone) && Number.isFinite(amount) && amount > 0 && amount <= balance;

  const purchase = async (pin: string) => {
    if (!isCurrentSession() || !valid || done || purchaseInFlight.current) return;
    const fingerprint = [selected, String(qty), phone.trim(), needsProfile ? profileId : ''].join('|');
    if (reviewedPayment.current !== null && reviewedPayment.current !== JSON.stringify([fingerprint, amount])) {
      setStep('confirm');
      notify('Review payment again', 'The payment details changed. Check them before entering your PIN.');
      return;
    }
    purchaseInFlight.current = true;
    let deliveryStarted = false;
    setBusy(true);
    try {
      const requestKey = await acquireSpendAttempt('exam', fingerprint);
      if (!isCurrentSession()) return;
      deliveryStarted = true;
      const res = await examsService.buy(selected, qty, phone, pin, requestKey, amount, needsProfile ? profileId : undefined);
      if (!isCurrentSession()) return;
      const outcome = classifySpendResponse(res);
      if (outcome === 'success') {
        await clearSpendAttempt('exam', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setRecovered(recoveredBill(res));
        setTxnRef(String(res.reference || ''));
        const delivered = Array.isArray(res.pins)
          ? res.pins
          : (res.pins ? [res.pins] : []);
        setPurchasedPins(delivered.map((value: unknown) => String(value ?? '').trim()).filter(Boolean));
        setStep(null);
        setDone(true);
        refreshBillRecents();
        reload();
      } else if (outcome === 'pending' || outcome === 'unknown') {
        setPending(true);
        setPendingMessage(outcome === 'pending'
          ? (res.message || 'Your exam PIN purchase is processing. Its final status will update only after provider confirmation.')
          : 'We could not confirm this exam PIN purchase. Check History before trying again.');
        setTxnRef(String(res.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      } else if (res.code === 'pin_incorrect' || res.code === 'pin_locked') {
        setPinError(res.message || 'Incorrect PIN');
      } else {
        await clearSpendAttempt('exam', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        if (res.code === 'price_changed') { setExams([]); setQuoteRevision((value) => value + 1); }
        notify('Error', res.message || 'Transaction failed');
        setStep(null);
      }
    } catch {
      if (!isCurrentSession()) return;
      if (deliveryStarted) {
        setPending(true);
        setPendingMessage('We could not confirm this exam PIN purchase. Check History before trying again.');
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

  if (done && exam) {
    const receiptTotal = recovered ? recovered.total : amount;
    return (
      <Screen scroll={false}>
        <Receipt
          title={pending ? 'Purchase processing' : !purchasedPins.length ? 'Payment confirmed' : recovered ? 'Earlier attempt confirmed' : 'PIN purchased'}
          message={pending
            ? pendingMessage
            : !purchasedPins.length
              ? 'Your payment succeeded, but the PIN is missing from this receipt. Check History or contact support with the reference. Do not pay again.'
            : recovered
              ? 'This confirms your earlier exam PIN purchase. No new purchase was made. Start a new purchase to buy again.'
            : `Your ${exam.name} ${exam.description} (${qty}) purchase is complete. Keep your PIN details for use.`}
          rows={[
            ['Exam', exam.name],
            ['Item', exam.description],
            ['Quantity', String(qty)],
            ['Phone', phone],
            ['Total', receiptTotal == null ? 'Check History' : money(receiptTotal), true],
          ]}
          reference={txnRef}
          status={pending ? 'Processing' : 'Successful'}
          footer={pending || !purchasedPins.length ? (
            <Btn label="Check transaction history" variant="outline" onPress={() => txnRef
              ? router.push({ pathname: '/txndetail', params: {
                type: 'Exam PIN', amount: String(receiptTotal ?? ''), dir: 'out', reference: txnRef,
                status: pending ? 'Pending' : 'Successful',
              } })
              : router.push('/history')} />
          ) : <ExamPins reference={txnRef} issued={purchasedPins} />}
          onDone={() => router.replace('/home')}
        />
      </Screen>
    );
  }

  // Nothing to choose from: say so on its own, not above a form that cannot be used.
  if (!catalogueLoading && exams.length === 0) {
    return (
      <Screen>
        <Header title="Exams · JAMB / WAEC" onBack={() => router.back()} />
        <View style={{ alignItems: 'center', paddingHorizontal: 16, paddingTop: 46 }}>
          <View style={{ width: 72, height: 72, borderRadius: 24, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center' }}>
            <ZIcon name="jamb" size={30} color={c.ink3} />
          </View>
          <Text style={{ fontSize: 18, fontFamily: font.bold, color: c.ink1, marginTop: 18, textAlign: 'center' }}>No exam PINs right now</Text>
          <Text style={{ fontSize: 13.5, color: c.ink3, fontFamily: font.regular, lineHeight: 20, textAlign: 'center', marginTop: 8 }}>JAMB and WAEC PINs are not available at the moment. Please try again later.</Text>
          <View style={{ width: '100%', marginTop: 22 }}>
            <Btn label="Try again" variant="outline" onPress={() => setQuoteRevision((value) => value + 1)} />
          </View>
        </View>
      </Screen>
    );
  }

  return (
    <Screen>
      <Header title="Exams · JAMB / WAEC" onBack={() => router.back()} />

      <Label>Select exam</Label>
      {catalogueLoading ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Loading available exam products…</Text> : null}

      <View style={{ gap: 10, marginBottom: 16 }}>
        {exams.map((e) => {
          const on = selected === e.code;
          return (
            <Pressable
              key={e.code}
              accessibilityRole="radio"
              accessibilityLabel={`${e.name}, ${e.description}, ${money(Number(e.price))}`}
              accessibilityState={{ selected: on }}
              onPress={() => setSelected(e.code)}
              style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 13, paddingHorizontal: 14, borderRadius: 15, backgroundColor: c.surface, borderWidth: 2, borderColor: on ? c.brand : c.line }}
            >
              <Monogram text={e.name.slice(0, 2)} color={EXAM_COLORS[e.code] || c.brand} />
              <View style={{ flex: 1 }}>
                <Text style={{ fontSize: 15, fontFamily: font.bold, color: c.ink1 }}>{e.name}</Text>
                <Text style={{ fontSize: 12.5, color: c.ink3, fontFamily: font.regular }}>{e.description}</Text>
              </View>
              <Text style={{ fontFamily: font.bold, color: on ? c.brand : c.ink1, fontVariant: ['tabular-nums'] }}><Naira />{Number(e.price).toLocaleString()}</Text>
            </Pressable>
          );
        })}
      </View>

      <Label>Quantity</Label>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 16, marginBottom: 16 }}>
        <Pressable accessibilityRole="button" accessibilityLabel="Decrease quantity" accessibilityState={{ disabled: qty <= 1 }} disabled={qty <= 1} onPress={() => setQty((q) => Math.max(1, q - 1))} style={{ width: 46, height: 46, borderRadius: 13, borderWidth: 1.5, borderColor: c.line, backgroundColor: c.surface, alignItems: 'center', justifyContent: 'center' }}>
          <Text style={{ fontSize: 22, fontFamily: font.bold, color: c.ink1 }}>−</Text>
        </Pressable>
        <Text style={{ fontSize: 20, fontFamily: font.extrabold, color: c.ink1, minWidth: 28, textAlign: 'center' }}>{qty}</Text>
        <Pressable accessibilityRole="button" accessibilityLabel="Increase quantity" accessibilityState={{ disabled: qty >= maxQty }} disabled={qty >= maxQty} onPress={() => setQty((q) => Math.min(maxQty, q + 1))} style={{ width: 46, height: 46, borderRadius: 13, borderWidth: 1.5, borderColor: c.line, backgroundColor: c.surface, alignItems: 'center', justifyContent: 'center' }}>
          <Text style={{ fontSize: 22, fontFamily: font.bold, color: c.ink1 }}>+</Text>
        </Pressable>
      </View>

      {needsProfile ? (
        <>
          <Label>JAMB Profile ID</Label>
          <Field
            tint
            value={profileId}
            onChangeText={(v) => setProfileId(v.replace(/\D/g, '').slice(0, 10))}
            keyboardType="number-pad"
            maxLength={10}
            placeholder="10-digit Profile ID"
          />
          <Text style={{ color: candidateError ? c.red : c.ink3, fontFamily: font.regular, fontSize: 12.5, marginTop: 6, marginBottom: 12 }}>
            {profileReady && candidate ? `Candidate: ${candidate.name}` : candidateError || 'We check the Profile ID with JAMB before you pay.'}
          </Text>
          {candidateError ? (
            <Btn label="Retry verification" variant="outline" onPress={() => retryVerification((value) => value + 1)} />
          ) : null}
        </>
      ) : null}

      <RecentField
        label="Phone number (PIN delivery)"
        value={phone}
        onChangeText={changePhone}
        onPick={(it) => changePhone(it.value)}
        items={phoneItems}
        menuTitle="Recent numbers"
        anotherLabel="Use another number"
        tag={phone && phone === own ? 'My number' : undefined}
        format={groupPhone}
        maxLength={15}
        placeholder="0801 234 5678"
        autoComplete="tel"
      />
      <View style={{ height: 10 }} />
      <BalanceHint amount={amount} balance={balance} />
      {billPaymentsAvailable !== true ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Bill payments are currently unavailable. Refresh your wallet or try again later.</Text> : null}

      <Btn label={amount > 0 ? `Continue · ${money(amount)}` : 'Continue'} disabled={!valid} onPress={() => setStep('confirm')} />

      <ConfirmSheet
        open={step === 'confirm'}
        onClose={() => setStep(null)}
        title="Confirm purchase"
        total={amount}
        balance={balance}
        rows={exam ? [['Exam', exam.name], ['Item', exam.description], ['Quantity', String(qty)], ...(needsProfile && candidate ? [['Candidate', `${candidate.name} · ${profileId}`] as [string, string]] : []), ['Phone', phone]] : []}
        onPay={() => { reviewedPayment.current = JSON.stringify([[selected, String(qty), phone.trim(), needsProfile ? profileId : ''].join('|'), amount]); setStep(null); setPinError(''); setTimeout(() => setStep('pin'), 320); }}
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

export default Exams;

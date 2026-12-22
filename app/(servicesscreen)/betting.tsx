import React, { useEffect, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { router } from 'expo-router';
import { publicPost } from '@/lib/api';
import { getSessionGeneration } from '@/lib/secureStore';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, recoveredBill } from '@/lib/spendOutcome';
import { bettingService } from '@/lib/services/bills';
import ZIcon from '@/components/design/ZIcon';
import { Screen, Header, Field, Btn, Sheet, PinPad, money, Naira } from '@/components/design/ui';
import { Label, ProviderGrid, QuickAmounts, ConfirmSheet, BalanceHint } from '@/components/design/flowkit';
import { RecentField, Tick } from '@/components/design/billkit';
import { useBillRecents, refreshBillRecents, shortDate } from '@/lib/recents';
import Receipt from '@/components/design/Receipt';
import { notify } from '@/components/design/Notify';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';
import { normalizeAmountInput } from '@/lib/amounts';

const AMOUNTS = [200, 500, 1000, 2000, 5000, 10000];
type Platform = { code: string; name: string; color: string; bank_fee?: string };
type Step = null | 'confirm' | 'pin';

const Betting = () => {
  const { c } = useTheme();
  const sessionGeneration = useRef(getSessionGeneration());
  const isCurrentSession = () => sessionGeneration.current === getSessionGeneration();
  const { balance, reload, billPaymentsAvailable } = useWallet();
  const [platforms, setPlatforms] = useState<Platform[]>([]);
  const [quoteRevision, setQuoteRevision] = useState(0);
  const [catalogueLoading, setCatalogueLoading] = useState(true);
  const [selected, setSelected] = useState('');
  const [userId, setUserId] = useState('');
  const [amt, setAmt] = useState('');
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
  useEffect(() => {
    let current = true;
    setCatalogueLoading(true);
    publicPost('/api/betting/list/', {}, 15000)
      .then((r) => { if (r.ok === false) throw new Error('Catalogue unavailable'); return r.json(); })
      .then((res) => { if (current && Array.isArray(res.platforms)) setPlatforms(res.platforms); })
      .catch(() => { if (current) setPlatforms([]); })
      .finally(() => { if (current) setCatalogueLoading(false); });
    return () => { current = false; };
  }, [quoteRevision]);

  // The ID field opens with the last ID used on the chosen platform; the name on
  // the betting account shows once the ID is in, where the platform can be checked.
  const recents = useBillRecents();
  const idEdited = useRef(false);
  const platformChosen = useRef(false);
  // The platform starts on the one last paid, when it is still listed, else the
  // first; a platform the customer picks is kept.
  useEffect(() => {
    if (!platforms.length) return;
    const listed = (code?: string) => !!code && platforms.some((p) => p.code === code);
    if (platformChosen.current && listed(selected)) return;
    const last = recents.betting[0]?.platform;
    const next = listed(last) && !idEdited.current ? last! : listed(selected) ? selected : platforms[0].code;
    if (next !== selected) setSelected(next);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [platforms, recents]);
  const ids = recents.betting.filter((r) => r.platform === selected);
  useEffect(() => {
    if (idEdited.current || !selected) return;
    const last = recents.betting.find((r) => r.platform === selected);
    setUserId(last ? last.user_id : '');
  }, [recents, selected]);
  const [accountName, setAccountName] = useState({ key: '', name: '' });
  const nameKey = `${selected}|${userId}`;
  useEffect(() => {
    if (!selected || userId.length < 6) return;
    let live = true;
    const key = `${selected}|${userId}`;
    const t = setTimeout(() => {
      bettingService.verify(selected, userId).then((r) => {
        if (live && isCurrentSession() && r?.success && r.account_name) setAccountName({ key, name: String(r.account_name) });
      }).catch(() => {});
    }, 450);
    return () => { live = false; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected, userId]);
  const shownName = accountName.key === nameKey ? accountName.name : '';

  const platform = platforms.find((p) => p.code === selected);
  const amount = Number(amt || 0);
  const bankFee = Number(platform?.bank_fee ?? 0);
  const total = amount + bankFee;
  const valid = billPaymentsAvailable === true && !catalogueLoading && !!platform && userId.length >= 4
    && Number.isFinite(total) && bankFee >= 0 && amount >= 100 && total <= balance;

  const fund = async (pin: string) => {
    if (!isCurrentSession() || !valid || done || purchaseInFlight.current) return;
    const fingerprint = [selected, userId.trim(), String(amount)].join('|');
    if (reviewedPayment.current !== null && reviewedPayment.current !== JSON.stringify([fingerprint, total])) {
      setStep('confirm');
      notify('Review payment again', 'The payment details changed. Check them before entering your PIN.');
      return;
    }
    purchaseInFlight.current = true;
    let deliveryStarted = false;
    setBusy(true);
    try {
      const requestKey = await acquireSpendAttempt('betting', fingerprint);
      if (!isCurrentSession()) return;
      deliveryStarted = true;
      const res = await bettingService.fund(selected, userId, amt, pin, requestKey, total.toFixed(2));
      if (!isCurrentSession()) return;
      const outcome = classifySpendResponse(res);
      if (outcome === 'success') {
        await clearSpendAttempt('betting', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setRecovered(recoveredBill(res));
        setTxnRef(String(res.reference || ''));
        setStep(null);
        setDone(true);
        refreshBillRecents();
        reload();
      } else if (outcome === 'pending' || outcome === 'unknown') {
        setPending(true);
        setPendingMessage(outcome === 'pending'
          ? (res.message || 'Your betting-wallet funding is processing. Its final status will update only after provider confirmation.')
          : 'We could not confirm this funding attempt. Check History before trying again.');
        setTxnRef(String(res.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      } else if (res.code === 'pin_incorrect' || res.code === 'pin_locked') {
        setPinError(res.message || 'Incorrect PIN');
      } else {
        await clearSpendAttempt('betting', fingerprint, requestKey);
        if (!isCurrentSession()) return;
        if (res.code === 'price_changed') setQuoteRevision((value) => value + 1);
        notify('Error', res.message || 'Transaction failed');
        setStep(null);
      }
    } catch {
      if (!isCurrentSession()) return;
      if (deliveryStarted) {
        setPending(true);
        setPendingMessage('We could not confirm this funding attempt. Check History before trying again.');
        setStep(null);
        setDone(true);
        reload();
      } else {
        notify('Unable to start funding', 'Could not safely prepare this request. Please try again.');
      }
    } finally {
      purchaseInFlight.current = false;
      if (isCurrentSession()) setBusy(false);
    }
  };

  if (done && platform) {
    return (
      <Screen scroll={false}>
        <Receipt
          title={pending ? 'Funding processing' : recovered ? 'Earlier attempt confirmed' : 'Wallet funded'}
          message={pending
            ? pendingMessage
            : recovered
              ? 'This confirms your earlier betting-wallet funding. No new funding was made. Start a new purchase to fund again.'
            : `${money(amount)} added to your ${platform.name} account ${userId}.`}
          rows={recovered?.total ? [['Platform', platform.name], ['User ID', userId], ['Total', money(recovered.total), true]]
            : pending || recovered ? [['Platform', platform.name], ['User ID', userId]]
            : [['Platform', platform.name], ['User ID', userId], ['Bank fee', money(bankFee)], ['Total', money(total), true]]}
          reference={txnRef}
          status={pending ? 'Processing' : 'Successful'}
          footer={pending ? <Btn label="Check transaction history" variant="outline" onPress={() => router.push('/history')} /> : undefined}
          onDone={() => router.replace('/home')}
        />
      </Screen>
    );
  }

  // Nothing to choose from: say so on its own, not above a form that cannot be used.
  if (!catalogueLoading && platforms.length === 0) {
    return (
      <Screen>
        <Header title="Betting" sub="Fund your betting wallet instantly" onBack={() => router.back()} />
        <View style={{ alignItems: 'center', paddingHorizontal: 16, paddingTop: 46 }}>
          <View style={{ width: 72, height: 72, borderRadius: 24, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center' }}>
            <ZIcon name="dice" size={30} color={c.ink3} />
          </View>
          <Text style={{ fontSize: 18, fontFamily: font.bold, color: c.ink1, marginTop: 18, textAlign: 'center' }}>No betting platforms right now</Text>
          <Text style={{ fontSize: 13.5, color: c.ink3, fontFamily: font.regular, lineHeight: 20, textAlign: 'center', marginTop: 8 }}>Betting top-ups are not available at the moment. Please try again later.</Text>
          <View style={{ width: '100%', marginTop: 22 }}>
            <Btn label="Try again" variant="outline" onPress={() => setQuoteRevision((value) => value + 1)} />
          </View>
        </View>
      </Screen>
    );
  }

  return (
    <Screen>
      <Header title="Betting" sub="Fund your betting wallet instantly" onBack={() => router.back()} />

      <Label>Select platform</Label>
      {catalogueLoading ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Loading available platforms…</Text> : null}

      <ProviderGrid items={platforms.map((p) => ({ id: p.code, name: p.name, color: p.color }))} value={selected} onPick={(code) => { platformChosen.current = true; idEdited.current = false; setSelected(code); }} cols={3} borderless />

      <RecentField
        label="User ID"
        value={userId}
        onChangeText={(v) => { idEdited.current = true; setUserId(v.replace(/\s/g, '').slice(0, 20)); }}
        onPick={(it) => { idEdited.current = true; setUserId(it.value); }}
        items={ids.slice(0, 5).map((r) => ({ value: r.user_id, sub: `Last funded ${shortDate(r.last_used)}` }))}
        menuTitle={`Recent ${platform?.name || 'betting'} IDs`}
        anotherLabel="Use another ID"
        tag={userId && ids.some((r) => r.user_id === userId) ? 'Last used' : undefined}
        leading={<ZIcon name="dice" size={18} color={c.ink3} />}
        keyboardType="default"
        placeholder="Enter betting ID"
        maxLength={20}
        below={shownName ? (
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 7, marginTop: 9, paddingLeft: 4 }}>
            <Tick size={16} bg="#00A01A" />
            <Text style={{ fontSize: 13, fontFamily: font.extrabold, color: c.ink1, letterSpacing: 0.2 }}>{shownName}</Text>
            <Text style={{ fontSize: 12, fontFamily: font.regular, color: c.ink3 }}>· {platform?.name} account</Text>
          </View>
        ) : null}
      />
      <View style={{ height: 16 }} />

      <Label>Amount</Label>
      <QuickAmounts amounts={AMOUNTS} value={amt} onPick={setAmt} />
      <Field
        tint
        grouped
        value={amt}
        onChangeText={(v) => { const normalized = normalizeAmountInput(v); if (normalized !== null) setAmt(normalized); }}
        keyboardType="decimal-pad"
        placeholder="Enter amount"
        prefix={<Naira style={{ color: c.ink2, fontSize: 16, fontWeight: '800' }} />}
      />
      <View style={{ height: 6 }} />
      <BalanceHint amount={total} balance={balance} />
      {billPaymentsAvailable !== true ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Bill payments are currently unavailable. Refresh your wallet or try again later.</Text> : null}

      <Btn label="Continue" disabled={!valid} onPress={() => setStep('confirm')} />

      <ConfirmSheet
        open={step === 'confirm'}
        onClose={() => setStep(null)}
        title="Confirm funding"
        total={total}
        balance={balance}
        rows={platform ? [['Platform', platform.name], ['User ID', userId], ['Funding amount', money(amount)], ['Bank fee', money(bankFee)]] : []}
        onPay={() => { reviewedPayment.current = JSON.stringify([[selected, userId.trim(), String(amount)].join('|'), total]); setStep(null); setPinError(''); setTimeout(() => setStep('pin'), 320); }}
      />

      <Sheet protectScreen open={step === 'pin'} onClose={() => !busy && setStep(null)} title="Enter your PIN">
        <Text style={{ fontSize: 13.5, lineHeight: 20, color: c.ink3, marginBottom: 16, marginTop: 0, fontFamily: font.regular }}>
          {busy ? 'Authorizing payment…' : `Confirm payment of ${money(total)}`}
        </Text>
        <PinPad onComplete={(p) => fund(p)} busy={busy} error={pinError} />
      </Sheet>
    </Screen>
  );
};

export default Betting;

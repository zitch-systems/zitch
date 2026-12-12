import React, { useEffect, useMemo, useRef, useState } from 'react';
import { View, Text, Alert, Keyboard, Pressable } from 'react-native';
import { router, useLocalSearchParams } from 'expo-router';
import { getToken, getSessionGeneration } from '@/lib/secureStore';
import { apiPost, publicPost } from '@/lib/api';
import { acquireSpendAttempt, clearSpendAttempt } from '@/lib/pendingSpend';
import { classifySpendResponse, isRecoveredSpendResponse } from '@/lib/spendOutcome';
import { EP } from '@/lib/endpoints';
import { transfersService } from '@/lib/services/transfers';
import { isBiometricAvailable, authenticate } from '@/lib/biometrics';
import ZIcon from '@/components/design/ZIcon';
import { Screen, Header, Field, Btn, Sheet, PinPad, money, Naira } from '@/components/design/ui';
import { Label, Segmented, ConfirmSheet, BalanceHint, Monogram, BankLogo } from '@/components/design/flowkit';
import { searchBanks, type BankOption } from '@/lib/bankSearch';
import Receipt from '@/components/design/Receipt';
import { notify } from '@/components/design/Notify';
import { useTheme, font } from '@/lib/theme';
import { useWallet } from '@/lib/wallet';
import { paymentDestination } from '@/lib/phone';
import { normalizeAmountInput, MIN_TRANSFER } from '@/lib/amounts';

// Mirrors backend User.LARGE_TXN_THRESHOLD — drives the device biometric step-up.
const LARGE_TXN = 100000;
type Step = null | 'confirm' | 'pin';
type Bank = BankOption;
type Beneficiary = {
  id: number; name: string; account_number: string; bank_name: string; bank_code?: string; initials: string; color: string;
  display_name?: string; saved?: boolean; last_sent_at?: string | null;
};
// `likely`: the server ranks the banks most probable first and flags the top
// one only when a real signal sets it apart (history, check digit).
type BankMatch = { bank: string; bank_name: string; name: string; likely?: boolean };
type PendingAttempt = { scope: string; fingerprint: string; key: string };

const SendMoney = () => {
  const { c, theme } = useTheme();
  const sessionGeneration = useRef(getSessionGeneration());
  const isCurrentSession = () => sessionGeneration.current === getSessionGeneration();
  const { balance, reload, transfersAvailable } = useWallet();
  const params = useLocalSearchParams<{ identifier?: string; mode?: string }>();

  const initialDestination = paymentDestination(params.identifier);
  const [mode, setMode] = useState<'bank' | 'zitch'>(initialDestination?.mode || 'bank');
  const [banks, setBanks] = useState<Bank[]>([]);
  const [banksLoading, setBanksLoading] = useState(true);
  const [bankRevision, setBankRevision] = useState(0);
  const [beneficiaries, setBeneficiaries] = useState<Beneficiary[]>([]);
  // A failed load is not an empty address book: say so, with a retry.
  const [beneficiariesFailed, setBeneficiariesFailed] = useState(false);
  const [beneficiariesRevision, setBeneficiariesRevision] = useState(0);
  const [query, setQuery] = useState('');
  const [listTab, setListTab] = useState<'recent' | 'saved'>('recent');
  const [searching, setSearching] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const [picked, setPicked] = useState<Beneficiary | null>(null);

  // bank mode
  const [acct, setAcct] = useState(initialDestination?.mode === 'bank' ? initialDestination.identifier : '');
  const [bank, setBank] = useState<Bank | null>(null);
  // zitch mode
  const [identifier, setIdentifier] = useState(initialDestination?.mode === 'zitch' ? initialDestination.identifier : '');
  const [resolvedName, setResolvedName] = useState('');
  const [resolvedRecipient, setResolvedRecipient] = useState('');
  const [resolvedFor, setResolvedFor] = useState('');
  const [resolving, setResolving] = useState(false);
  const resolveGeneration = useRef(0);

  const [amt, setAmt] = useState('');
  const [note, setNote] = useState('');
  const [bankSheet, setBankSheet] = useState(false);
  // Typing in the Bank field (null = not typing: the field shows the chosen
  // bank) and the search box at the top of the bank sheet.
  const [bankTyping, setBankTyping] = useState<string | null>(null);
  const [bankQuery, setBankQuery] = useState('');
  // Leaving the Bank field closes its suggestions a moment later, not at once:
  // where a tap on a suggestion takes focus from the field first (the web app,
  // and phones that dismiss the keyboard on a tap), closing at once removed the
  // suggestion before the tap reached it, and nothing was chosen.
  const bankBlurTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const keepBankSuggestions = () => { if (bankBlurTimer.current) { clearTimeout(bankBlurTimer.current); bankBlurTimer.current = null; } };
  useEffect(() => keepBankSuggestions, []);
  const [step, setStep] = useState<Step>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [pending, setPending] = useState(false);
  const [underReview, setUnderReview] = useState(false);
  const [pendingMessage, setPendingMessage] = useState('');
  const [pendingAttempt, setPendingAttempt] = useState<PendingAttempt | null>(null);
  const [recovered, setRecovered] = useState(false);
  // The bank fee the server reports it charged with this transfer, for the receipt.
  const [chargedFee, setChargedFee] = useState(0);
  const [txnRef, setTxnRef] = useState('');
  const [pinError, setPinError] = useState('');
  // The bank's fee on a transfer to another bank, quoted when the confirm sheet
  // opens and debited with the transfer. null = not known yet (or quote failed).
  const [fee, setFee] = useState<number | null>(null);
  const [feeLoading, setFeeLoading] = useState(false);
  const [quoteRevision, setQuoteRevision] = useState(0);
  const sendInFlight = useRef(false);
  const reviewedPayment = useRef<string | null>(null);

  useEffect(() => {
    let current = true;
    setBanksLoading(true);
    getToken().then(async (token) => {
      if (!token || !current || !isCurrentSession()) return;
      const response = await publicPost('/api/transfers/banks/', {}, 15000);
      if (response.ok === false) throw new Error('Banks unavailable');
      const result = await response.json();
      if (current && isCurrentSession() && Array.isArray(result.banks)) setBanks(result.banks);
    }).catch(() => {}).finally(() => { if (current && isCurrentSession()) setBanksLoading(false); });
    return () => { current = false; };
  }, [bankRevision]);

  useEffect(() => {
    let current = true;
    getToken().then(async (token) => {
      if (!token || !current || !isCurrentSession()) return;
      const response = await apiPost(EP.transfers.beneficiaries);
      if (response.ok === false) throw new Error('Recipients unavailable');
      const result = await response.json();
      if (!Array.isArray(result?.beneficiaries)) throw new Error('Recipients unavailable');
      if (current && isCurrentSession()) { setBeneficiaries(result.beneficiaries); setBeneficiariesFailed(false); }
    }).catch(() => { if (current && isCurrentSession()) setBeneficiariesFailed(true); });
    return () => { current = false; };
  }, [beneficiariesRevision]);

  const amount = Number(amt || 0);
  // Bank mode: type a 10-digit account and we AUTO-DETECT the bank — the server
  // name-enquires across banks and returns the match, so the bank + holder name
  // fill in by themselves. The user can still tap the bank field to override
  // (which resolves at just that one bank).
  const [bankName, setBankName] = useState('');   // resolved account holder name
  const [bankNameFor, setBankNameFor] = useState('');
  const [resolvingBank, setResolvingBank] = useState(false);
  const [bankErr, setBankErr] = useState('');
  const [matches, setMatches] = useState<BankMatch[]>([]);  // shown when >1 bank matches
  const bankResolveGeneration = useRef(0);
  // Bumped by "Try again" under a failed check, to ask the bank(s) once more
  // without retyping the account (the bank's name check can be down for a while).
  const [detectRetry, setDetectRetry] = useState(0);

  const applyMatch = (m: BankMatch, requestedAccount = acct) => {
    setBank(banks.find((b) => b.code === m.bank) || { code: m.bank, name: m.bank_name, color: c.brand });
    setBankName(m.name);
    setBankNameFor(`${requestedAccount}|${m.bank}`);
    setMatches([]);
    setBankErr('');
  };

  // Auto-detect on a 10-digit account. Keyed on acct only, so the bank it sets
  // (or a manual pick) doesn't re-trigger it; editing the account re-detects.
  useEffect(() => {
    if (!isCurrentSession() || mode !== 'bank') return;
    const requestedAccount = acct;
    const generation = ++bankResolveGeneration.current;
    setBank(null); setBankName(''); setBankNameFor(''); setBankErr(''); setMatches([]);
    if (requestedAccount.length !== 10) { setResolvingBank(false); return; }
    let cancelled = false;
    setResolvingBank(true);
    const t = setTimeout(async () => {
      if (!isCurrentSession() || cancelled) return;
      try {
        const res = await transfersService.resolve(requestedAccount); // no bank -> auto-detect
        if (!isCurrentSession() || cancelled || generation !== bankResolveGeneration.current) return;
        if (res.success && res.mock !== true && res.matches?.length === 1) applyMatch(res.matches[0], requestedAccount);
        else if (res.success && res.mock !== true && res.matches?.length) setMatches(res.matches);
        else setBankErr(res.message || "Couldn't detect the bank — tap “Bank” to pick it.");
      } catch {
        if (isCurrentSession() && !cancelled && generation === bankResolveGeneration.current) {
          setBankErr("Couldn't verify this account. Please try again.");
        }
      } finally {
        if (isCurrentSession() && !cancelled && generation === bankResolveGeneration.current) setResolvingBank(false);
      }
    }, 500);
    return () => { cancelled = true; clearTimeout(t); };
  }, [acct, mode, detectRetry]); // eslint-disable-line react-hooks/exhaustive-deps

  const sheetBanks = useMemo(() => searchBanks(banks, bankQuery), [banks, bankQuery]);
  // The full list is several hundred banks. Mounting every row the moment the
  // sheet opens stalled its slide-in, so the first screenful renders at once
  // and the rest follows in chunks over the next frames.
  const SHEET_FIRST = 30;
  const [sheetLimit, setSheetLimit] = useState(SHEET_FIRST);
  useEffect(() => { setSheetLimit(SHEET_FIRST); }, [bankSheet, bankQuery]);
  useEffect(() => {
    if (!bankSheet || sheetLimit >= sheetBanks.length) return undefined;
    const timer = setTimeout(() => setSheetLimit((n) => n + 120), 60);
    return () => clearTimeout(timer);
  }, [bankSheet, sheetLimit, sheetBanks.length]);

  // Manual override: resolve at the specific bank the user picks from the sheet.
  const chooseBank = async (b: Bank) => {
    if (!isCurrentSession()) return;
    const requestedAccount = acct;
    const generation = ++bankResolveGeneration.current;
    keepBankSuggestions();
    setBank(b); setBankSheet(false); setBankTyping(null); setBankQuery(''); Keyboard.dismiss(); setMatches([]); setBankName(''); setBankNameFor(''); setBankErr('');
    if (requestedAccount.length !== 10) { setResolvingBank(false); return; }
    setResolvingBank(true);
    try {
      const res = await transfersService.resolve(requestedAccount, b.code);
      if (!isCurrentSession() || generation !== bankResolveGeneration.current) return;
      if (res.success && res.mock !== true && res.name) {
        setBankName(res.name);
        setBankNameFor(`${requestedAccount}|${b.code}`);
      }
      else setBankErr(res.message || "Couldn't verify this account at that bank.");
    } catch {
      if (isCurrentSession() && generation === bankResolveGeneration.current) {
        setBankErr("Couldn't verify this account. Please try again.");
      }
    }
    finally {
      if (isCurrentSession() && generation === bankResolveGeneration.current) setResolvingBank(false);
    }
  };

  const identifierKey = identifier.trim().toLowerCase();
  const activeResolvedName = resolvedFor === identifierKey ? resolvedName : '';
  const activeResolvedRecipient = resolvedFor === identifierKey ? resolvedRecipient : '';
  const bankResolutionKey = `${acct.trim()}|${bank?.code || ''}`;
  const activeBankName = bankNameFor === bankResolutionKey ? bankName : '';
  const pickedBankCode = picked?.bank_code
    || banks.find((candidate) => candidate.name === picked?.bank_name)?.code
    || '';
  const pickedReady = !!picked && (picked.bank_name === 'Zitch' || !!pickedBankCode);
  const acctReady = mode === 'bank'
    ? acct.length === 10 && !!bank && !!activeBankName
    : !!activeResolvedName;
  const recipientName = picked ? picked.name : mode === 'bank' ? activeBankName : activeResolvedName;
  const valid = transfersAvailable === true && (pickedReady || acctReady) && amount >= MIN_TRANSFER && amount <= balance;
  // Zitch-to-Zitch transfers never reach a bank, so they carry no bank fee.
  const sendsToBank = (picked && picked.bank_name !== 'Zitch') || (!picked && mode === 'bank');
  const quoteBankCode = picked ? pickedBankCode : bank?.code || '';

  const reviewTransfer = () => {
    setFee(sendsToBank ? null : 0);
    setFeeLoading(sendsToBank);
    setStep('confirm');
    setQuoteRevision((value) => value + 1);
  };
  useEffect(() => {
    if (step !== 'confirm' || !sendsToBank) return;
    let current = true;
    setFee(null);
    setFeeLoading(true);
    transfersService.charge(amount, quoteBankCode).then((res) => {
      if (!current || !isCurrentSession()) return;
      const raw = String(res?.fee ?? '').trim();
      if (res?.success === true && /^\d+(?:\.\d{1,2})?$/.test(raw) && Number.isFinite(Number(raw))) {
        setFee(Number(raw));
      }
    }).catch(() => {
      // Keep the quote unavailable until the customer retries.
    }).finally(() => {
      if (current && isCurrentSession()) setFeeLoading(false);
    });
    return () => { current = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, sendsToBank, amount, quoteBankCode, quoteRevision]);

  const feeLabel = fee ? money(fee) : 'Free';
  const totalWithFee = amount + (fee ?? 0);
  const needsQuote = sendsToBank && (feeLoading || fee === null);

  const resolveZitch = async () => {
    if (!isCurrentSession()) return;
    const requestedIdentifier = identifier.trim();
    if (requestedIdentifier.length < 4) { notify('Error', 'Enter the recipient phone number.'); return; }
    const requestedFor = requestedIdentifier.toLowerCase();
    const generation = ++resolveGeneration.current;
    setResolving(true);
    try {
      const res = await transfersService.resolveLegacy(requestedIdentifier);
      if (!isCurrentSession() || generation !== resolveGeneration.current) return;
      const recipientKey = String(res.recipient_key || '').trim();
      if (res.success && recipientKey) {
        setResolvedName(res.name);
        // The same account may be typed as phone, email or @username. Bind the
        // local durable marker to the backend's immutable opaque account key,
        // never to mutable PII or the alias the customer happened to type.
        setResolvedRecipient(recipientKey);
        setResolvedFor(requestedFor);
      }
      else if (res.success) {
        notify('Unable to confirm recipient', 'Refresh the app and confirm this recipient again.');
      }
      else notify('Not found', res.message || 'No Zitch user with that detail.');
    } catch {
      if (isCurrentSession() && generation === resolveGeneration.current) notify('Error', 'Something went wrong.');
    }
    finally {
      if (isCurrentSession() && generation === resolveGeneration.current) setResolving(false);
    }
  };

  const changeIdentifier = (value: string) => {
    resolveGeneration.current += 1;
    setResolving(false);
    setResolvedName('');
    setResolvedRecipient('');
    setResolvedFor('');
    setIdentifier(value.replace(/[^\d@a-zA-Z._+\-]/g, '').slice(0, 150));
  };

  const transferAttempt = () => {
    const usingBank = (picked && picked.bank_name !== 'Zitch') || (!picked && mode === 'bank');
    if (usingBank) {
      const accountNumber = picked ? picked.account_number : acct;
      const bankCode = picked ? pickedBankCode : bank?.code;
      return {
        scope: 'bank-transfer',
        fingerprint: [
          accountNumber.trim(),
          String(bankCode || '').trim(),
          String(amount),
        ].join('|'),
      };
    }
    const id = picked ? picked.account_number : activeResolvedRecipient;
    return {
      scope: 'zitch-transfer',
      fingerprint: [id.trim().toLowerCase(), String(amount)].join('|'),
    };
  };

  const postSend = async (pin: string, idempotencyKey: string) => {
    const usingBank = (picked && picked.bank_name !== 'Zitch') || (!picked && mode === 'bank');
    if (usingBank) {
      const accountNumber = picked ? picked.account_number : acct;
      const bankCode = picked ? pickedBankCode : bank?.code;
      return transfersService.send({
        account_number: accountNumber, bank: bankCode, name: recipientName, amount: amt,
        expected_total: totalWithFee.toFixed(2),
        transaction_pin: pin, note, idempotency_key: idempotencyKey,
      });
    }
    const id = picked ? picked.account_number : identifier;
    return transfersService.sendLegacy({
      identifier: id,
      recipient_key: picked ? undefined : activeResolvedRecipient,
      amount: amt, transaction_pin: pin, note, idempotency_key: idempotencyKey,
    });
  };

  const send = async (pin: string) => {
    if (!isCurrentSession() || !valid || needsQuote || done || sendInFlight.current) return;
    const attempt = transferAttempt();
    if (reviewedPayment.current !== null && reviewedPayment.current !== JSON.stringify([attempt.scope, attempt.fingerprint, recipientName, note, totalWithFee])) {
      reviewTransfer();
      notify('Review transfer again', 'The transfer details changed. Check them before entering your PIN.');
      return;
    }
    sendInFlight.current = true;
    const generation = getSessionGeneration();
    let requestKey = '';
    let deliveryStarted = false;
    setBusy(true);
    try {
      // Defense-in-depth: a device biometric step-up for large transfers, on top
      // of the transaction PIN and the server-side face_verified gate. If the
      // device has no enrolled biometrics, the PIN + server checks still apply.
      // Biometric-only: the phone's unlock passcode must not stand in for it.
      const biometricAvailable = amount >= LARGE_TXN && await isBiometricAvailable();
      if (!isCurrentSession()) return;
      if (biometricAvailable) {
        const okScan = await authenticate(`Authorize ${money(amount)} transfer`, true);
        if (!isCurrentSession()) return;
        if (!okScan) { setStep(null); return; }
      }
      if (generation !== getSessionGeneration()) throw new Error('Your session changed');
      // Persist before delivery. A retry after an app restart therefore presents
      // the same key, while a different material recipient/amount gets its own.
      requestKey = await acquireSpendAttempt(attempt.scope, attempt.fingerprint);
      if (generation !== getSessionGeneration()) throw new Error('Your session changed');
      deliveryStarted = true;
      const res = await postSend(pin, requestKey);
      if (!isCurrentSession()) return;
      const outcome = classifySpendResponse(res);

      // Large transfers need durable face verification (done once in KYC).
      if (outcome === 'failed' && res.code === 'face_required') {
        await clearSpendAttempt(attempt.scope, attempt.fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setStep(null);
        Alert.alert(
          'Face verification needed',
          'For transfers this large, verify your identity once in KYC. It only takes a moment.',
          [
            { text: 'Not now', style: 'cancel' },
            { text: 'Verify now', onPress: () => router.push('/kyc') },
          ],
        );
        return;
      }

      if (outcome === 'success') {
        await clearSpendAttempt(attempt.scope, attempt.fingerprint, requestKey);
        if (!isCurrentSession()) return;
        setRecovered(isRecoveredSpendResponse(res));
        const charged = Number(res.fee);
        setChargedFee(Number.isFinite(charged) && charged > 0 ? charged : 0);
        setTxnRef(String(res.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      }
      else if (outcome === 'pending' || outcome === 'unknown') {
        setPending(true);
        setUnderReview(outcome === 'pending' && res.under_review === true);
        setPendingAttempt({ ...attempt, key: requestKey });
        setPendingMessage(outcome === 'pending'
          ? (res.message || 'Your transfer is processing. Its final status will update only after provider confirmation.')
          : 'We could not confirm this transfer. Check History before trying again.');
        setTxnRef(String(res.reference || ''));
        setStep(null);
        setDone(true);
        reload();
      }
      else if (res.code === 'pin_incorrect' || res.code === 'pin_locked') { setPinError(res.message || 'Incorrect PIN'); }
      else {
        await clearSpendAttempt(attempt.scope, attempt.fingerprint, requestKey);
        if (!isCurrentSession()) return;
        notify('Error', res.message || 'Transfer failed');
        setStep(null);
      }
    } catch {
      if (!isCurrentSession()) return;
      if (deliveryStarted) {
        setPending(true);
        setUnderReview(false);
        setPendingAttempt({ ...attempt, key: requestKey });
        setPendingMessage('We could not confirm this transfer. Check History before trying again.');
        setStep(null);
        setDone(true);
        reload();
      } else {
        notify('Unable to start transfer', 'Could not safely prepare or authorize this request. Please try again.');
      }
    } finally {
      sendInFlight.current = false;
      if (isCurrentSession()) setBusy(false);
    }
  };

  if (done) {
    const acctShown = picked ? picked.account_number : mode === 'bank' ? acct : identifier;
    const bankShown = picked ? picked.bank_name : mode === 'bank' ? bank?.name || 'Bank' : 'Zitch';
    return (
      <Screen scroll={false}>
        <Receipt
          title={pending ? (underReview ? 'Transfer under review' : 'Transfer processing') : recovered ? 'Earlier attempt confirmed' : 'Money sent'}
          message={pending
            ? pendingMessage
            : recovered
              ? 'This confirms your earlier transfer. No new transfer was made. Authorize a new transfer to send again.'
            : `${money(amount)} sent to ${recipientName || 'recipient'}.`}
          rows={[
            ['Recipient', recipientName || '—'], ['Account', acctShown], ['Bank', bankShown],
            ...(note ? ([['Note', note]] as [string, string][]) : []),
            ['Transfer amount', money(amount), true],
            // The fee the bank took with it, as the WhatsApp receipt names it.
            ...(!pending && chargedFee > 0
              ? ([['Bank fee', money(chargedFee)], ['Total debited', money(amount + chargedFee)]] as [string, string][])
              : []),
          ]}
          reference={txnRef}
          status={pending ? (underReview ? 'Under review' : 'Processing') : 'Successful'}
          footer={pending ? (
            <View style={{ marginTop: 12 }}>
              <Btn
                label={txnRef ? 'View transfer status' : 'Check transaction history'}
                variant="outline"
                icon="history"
                onPress={() => txnRef
                  ? router.push({
                    pathname: '/txndetail',
                    params: {
                      type: 'Transfer', amount: String(amount), status: underReview ? 'Under review' : 'Pending',
                      dir: 'out', reference: txnRef, underReview: underReview ? '1' : '0', statusMessage: pendingMessage,
                      spendScope: pendingAttempt?.scope || '', spendFingerprint: pendingAttempt?.fingerprint || '',
                      spendKey: pendingAttempt?.key || '',
                    },
                  })
                  : router.push('/history')}
              />
            </View>
          ) : undefined}
          onDone={() => router.replace('/home')}
        />
      </Screen>
    );
  }

  // Recent: newest transfer first (the server's last_sent_at; older servers
  // order by first payment). Saved: the customer's own address book.
  const sentAt = (b: Beneficiary) => Date.parse(String(b.last_sent_at || '')) || 0;
  // Recent lists people actually paid; a saved-but-never-paid recipient belongs
  // on the Saved tab. Older servers send no last_sent_at, so fall back to all.
  const paid = beneficiaries.filter((b) => sentAt(b) > 0);
  const pool = listTab === 'saved' ? beneficiaries.filter((b) => b.saved)
    : [...(paid.length ? paid : beneficiaries)].sort((x, y) => sentAt(y) - sentAt(x));
  const q = query.trim().toLowerCase();
  const shownBens = (q ? pool.filter((b) => `${b.display_name || ''} ${b.name} ${b.account_number}`.toLowerCase().includes(q)) : pool).slice(0, listTab === 'saved' || q ? 20 : 5);

  return (
    <Screen>
      <Header title="Send money" onBack={() => router.back()} />

      <Segmented
        options={[{ v: 'bank', label: 'To Bank' }, { v: 'zitch', label: 'To Zitch' }]}
        value={mode}
        onChange={(v) => {
          resolveGeneration.current += 1;
          bankResolveGeneration.current += 1;
          setResolving(false);
          setResolvingBank(false);
          setResolvedFor('');
          setResolvedRecipient('');
          setMode(v as any);
          setPicked(null);
          setAcct('');
          setBank(null);
          setBankName('');
          setBankNameFor('');
          setBankErr('');
          setMatches([]);
          setIdentifier('');
          setResolvedName('');
        }}
      />

      {picked ? (
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, padding: 14, borderRadius: 16, backgroundColor: c.surface, borderWidth: 1.5, borderColor: c.line, marginBottom: 16 }}>
          <Monogram text={picked.initials} color={picked.color} />
          <View style={{ flex: 1 }}>
            <Text style={{ fontFamily: font.bold, color: c.ink1 }}>{picked.name}</Text>
            <Text style={{ fontSize: 12.5, color: c.ink3, fontFamily: font.regular }}>{picked.account_number} · {picked.bank_name}</Text>
          </View>
          <Pressable accessibilityRole="button" onPress={() => setPicked(null)}><Text style={{ fontSize: 13, fontFamily: font.bold, color: c.brand }}>Change</Text></Pressable>
        </View>
      ) : mode === 'bank' ? (
        <>
          <Field
            label="Account number"
            value={acct}
            onChangeText={(v) => {
              bankResolveGeneration.current += 1;
              setResolvingBank(false);
              setBank(null);
              setBankName('');
              setBankNameFor('');
              setBankErr('');
              setMatches([]);
              setAcct(v.replace(/\D/g, '').slice(0, 10));
            }}
            keyboardType="number-pad"
            placeholder="Enter 10-digit account number"
            prefix={<ZIcon name="bank" size={18} color={c.ink3} />}
          />
          <View style={{ height: 14 }} />
          {/* Type a bank's name here, or open the full list with the arrow. */}
          <Field
            label="Bank"
            accessibilityLabel="Bank"
            value={bankTyping ?? (bank?.name || '')}
            onChangeText={setBankTyping}
            onFocus={() => { keepBankSuggestions(); setBankTyping(''); }}
            onBlur={() => { keepBankSuggestions(); bankBlurTimer.current = setTimeout(() => { bankBlurTimer.current = null; setBankTyping(null); }, 250); }}
            autoCapitalize="words"
            autoCorrect={false}
            returnKeyType="search"
            placeholder={resolvingBank ? 'Loading bank…' : bankTyping === null ? 'Select bank' : bank ? `${bank.name} · type to change` : 'Type a bank name'}
            prefix={bank && bankTyping === null ? <BankLogo name={bank.name} color={bank.color} logo={bank.logo} code={bank.code} size={26} /> : <ZIcon name={bankTyping === null ? 'bank' : 'search'} size={18} color={c.ink3} />}
            suffix={(
              <Pressable accessibilityRole="button" accessibilityLabel="Select bank" hitSlop={12} onPress={() => { keepBankSuggestions(); Keyboard.dismiss(); setBankTyping(null); setBankQuery(''); setBankSheet(true); }} style={{ width: 32, height: 32, alignItems: 'center', justifyContent: 'center' }}>
                <ZIcon name="down" size={16} color={c.ink3} />
              </Pressable>
            )}
          />
          {bankTyping !== null && bankTyping.trim() ? (() => {
            const found = searchBanks(banks, bankTyping).slice(0, 6);
            return (
              <View testID="bank-suggestions" style={{ marginTop: 8, borderRadius: 16, borderWidth: 1, borderColor: c.line, backgroundColor: c.surface, paddingHorizontal: 12 }}>
                {found.length === 0 ? (
                  <Text style={{ paddingVertical: 14, color: c.ink3, fontFamily: font.regular, fontSize: 13.5 }}>{banksLoading ? 'Loading banks…' : `No bank matches “${bankTyping.trim()}”.`}</Text>
                ) : found.map((b, i) => (
                  <Pressable key={b.code} accessibilityRole="button" accessibilityLabel={b.name} onPress={() => chooseBank(b)} style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 10, borderTopWidth: i === 0 ? 0 : 1, borderTopColor: c.line }}>
                    <BankLogo name={b.name} color={b.color} logo={b.logo} code={b.code} size={32} />
                    <Text style={{ flex: 1, fontFamily: font.semibold, color: c.ink1 }}>{b.name}</Text>
                  </Pressable>
                ))}
              </View>
            );
          })() : null}
          {resolvingBank ? (
            <Text style={{ color: c.ink3, fontFamily: font.medium, fontSize: 12.5, marginTop: 8 }}>Loading bank…</Text>
          ) : matches.length > 1 ? (
            <View style={{ marginTop: 8 }}>
              <Text style={{ color: c.ink3, fontFamily: font.regular, fontSize: 12, marginBottom: 4 }}>Found at more than one bank — pick the right one:</Text>
              {matches.map((m) => (
                <Pressable
                  key={m.bank}
                  accessibilityRole="button"
                  onPress={() => {
                    bankResolveGeneration.current += 1;
                    setResolvingBank(false);
                    applyMatch(m);
                  }}
                  style={{ paddingVertical: 7 }}
                >
                  <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
                    <Text style={{ color: c.brandDeep, fontFamily: font.bold, fontSize: 13 }}>{m.bank_name}</Text>
                    {m.likely ? (
                      <View testID="bank-match-likely" style={{ paddingVertical: 2, paddingHorizontal: 8, borderRadius: 999, backgroundColor: 'rgba(6,110,102,0.12)' }}>
                        <Text style={{ color: c.brand, fontFamily: font.bold, fontSize: 10.5 }}>Most likely</Text>
                      </View>
                    ) : null}
                  </View>
                  <Text style={{ color: c.ink2, fontFamily: font.regular, fontSize: 12 }}>{m.name}</Text>
                </Pressable>
              ))}
            </View>
          ) : activeBankName ? (
            <Text style={{ color: c.brandDeep, fontFamily: font.bold, fontSize: 12.5, marginTop: 8 }}>✓ {activeBankName}</Text>
          ) : bankErr ? (
            <View style={{ flexDirection: 'row', alignItems: 'flex-start', gap: 12, marginTop: 8 }}>
              <Text style={{ flex: 1, color: c.red, fontFamily: font.semibold, fontSize: 12.5 }}>{bankErr}</Text>
              {acct.length === 10 ? (
                <Pressable accessibilityRole="button" accessibilityLabel="Check the account again" hitSlop={10}
                  onPress={() => (bank ? chooseBank(bank) : setDetectRetry((n) => n + 1))}>
                  <Text style={{ color: c.brand, fontFamily: font.bold, fontSize: 12.5 }}>Try again</Text>
                </Pressable>
              ) : null}
            </View>
          ) : null}
          <View style={{ height: 16 }} />
        </>
      ) : (
        <>
          <Field label="Zitch tag or phone" value={identifier} onChangeText={changeIdentifier} placeholder="@username / 0801…" prefix={<ZIcon name="user" size={18} color={c.ink3} />} />
          <View style={{ marginTop: 8, marginBottom: 8 }}>
            {activeResolvedName ? <Text style={{ color: c.brandDeep, fontFamily: font.bold, fontSize: 12.5 }}>✓ {activeResolvedName}</Text>
              : <Btn label="Confirm recipient" variant="outline" size="sm" full={false} onPress={resolveZitch} disabled={resolving} />}
          </View>
        </>
      )}

      <Label>Amount</Label>
      <Field value={amt} onChangeText={(v) => { const normalized = normalizeAmountInput(v); if (normalized !== null) setAmt(normalized); }} keyboardType="decimal-pad" placeholder="Enter amount" prefix={<Naira style={{ color: c.ink2, fontSize: 16, fontWeight: '800' }} />} />
      <View style={{ height: 6 }} />
      {/* The note is one tap away instead of a field of its own, so the recent
          transfers fit on the screen (review, Nov 2026). */}
      <View style={{ flexDirection: 'row', alignItems: 'flex-start', gap: 12 }}>
        {noteOpen || note ? null : (
          <Pressable onPress={() => setNoteOpen(true)} accessibilityRole="button" accessibilityLabel="Add a note" hitSlop={8} style={{ flexDirection: 'row', alignItems: 'center', gap: 5, paddingTop: 2 }}>
            <ZIcon name="plus" size={15} color={c.brand} stroke={2.4} />
            <Text style={{ fontSize: 13, fontFamily: font.bold, color: c.brand }}>Add a note</Text>
          </Pressable>
        )}
        <View style={{ flex: 1 }}>
          <BalanceHint amount={amount} balance={balance} min={MIN_TRANSFER} />
        </View>
      </View>
      {transfersAvailable !== true ? <Text style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 12 }}>Transfers are currently unavailable. Refresh your wallet or try again later.</Text> : null}

      {noteOpen || note ? (
        <>
          <Field label="Note (optional)" value={note} onChangeText={setNote} placeholder="What's it for?" />
          <View style={{ height: 14 }} />
        </>
      ) : null}

      <Btn label="Continue" disabled={!valid} onPress={reviewTransfer} />

      {/* Recent transfers first, saved recipients a tab away; tap one to fill the form above */}
      {!picked && (
        <>
          <View style={{ height: 22 }} />
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
            <View accessibilityRole="tablist" style={{ flex: 1, flexDirection: 'row', gap: 4, padding: 4, borderRadius: 14, backgroundColor: theme === 'dark' ? 'rgba(234,251,247,0.07)' : 'rgba(6,110,102,0.07)' }}>
              {([['recent', 'Recent transfers'], ['saved', 'Saved beneficiaries']] as const).map(([v, label]) => {
                const on = listTab === v;
                return (
                  <Pressable key={v} onPress={() => setListTab(v)} accessibilityRole="tab" accessibilityLabel={label} accessibilityState={{ selected: on }}
                    style={{ flex: 1, alignItems: 'center', paddingVertical: 9, borderRadius: 10, backgroundColor: on ? c.surface : 'transparent' }}>
                    <Text style={{ fontSize: 13.5, fontFamily: font.bold, color: on ? c.brand : c.ink3 }}>{label}</Text>
                  </Pressable>
                );
              })}
            </View>
            <Pressable onPress={() => { setSearching((s) => !s); setQuery(''); }} accessibilityRole="button" accessibilityLabel="Search by name or account"
              style={{ width: 44, height: 44, borderRadius: 14, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center' }}>
              <ZIcon name={searching ? 'x' : 'search'} size={19} color={c.ink2} />
            </Pressable>
          </View>
          {searching ? (
            <View style={{ marginTop: 12 }}>
              <Field value={query} onChangeText={setQuery} placeholder="Search by name or account" prefix={<ZIcon name="search" size={18} color={c.ink3} />} />
            </View>
          ) : null}
          {shownBens.length === 0 && beneficiariesFailed ? (
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, marginTop: 14, marginBottom: 14 }}>
              <Text style={{ flex: 1, fontSize: 13, color: c.red, fontFamily: font.semibold }}>
                We could not load your recipients. Check your connection and try again.
              </Text>
              <Pressable accessibilityRole="button" accessibilityLabel="Retry loading recipients" hitSlop={10}
                onPress={() => setBeneficiariesRevision((n) => n + 1)}>
                <Text style={{ color: c.brand, fontFamily: font.bold, fontSize: 13 }}>Retry</Text>
              </Pressable>
            </View>
          ) : shownBens.length === 0 ? (
            <Text style={{ fontSize: 13, color: c.ink3, marginTop: 14, marginBottom: 14, fontFamily: font.regular }}>
              {query ? 'No matching recipient' : listTab === 'saved' ? 'No saved beneficiaries yet' : 'No recent transfers yet'}
            </Text>
          ) : (
            <View style={{ marginTop: 12, borderRadius: 18, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, paddingHorizontal: 14 }}>
              {shownBens.map((b, i) => (
                <Pressable key={b.id} accessibilityRole="button" accessibilityLabel={`${b.display_name || b.name}, ${b.bank_name}, ${b.account_number}`} onPress={() => {
                  if (b.bank_name === 'Zitch') {
                    // Resolve mutable saved aliases again so they bind to the
                    // same immutable recipient key as a manually entered send.
                    setPicked(null); setMode('zitch'); changeIdentifier(b.account_number);
                  } else setPicked(b);
                }} style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 9, borderBottomWidth: i === shownBens.length - 1 ? 0 : 1, borderBottomColor: c.line, opacity: pressed ? 0.7 : 1 })}>
                  <View style={{ width: 38, height: 38, borderRadius: 12, backgroundColor: `${b.color || c.brand}22`, alignItems: 'center', justifyContent: 'center' }}>
                    <Text style={{ color: b.color || c.brand, fontFamily: font.extrabold, fontSize: 13.5 }}>{b.initials}</Text>
                  </View>
                  <View style={{ flex: 1, minWidth: 0 }}>
                    <Text numberOfLines={1} style={{ fontSize: 14, fontFamily: font.semibold, color: c.ink1 }}>{b.display_name || b.name}</Text>
                    <Text numberOfLines={1} style={{ fontSize: 12, marginTop: 2, fontFamily: font.regular, color: c.ink3, fontVariant: ['tabular-nums'] }}>{b.bank_name} · {b.account_number}</Text>
                  </View>
                  <ZIcon name="right" size={16} color={c.ink3} />
                </Pressable>
              ))}
            </View>
          )}
        </>
      )}

      {/* Bank picker */}
      <Sheet
        open={bankSheet}
        onClose={() => setBankSheet(false)}
        title="Select bank"
        header={banks.length > 0 ? (
          <Field
            accessibilityLabel="Search banks"
            value={bankQuery}
            onChangeText={setBankQuery}
            placeholder="Search banks"
            autoCapitalize="none"
            autoCorrect={false}
            returnKeyType="search"
            prefix={<ZIcon name="search" size={18} color={c.ink3} />}
            suffix={bankQuery ? (
              <Pressable accessibilityRole="button" accessibilityLabel="Clear bank search" hitSlop={12} onPress={() => setBankQuery('')}>
                <ZIcon name="x" size={16} color={c.ink3} />
              </Pressable>
            ) : undefined}
          />
        ) : undefined}
      >
        {banksLoading ? <Text style={{ color: c.ink2, marginBottom: 12 }}>Loading banks…</Text> : banks.length === 0 ? <View><Text style={{ color: c.ink2, marginBottom: 12 }}>We could not load the bank list. Check your connection and try again.</Text><Btn label="Retry bank list" variant="outline" onPress={() => setBankRevision((value) => value + 1)} /></View> : null}
        {banks.length > 0 && sheetBanks.length === 0 ? (
          <Text style={{ color: c.ink3, fontFamily: font.regular, paddingVertical: 18, textAlign: 'center' }}>{`No bank matches “${bankQuery.trim()}”.`}</Text>
        ) : null}
        {sheetBanks.slice(0, sheetLimit).map((b, i) => (
          <Pressable key={b.code} accessibilityRole="button" accessibilityLabel={b.name} onPress={() => chooseBank(b)} style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 12, borderTopWidth: i === 0 ? 0 : 1, borderTopColor: c.line }}>
            <BankLogo name={b.name} color={b.color} logo={b.logo} code={b.code} size={36} />
            <Text style={{ flex: 1, fontFamily: font.semibold, color: c.ink1 }}>{b.name}</Text>
            {bank?.code === b.code && <ZIcon name="check" size={18} color={c.brand} />}
          </Pressable>
        ))}
      </Sheet>

      <ConfirmSheet
        open={step === 'confirm'}
        onClose={() => setStep(null)}
        title="Confirm transfer"
        quoteState={needsQuote ? (feeLoading ? 'loading' : 'failed') : undefined}
        onRetryQuote={reviewTransfer}
        total={totalWithFee}
        balance={balance}
        rows={[
          ['To', recipientName || '—'],
          ['Account', picked ? picked.account_number : mode === 'bank' ? acct : identifier],
          ['Bank', picked ? picked.bank_name : mode === 'bank' ? bank?.name || '—' : 'Zitch'],
          ...(sendsToBank ? [['Amount', money(amount)] as [string, string], ['Bank fee', feeLabel] as [string, string]] : []),
        ]}
        onPay={() => {
          if (needsQuote) return;
          if (fee !== null && totalWithFee > balance) {
            setStep(null);
            notify('Error', `You need ${money(totalWithFee)} for this transfer: ${money(amount)} plus the ${money(fee)} bank fee. Your balance is ${money(balance)}.`);
            return;
          }
          const attempt = transferAttempt(); reviewedPayment.current = JSON.stringify([attempt.scope, attempt.fingerprint, recipientName, note, totalWithFee]); setStep(null); setPinError(''); setTimeout(() => setStep('pin'), 320); }}
      />

      <Sheet protectScreen open={step === 'pin'} onClose={() => !busy && setStep(null)} title="Enter your PIN">
        <Text style={{ fontSize: 13.5, color: c.ink3, marginBottom: 18, fontFamily: font.regular }}>
          {busy ? 'Sending…' : `Confirm transfer of ${money(amount)}${sendsToBank && fee ? ` + ${money(fee)} bank fee` : ''}`}
        </Text>
        <PinPad onComplete={(p) => send(p)} busy={busy} error={pinError} />
      </Sheet>
    </Screen>
  );
};

export default SendMoney;

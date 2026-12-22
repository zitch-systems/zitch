import React, { useCallback, useEffect, useRef, useState } from 'react';
import { View, Text, Pressable } from 'react-native';
import * as Clipboard from 'expo-clipboard';
import { router, useFocusEffect } from 'expo-router';
import { LinearGradient } from 'expo-linear-gradient';
import ZIcon from '@/components/design/ZIcon';
import { Screen, Btn, TxnRow, money, NText, settledTransactionTotal } from '@/components/design/ui';
import { SectionLabel } from '@/components/design/widgets';
import { ZCoil } from '@/components/design/Loading';
import { ConnectedAccounts } from '@/components/design/ConnectedAccounts';
import { useTheme, font } from '@/lib/theme';
import { groupAccountNumber, whenLabel } from '@/lib/format';
import { transactionParams, useWallet } from '@/lib/wallet';
import { notify } from '@/components/design/Notify';
import { walletCapabilityMessage } from '@/lib/services/wallet';

const Wallet = () => {
  const { c } = useTheme();
  const { balance, totalBalance, fullName, firstName, accountNumber, bankName, billPaymentsAvailable, transfersAvailable, fundingMessage, txns, showBal, setShowBal, reload, reloadLinked, loading, hydrated, balanceLoaded, balanceError, historyError } = useWallet();
  const capabilityMessage = walletCapabilityMessage({ billPaymentsAvailable, transfersAvailable });
  const [copied, setCopied] = useState(false);
  const copiedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => { if (copiedTimer.current) clearTimeout(copiedTimer.current); }, []);

  // Keep balance & transactions fresh each time the tab is opened.
  useFocusEffect(useCallback(() => { reload(); }, [reload]));

  // Only explicitly settled rows contribute. Pending/unknown value remains in
  // History but cannot inflate either movement total before confirmation.
  const moneyIn = settledTransactionTotal(txns, 'in');
  const moneyOut = settledTransactionTotal(txns, 'out');

  // Copy ONLY the bare account number (not the "· bank" suffix); pop a brief
  // local confirmation bubble above the chip, matching Home's pattern.
  const copyAccount = async () => {
    if (!accountNumber) return;
    try {
      await Clipboard.setStringAsync(accountNumber);
      setCopied(true);
      if (copiedTimer.current) clearTimeout(copiedTimer.current);
      copiedTimer.current = setTimeout(() => setCopied(false), 1300);
    } catch { notify('Could not copy', 'Please try again.'); }
  };

  // One grouping everywhere the number shows: "012 345 6789".
  const groupedAccount = groupAccountNumber(accountNumber);

  return (
    // The title and the wallet card stay put (17 Nov 2026): only what is below
    // them scrolls, and a pull there refreshes with the coil.
    <Screen pad={false} tab refreshing={loading && hydrated} onRefresh={() => { void reload(); void reloadLinked(); }} header={(
      <>
        <Text style={{ paddingHorizontal: 20, paddingTop: 6, fontSize: 26, fontFamily: font.extrabold, color: c.ink1 }}>Wallet</Text>

        {/* Primary Zitch wallet card — uses its own distinct wallet gradient (NOT the
            shared Hero/heroGradient) per the design hand-off. */}
        <LinearGradient
          colors={['#087F77', '#006D65', '#004D47']}
          start={{ x: 0, y: 0 }}
          end={{ x: 1, y: 1 }}
          style={{ marginHorizontal: 20, marginVertical: 16, borderRadius: 22, padding: 18, overflow: 'hidden', shadowColor: '#004D47', shadowOpacity: 0.22, shadowRadius: 12, shadowOffset: { width: 0, height: 8 }, elevation: 4 }}
        >
          <View pointerEvents="none" style={{ position: 'absolute', right: -18, bottom: -22, opacity: 0.18 }}>
            <ZCoil height={175} box={140} />
          </View>
          <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }}>
            <Text style={{ fontSize: 11, color: 'rgba(255,255,255,.82)', fontFamily: font.bold, letterSpacing: 1.5 }}>ZITCH WALLET</Text>
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: 5, paddingVertical: 3, paddingHorizontal: 9, borderRadius: 999, backgroundColor: 'rgba(255,255,255,.16)' }}>
              <View style={{ width: 6, height: 6, borderRadius: 3, backgroundColor: c.cyan }} />
              <Text style={{ fontSize: 10, color: '#fff', fontFamily: font.bold }}>Primary</Text>
            </View>
          </View>
          <Text style={{ color: 'rgba(255,255,255,.88)', fontSize: 12, fontFamily: font.medium, marginTop: 10 }}>Available balance</Text>
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10, marginTop: 8 }}>
            <NText numberOfLines={1} adjustsFontSizeToFit minimumFontScale={0.65} style={{ flexShrink: 1, fontSize: 27, fontFamily: font.extrabold, color: '#fff', fontVariant: ['tabular-nums'] }}>
              {!balanceLoaded ? (hydrated ? 'Unavailable' : 'Loading…') : showBal ? money(balance) : '₦ ••••••'}
            </NText>
            <Pressable accessibilityRole="button" accessibilityLabel={showBal ? 'Hide balance' : 'Show balance'} onPress={() => setShowBal(!showBal)} hitSlop={8}>
              <ZIcon name={showBal ? 'eye' : 'eyeoff'} size={17} color="rgba(255,255,255,.85)" />
            </Pressable>
          </View>
          {balanceLoaded && (totalBalance > balance) ? (
            <View style={{ gap: 3, marginTop: 10 }}>
              <NText style={{ color: 'rgba(255,255,255,.88)', fontSize: 12, fontFamily: font.medium }}>Total balance: {showBal ? money(totalBalance) : '₦ ••••••'}</NText>
              <NText style={{ color: 'rgba(255,255,255,.88)', fontSize: 12, fontFamily: font.medium }}>Funds under review: {showBal ? money(totalBalance - balance) : '₦ ••••••'}</NText>
            </View>
          ) : null}

          {/* Two-line account chip — name over "{grouped number} · {bank}", tap to copy. */}
          {accountNumber ? (
            <View style={{ marginTop: 10, alignSelf: 'stretch' }}>
              {copied && (
                <View style={{ position: 'absolute', bottom: '100%', left: 0, marginBottom: 7, flexDirection: 'row', alignItems: 'center', gap: 5, paddingVertical: 5, paddingHorizontal: 10, borderRadius: 999, backgroundColor: c.ink1 }}>
                  <ZIcon name="check" size={12} color={c.cyan} stroke={2.6} />
                  <Text style={{ color: '#fff', fontSize: 11.5, fontFamily: font.semibold }}>Account number copied</Text>
                </View>
              )}
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={`Copy account number ${accountNumber}`}
                onPress={copyAccount}
                style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingVertical: 7, paddingHorizontal: 12, borderRadius: 16, backgroundColor: 'rgba(255,255,255,.16)' }}
              >
                <View style={{ flex: 1, minWidth: 0 }}>
                  <Text numberOfLines={1} style={{ color: '#fff', fontSize: 12.5, fontFamily: font.bold }}>
                    {fullName || firstName || 'Your account'}
                  </Text>
                  <NText numberOfLines={1} style={{ color: 'rgba(255,255,255,.82)', fontSize: 11.5, fontFamily: font.medium, marginTop: 1 }}>
                    {groupedAccount} · {bankName || 'Zitch account'}
                  </NText>
                </View>
                <ZIcon name="copy" size={15} color="rgba(255,255,255,.85)" />
              </Pressable>
            </View>
          ) : null}

          <View style={{ flexDirection: 'row', gap: 10, marginTop: 14 }}>
            <Pressable accessibilityRole="button" accessibilityLabel="Add money" onPress={() => router.push('/addmoney')} style={{ flex: 1, paddingVertical: 12, borderRadius: 14, backgroundColor: '#fff', alignItems: 'center' }}>
              <Text style={{ color: c.brandDeep, fontFamily: font.bold, fontSize: 14 }}>+ Add money</Text>
            </Pressable>
            <Pressable accessibilityRole="button" accessibilityLabel="Send money" onPress={() => router.push('/sendmoney')} style={{ flex: 1, paddingVertical: 12, borderRadius: 14, backgroundColor: 'rgba(255,255,255,.18)', borderWidth: 1, borderColor: 'rgba(255,255,255,.25)', alignItems: 'center' }}>
              <Text style={{ color: '#fff', fontFamily: font.bold, fontSize: 14 }}>Send</Text>
            </Pressable>
          </View>
        </LinearGradient>
      </>
    )}>
      {balanceError ? <Text accessibilityRole="alert" style={{ color: c.amber, marginHorizontal: 20, marginBottom: 12, fontFamily: font.medium }}>{balanceLoaded ? 'Showing your last known balance. ' : ''}{balanceError} Pull down to retry.</Text> : null}
      {balanceError || historyError ? <View style={{ marginHorizontal: 20, marginBottom: 12 }}><Btn label="Refresh account" disabled={loading} onPress={() => { void reload(); void reloadLinked(); }} /></View> : null}
      {balanceLoaded && capabilityMessage ? (
        <Text style={{ color: c.ink2, fontFamily: font.regular, lineHeight: 20, marginHorizontal: 20, marginBottom: 16 }}>
          {capabilityMessage} {fundingMessage}
        </Text>
      ) : null}

      {/* Money in and out on one compact strip (17 Nov 2026: "reduce the heights"). */}
      <View testID="money-in-out" style={{ flexDirection: 'row', marginHorizontal: 20, borderRadius: 14, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, paddingVertical: 9 }}>
        {[
          { k: 'Money in', v: moneyIn, color: c.lime, sign: '+' },
          { k: 'Money out', v: moneyOut, color: c.ink1, sign: '-' },
        ].map((s, i) => (
          <View key={s.k} style={{ flex: 1, minWidth: 0, paddingHorizontal: 14, borderLeftWidth: i ? 1 : 0, borderLeftColor: c.line }}>
            <Text style={{ fontSize: 11.5, color: c.ink3, fontFamily: font.regular }}>{s.k}</Text>
            <Text numberOfLines={1} adjustsFontSizeToFit minimumFontScale={0.65} style={{ fontSize: 16, fontFamily: font.extrabold, color: s.color, marginTop: 1, fontVariant: ['tabular-nums'] }}>
              {historyError ? 'Unavailable' : !hydrated ? 'Loading…' : showBal ? `${s.v > 0 ? s.sign : ''}${money(s.v)}` : '₦ ••••••'}
            </Text>
          </View>
        ))}
      </View>

      {/* Connected external bank accounts (Mono open-banking) */}
      <ConnectedAccounts />

      <View style={{ paddingHorizontal: 20, paddingTop: 16 }}>
        <SectionLabel action="See all" onAction={() => router.push('/history')}>Recent activity</SectionLabel>
        {historyError && txns.length > 0 ? <Text accessibilityRole="alert" style={{ color: c.amber, marginBottom: 10 }}>Showing previously loaded activity. {historyError} Pull down to retry.</Text> : null}
        {txns.length === 0 ? (
          <Text accessibilityRole={historyError ? 'alert' : undefined} style={{ color: c.ink3, fontFamily: font.regular, paddingVertical: 8 }}>{!hydrated ? 'Loading transactions…' : historyError || 'No transactions yet'}</Text>
        ) : (
          txns.slice(0, 10).map((x, i) => (
            <TxnRow
              key={x.id}
              txn={x}
              when={x.ts != null ? whenLabel(x.ts) : undefined}
              last={i === Math.min(9, txns.length - 1)}
              onPress={() => router.push({ pathname: '/txndetail', params: transactionParams(x) })}
            />
          ))
        )}
      </View>
    </Screen>
  );
};

export default Wallet;

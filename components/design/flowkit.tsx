import React, { useState } from 'react';
import { View, Text, Pressable, Image, ScrollView } from 'react-native';
import ZIcon from '@/components/design/ZIcon';
import { Sheet, Btn, Money, money, Field } from '@/components/design/ui';
import { Naira, NText } from '@/components/design/Naira';
import { formatAmountInput } from '@/lib/format';
import { bundledBankLogo } from '@/lib/bankLogos';
import { normalizeAmountInput } from '@/lib/amounts';
import { useTheme, font, iconTint } from '@/lib/theme';
import { router } from 'expo-router';
import { preferKeypadOnce } from '@/lib/payApproval';

// Network/provider id → brand color, for monograms & accents.
export const NET_COLORS: Record<string, string> = {
  '1': '#FFCC00', // MTN
  '2': '#2BB24C', // GLO
  '3': '#E40000', // Airtel
  '4': '#0A8A3D', // 9mobile
};
export const QUICK_AMOUNTS = [200, 500, 1000, 2000, 5000, 10000];

export const Label = ({ children }: { children: string }) => {
  const { c } = useTheme();
  return <Text style={{ fontSize: 13, fontFamily: font.bold, color: c.ink1, marginTop: 6, marginBottom: 10 }}>{children}</Text>;
};

// Two-option pill toggle.
export const Segmented = ({
  options,
  value,
  onChange,
}: {
  options: { v: string; label: string }[];
  value: string;
  onChange: (v: string) => void;
}) => {
  const { c, theme } = useTheme();
  // Not `surface3`: that is the page's own colour, so the track vanished and the
  // unselected option read as stray text.
  const track = theme === 'dark' ? 'rgba(234,251,247,0.09)' : 'rgba(6,110,102,0.09)';
  return (
    <View style={{ flexDirection: 'row', gap: 4, padding: 4, backgroundColor: track, borderRadius: 14, marginBottom: 18 }}>
      {options.map((o) => {
        const on = value === o.v;
        return (
          <Pressable
            key={o.v}
            onPress={() => onChange(o.v)}
            accessibilityRole="radio"
            accessibilityLabel={o.label}
            accessibilityState={{ selected: on }}
            style={{ flex: 1 }}
          >
            {/* Pill radius = container radius (14) − padding (4) = 10, so the active
                pill's corners nest cleanly inside the track instead of poking past
                its rounded edge. alignSelf:'stretch' keeps the pill full-tab-width. */}
            <View style={{ alignSelf: 'stretch', alignItems: 'center', paddingVertical: 10, borderRadius: 10, backgroundColor: on ? c.surface : 'transparent' }}>
              <Text style={{ fontSize: 14, fontFamily: font.bold, color: on ? c.brand : c.ink2 }}>{o.label}</Text>
            </View>
          </Pressable>
        );
      })}
    </View>
  );
};

// Quick amount presets — one horizontally-scrollable row of compact pills
// (replaces the old 3-per-row grid of boxy chips, which dominated the screen
// and pushed the actual amount field below the fold).
export const QuickAmounts = ({ amounts, value, onPick }: { amounts: number[]; value: string; onPick: (a: string) => void }) => {
  const { c } = useTheme();
  return (
    <ScrollView
      horizontal
      showsHorizontalScrollIndicator={false}
      style={{ marginBottom: 12, flexGrow: 0 }}
      contentContainerStyle={{ gap: 8, paddingVertical: 2 }}
    >
      {amounts.map((a) => {
        const on = String(value) === String(a);
        return (
          <Pressable
            key={a}
            onPress={() => onPick(String(a))}
            accessibilityRole="radio"
            accessibilityLabel={`Select ${money(a)}`}
            accessibilityState={{ selected: on }}
            style={{
              paddingHorizontal: 16,
              paddingVertical: 9,
              borderRadius: 999,
              backgroundColor: on ? c.brand : c.surface,
              borderWidth: 1.5,
              borderColor: on ? c.brand : c.line,
            }}
          >
            <Text style={{ fontSize: 13.5, fontFamily: font.bold, color: on ? c.inkOnBrand : c.ink2, fontVariant: ['tabular-nums'] }}>
              <Naira />{a.toLocaleString()}
            </Text>
          </Pressable>
        );
      })}
    </ScrollView>
  );
};

// The one money-amount input used by every transaction flow (transfer, airtime,
// data, electricity, betting, card funding, savings, Remita, bank link…).
// Thousands are grouped when the field is not being edited. Editing uses the
// raw value so inserted grouping commas cannot block typing or deletion. Kobo
// and correctly grouped pasted amounts retain their exact monetary value.
export const AmountField = ({
  label,
  value,
  onChangeText,
  placeholder = 'Enter amount',
  editable = true,
}: {
  label?: string;
  value: string;
  onChangeText: (v: string) => void;
  placeholder?: string;
  editable?: boolean;
}) => {
  const { c } = useTheme();
  const [focused, setFocused] = useState(false);
  return (
    <Field
      label={label}
      value={focused ? value : formatAmountInput(value)}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
      onChangeText={(v) => { const normalized = normalizeAmountInput(v); if (normalized !== null) onChangeText(normalized); }}
      // decimal-pad, not number-pad: number-pad has no "." key on iOS, so kobo
      // would be untypeable there.
      keyboardType="decimal-pad"
      placeholder={placeholder}
      editable={editable}
      prefix={<Naira style={{ color: c.ink2, fontSize: 16, fontWeight: '800' }} />}
    />
  );
};

// Bank logo badge: the bank's real logo (served by the API) on a white tile,
// falling back to a colored monogram square when there's no logo URL or the
// image fails to load — the picker never shows a blank/broken image.
export const BankLogo = ({ name, color, logo, code, size = 36 }: { name: string; color: string; logo?: string; code?: string; size?: number }) => {
  const { c } = useTheme();
  // Track WHICH uri failed (not a plain boolean): the same mounted instance is
  // reused when the user switches banks (e.g. the field prefix), and one bank's
  // broken logo must not blank out the next bank's working one.
  const [failedUri, setFailedUri] = useState('');
  // The common banks' logos ship inside the app: drawn on the first frame, with
  // no download that could arrive late, flash, or fail into a monogram.
  const bundled = bundledBankLogo(code, logo);
  if (bundled) {
    return (
      <View
        style={{
          width: size, height: size, borderRadius: size * 0.3, backgroundColor: '#fff',
          borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center', overflow: 'hidden',
        }}
      >
        <Image source={bundled} fadeDuration={0} resizeMode="contain" style={{ width: size * 0.72, height: size * 0.72 }} />
      </View>
    );
  }
  if (logo && failedUri !== logo) {
    return (
      <View
        style={{
          width: size, height: size, borderRadius: size * 0.3, backgroundColor: '#fff',
          borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center', overflow: 'hidden',
        }}
      >
        <Image source={{ uri: logo }} onError={() => setFailedUri(logo)} resizeMode="contain" style={{ width: size * 0.72, height: size * 0.72 }} />
      </View>
    );
  }
  const initials = (name || '').replace(/[^A-Za-z ]/g, '').split(' ').map((w) => w[0] || '').join('').slice(0, 2).toUpperCase() || 'BK';
  return (
    <View style={{ width: size, height: size, borderRadius: size * 0.3, backgroundColor: color || c.brand, alignItems: 'center', justifyContent: 'center' }}>
      <Text style={{ color: '#fff', fontFamily: font.extrabold, fontSize: size * 0.36 }}>{initials}</Text>
    </View>
  );
};

// Monogram disc with brand tint.
export const Monogram = ({ text, color, size = 44 }: { text: string; color: string; size?: number }) => (
  <View style={{ width: size, height: size, borderRadius: size * 0.32, backgroundColor: color + '22', alignItems: 'center', justifyContent: 'center' }}>
    <Text style={{ color, fontFamily: font.extrabold, fontSize: size * 0.32 }}>{text}</Text>
  </View>
);

// Selectable provider grid (4 per row) with check badge.
export const ProviderGrid = ({
  items,
  value,
  onPick,
  cols = 4,
  borderless = false,
}: {
  items: { id: string; name: string; color: string; logo?: any }[];
  value: string;
  onPick: (id: string) => void;
  cols?: number;
  /** No borders: the chosen tile keeps a soft teal tint instead of a ring (review, Nov 2026). */
  borderless?: boolean;
}) => {
  const { c } = useTheme();
  return (
    <View style={{ flexDirection: 'row', flexWrap: 'wrap', marginHorizontal: -5, marginBottom: 18 }}>
      {items.map((it) => {
        const on = value === it.id;
        const initials = (it.name || '').replace(/[^A-Za-z0-9 ]/g, '').split(' ').map((w) => w[0] || '').join('').slice(0, 2).toUpperCase();
        return (
          <View key={it.id} style={{ width: `${100 / cols}%`, padding: 5 }}>
            <Pressable
              onPress={() => onPick(it.id)}
              accessibilityRole="radio"
              accessibilityLabel={it.name}
              accessibilityState={{ selected: on }}
              // flex: every tile in a row is as tall as the tallest one.
              style={{ flex: 1, alignItems: 'center', gap: 7, paddingVertical: 12, paddingHorizontal: 6, borderRadius: 16, backgroundColor: borderless && on ? 'rgba(6,110,102,0.10)' : c.surface, borderWidth: borderless ? 0 : 2, borderColor: on ? c.brand : c.line }}
            >
              {it.logo ? (
                <View style={{ width: '100%', height: 46, borderRadius: 12, backgroundColor: '#fff', borderWidth: borderless ? 0 : 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 6 }}>
                  <Image source={it.logo} resizeMode="contain" style={{ width: '100%', height: 32 }} />
                </View>
              ) : (
                // 46, the logo box's height, so names line up across a mixed row.
                <View style={{ width: 46, height: 46, borderRadius: 12, backgroundColor: it.color, alignItems: 'center', justifyContent: 'center' }}>
                  <Text style={{ color: '#fff', fontFamily: font.extrabold, fontSize: 14 }}>{initials}</Text>
                </View>
              )}
              <Text numberOfLines={1} style={{ fontSize: 11, fontFamily: font.semibold, color: c.ink2, textAlign: 'center' }}>{it.name}</Text>
              {on && (
                <View style={{ position: 'absolute', top: 6, right: 6, width: 16, height: 16, borderRadius: 9, backgroundColor: c.brand, alignItems: 'center', justifyContent: 'center' }}>
                  <ZIcon name="check" size={10} color="#fff" stroke={3} />
                </View>
              )}
            </Pressable>
          </View>
        );
      })}
    </View>
  );
};

// Selectable plan list (label / sub / price).
export const PlanList = ({
  plans,
  value,
  onPick,
  borderless = false,
}: {
  plans: { id: string; label: string; sub?: string; price: number }[];
  value: string;
  onPick: (id: string) => void;
  borderless?: boolean;
}) => {
  const { c } = useTheme();
  return (
    <View style={{ gap: 10 }}>
      {plans.map((p) => {
        const on = value === p.id;
        return (
          <Pressable
            key={p.id}
            onPress={() => onPick(p.id)}
            accessibilityRole="radio"
            accessibilityLabel={`${p.label}, ${money(p.price)}`}
            accessibilityState={{ selected: on }}
            style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 14, paddingHorizontal: 16, borderRadius: 15, backgroundColor: borderless && on ? 'rgba(6,110,102,0.10)' : c.surface, borderWidth: borderless ? 0 : 2, borderColor: on ? c.brand : c.line }}
          >
            <View style={{ flex: 1 }}>
              <Text style={{ fontSize: 15, fontFamily: font.bold, color: c.ink1 }}>{p.label}</Text>
              {p.sub ? <Text style={{ fontSize: 12.5, color: c.ink3, marginTop: 2, fontFamily: font.regular }}>{p.sub}</Text> : null}
            </View>
            <Text style={{ fontSize: 15, fontFamily: font.bold, color: on ? c.brand : c.ink1, fontVariant: ['tabular-nums'] }}><Naira />{p.price.toLocaleString()}</Text>
          </Pressable>
        );
      })}
    </View>
  );
};

// Balance hint / insufficient-funds warning under an amount field.
export const BalanceHint = ({ amount, balance, min = 0 }: { amount: number; balance: number; min?: number }) => {
  const { c } = useTheme();
  const short = amount > 0 && amount > balance;
  // Say why Continue is disabled rather than leaving a valid-looking amount inert.
  if (amount > 0 && amount < min) {
    return (
      <Text style={{ fontSize: 12, fontFamily: font.semibold, color: c.red, marginTop: 2, marginBottom: 14 }}>
        Minimum amount is <NText style={{ fontFamily: font.bold, color: c.red }}>{money(min)}</NText>
      </Text>
    );
  }
  if (short) {
    return (
      <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginTop: 2, marginBottom: 14 }}>
        <Text style={{ fontSize: 12, fontFamily: font.semibold, color: c.red }}>Insufficient balance</Text>
        <Pressable
          onPress={() => router.push('/addmoney')}
          accessibilityRole="button"
          accessibilityLabel="Add money"
          hitSlop={8}
        >
          <Text style={{ fontSize: 12, fontFamily: font.bold, color: c.brand }}>+ Add money</Text>
        </Pressable>
      </View>
    );
  }
  return (
    <Text style={{ textAlign: 'right', fontSize: 12, color: c.ink3, marginTop: 2, marginBottom: 14, fontFamily: font.regular }}>
      Balance: <NText style={{ fontFamily: font.bold, color: c.ink2 }}>{money(balance)}</NText>
    </Text>
  );
};

const Row2 = ({ k, v, strong, icon, first }: { k: string; v: string; strong?: boolean; icon?: any; first?: boolean }) => {
  const { c } = useTheme();
  return (
    <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, paddingVertical: 11, borderTopWidth: first ? 0 : 1, borderTopColor: c.line }}>
      <Text style={{ flexShrink: 1, maxWidth: '46%', fontSize: 14, color: c.ink3, fontFamily: font.regular }}>{k}</Text>
      <View style={{ flex: 1, minWidth: 0, flexDirection: 'row', justifyContent: 'flex-end', alignItems: 'center', gap: 8 }}>
        {icon ? (
          <View style={{ width: 22, height: 22, marginVertical: -2, borderRadius: 11, backgroundColor: '#fff', borderWidth: 1, borderColor: c.line, alignItems: 'center', justifyContent: 'center', overflow: 'hidden' }}>
            <Image source={icon} resizeMode="contain" style={{ width: 15, height: 15 }} />
          </View>
        ) : null}
        <NText selectable style={{ flexShrink: 1, minWidth: 0, textAlign: 'right', fontSize: strong ? 16 : 14, fontFamily: strong ? font.extrabold : font.semibold, color: c.ink1, fontVariant: ['tabular-nums'] }}>{v}</NText>
      </View>
    </View>
  );
};

// Confirm sheet — review rows, wallet method, "Pay ₦…" CTA.
export const ConfirmSheet = ({
  open,
  onClose,
  title,
  total,
  rows,
  balance,
  onPay,
  cta,
  methodTitle = 'Payment method',
  totalLabel = 'Total',
  methodSub,
  productIcon,
  quoteState,
  onRetryQuote,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  total: number;
  rows: [string, string][];
  balance: number;
  /** `pinOnly` is true when the customer chose "Use payment PIN" rather than the
   *  Pay button. The next PIN pad then opens on the keypad by itself
   *  (preferKeypadOnce), so callers need not pass it on. */
  onPay: (pinOnly?: boolean) => void;
  // Overrides for non-payment flows (e.g. a loan disbursement, where money is
  // received, not paid). Defaults reproduce the standard "Pay with wallet" look.
  cta?: string;            // pay-button label (default: "Pay ₦…")
  methodTitle?: string;    // heading above the wallet card
  totalLabel?: string;     // the last row (default: "Total")
  methodSub?: string;      // sub-line under "Zitch Wallet" (default: "Available ₦…")
  /** Logo for the first review row (the network/provider being bought from). */
  productIcon?: any;
  quoteState?: 'loading' | 'failed';
  onRetryQuote?: () => void;
}) => {
  const { c, theme } = useTheme();
  if (quoteState) {
    return (
      <Sheet open={open} onClose={onClose} title={title}>
        <Text accessibilityLiveRegion="polite" style={{ fontSize: 15, fontFamily: font.regular, color: c.ink2, marginBottom: 18 }}>
          {quoteState === 'loading' ? 'Checking the bank fee…' : 'We couldn’t confirm the bank fee. Try again to see the total before you send.'}
        </Text>
        {quoteState === 'failed' && onRetryQuote ? <Btn label="Retry fee check" onPress={onRetryQuote} /> : null}
      </Sheet>
    );
  }
  // Never let a wallet-funded payment proceed past confirm when the funds (or,
  // for a loan, the available credit) can't cover it — the server rejects it
  // anyway, but the user should be blocked here, not after entering their PIN.
  const insufficient = !Number.isFinite(total) || !Number.isFinite(balance) || total <= 0 || total > balance;
  return (
    <Sheet open={open} onClose={onClose} title={title}>
      {/* Sheet owns the single close control. Keep typed PIN approval available
          before Pay so customers can choose it without a biometric prompt. */}
      <View style={{ alignItems: 'flex-end', marginBottom: 10 }}>
        <Pressable
          onPress={() => { preferKeypadOnce(); onPay(true); }}
          accessibilityRole="button"
          accessibilityLabel="Use payment PIN"
          hitSlop={10}
          disabled={insufficient}
          accessibilityState={{ disabled: insufficient }}
          style={{ minHeight: 44, justifyContent: 'center' }}
        >
          <Text style={{ fontSize: 14, fontFamily: font.bold, color: insufficient ? c.ink3 : c.brand }}>Use payment PIN</Text>
        </Pressable>
      </View>

      <View style={{ alignItems: 'center', marginBottom: 18 }}>
        <Money amount={total} size={34} />
      </View>

      <View style={{ borderRadius: 16, backgroundColor: c.surface2, paddingHorizontal: 14, paddingBottom: 2, marginBottom: 18 }}>
        {rows.map((r, i) => <Row2 key={i} k={r[0]} v={r[1]} first={i === 0} icon={i === 0 ? productIcon : undefined} />)}
        <Row2 k={totalLabel} v={money(total)} strong first={!rows.length} />
      </View>

      <Text style={{ fontSize: 14, fontFamily: font.bold, color: c.ink1, marginBottom: 10 }}>{methodTitle}</Text>
      <View style={{ borderRadius: 14, backgroundColor: c.surface2, borderWidth: 1.5, borderColor: insufficient ? c.line : c.brand, padding: 14, marginBottom: 18 }}>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
          <View style={{ width: 38, height: 38, borderRadius: 19, backgroundColor: iconTint(c.brand, theme === 'dark'), alignItems: 'center', justifyContent: 'center' }}>
            <ZIcon name="wallet" size={20} color={c.brand} />
          </View>
          <View style={{ flex: 1 }}>
            <Text style={{ fontSize: 14, fontFamily: font.bold, color: c.ink1 }}>Zitch Wallet</Text>
            <NText style={{ fontSize: 12.5, color: c.ink3, fontFamily: font.regular }}>{methodSub ?? `Available ${money(balance)}`}</NText>
          </View>
          {/* A filled radio, not a bare tick: this row is a CHOICE of funding
              source, and it should look selectable even while the wallet is the
              only one there is. */}
          <View style={{ width: 22, height: 22, borderRadius: 11, borderWidth: 2, borderColor: insufficient ? c.line : c.brand, backgroundColor: insufficient ? 'transparent' : c.brand, alignItems: 'center', justifyContent: 'center' }}>
            {!insufficient && <ZIcon name="check" size={12} color={c.inkOnBrand} stroke={3} />}
          </View>
        </View>
        {insufficient && (
          <Text style={{ fontSize: 12.5, fontFamily: font.semibold, color: c.red, marginTop: 10 }}>
            {money(total - balance)} short — add money to continue.
          </Text>
        )}
      </View>
      <Btn
        label={insufficient ? 'Insufficient balance' : (cta ?? `Pay ${money(total)}`)}
        icon="lock"
        onPress={() => onPay(false)}
        disabled={insufficient}
      />
    </Sheet>
  );
};

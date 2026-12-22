import React, { useCallback, useRef, useState } from 'react';
import { View, Text, Pressable, RefreshControl, ScrollView } from 'react-native';
import { Loading } from '@/components/design/Loading';
import { router, useFocusEffect } from 'expo-router';
import { getToken } from '@/lib/secureStore';
import { savingsService } from '@/lib/services/savings';
import { Screen, Header, Btn, money } from '@/components/design/ui';
import { Hero, SectionLabel } from '@/components/design/widgets';
import ZIcon from '@/components/design/ZIcon';
import { useTheme, font } from '@/lib/theme';
import { dateLabel } from '@/lib/format';
import { daysUntil, ratePct, lockProgress } from '@/lib/savings';

type Plan = {
  reference: string;
  principal: string;
  interest: string;
  rate: string;
  duration_days: number;
  maturity_value: string;
  status: 'active' | 'matured';
  matures_at: string;
};

const StatusPill = ({ matured }: { matured: boolean }) => {
  const { c } = useTheme();
  const color = matured ? c.lime : c.brand;
  return (
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 10, paddingVertical: 5, borderRadius: 999, backgroundColor: `${color}1A` }}>
      <View style={{ width: 6, height: 6, borderRadius: 3, backgroundColor: color }} />
      <Text style={{ fontSize: 11.5, fontFamily: font.bold, color }}>{matured ? 'Paid out' : 'Active'}</Text>
    </View>
  );
};

const Row = ({ k, v, strong }: { k: string; v: string; strong?: boolean }) => {
  const { c } = useTheme();
  return (
    <View style={{ flexDirection: 'row', justifyContent: 'space-between', paddingVertical: 9, borderTopWidth: 1, borderTopColor: c.line }}>
      <Text style={{ fontSize: 13.5, color: c.ink3, fontFamily: font.regular }}>{k}</Text>
      <Text style={{ fontSize: strong ? 15 : 13.5, fontFamily: strong ? font.extrabold : font.semibold, color: c.ink1, fontVariant: ['tabular-nums'] }}>{v}</Text>
    </View>
  );
};

const PlanCard = ({ plan }: { plan: Plan }) => {
  const { c } = useTheme();
  const matured = plan.status === 'matured';
  const left = daysUntil(plan.matures_at);
  const progress = lockProgress(matured, plan.duration_days, left);
  const matureLine = matured
    ? 'Matured'
    : left < 0
      ? `${dateLabel(plan.matures_at)} · Awaiting payout`
      : left === 0
        ? 'Maturing today'
        : `${dateLabel(plan.matures_at)} · ${left} day${left === 1 ? '' : 's'} left`;

  return (
    <View style={{ borderRadius: 18, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, padding: 16, marginBottom: 12 }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }}>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
          <View style={{ width: 42, height: 42, borderRadius: 13, backgroundColor: 'rgba(15,162,149,.16)', alignItems: 'center', justifyContent: 'center' }}>
            <ZIcon name={matured ? 'check' : 'lock'} size={20} color={c.brand} />
          </View>
          <View>
            <Text style={{ fontFamily: font.bold, fontSize: 15, color: c.ink1 }}>Fixed Save</Text>
            <Text style={{ fontSize: 12.5, color: c.ink3, marginTop: 2, fontFamily: font.regular }}>{ratePct(plan.rate)} · {plan.duration_days} days</Text>
          </View>
        </View>
        <StatusPill matured={matured} />
      </View>

      <View style={{ marginTop: 14, marginBottom: 4 }}>
        <View style={{ height: 6, borderRadius: 4, backgroundColor: c.surface3, overflow: 'hidden' }}>
          <View style={{ width: `${Math.round(progress * 100)}%`, height: '100%', backgroundColor: matured ? c.lime : c.brand }} />
        </View>
      </View>

      <Row k="Principal" v={money(Number(plan.principal))} />
      <Row k={matured ? 'Status' : 'Matures'} v={matureLine} />
      <Row k={matured ? 'Paid to wallet' : 'You get back'} v={money(Number(plan.maturity_value))} strong />
    </View>
  );
};

const MySavings = () => {
  const { c } = useTheme();
  const [plans, setPlans] = useState<Plan[]>([]);
  const [totalLocked, setTotalLocked] = useState(0);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [productAvailable, setProductAvailable] = useState(false);
  const [unavailableMessage, setUnavailableMessage] = useState('Fixed savings is not available right now.');
  const loadInFlight = useRef(false);

  const load = useCallback(async () => {
    if (loadInFlight.current) return;
    loadInFlight.current = true;
    setRefreshing(true);
    try {
      const token = await getToken();
      if (!token) throw new Error('Session unavailable');
      const res = await savingsService.list();
      if (res?.success !== true || !Array.isArray(res.plans)
        || typeof res.product_available !== 'boolean' || res.total_locked == null
        || !Number.isFinite(Number(res.total_locked)) || Number(res.total_locked) < 0) {
        throw new Error('Savings status unavailable');
      }
      setProductAvailable(res.product_available);
      setUnavailableMessage(res?.unavailable_message || 'Fixed savings is not available right now.');
      setPlans(res.plans);
      setTotalLocked(Number(res.total_locked));
      setLoaded(true);
      setLoadError('');
    } catch {
      // A failed lookup says nothing about whether the customer has savings.
      // Keep a previously loaded balance/history and clearly mark it as stale.
      setLoadError('We could not refresh your savings. Please try again.');
    } finally {
      loadInFlight.current = false;
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useFocusEffect(useCallback(() => { load(); }, [load]));

  const onRefresh = () => { void load(); };

  const activeCount = plans.filter((p) => p.status === 'active').length;
  const topRate = plans.reduce((m, p) => Math.max(m, Number(p.rate)), 0);

  const header = (
    <Header
      title="My Fixed Saves"
      sub={productAvailable ? 'Locked & earning' : 'Existing plans and status'}
      onBack={() => router.back()}
      right={productAvailable && !loadError ? (
        <Pressable
          accessibilityRole="button"
          accessibilityLabel="Start a fixed save"
          onPress={() => router.push('/fixedsave')}
          style={{ width: 42, height: 42, borderRadius: 13, backgroundColor: c.brand, alignItems: 'center', justifyContent: 'center' }}
        >
          <ZIcon name="plus" size={20} color="#fff" stroke={2.4} />
        </Pressable>
      ) : undefined}
    />
  );

  if (loading) {
    return (
      <Screen scroll={false}>
        {header}
        <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center' }}>
          <Loading full={false} />
        </View>
      </Screen>
    );
  }

  if (!loaded) {
    return (
      <Screen>
        {header}
        <View style={{ paddingVertical: 36 }}>
          <Text accessibilityRole="alert" style={{ fontFamily: font.bold, color: c.ink1, fontSize: 18 }}>Unable to load your savings</Text>
          <Text style={{ color: c.ink3, fontFamily: font.regular, lineHeight: 20, marginTop: 8, marginBottom: 20 }}>
            We could not retrieve your savings balance or plans. Please try again.
          </Text>
          <Btn label={refreshing ? 'Retrying…' : 'Retry'} disabled={refreshing} onPress={onRefresh} />
        </View>
      </Screen>
    );
  }

  return (
    <Screen scroll={false} pad={false}>
      <View style={{ paddingHorizontal: 20 }}>{header}</View>
      <ScrollView
        showsVerticalScrollIndicator={false}
        // The page margin is inside the list, so the card's shadow is not cut off.
        contentContainerStyle={{ paddingHorizontal: 20, paddingBottom: 28 }}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={onRefresh} tintColor={c.brand} colors={[c.brand]} />}
      >
        {loadError ? (
          <View style={{ borderRadius: 16, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, padding: 16, marginBottom: 18 }}>
            <Text accessibilityRole="alert" style={{ fontFamily: font.bold, color: c.ink1 }}>Showing previously loaded savings</Text>
            <Text style={{ color: c.ink3, fontFamily: font.regular, lineHeight: 20, marginTop: 6, marginBottom: 12 }}>{loadError}</Text>
            <Btn label={refreshing ? 'Retrying…' : 'Retry'} disabled={refreshing} variant="outline" onPress={onRefresh} />
          </View>
        ) : null}
        <Hero style={{ marginBottom: 18 }}>
          <Text style={{ fontSize: 13, color: 'rgba(255,255,255,.85)', fontFamily: font.regular }}>Total locked</Text>
          <Text style={{ fontSize: 32, fontFamily: font.extrabold, color: '#fff', marginTop: 4, fontVariant: ['tabular-nums'] }}>{money(totalLocked)}</Text>
          <Text style={{ fontSize: 12.5, color: 'rgba(255,255,255,.85)', marginTop: 6, fontFamily: font.regular }}>
            {activeCount > 0
              ? `${activeCount} active plan${activeCount === 1 ? '' : 's'}${topRate > 0 ? ` · up to ${(topRate * 100).toFixed(0)}% p.a` : ''}`
              : productAvailable ? 'No funds currently locked' : 'Existing plans remain visible here'}
          </Text>
        </Hero>

        {!productAvailable && !loadError && (
          <View style={{ borderRadius: 16, backgroundColor: c.surface, borderWidth: 1, borderColor: c.line, padding: 16, marginBottom: 18 }}>
            <Text style={{ fontSize: 15, fontFamily: font.bold, color: c.ink1 }}>New fixed saves are unavailable</Text>
            <Text style={{ fontSize: 13, color: c.ink3, fontFamily: font.regular, lineHeight: 19, marginTop: 6 }}>{unavailableMessage}</Text>
          </View>
        )}

        {plans.length === 0 ? (
          <View style={{ alignItems: 'center', paddingVertical: 40, paddingHorizontal: 24 }}>
            <View style={{ width: 64, height: 64, borderRadius: 20, backgroundColor: c.surface3, alignItems: 'center', justifyContent: 'center', marginBottom: 16 }}>
              <ZIcon name="fixed" size={28} color={c.brand} />
            </View>
            <Text style={{ fontSize: 16, fontFamily: font.bold, color: c.ink1, marginBottom: 6 }}>No existing saves</Text>
            <Text style={{ fontSize: 13.5, color: c.ink3, fontFamily: font.regular, textAlign: 'center', marginBottom: 20 }}>
              {productAvailable
                ? 'Choose an amount and lock period to start a fixed save.'
                : 'Any existing fixed saves would appear here.'}
            </Text>
            {productAvailable && !loadError ? <Btn label="Start saving" icon="fixed" onPress={() => router.push('/fixedsave')} full={false} /> : null}
          </View>
        ) : (
          <>
            <SectionLabel>Your plans</SectionLabel>
            {plans.map((p) => <PlanCard key={p.reference} plan={p} />)}
          </>
        )}
      </ScrollView>
    </Screen>
  );
};

export default MySavings;

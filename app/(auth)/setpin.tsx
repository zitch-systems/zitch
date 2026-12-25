import React, { useEffect, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { router } from 'expo-router';
import { clearTransactionPin, getSessionGeneration } from '@/lib/secureStore';
import AuthGuard from '@/components/AuthGuard';
import { usePinScreenProtection } from '@/lib/screenCapture';
import { apiPost } from '@/lib/api';
import { EP } from '@/lib/endpoints';
import { notify } from '@/components/design/Notify';
import { ZLockup } from '@/components/design/Brand';
import { Screen, Btn } from '@/components/design/ui';
import { Keypad } from '@/components/design/Keypad';
import { useTheme, font } from '@/lib/theme';
import { TRANSACTION_PIN_LENGTH } from '@/lib/transactionPin';

const SetPin = () => {
  const { c, theme } = useTheme();
  const [pin, setPin] = useState('');
  const [confirm, setConfirm] = useState<string | null>(null);
  const [err, setErr] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const screenGeneration = useRef(getSessionGeneration()).current;
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  usePinScreenProtection();

  const active = confirm === null ? pin : confirm;


  const submit = async (finalPin: string) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setSubmitting(true);
    const generation = screenGeneration;
    const current = () => mounted.current && generation === getSessionGeneration();
    try {
      if (!current()) return;
      const response = await apiPost(EP.auth.setTransactionPin, { pin: finalPin });
      const result = await response.json().catch(() => ({}));
      if (!current()) return;
      if (response.ok) {
        await clearTransactionPin(); // biometric payments require a separate explicit opt-in
        if (!current()) return;
        router.replace('/completed');
      } else if (result.code === 'password_required') {
        // This account already has a PIN (e.g. re-onboarding the same number);
        // changing it needs the password, which isn't part of first-time setup.
        // The account is already secured, so move on instead of getting stuck.
        router.replace('/completed');
      } else {
        notify('Error', result.message || 'Could not set your PIN');
        setConfirm('');
        setSubmitting(false);
      }
    } catch (error) {
      if (!current()) return;
      notify('Error', 'Something went wrong. Please try again later.');
      setConfirm('');
      setSubmitting(false);
    } finally { inFlight.current = false; }
  };

  // Drive the create → confirm → submit flow.
  useEffect(() => {
    if (confirm === null && pin.length === TRANSACTION_PIN_LENGTH) {
      const t = setTimeout(() => setConfirm(''), 180);
      return () => clearTimeout(t);
    }
    if (confirm !== null && confirm.length === TRANSACTION_PIN_LENGTH) {
      if (confirm === pin) {
        const t = setTimeout(() => submit(pin), 220);
        return () => clearTimeout(t);
      }
      setErr(true);
      const t = setTimeout(() => { setErr(false); setConfirm(''); }, 700);
      return () => clearTimeout(t);
    }
  }, [pin, confirm]); // eslint-disable-line react-hooks/exhaustive-deps

  const onKey = (k: string) => {
    if (submitting || (k !== 'del' && !/^[0-9]$/.test(k))) return;
    setErr(false);
    if (confirm === null) {
      setPin((p) => (k === 'del' ? p.slice(0, -1) : p.length < TRANSACTION_PIN_LENGTH ? p + k : p));
    } else {
      setConfirm((cf) => (k === 'del' ? (cf || '').slice(0, -1) : (cf || '').length < TRANSACTION_PIN_LENGTH ? (cf || '') + k : cf));
    }
  };

  return (
    <Screen>
      <View style={{ flex: 1, alignItems: 'center' }}>
        <View style={{ marginTop: 26 }}>
          <ZLockup height={52} />
        </View>
        <Text style={{ fontSize: 22, fontFamily: font.extrabold, color: c.ink1, marginTop: 20 }}>
          {confirm === null ? `Create a ${TRANSACTION_PIN_LENGTH}-digit PIN` : 'Confirm your PIN'}
        </Text>
        <Text style={{ fontSize: 14, color: err ? c.red : c.ink3, marginTop: 6, textAlign: 'center', fontFamily: err ? font.bold : font.regular }}>
          {err ? "PINs don't match, try again" : submitting ? 'Setting up your PIN…'
            : confirm === null ? "You'll use this to authorize payments" : `Enter the same ${TRANSACTION_PIN_LENGTH} digits again`}
        </Text>

        <View accessible accessibilityLabel={`${active.length} of ${TRANSACTION_PIN_LENGTH} PIN digits entered`} style={{ flexDirection: 'row', gap: 18, marginVertical: 30 }}>
          {Array.from({ length: TRANSACTION_PIN_LENGTH }).map((_, k) => {
            const filled = active.length > k;
            const color = err ? c.red : c.brand;
            return (
              <View
                key={k}
                style={{
                  width: 18,
                  height: 18,
                  borderRadius: 10,
                  backgroundColor: filled ? color : 'transparent',
                  borderWidth: 2,
                  // `line` is within a shade of the page: the empty dots could not be seen.
                  borderColor: filled ? color : theme === 'dark' ? 'rgba(234,251,247,0.34)' : 'rgba(6,110,102,0.38)',
                }}
              />
            );
          })}
        </View>

        {confirm !== null && <Btn label="Choose a different PIN" variant="ghost" disabled={submitting}
          onPress={() => { setPin(''); setConfirm(null); setErr(false); }} />}

        <View style={{ flex: 1 }} />
        <View style={{ width: '100%', paddingBottom: 24 }}>
          <Keypad onKey={onKey} />
        </View>
      </View>
    </Screen>
  );
};

export default function GuardedSetPin() { return <AuthGuard fresh><SetPin /></AuthGuard>; }

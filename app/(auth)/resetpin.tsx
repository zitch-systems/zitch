import React, { useEffect, useRef, useState } from 'react';
import { View, Text } from 'react-native';
import { router } from 'expo-router';
import { apiPost } from '@/lib/api';
import { EP } from '@/lib/endpoints';
import { extractCode } from '@/lib/code';
import { clearTransactionPin, getSessionGeneration, saveTransactionPin } from '@/lib/secureStore';
import { isBiometricTxnEnabled } from '@/lib/biometrics';
import AuthGuard from '@/components/AuthGuard';
import { usePinScreenProtection } from '@/lib/screenCapture';
import ZIcon from '@/components/design/ZIcon';
import { notify } from '@/components/design/Notify';
import { Screen, Header, Field, Btn } from '@/components/design/ui';
import { useTheme, font } from '@/lib/theme';
import { TRANSACTION_PIN_LENGTH } from '@/lib/transactionPin';

const CODE_LENGTH = 6;

// A code the server has thrown away: the customer has to ask for a new one.
const DEAD_CODE = new Set(['pin_reset_code_expired', 'pin_reset_code_exhausted', 'pin_reset_code_required']);

// Reset a forgotten transaction PIN for a signed-in user. Two steps:
//  1. we text a one-time code to the account's verified phone;
//  2. the customer enters that code, their account password and the new PIN.
// The password alone is not enough: a stolen password already buys a session,
// so the backend also wants the code, which only the phone's holder receives.
const ResetPin = () => {
  const { c } = useTheme();
  const [step, setStep] = useState<'request' | 'confirm'>('request');
  const [phoneHint, setPhoneHint] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [pin, setPin] = useState('');
  const [pin2, setPin2] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const screenGeneration = useRef(getSessionGeneration()).current;
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  usePinScreenProtection();

  const current = () => mounted.current && screenGeneration === getSessionGeneration();

  const requestCode = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      if (!current()) return;
      const response = await apiPost(EP.auth.pinResetStart, {});
      const result = await response.json();
      if (!current()) return;
      if (response.ok && result.success) {
        setPhoneHint(String(result.phone_hint || ''));
        setCode('');
        setStep('confirm');
      } else {
        notify('Could not send code', result.message || 'Please try again shortly.');
      }
    } catch {
      if (current()) notify('Error', 'Something went wrong. Please try again later.');
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const canSubmit = code.length === CODE_LENGTH
    && password.length > 0
    && pin.length === TRANSACTION_PIN_LENGTH
    && pin === pin2;

  const submit = async () => {
    if (!canSubmit || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      if (!current()) return;
      const response = await apiPost(EP.auth.setTransactionPin, { pin, password, reset_code: code });
      const result = await response.json();
      if (!current()) return;
      if (response.ok) {
        // Remove the old PIN even if the customer cancels the OS prompt for the
        // replacement. A successful server change must not leave a stale secret.
        const biometricPay = await isBiometricTxnEnabled();
        if (!current()) return;
        await clearTransactionPin();
        if (!current()) return;
        if (biometricPay) {
          try { await saveTransactionPin(pin); }
          catch { if (current()) notify('Biometric payments paused', 'Your PIN changed. Enable biometric payments again from Security when you are ready.'); }
        }
        if (!current()) return;
        notify('Done', 'Your transaction PIN has been changed.');
        router.back();
        return;
      }
      const message = result.message || 'Could not change your PIN';
      if (DEAD_CODE.has(result.code)) {
        // The code is spent: start again from "send code".
        setCode('');
        setStep('request');
        notify('Request a new code', message);
      } else if (result.code === 'pin_reset_code_invalid') {
        setCode('');
        setError(message);
      } else {
        setError(message);
      }
    } catch {
      if (current()) notify('Error', 'Something went wrong. Please try again later.');
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  if (step === 'request') {
    return (
      <Screen>
        <Header title="Reset transaction PIN" onBack={() => router.back()} />
        <Text style={{ fontSize: 14, color: c.ink3, marginTop: 2, marginBottom: 22, fontFamily: font.regular }}>
          For your security, we&apos;ll text a 6-digit code to the phone number on your account. You&apos;ll then enter the code, your account password and your new {TRANSACTION_PIN_LENGTH}-digit PIN.
        </Text>
        <Btn label={busy ? 'Sending…' : 'Send code'} onPress={requestCode} disabled={busy} />
      </Screen>
    );
  }

  return (
    <Screen>
      <Header title="Reset transaction PIN" onBack={() => router.back()} />
      <Text style={{ fontSize: 14, color: c.ink3, marginTop: 2, marginBottom: 22, fontFamily: font.regular }}>
        Enter the code we sent by SMS{phoneHint ? ` to ${phoneHint}` : ''}, your account password and a new {TRANSACTION_PIN_LENGTH}-digit transaction PIN.
      </Text>

      <View style={{ gap: 16 }}>
        <Field
          label="SMS code"
          value={code}
          onChangeText={(v) => setCode(extractCode(v, CODE_LENGTH))}
          editable={!busy}
          keyboardType="number-pad"
          autoComplete="sms-otp"
          textContentType="oneTimeCode"
          placeholder="6-digit code"
          prefix={<ZIcon name="lock" size={18} color={c.ink3} />}
        />
        <Field
          label="Account password"
          value={password}
          onChangeText={setPassword}
          secureTextEntry
          editable={!busy}
          autoComplete="current-password"
          textContentType="password"
          placeholder="Enter your password"
          prefix={<ZIcon name="lock" size={18} color={c.ink3} />}
        />
        <Field
          label="New PIN"
          value={pin}
          onChangeText={(v) => setPin(v.replace(/\D/g, '').slice(0, TRANSACTION_PIN_LENGTH))}
          secureTextEntry
          editable={!busy}
          keyboardType="number-pad"
          maxLength={TRANSACTION_PIN_LENGTH}
          placeholder={`${TRANSACTION_PIN_LENGTH}-digit PIN`}
          prefix={<ZIcon name="lock" size={18} color={c.ink3} />}
        />
        <Field
          label="Confirm new PIN"
          value={pin2}
          onChangeText={(v) => setPin2(v.replace(/\D/g, '').slice(0, TRANSACTION_PIN_LENGTH))}
          secureTextEntry
          editable={!busy}
          returnKeyType="done"
          onSubmitEditing={submit}
          keyboardType="number-pad"
          maxLength={TRANSACTION_PIN_LENGTH}
          placeholder="Re-enter PIN"
          prefix={<ZIcon name="lock" size={18} color={c.ink3} />}
        />
      </View>
      {pin2.length > 0 && pin !== pin2 && <Text accessibilityLiveRegion="polite" style={{ fontSize: 12.5, color: c.red, marginTop: 8, fontFamily: font.regular }}>PINs do not match.</Text>}
      {error ? <Text accessibilityRole="alert" accessibilityLiveRegion="polite" style={{ fontSize: 12.5, color: c.red, marginTop: 8, fontFamily: font.regular }}>{error}</Text> : null}

      <View style={{ marginTop: 26, gap: 12 }}>
        <Btn label={busy ? 'Saving…' : 'Change PIN'} onPress={submit} disabled={!canSubmit || busy} />
        <Btn label="Resend code" variant="ghost" onPress={requestCode} disabled={busy} />
      </View>
    </Screen>
  );
};

export default function GuardedResetPin() { return <AuthGuard fresh><ResetPin /></AuthGuard>; }

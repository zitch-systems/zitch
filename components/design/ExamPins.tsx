import React, { useEffect, useRef, useState } from 'react';
import { AppState, Text, View } from 'react-native';
import { Btn, Sheet } from '@/components/design/ui';
import { apiJson } from '@/lib/api';
import { EP } from '@/lib/endpoints';
import { getSessionGeneration } from '@/lib/secureStore';
import { useTheme, font } from '@/lib/theme';
import { txnState } from '@/lib/transactionStatus';

type PinResponse = {
  success?: boolean;
  _httpOk?: boolean;
  transaction?: {
    reference: string;
    direction: string;
    transaction_status: string;
    under_review: boolean;
    pins?: unknown;
  };
};

// Render outside ReceiptTicket so Save, Share and Copy reference never include codes.
export default function ExamPins({ reference, issued }: { reference: string; issued?: string[] }) {
  const { c } = useTheme();
  const session = useRef(getSessionGeneration()).current;
  const [open, setOpen] = useState(false);
  const [codes, setCodes] = useState<string[] | null>(null);
  const currentSession = session === getSessionGeneration();
  useEffect(() => {
    if (!open || !currentSession) return;
    let active = true;
    const subscription = AppState.addEventListener('change', (state) => {
      if (state !== 'active') setOpen(false);
    });
    if (!issued?.length) {
      apiJson<PinResponse>(EP.wallet.transactionStatus, { reference, include_exam_pins: true })
        .then((res) => {
          if (!active || session !== getSessionGeneration()) return;
          const txn = res?.transaction;
          const confirmed = res?.success === true && res._httpOk !== false && txn?.reference === reference
            && txn.direction === 'out' && txn.under_review === false && txnState(txn.transaction_status) === 'success';
          setCodes(confirmed && Array.isArray(txn.pins)
            ? txn.pins.filter((pin): pin is string => typeof pin === 'string' && !!pin.trim()) : []);
        })
        .catch(() => { if (active) setCodes([]); });
    }
    return () => { active = false; subscription.remove(); };
  }, [open, reference, issued, currentSession, session]);

  if (!currentSession) return null;
  const pins = issued?.length ? issued : codes;
  return (
    <View style={{ marginTop: 10 }}>
      <Btn label="View exam PINs" variant="outline" onPress={() => { setCodes(null); setOpen(true); }} />
      <Sheet protectScreen open={open} title="Your exam PINs" onClose={() => setOpen(false)}>
        <Text accessibilityLiveRegion="polite" style={{ color: c.ink3, fontFamily: font.regular, marginBottom: 14 }}>
          {!pins ? 'Retrieving your PINs…' : pins.length ? 'These codes are private and excluded from shared receipts.'
            : 'We couldn’t retrieve your PINs. Do not pay again. Retry from History or contact support with your reference.'}
        </Text>
        {pins?.map((code, index) => (
          <Text selectable key={index} style={{ color: c.ink1, fontFamily: font.bold, fontSize: 17, marginBottom: 14 }}>
            {code}
          </Text>
        ))}
        <Btn label="Close" onPress={() => setOpen(false)} />
      </Sheet>
    </View>
  );
}

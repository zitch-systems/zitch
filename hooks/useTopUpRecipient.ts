import { useState } from 'react';
import { purchasablePhoneNumber } from '@/lib/phone';
import { networkForPhone, useBillRecents } from '@/lib/recents';

export function useTopUpRecipient(walletPhone: unknown, initialPhone?: string) {
  const recents = useBillRecents();
  const own = purchasablePhoneNumber(walletPhone);
  // A cleared input stays empty even if the wallet finishes loading later.
  const [edited, setEdited] = useState<string | null>(() => purchasablePhoneNumber(initialPhone) || null);
  const phone = edited ?? own;
  const [picked, pickNetwork] = useState('');
  const [reviewed, setReviewed] = useState('');
  const suggestion = (number: string) => {
    const saved = recents.phones.find((item) => item.phone === number)?.network;
    return saved && /^[1-4]$/.test(saved) ? saved : networkForPhone(number);
  };
  const suggested = suggestion(phone);
  const net = picked || reviewed || suggested || '1';
  const changePhone = (raw: string) => {
    setReviewed('');
    setEdited(purchasablePhoneNumber(raw) || raw.replace(/\D/g, '').slice(0, 15));
  };
  // A background refresh of recent purchases must not alter a review or receipt.
  const lockRecipient = () => { setEdited(phone); setReviewed(net); };
  return { recents, own, ownNet: suggestion(own), phone, net, suggested, changePhone, pickNetwork, lockRecipient };
}

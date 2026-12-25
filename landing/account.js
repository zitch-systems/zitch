/* zitch.ng: the account both phones on the home page share.
 *
 * Pay in the chat and the app shows it, and the other way round: one account, one
 * balance, one daily limit. The people and the balance are made up. The account
 * and meter numbers fail their check digits, so they can't be anyone's, and the
 * phone number is Zitch's own. Nothing here leaves the page. chat.js and app.js use it, so load it before them
 * and after site.js.
 */
(function () {
  'use strict';

  const Z = window.Zitch;
  if (!Z) return;

  const PEOPLE = {
    ada: { name: 'ADA OBI', bank: 'GTBank', acct: '0142867395' },
    chinedu: { name: 'CHINEDU EZE', bank: 'Access Bank', acct: '1047382956' },
    kemi: { name: 'KEMI BALOGUN', bank: 'Zenith Bank', acct: '2186540397' },
    tunde: { name: 'TUNDE BELLO', bank: 'UBA', acct: '2093715846' }
  };
  const NETS = {
    1: { name: 'MTN', at: '0803 0806 0703 0706 0813 0816 0810 0814 0903 0906 0913 0916' },
    2: { name: 'GLO', at: '0805 0807 0705 0815 0811 0905 0915' },
    3: { name: 'Airtel', at: '0802 0808 0708 0812 0701 0902 0901 0904 0907 0912' },
    4: { name: '9mobile', at: '0809 0817 0818 0908 0909' }
  };
  const DISCOS = ['Ikeja Electric (IKEDC)', 'Eko Electric (EKEDC)', 'Abuja Electric (AEDC)', 'Kano Electric (KEDCO)', 'Port Harcourt Electric (PHED)', 'Jos Electric (JED)', 'Kaduna Electric (KAEDCO)', 'Enugu Electric (EEDC)', 'Ibadan Electric (IBEDC)', 'Aba Electric (APLE)', 'Benin Electric (BEDC)', 'Yola Electric (YEDC)'];

  // A Tier 1 account: ₦30,000 a day in all (the bank's rule), ₦20,000 of it on bills.
  const START = 342808.62, ONCE = 50000, DAY = 30000, BILLS = 20000;
  const whole = n => '₦' + Z.whole(Z.round2(n));
  const watchers = [];

  const account = {
    name: 'WILLIAM ADEYEMI', first: 'William', number: '8137025496', bank: 'Wema Bank', masked: '8137****96', phone: '09062831750',
    people: PEOPLE, nets: NETS, discos: DISCOS,
    meter: { number: '45082716394', name: 'WILLIAM ADEYEMI', address: '12 Unity Road, Ikeja' }, token: '4821 0937 5520 1846 7713',
    billFee: 100, // the bank's charge on every electricity and TV payment

    // balance, what has left it today (sent), how much of that was bills, and the payments so far, newest first:
    // { out, amount, what, kind, back: days ago, at: '09:41 AM' }
    reset() {
      account.balance = START;
      account.sent = account.bills = 0;
      account.past = [
        [true, 1000, 'Airtime - GLO', 'airtime', 1, '01:45 PM'], [true, 2000, 'Data - MTN 3GB', 'data', 1, '08:03 AM'],
        [false, 35000, 'Wallet funding', 'in', 2, '11:26 AM'], [true, 10100, 'Electricity - Ikeja', 'electricity', 4, '08:11 PM'],
        [true, 30000, 'Transfer to ADA OBI', 'transfer', 7, '04:47 PM']
      ].map(([out, amount, what, kind, back, at]) => ({ out, amount, what, kind, back, at }));
      tell();
    },
    // What a payment counts for against the limits: a bill with its fee, a transfer without.
    counts: p => (p.kind === 'transfer' ? p.amount : p.total),
    // Why a payment { kind, amount, total } cannot go through, or ''. The backend's checks, in its order and words.
    stop(p) {
      const bill = p.kind !== 'transfer', left = DAY - account.sent, amount = account.counts(p);
      if (amount > ONCE) return `This exceeds your Tier 1 limit of ${whole(bill ? BILLS : DAY)}. Upgrade your KYC to send more.`;
      if (amount > left) return `${left > 0 ? `This would pass your bank account's daily limit of ${whole(DAY)} — ${whole(left)} left today.` : `You've reached your bank account's daily limit of ${whole(DAY)}.`} Upgrade to Tier 2 to raise it.`;
      return bill && account.bills + amount > BILLS ? `This would pass your daily bill payment limit of ${whole(BILLS)} (${whole(BILLS - account.bills)} left today). Upgrade your KYC in the app to raise it.` : '';
    },
    // Take a payment { kind, amount, total, lines: [[amount, what], …] } off the balance and add its lines to the list.
    pay(p) {
      const kind = p.kind;
      account.balance = Z.round2(account.balance - p.total);
      account.sent += account.counts(p);
      if (kind !== 'transfer') account.bills += account.counts(p);
      p.lines.forEach(([amount, what]) => account.past.unshift({ out: true, amount, what, kind, back: 0, at: '09:41 AM', of: p }));
      tell();
    },
    // Take one payment back, as if it had not been made. The chat does this with the one it plays by itself.
    undo(p) {
      const left = account.past.filter(line => line.of !== p);
      if (!p || left.length === account.past.length) return;
      account.past = left;
      account.balance = Z.round2(account.balance + p.total);
      account.sent -= account.counts(p);
      if (p.kind !== 'transfer') account.bills -= account.counts(p);
      tell();
    },
    // Run this whenever the balance or the list changes.
    watch(fn) { watchers.push(fn); },

    netOf: n => Object.keys(NETS).find(k => NETS[k].at.includes(n.slice(0, 4))) || '1',
    ref: () => 'ZTCH' + Array.from({ length: 12 }, () => '0123456789ABCDEF'[Math.floor(Math.random() * 16)]).join(''),
    day: back => { const d = new Date(); d.setDate(d.getDate() - back); return d; }
  };
  function tell() { watchers.forEach(fn => fn(account)); }

  Z.account = account;
  account.reset();
})();

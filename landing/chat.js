/* zitch.ng: the WhatsApp chat on the home page.
 *
 * It plays one payment, then answers whatever a visitor taps or types.
 *
 * The wording is the real thing. Every reply, form, field and receipt here was
 * recorded from the bot (backend/whatsapp) and must keep matching it. The
 * people, numbers and balance are made up. Nothing typed here leaves the page,
 * and the PIN fills itself: this page never asks anyone for a real PIN.
 */
(function () {
  'use strict';

  const Z = window.Zitch;
  const phone = document.getElementById('chat');
  if (!Z || !phone) return;

  const { money, calm, round2 } = Z;
  const ART = 'assets/landing-v3/';
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => [...(r || document).querySelectorAll(s)];
  const inner = $('.phone-in', phone), screen = $('.screen', phone), thread = $('.wa-thread', phone);
  const head = $('.wa-head', phone), bar = $('.wa-bar', phone), box = bar.elements.message, sendBtn = $('.wa-send', phone);
  const control = $('[data-play]');

  /* ---- what the bot knows in this example ---- */
  const ME = 'WILLIAM ADEYEMI', MY_BANK = 'Wema Bank · 0123****89', MY_PHONE = '08030000000', START = 342808.62;
  const TOKEN = '4821 0937 5520 1846 7713';
  const PEOPLE = {
    ada: { name: 'ADA OBI', bank: 'GTBank', acct: '0123456789' },
    chinedu: { name: 'CHINEDU EZE', bank: 'Access Bank', acct: '0123456781' },
    kemi: { name: 'KEMI BALOGUN', bank: 'Zenith Bank', acct: '0123456772' },
    tunde: { name: 'TUNDE BELLO', bank: 'UBA', acct: '0123456763' }
  };
  const NETS = {
    1: { name: 'MTN', at: '0803 0806 0703 0706 0813 0816 0810 0814 0903 0906 0913 0916', plans: [['1.5GB', 1000], ['3GB', 1500], ['6GB', 2500], ['11GB', 4500], ['2GB', 1400], ['40GB', 11000]] },
    2: { name: 'GLO', at: '0805 0807 0705 0815 0811 0905 0915', plans: [['2GB', 1000], ['5.8GB', 2000]] },
    3: { name: 'Airtel', at: '0802 0808 0708 0812 0701 0902 0901 0904 0907 0912', plans: [['1.5GB', 1000], ['10GB', 4000]] },
    4: { name: '9mobile', at: '0809 0817 0818 0908 0909', plans: [['1GB', 1000], ['11GB', 5000]] }
  };
  const DISCOS = ['Ikeja Electric (IKEDC)', 'Eko Electric (EKEDC)', 'Abuja Electric (AEDC)', 'Kano Electric (KEDCO)', 'Port Harcourt Electric (PHED)', 'Jos Electric (JED)', 'Kaduna Electric (KAEDCO)', 'Enugu Electric (EEDC)', 'Ibadan Electric (IBEDC)', 'Aba Electric (APLE)', 'Benin Electric (BEDC)', 'Yola Electric (YEDC)'];
  const TV = {
    1: { name: 'GOtv', packs: [['GOtv Smallie', 1575], ['GOtv Jolli', 3950], ['GOtv Max', 5700]] },
    2: { name: 'DStv', packs: [['DStv Padi', 4400], ['DStv Yanga', 6000], ['DStv Compact', 19000]] },
    3: { name: 'StarTimes', packs: [['StarTimes Nova (Antenna)', 1900], ['StarTimes Nova (Dish)', 1900], ['StarTimes Basic (Antenna)', 4200], ['StarTimes Basic (Dish)', 4200]] }
  };
  const MENU = [
    ['💰', 'Check balance', 'Your Zitch balance'], ['💸', 'Send money', 'Opens the send form'], ['📱', 'Airtime / Data', 'Opens the airtime and data form'],
    ['💡', 'Pay a bill', 'Electricity and cable TV'], ['🎓', 'Exam PIN', 'WAEC, NECO, JAMB'], ['🏦', 'Add money', 'Your account number'],
    ['🧾', 'My account details', 'Name, account number and email'], ['✅', 'Verify my identity', 'Upgrade your tier'], ['📜', 'Transaction history', 'Your recent payments'],
    ['📷', 'Scan a QR code', 'Pay with a QR code'], ['⭐', 'My saved people', 'People you send to often']
  ];
  const HELP = '🌐 More information: https://zitch.ng\n📲 Get the Zitch app: https://zitch.ng/app\n💬 Chat with our customer support 24/7: https://wa.me/2349062831750';
  const UPGRADE = `Reply *8* to review your verification status. Contact Zitch Support for help with higher limits.\n\n${HELP}`;
  const MENU_TEXT = '💚 *Zitch* - what would you like to do?\n\n' + MENU.map((m, i) => `*${i + 1}.*  ${m[0]}  ${m[1]}`).join('\n') +
    '\n\nOr just type what you want - "send 5k to Ada", "2k airtime".\nReply "cancel" anytime.\n\n' + HELP;

  const MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(' ');
  const day = back => { const d = new Date(); d.setDate(d.getDate() - back); return d; };
  const short = d => `${String(d.getDate()).padStart(2, '0')} ${MONTHS[d.getMonth()]}`;
  const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const stamp = () => `${short(day(0))} ${day(0).getFullYear()}, 09:41`;
  const ref = () => 'ZTCH' + Array.from({ length: 12 }, () => '0123456789ABCDEF'[Math.floor(Math.random() * 16)]).join('');
  const mine = n => (n === MY_PHONE ? n + ' (you)' : n);
  const netOf = n => Object.keys(NETS).find(k => NETS[k].at.includes(n.slice(0, 4))) || '1';

  // A Tier 1 account: ₦30,000 a day in all (the bank's rule), ₦20,000 of it on bills.
  const TIER1 = 'This exceeds your Tier 1 limit of ₦30,000. Upgrade your KYC to send more.', DAY = 30000, BILLS = 20000;
  let balance, past, waiting, sent, bills;
  function reset() {
    balance = START;
    waiting = null;
    sent = bills = 0;
    past = [
      ['－', 1000, 'Airtime - GLO', short(day(1)) + ', 01:45 PM'], ['－', 2500, 'Data - MTN 6GB', short(day(1)) + ', 08:03 AM'],
      ['＋', 35000, 'Wallet funding', short(day(2)) + ', 11:26 AM'], ['－', 10000, 'Electricity - Ikeja', short(day(4)) + ', 08:11 PM'],
      ['－', 30000, 'Transfer to ADA OBI', short(day(7)) + ', 04:47 PM']
    ];
  }
  reset();

  /* ---- building blocks. Text always goes in as text, never as markup. ---- */
  const el = (tag, cls, ...kids) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    n.append(...kids.filter(k => k !== null && k !== undefined && k !== ''));
    return n;
  };
  const SVG = 'http://www.w3.org/2000/svg';
  const shape = (tag, at, ...kids) => {
    const n = document.createElementNS(SVG, tag);
    Object.keys(at || {}).forEach(k => n.setAttribute(k, at[k]));
    n.append(...kids);
    return n;
  };
  const icon = (id, cls) => shape('svg', cls ? { class: cls, 'aria-hidden': 'true' } : { 'aria-hidden': 'true' }, shape('use', { href: '#' + id }));
  const button = (cls, label, ...kids) => {
    const b = el('button', cls, ...kids);
    b.type = 'button';
    if (label) b.setAttribute('aria-label', label);
    return b;
  };
  // WhatsApp's own formatting: *bold*, _italic_, links.
  function rich(text, approve) {
    const out = document.createDocumentFragment();
    text.split(/(\*[^*\n]+\*|_[^_\n]+_|https:\/\/[^\s]+|\n)/).forEach(p => {
      if (!p) return;
      if (p === '\n') out.append(el('br'));
      else if (/^\*.+\*$/.test(p)) out.append(el('b', '', p.slice(1, -1)));
      else if (/^_.+_$/.test(p)) out.append(el('i', '', rich(p.slice(1, -1))));
      else if (!p.startsWith('https://')) out.append(p);
      else if (p.includes('/a/')) {
        const b = button('lnk', 'Approve with your fingerprint or Face ID', p);
        b.addEventListener('click', () => approve(b));
        out.append(b);
      } else {
        const a = el('a', 'lnk', p);
        a.href = p === 'https://zitch.ng' ? '#top' : p === 'https://zitch.ng/app' ? '#app' : p;
        out.append(a);
      }
    });
    return out;
  }

  /* ---- timing. One exchange runs at a time. A new one lets the last reply land first. ---- */
  const STOP = {};
  let now = { done: Promise.resolve() }, paused = false, seen = 0;
  const nap = ms => new Promise(r => setTimeout(r, ms));
  const held = () => paused || document.hidden || seen < (now.need || 0.2);

  async function wait(f, ms) {
    if (calm.matches) ms = Math.min(ms, 30);
    let last = performance.now();
    while (ms > 0 && !f.hurry) {
      await nap(Math.min(ms, 40));
      if (f.dead) throw STOP;
      const t = performance.now();
      if (!(f.film && held())) ms -= t - last;
      last = t;
    }
    if (f.dead) throw STOP;
  }
  function run(job, opt) {
    const before = now, f = Object.assign({ film: false, hurry: false, dead: false, over: false }, opt);
    const cut = f.fresh && before.film && !before.over;
    if (cut) before.dead = true; else before.hurry = true;
    now = f;
    f.done = before.done.then(async () => {
      if (cut) clear();
      try { await job(f); } catch (e) { if (e !== STOP) throw e; } finally { f.over = true; controls(); }
    });
    controls();
    return f.done;
  }

  /* ---- the thread ---- */
  function toEnd() { thread.scrollTo({ top: thread.scrollHeight, behavior: calm.matches ? 'auto' : 'smooth' }); }
  function put(node) {
    node.classList.add('new');
    thread.append(node);
    const all = $$('.msg, .wa-note.tip', thread);
    all.slice(0, Math.max(0, all.length - 40)).forEach(n => n.remove());
    toEnd();
    return node;
  }
  function clear() {
    if (sheet) sheet.close(true);
    $$('.msg, .wa-note.tip', thread).forEach(n => n.remove());
    $$('.zapp, .viewer, .finger', screen).forEach(n => n.remove());
    screen.classList.remove('on-dark');
    shut(false);
    box.value = '';
    typing();
    reset();
  }
  const clock = kids => el('span', 't', '9:41', kids);
  function outgoing(text) {
    const tick = icon('i-ticks', 'tk sent');
    const m = el('div', 'msg out', el('div', 'bub', text, clock(tick)));
    m.read = () => tick.setAttribute('class', 'tk');
    return m;
  }
  function incoming(m) {
    const b = el('div', 'bub' + (m.pic ? ' bub-pic' : m.doc ? ' bub-doc' : ''));
    if (m.pic) b.append(m.pic);
    if (m.doc) b.append(el('div', 'doc', el('span', 'doc-ic', 'PDF'), el('span', 'doc-n', el('span', '', m.doc), el('small', '', 'PDF'))));
    if (m.head) b.append(el('b', 'bub-h', m.head));
    b.append(el('span', m.doc ? 'rows' : '', rich(m.text, m.approve)));
    if (m.foot) b.append(el('span', 'bub-f', m.foot));
    b.append(clock());
    const node = el('div', 'msg in', b);
    node.buttons = (m.buttons || []).map(o => {
      const k = button('bub-btn', '', o.icon ? icon(o.icon) : null, o.label);
      k.addEventListener('click', () => o.tap(k));
      b.append(k);
      return k;
    });
    return node;
  }
  async function reply(f, m, ms) {
    const dots = put(el('div', 'msg in dots', el('div', 'bub', el('i'), el('i'), el('i'))));
    dots.setAttribute('aria-hidden', 'true');
    try { await wait(f, ms || 850); } finally { dots.remove(); }
    return put(incoming(typeof m === 'string' ? { text: m } : m));
  }
  const tip = text => put(el('p', 'wa-note tip', text));

  /* ---- receipts: the backend's own artwork, with this payment's details drawn in ----
     Positions are the real renderer's (backend/whatsapp/receipt.py), written out by scripts/build-landing-receipts.py. */
  const BIG = [553.5, 302.5, 86.5, 800, '#000', 'center'], WHEN = [553.5, 461.5, 28.5, 500, '#526863', 'center'];
  const row = y => [1001.5, y, 29.5, 700, '#000', 'right'], sub = y => [1001.5, y, 25.5, 500, '#526863', 'right'];
  const RECEIPT = {
    transfer: [1494, BIG, WHEN, row(583), sub(621), row(697), sub(735), row(811), row(887), row(963)],
    airtime: [1380, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849)],
    data: [1456, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849), row(925)],
    cable: [1456, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849), row(925)],
    electricity: [1682, BIG, WHEN, [135, 654.5, 40.5, 800, '#000', 'left'], row(733), sub(771), row(847), row(923), row(999), row(1075), row(1151)],
    postpaid: [1532, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849), row(925), row(1001)]
  };
  const art = {};
  function blank(kind) {
    if (!art[kind]) {
      art[kind] = new Promise((ok, no) => {
        const i = new Image();
        i.onload = () => ok(i);
        i.onerror = () => { delete art[kind]; no(new Error('receipt artwork did not load')); };
        i.src = `${ART}receipt-${kind}.webp`;
      });
      art[kind].catch(() => {});
    }
    return art[kind];
  }
  // Manrope has no naira sign, so it is an N with two bars, exactly as the real receipts draw it.
  function write(c, text, [x, y, size, weight, fill, align]) {
    c.font = `${weight} ${size}px "Zitch Receipt"`;
    c.fillStyle = fill;
    c.textBaseline = 'alphabetic';
    c.textAlign = 'left';
    const over = size * 0.05, n = c.measureText('N').width + over * 2, parts = text.split('₦');
    const width = parts.reduce((w, p) => w + c.measureText(p).width, 0) + n * (parts.length - 1);
    x -= align === 'center' ? width / 2 : align === 'right' ? width : 0;
    parts.forEach((p, i) => {
      if (i) {
        const cap = size * 0.72, stem = c.measureText('I');
        const half = Math.max(1, (stem.actualBoundingBoxRight + stem.actualBoundingBoxLeft) * 0.17);
        c.fillText('N', x + over, y);
        [0.355, 0.645].forEach(at => c.fillRect(x, y - cap * at - half, n, half * 2));
        x += n;
      }
      c.fillText(p, x, y);
      x += c.measureText(p).width;
    });
  }
  function draw(canvas, kind, values) {
    const [h, ...spots] = RECEIPT[kind];
    canvas.width = 1107;
    canvas.height = h;
    return Promise.all([blank(kind), document.fonts.load('700 30px "Zitch Receipt"'), document.fonts.load('800 80px "Zitch Receipt"')]).then(([img]) => {
      const c = canvas.getContext('2d');
      c.drawImage(img, 0, 0, 1107, h);
      spots.forEach((s, i) => write(c, values[i], s));
      canvas.dataset.ready = '1';
    }).catch(() => { canvas.dataset.ready = 'failed'; });
  }
  function picture(p) {
    const canvas = el('canvas');
    draw(canvas, p.kind, p.receipt);
    const b = button('pic', `${p.title} for ${money(p.amount)}, successful. Open the picture`, canvas);
    b.addEventListener('click', () => {
      yieldToVisitor();
      const big = el('canvas');
      draw(big, p.kind, p.receipt);
      view(big, b);
    });
    return b;
  }
  function view(node, from) {
    const x = button('', 'Close picture', icon('i-back'));
    const v = el('div', 'viewer', el('div', 'viewer-top', x, el('b', '', 'Zitch Banking')), el('div', 'pic', node));
    v.setAttribute('role', 'dialog');
    v.setAttribute('aria-label', 'Receipt');
    v.tabIndex = -1;
    const close = () => { v.remove(); screen.classList.remove('on-dark'); shut(false); from.focus({ preventScroll: true }); };
    x.addEventListener('click', close);
    v.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });
    shut(true);
    screen.classList.add('on-dark');
    screen.append(v);
    x.focus({ preventScroll: true });
  }

  /* ---- payments ---- */
  function transfer(to, amount, note) {
    const free = /wema|alat/i.test(to.bank), fee = free ? 0 : Z.fee(amount).total, total = round2(amount + fee);
    return {
      kind: 'transfer', title: 'Transfer receipt', leave: 'transfer', amount, total,
      text: `Send ${money(amount)} to\n${to.name}\n${to.bank} ${to.acct}${fee ? `\nBank fee ${money(fee)}` : ''}`,
      who: `To: ${to.name}`, details: `Account: ${to.bank} · ${to.acct}\n${fee ? `Bank fee: ${money(fee)}\n` : ''}Total: ${money(total)}`, note, cta: 'Send',
      result: `${money(amount)} sent to ${to.name}. Receipt sent to your chat.`,
      caption: `*Transfer receipt*\n${money(amount)} to ${to.name}`,
      receipt: [money(amount), stamp(), to.name, `${to.bank} · ${to.acct}`, ME, MY_BANK, money(fee), money(total), ref()],
      lines: [['－', amount, `Transfer to ${to.name}`]].concat(fee ? [['－', fee, 'Transfer fee']] : [])
    };
  }
  function airtime(amount, to, net) {
    const n = NETS[net].name, what = `${money(amount)} ${n} airtime`;
    return {
      kind: 'airtime', title: 'Airtime receipt', leave: 'purchase', amount, total: amount, text: `${what}\n${mine(to)}`,
      who: `Airtime: ${n}`, details: `Phone: ${mine(to)}\nTotal (no fee): ${money(amount)}`, cta: 'Pay',
      result: `Airtime - ${n} successful. Receipt sent to your chat.`, caption: `*Airtime receipt*\n${what}`,
      after: `✅ *Airtime sent*\n\n${what} to ${to}`, receipt: [money(amount), stamp(), ME, MY_BANK, n, to, ref()], lines: [['－', amount, `Airtime - ${n}`]]
    };
  }
  function data(plan, to, net) {
    const n = NETS[net].name, size = `${plan[0]} · 30 days`;
    return {
      kind: 'data', title: 'Data receipt', leave: 'purchase', amount: plan[1], total: plan[1], text: `${size} (${n})\n${mine(to)}\n${money(plan[1])}`,
      who: `Plan: ${size}`, details: `Network: ${n}\nPhone: ${mine(to)}\nTotal (no fee): ${money(plan[1])}`, cta: 'Pay',
      result: `Data - ${n} ${plan[0]} successful. Receipt sent to your chat.`, caption: `*Data receipt*\n${size} (${n})`,
      after: `✅ *Data sent*\n\n${size} (${n}) to ${to} · ${money(plan[1])}`, receipt: [money(plan[1]), stamp(), ME, MY_BANK, n, size, to, ref()], lines: [['－', plan[1], `Data - ${n} ${plan[0]}`]]
    };
  }
  function electricity(amount, disco, meter, prepaid) {
    const long = disco.replace(/ \(.+\)$/, ''), brief = long.replace(/ Electric$/, ''), type = prepaid ? 'Prepaid' : 'Postpaid';
    const who = ['ADEYEMI WILLIAM', '12 Marina Road, Lagos'];
    return {
      kind: prepaid ? 'electricity' : 'postpaid', title: 'Electricity receipt', leave: 'purchase', amount, total: amount,
      who: `Biller: ${long} · ${type}`, details: `Meter: ${meter} · ${who[0]}\nAddress: ${who[1]}\nTotal (no fee): ${money(amount)}`, cta: 'Pay',
      result: `Electricity - ${brief} successful. Receipt sent to your chat.`, caption: `*Electricity receipt*\n${money(amount)} · ${long}`,
      after: `✅ *Electricity paid*\n\n${money(amount)} · ${long} · Meter ${meter}${prepaid ? `\n\n🔑 *Token:* ${TOKEN}` : ''}`,
      receipt: [money(amount), stamp()].concat(prepaid ? [TOKEN] : [], [ME, MY_BANK, brief, `${meter} (${type.toLowerCase()})`, who[0], who[1], ref()]), lines: [['－', amount, `Electricity - ${brief}`]]
    };
  }
  function cable(tv, pack, card) {
    return {
      kind: 'cable', title: 'Cable receipt', leave: 'purchase', amount: pack[1], total: pack[1],
      who: `Package: ${pack[0]}`, details: `Smartcard: ${card} · ADEYEMI WILLIAM\nTotal (no fee): ${money(pack[1])}`, cta: 'Pay',
      result: `Cable - ${pack[0]} successful. Receipt sent to your chat.`, caption: `*Cable receipt*\n${money(pack[1])} · ${pack[0]}`,
      after: `✅ *Subscription paid*\n\n${money(pack[1])} · ${pack[0]} · Smartcard ${card}`, receipt: [money(pack[1]), stamp(), ME, MY_BANK, tv, pack[0], card, ref()], lines: [['－', pack[1], `Cable - ${pack[0]}`]]
    };
  }
  const available = () => `Available balance ${money(balance)}`;
  const whole = n => '₦' + n.toLocaleString('en-NG');
  // Why this payment cannot go through, or ''. The same checks, in the same order and words, as the bot.
  function stop(p) {
    const bill = p.kind !== 'transfer', left = DAY - sent;
    if (p.amount > 50000) return TIER1;
    if (p.amount > left) return `${left > 0 ? `This would pass your bank account's daily limit of ${whole(DAY)} — ${whole(left)} left today.` : `You've reached your bank account's daily limit of ${whole(DAY)}.`} Upgrade to Tier 2 to raise it.`;
    if (bill && bills + p.amount > BILLS) return `This would pass your daily bill payment limit of ${whole(BILLS)} (${whole(BILLS - bills)} left today). Upgrade your KYC in the app to raise it.`;
    return p.total > balance ? `Insufficient balance. You have ${money(balance)} available.` : '';
  }

  function settle(p) {
    if (p.paid) return;
    p.paid = true;
    if (waiting === p) waiting = null;
    balance = round2(balance - p.total);
    sent += p.amount;
    if (p.kind !== 'transfer') bills += p.amount;
    past.unshift(...p.lines.map(l => [...l, short(day(0)) + ', 09:41 AM']).reverse());
    put(incoming({ pic: picture(p), text: p.caption }));
    if (p.after) put(incoming({ text: p.after }));
    put(incoming({ text: `💰 Your Zitch balance is now ${money(balance)}.` }));
  }
  // The confirm card. Resolves to the message, whose first button is "Use PIN".
  async function offer(f, p) {
    const no = stop(p);
    if (no) return reply(f, /limit/.test(no) ? `${no}\n\n${UPGRADE}` : no);
    waiting = p;
    const code = Array.from({ length: 6 }, () => 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'[Math.floor(Math.random() * 55)]).join('');
    blank(p.kind).catch(() => {});
    return reply(f, {
      head: 'Confirm payment', text: `${p.text}\n\n📲 *Approve with your fingerprint or Face ID*: https://zitch.ng/a/${code}`, foot: available(),
      approve: from => visitor(g => openApp(g, p, from)),
      buttons: [{ label: 'Use PIN', icon: 'i-form', tap: from => visitor(g => openSheet(g, pinForm(p), from)) }]
    }, 1100);
  }

  /* ---- the form that opens over the chat ---- */
  let sheet = null, ids = 0;
  // While a form is open, the chat behind it is out of reach, as on a phone.
  function shut(on) { [thread, head, bar].forEach(n => { n.inert = on; }); }

  const part = {
    logo: () => { const i = el('img', 'sheet-logo'); i.src = 'assets/landing-v2/ribbon-s.webp?v=coil'; i.alt = 'Zitch'; i.width = 87; i.height = 120; return i; },
    h: t => el('h3', '', t),
    cap: t => el('p', 'cap', t),
    txt: t => el('p', 'txt', t),
    learn: () => { const a = el('a', 'lnk cap', 'Learn more'); a.href = 'partnership.html'; return a; },
    text: o => {
      const i = el('input'), id = 'zf' + (++ids);
      i.type = 'text'; i.name = o.name; i.id = id; i.value = o.value || ''; i.maxLength = o.max || 40; i.autocomplete = 'off';
      if (o.digits) i.inputMode = 'numeric';
      const l = el('label', 'lab', o.label); l.htmlFor = id;
      const help = el('span', 'help', o.help || '');
      help.id = id + 'h'; i.setAttribute('aria-describedby', help.id);
      return el('div', 'f', l, i, help);
    },
    pick: o => {
      const s = el('select'), id = 'zf' + (++ids);
      s.name = o.name; s.id = id;
      o.options.forEach(([v, t]) => { const n = el('option', '', t); n.value = v; n.selected = v === o.value; s.append(n); });
      const l = el('label', 'lab', o.label); l.htmlFor = id;
      return el('div', 'f', l, s, o.help ? el('span', 'help', o.help) : null);
    },
    radio: o => {
      const g = el('div', 'opts', ...o.options.map(([v, t, d], i) => {
        const r = el('input'); r.type = 'radio'; r.name = o.name; r.value = v; r.checked = o.value ? v === o.value : i === 0;
        return el('label', 'opt', r, el('span', '', t), d ? el('small', '', d) : null, el('i'));
      }));
      g.setAttribute('role', 'radiogroup'); g.setAttribute('aria-label', o.label);
      return el('div', 'f', el('span', 'lab', o.label), g);
    },
    chips: o => {
      const g = el('div', 'chips', ...o.options.map(([v, t]) => { const r = el('input'); r.type = 'radio'; r.name = o.name; r.value = v; return el('label', '', r, t); }));
      g.setAttribute('role', 'radiogroup'); g.setAttribute('aria-label', o.label);
      return el('div', 'f', el('span', 'lab', o.label), g);
    },
    pin: () => {
      const d = el('div', 'pin', ...Array.from({ length: 6 }, () => el('i')));
      d.setAttribute('role', 'img'); d.setAttribute('aria-label', 'A six-digit PIN, filled in for this example');
      return el('div', 'f', el('span', 'lab', 'PIN'), d, el('span', 'help', 'Your 6-digit PIN. Filled in for this example.'));
    }
  };

  async function openSheet(f, def, from) {
    if (sheet) sheet.close(true);
    const veil = el('div', 'veil'), form = el('form', 'sheet');
    form.noValidate = true;
    form.tabIndex = -1;
    form.setAttribute('role', 'dialog');
    const title = el('b'), x = button('', 'Close the form', icon('i-close')), cta = el('button', 'cta');
    cta.type = 'submit';
    let body = el('div', 'sheet-body');
    form.append(el('div', 'sheet-top', x, title, icon('i-dots')), body, el('div', 'sheet-foot', cta, el('p', 'sheet-by', 'Managed by the business. Learn more')));
    const s = sheet = { cta, x, def: null, open: true };
    s.close = quick => {
      if (!s.open) return;
      s.open = false;
      if (sheet === s) sheet = null;
      shut(false);
      if (quick || calm.matches) { veil.remove(); form.remove(); } else {
        veil.classList.add('bye'); form.classList.add('bye');
        setTimeout(() => { veil.remove(); form.remove(); }, 280);
      }
      if (s.byVisitor && !quick) (from && from.isConnected ? from : thread).focus({ preventScroll: true });
      toEnd();
    };
    s.fail = text => {
      let e = $('.err', body);
      if (!e) { e = el('p', 'txt err'); e.setAttribute('role', 'alert'); const h = $('h3', body); if (h) h.after(e); else body.prepend(e); }
      e.textContent = text;
      body.scrollTop = 0;
    };
    s.show = async (g, d, swap) => {
      s.def = d;
      title.textContent = d.title;
      form.setAttribute('aria-label', d.title);
      const fresh = el('div', 'sheet-body' + (swap ? ' swap' : ''), part.logo(), ...d.parts.filter(Boolean).map(([k, v]) => part[k](v)));
      body.replaceWith(fresh);
      body = fresh;
      cta.textContent = d.cta;
      if (!g.film) { s.byVisitor = true; form.focus({ preventScroll: true }); }
      const dots = $$('.pin i', body);
      if (!dots.length) { cta.removeAttribute('aria-disabled'); return; }
      cta.setAttribute('aria-disabled', 'true');
      s.fill = () => { dots.forEach(i => i.classList.add('on')); cta.removeAttribute('aria-disabled'); };
      try {
        await wait(g, swap ? 420 : 640);
        for (const i of dots) { i.classList.add('on'); await wait(g, 105); }
      } finally { s.fill(); }
    };
    s.submit = async g => {
      if (!s.open || s.busy || cta.getAttribute('aria-disabled') === 'true') return;
      const d = s.def, v = Object.fromEntries(new FormData(form));
      let next = null;
      if (d.submit) {
        s.busy = true;
        cta.classList.add('busy');
        try { await wait(g, 620); } finally { s.busy = false; cta.classList.remove('busy'); }
        if (!s.open) return;
        next = d.submit(v, g);
      }
      if (typeof next === 'string') s.fail(next);
      else if (next && next.parts) await s.show(g, next, true);
      else { s.close(); if (typeof next === 'function') await next(g); }
    };
    form.addEventListener('submit', e => { e.preventDefault(); visitor(g => s.submit(g)); });
    x.addEventListener('click', () => { yieldToVisitor(); s.byVisitor = true; s.close(); });
    form.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); yieldToVisitor(); s.byVisitor = true; s.close(); } });
    // Picking a quick amount fills the box above it.
    form.addEventListener('change', e => { if (e.target.name === 'quick') { form.elements.amount.value = e.target.value; } });
    shut(true);
    screen.append(veil, form);
    await s.show(f, def);
    return s;
  }

  const result = (status, message) => ({ title: 'Request status', parts: [['h', status], ['txt', message], ['cap', 'Banking services by Wema Bank Plc, licensed by the CBN. Deposits insured by NDIC.'], ['learn']], cta: 'Done' });
  function pinForm(p) {
    if (p.paid) return result('✅ Successful', p.result);
    return {
      title: 'Confirm payment', cta: p.cta,
      parts: [['cap', available()], ['h', money(p.amount)], ['txt', p.who], ['txt', p.details], p.note ? ['txt', `Note: ${p.note}`] : null, ['pin']],
      submit: () => { const no = stop(p); if (no) return result('❌ Not completed', no); settle(p); return result('✅ Successful', p.result); }
    };
  }
  const digits = v => String(v || '').replace(/\D/g, '');
  const sendForm = () => ({
    title: 'Send money', cta: 'Continue',
    parts: [['h', 'Send money'], ['text', { name: 'account', label: 'Account number', help: '10 digits', value: '0123456789', digits: true, max: 10 }],
      ['text', { name: 'bank', label: 'Bank', help: 'Detected from the account or type to search', value: 'GTBank' }],
      ['text', { name: 'amount', label: 'Amount (₦)', help: available(), value: '5000', digits: true, max: 9 }], ['text', { name: 'note', label: 'Note', help: 'Shows on your receipt', max: 60 }]],
    submit: v => {
      const to = Object.values(PEOPLE).find(p => p.acct === digits(v.account)), n = Number(digits(v.amount));
      if (digits(v.account).length !== 10) return 'Enter the 10-digit account number.';
      if (!to) return 'This example only knows Ada’s account, 0123456789.';
      if (n < 50) return 'Minimum transfer is ₦50.';
      const p = transfer(to, n, v.note.trim());
      return stop(p) || pinForm(p);
    }
  });
  const airtimeForm = () => ({
    title: 'Airtime / Data', cta: 'Continue',
    parts: [['h', 'Airtime or data?'], ['radio', { name: 'kind', label: 'Choose one', options: [['airtime', 'Airtime'], ['data', 'Data']] }],
      ['text', { name: 'phone', label: 'Phone number', help: 'Change it to buy for someone else', value: MY_PHONE, digits: true, max: 14 }],
      ['pick', { name: 'net', label: 'Network', options: Object.keys(NETS).map(k => [k, NETS[k].name]), value: '1', help: 'Detected from the number' }],
      ['text', { name: 'amount', label: 'Enter amount (₦)', help: `${available()} · Minimum ₦50`, digits: true, max: 6 }],
      ['chips', { name: 'quick', label: 'Or pick one', options: [['500', '₦500'], ['1000', '₦1,000'], ['2000', '₦2,000'], ['5000', '₦5,000']] }],
      ['cap', 'For data, leave the amount blank - you\'ll choose a plan next.']],
    submit: v => {
      const to = phoneIn(v.phone), n = Number(digits(v.amount));
      if (!to) return 'Enter a Nigerian phone number, like 08030000000.';
      if (v.kind === 'data') return planForm(to, v.net);
      if (n < 50) return 'Enter an amount of ₦50 or more.';
      const p = airtime(n, to, v.net);
      return stop(p) || pinForm(p);
    }
  });
  const planForm = (to, net) => ({
    title: 'Choose a plan', cta: 'Continue',
    parts: [['h', `${NETS[net].name} data plans`], ['radio', { name: 'plan', label: 'Plan', options: NETS[net].plans.map((p, i) => [String(i), `${p[0]} · 30 days`, money(p[1])]) }]],
    submit: v => { const p = data(NETS[net].plans[Number(v.plan)], to, net); return stop(p) || pinForm(p); }
  });
  const billForm = () => ({
    title: 'Pay a bill', cta: 'Continue',
    parts: [['h', 'Which bill?'], ['radio', { name: 'bill', label: 'Choose the bill', options: [['electricity', 'Electricity', 'Prepaid or postpaid meter'], ['cable', 'Cable TV', 'DStv, GOtv, StarTimes']] }]],
    submit: v => (v.bill === 'cable' ? decoderForm() : meterForm())
  });
  const meterForm = () => ({
    title: 'Electricity', cta: 'Continue',
    parts: [['h', 'Your meter'], ['pick', { name: 'disco', label: 'Disco', options: DISCOS.map(d => [d, d]), value: DISCOS[0] }],
      ['radio', { name: 'type', label: 'Meter type', options: [['prepaid', 'Prepaid'], ['postpaid', 'Postpaid']] }],
      ['text', { name: 'meter', label: 'Meter number', help: '11–13 digits', value: '04123456789', digits: true, max: 13 }]],
    submit: v => {
      const m = digits(v.meter);
      if (m.length < 11) return 'Enter the 11–13 digit meter number.';
      if (m !== '04123456789') return 'This example only knows the meter 04123456789.';
      return {
        title: 'Electricity', cta: 'Continue',
        parts: [['txt', '✓ Meter verified · ADEYEMI WILLIAM'], ['txt', '12 Marina Road, Lagos'], ['h', 'How much?'], ['text', { name: 'amount', label: 'Amount (₦)', help: available(), value: '5000', digits: true, max: 6 }]],
        submit: a => {
          const n = Number(digits(a.amount));
          if (n < 1000) return 'Enter an amount of ₦1,000 or more.';
          const p = electricity(n, v.disco, m, v.type === 'prepaid');
          return stop(p) || pinForm(p);
        }
      };
    }
  });
  const decoderForm = () => ({
    title: 'Cable TV', cta: 'Continue',
    parts: [['h', 'Your decoder'], ['pick', { name: 'tv', label: 'Provider', options: Object.keys(TV).map(k => [k, TV[k].name]), value: '2' }],
      ['text', { name: 'card', label: 'Smartcard / IUC number', help: 'On your decoder or the back of the smartcard', value: '7012345678', digits: true, max: 12 }]],
    submit: v => {
      const c = digits(v.card), tv = TV[v.tv];
      if (c.length < 6) return 'Enter the number on your decoder.';
      if (c !== '7012345678') return 'This example only knows the smartcard 7012345678.';
      return {
        title: 'Cable TV', cta: 'Continue',
        parts: [['h', '✓ Smartcard verified · ADEYEMI WILLIAM'], ['txt', `${tv.name} · Smartcard ${c}`], ['cap', available()], ['radio', { name: 'pack', label: 'Package', options: tv.packs.map((p, i) => [String(i), p[0], money(p[1])]) }]],
        submit: a => { const p = cable(tv.name, tv.packs[Number(a.pack)], c); return stop(p) || pinForm(p); }
      };
    }
  });
  const menuForm = () => ({
    title: 'Menu', cta: 'Continue',
    parts: [['h', 'What would you like to do?'], ['radio', { name: 'item', label: 'Choose one', options: MENU.map((m, i) => [String(i + 1), `${m[0]} ${m[1]}`, m[2]]) }]],
    submit: v => ({
      1: () => result('💰 Your balance', `💰 Your Zitch balance is ${money(balance)}.`), 2: sendForm, 3: airtimeForm, 4: billForm,
      7: () => result('🧾 My account details', DETAILS.replace(/[*_]/g, ''))
    }[v.item] || (() => g => choose(g, v.item)))()
  });
  const DETAILS = `👤 William Adeyemi\n🔢 *0123456789*\n🏛️ Wema Bank\n📱 ${MY_PHONE}\n📧 william@example.com\n\n📌 _To keep this handy, press and hold this message and tap *Pin*._`;

  /* ---- approving in the Zitch app instead ---- */
  function faceId() {
    const line = { fill: 'none', stroke: 'currentColor', 'stroke-width': '3', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' };
    const d = el('div', 'faceid', shape('svg', { viewBox: '0 0 64 64', 'aria-hidden': 'true' },
      shape('path', Object.assign({ d: 'M4 18V12a8 8 0 0 1 8-8h6M46 4h6a8 8 0 0 1 8 8v6M60 46v6a8 8 0 0 1-8 8h-6M18 60h-6a8 8 0 0 1-8-8v-6' }, line)),
      shape('g', { class: 'face' }, shape('path', Object.assign({ d: 'M21 23v5M43 23v5M33 23v12h-3M22 42c5 5.500 15 5.500 20 0' }, line))),
      shape('path', Object.assign({ class: 'ok', d: 'm20 33 8.500 9L45 24' }, line))));
    d.setAttribute('role', 'img');
    d.setAttribute('aria-label', 'Checking your face');
    return d;
  }
  async function openApp(f, p, from) {
    if (p.paid) return openSheet(f, pinForm(p), from);
    const back = button('', 'Back to WhatsApp', icon('i-back'));
    const app = el('div', 'zapp', el('div', 'zapp-top', back, el('div', '', el('b', '', 'Approve payment'), el('small', '', 'Started in WhatsApp'))),
      el('div', 'zapp-card', p.text), el('p', 'zapp-note', 'Check the recipient and amount before approving. We’ll show the result here and send an update to your WhatsApp chat.'));
    app.setAttribute('role', 'dialog');
    app.setAttribute('aria-label', 'Approve payment in the Zitch app');
    app.tabIndex = -1;
    let open = true;
    const close = () => {
      if (!open) return;
      open = false;
      shut(false);
      app.classList.add('bye');
      setTimeout(() => app.remove(), calm.matches ? 0 : 300);
      if (from.isConnected) from.focus({ preventScroll: true });
      toEnd();
    };
    back.addEventListener('click', close);
    app.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });
    shut(true);
    screen.append(app);
    app.focus({ preventScroll: true });
    await wait(f, 900);
    if (!open) return;
    const face = faceId();
    app.append(face);
    await wait(f, 1250);
    face.classList.add('done');
    face.setAttribute('aria-label', 'Face recognised');
    await wait(f, 750);
    if (!open) return;
    const no = stop(p);
    if (!no) settle(p);
    const go = button('zapp-btn', '', icon('i-wa'), 'Back to WhatsApp');
    go.addEventListener('click', close);
    const tick = shape('svg', { class: 'big', viewBox: '0 0 24 24', 'aria-hidden': 'true' }, shape('path', { d: no ? 'm5 5 14 14M19 5 5 19' : 'm4 12.500 5.500 5.500L20 7', fill: 'none', stroke: 'currentColor', 'stroke-width': '3', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
    if (no) tick.style.background = '#c33';
    const end = el('div', 'zapp-end', tick, el('b', '', no ? 'Payment not completed' : 'Payment approved'), el('p', '', no || p.result), go);
    end.setAttribute('role', 'status');
    app.replaceChildren(end);
    go.focus({ preventScroll: true });
  }

  /* ---- understanding a message ---- */
  const PHONE = /(?:\+?234|0)([789][01]\d{8})(?!\d)/;
  function phoneIn(t) { const m = String(t).replace(/[\s-]/g, '').match(PHONE); return m ? '0' + m[1] : ''; }
  function amountIn(t) {
    const m = t.replace(/(?:\+?234|0)[789][01][\d\s-]{8,11}/g, ' ').replace(/\b\d{10}\b/g, ' ').match(/(\d[\d,]*(?:\.\d{1,2})?)\s*(k|m|thousand|million)?(?![a-z\d])/i);
    if (!m) return 0;
    return round2(Number(m[1].replace(/,/g, '')) * ({ k: 1e3, thousand: 1e3, m: 1e6, million: 1e6 }[(m[2] || '').toLowerCase()] || 1));
  }
  const formCard = (text, label, form) => ({ text, buttons: [{ label, icon: 'i-form', tap: from => visitor(g => openSheet(g, form(), from)) }] });
  const SUPPORT = '💬 *Zitch help & information*\n\n🌐 More information: https://zitch.ng\n📲 Get the Zitch app: https://zitch.ng/app\n💬 Chat with our customer support 24/7: https://wa.me/2348166938327\n\nOr just type your question here - reply "menu" for options.';
  const menuCard = () => ({ text: MENU_TEXT, buttons: [{ label: 'Menu', icon: 'i-list', tap: from => visitor(g => openSheet(g, menuForm(), from)) }] });
  const lost = f => reply(f, `Sorry, I didn't get that.\n\n${MENU_TEXT}`);
  const demoOnly = text => () => visitor(async () => { tip(text); });

  function choose(f, item) {
    switch (String(item)) {
      case '1': return reply(f, `💰 Your Zitch balance is ${money(balance)}.`, 600);
      case '2': return reply(f, formCard('💸 *Send money*\n\nTap *Send money* to use the secure form, or type it here - "send 5k to Ada" or "3k to opay 8166938327".', 'Send money', sendForm));
      case '3': return reply(f, formCard('📱 *Airtime / Data*\n\nTap *Buy airtime or data* to use the secure form, or type it here - "1k airtime" or "data for 08166938327".', 'Buy airtime or data', airtimeForm));
      case '4': return reply(f, formCard('💡 *Pay a bill*\n\nTap *Pay a bill* to use the secure form, or type *electricity* or *cable* to carry on here in the chat.', 'Pay a bill', billForm));
      case '5': return tip('This example leaves out exam PINs. Start a real chat to ask about them.');
      case '6': return reply(f, `🏦 *Add money to your wallet*\n\nTransfer to your dedicated Zitch account from any bank. Your wallet is credited automatically once the transfer arrives.\n\n🔢 *0123456789*\n🏛️ Wema Bank\n👤 ${ME}\n\nSend money to it whenever you're ready, then reply *1* to see your balance.`);
      case '7': return reply(f, `🧾 *My account details*\n\n${DETAILS}`);
      case '8': return reply(f, {
        text: '🪪 *Your verification*\n\n✅ Tier 1 · Phone number and BVN or NIN\n      _Verified · up to ₦30,000.00 a day_\n⬜ Tier 2 · BVN, NIN and face check\n      _Not started · up to ₦100,000.00 a day_\n⬜ Tier 3 · Address\n      _Not started · up to ₦5,000,000.00 a day_\n\n*Upgrade to Tier 2*\nEnter your BVN and NIN and take a quick selfie. Your bank checks them together.',
        buttons: [{ label: 'Upgrade to Tier 2', tap: demoOnly('This example stops here. Start a real chat to verify your account.') }, { label: 'Later', tap: demoOnly('You can come back to this at any time by replying 8.') }]
      });
      case '9': return reply(f, {
        doc: `Zitch-Statement-${iso(day(30))}_${iso(day(0))}.pdf`,
        text: `🧾 *Your last ${Math.min(8, past.length)} transactions*\n\n${past.slice(0, 8).map(l => `✅ ${l[0]}${money(l[1])}  ·  ${l[2]}\n     _${l[3]}_`).join('\n')}\n\nBalance: ${money(balance)}`
      }, 1100);
      case '10': return reply(f, {
        text: '📷 *Scan a payment code*\n\nTap below to open your camera and point it at any bank\'s QR code. I\'ll read the account and amount off it.\n\n*Or just take a photo of the code here in the chat* and send it - I\'ll read that too.\n\n_The link works for 15 minutes._',
        foot: 'Zitch secure scanner', buttons: [{ label: 'Open camera', icon: 'i-cam', tap: demoOnly('In a real chat, this opens your phone’s camera.') }]
      });
      case '11': return reply(f, `⭐ *My saved people*\n\n${Object.values(PEOPLE).map((p, i) => `${i + 1}. *${p.name}* - ${p.bank} ${p.acct}`).join('\n')}\n\nReply with a number to rename or remove someone, or just say "send 5k to ada obi".`);
      default: return lost(f);
    }
  }

  async function answer(f, raw) {
    const mineMsg = put(outgoing(raw));
    await wait(f, 420);
    mineMsg.read();
    const low = raw.toLowerCase().replace(/\s+/g, ' ').trim(), n = amountIn(low), to = phoneIn(low);
    if (/^\d{4,6}$/.test(low) && !(Number(low) >= 1 && Number(low) <= 11)) {
      return reply(f, '⚠️ That looks like a *PIN or code*, and nothing here was waiting for one.\n\nWe never ask for your PIN in this chat - please delete that message (press and hold -> Delete -> *Delete for everyone*).\n\n💡 Tip: turn on *disappearing messages* for this chat (tap our name -> Disappearing messages -> 24 hours) so anything sent here expires on its own.\n\nReply "menu" for options.');
    }
    if (/^(cancel|stop)\b/.test(low)) { waiting = null; return reply(f, 'Okay, cancelled. Reply "menu" for options.', 600); }
    if (/^(thanks|thank you|thank u|ok|okay|nice|great)\b/.test(low)) return reply(f, '👍 Reply "menu" whenever you need anything.', 600);
    if (/^help\b|\b(support|customer care|human|agent)\b/.test(low)) return reply(f, SUPPORT);
    if (/^(hi+|hello|hey+|menu|start|good (morning|afternoon|evening))\b/.test(low)) return reply(f, menuCard());

    const isSend = /\b(send|transfer|pay)\b/.test(low), isAir = /airtime|recharge/.test(low), isData = /\bdata\b/.test(low);
    const isLight = /electric|\blight\b|nepa|meter|prepaid|postpaid/.test(low), isTv = /cable|ds ?tv|go ?tv|startimes|\btv\b/.test(low), isBill = /\bbills?\b/.test(low);
    const item = /^(\d|10|11)$/.test(low) && low !== '0' ? low : '';
    const starts = isAir || isData || isLight || isTv || isBill || (isSend && (n || /money$/.test(low))) || /^[234]$/.test(item);
    if (waiting && starts) { await reply(f, `Okay - leaving that ${waiting.leave}.`, 500); waiting = null; }

    if (item) return choose(f, item);
    if (/balance|how much do i have/.test(low)) return choose(f, 1);
    if (/history|transactions?|statement/.test(low)) return choose(f, 9);
    if (/^(add money|add cash|fund|top ?up|deposit)\b/.test(low) && !isAir) return choose(f, 6);
    if (/saved people|beneficiar|my people/.test(low)) return choose(f, 11);
    if (/account (details|number)|my account/.test(low)) return choose(f, 7);
    if (/verif|\btier\b|\bkyc\b|\blimits?\b/.test(low)) return choose(f, 8);
    if (/\bscan\b|qr/.test(low)) return choose(f, 10);
    if (/\bexam|waec|neco|jamb/.test(low)) return choose(f, 5);
    if (isData) {
      const num = to || MY_PHONE, net = netOf(num);
      return reply(f, { text: `${NETS[net].name} · ${num}\nWhich plan?`, buttons: [{ label: 'Choose a plan', icon: 'i-list', tap: from => visitor(g => openSheet(g, planForm(num, net), from)) }] });
    }
    if (isAir) {
      if (!n) return choose(f, 3);
      if (n < 50) return reply(f, 'Minimum airtime is ₦50.');
      return offer(f, airtime(n, to || MY_PHONE, netOf(to || MY_PHONE)));
    }
    if (isLight || isTv || isBill) return choose(f, 4);
    if (isSend || /\bto [a-z]/.test(low)) {
      const who = Object.keys(PEOPLE).find(k => PEOPLE[k].name.toLowerCase().split(' ').some(w => low.split(/[^a-z\d]+/).includes(w)) || low.includes(PEOPLE[k].acct));
      if (!n && !who) return choose(f, 2);
      if (!who) { tip('This example knows four people: Ada, Chinedu, Kemi and Tunde.'); return null; }
      if (!n) return choose(f, 2);
      if (n < 50) return reply(f, 'Minimum transfer is ₦50.');
      return offer(f, transfer(PEOPLE[who], n));
    }
    return lost(f);
  }

  /* ---- playing by itself ---- */
  async function tapAt(f, node) {
    if (f.hurry) throw STOP;
    const a = node.getBoundingClientRect(), b = screen.getBoundingClientRect(), dot = el('span', 'finger');
    dot.style.left = `${a.left - b.left + a.width / 2}px`;
    dot.style.top = `${a.top - b.top + a.height / 2}px`;
    screen.append(dot);
    try { await wait(f, 400); } finally { setTimeout(() => dot.remove(), 260); }
    if (f.hurry) throw STOP;
  }
  async function film(f) {
    clear();
    await wait(f, 900);
    for (const c of 'send 5k to Ada') { box.value += c; typing(); await wait(f, 62); }
    await wait(f, 350);
    await tapAt(f, sendBtn);
    box.value = '';
    typing();
    const said = put(outgoing('send 5k to Ada')), p = transfer(PEOPLE.ada, 5000);
    await wait(f, 520);
    said.read();
    const card = await offer(f, p);
    // The first message shows as soon as the phone peeks into view. The form waits until most of it is on screen.
    f.need = 0.5;
    await wait(f, 1900);
    await tapAt(f, card.buttons[0]);
    const s = await openSheet(f, pinForm(p), card.buttons[0]);
    await wait(f, 700);
    await tapAt(f, s.cta);
    await s.submit(f);
    await wait(f, 1700);
    await tapAt(f, s.cta);
    await s.submit(f);
    toEnd();
  }
  // Someone touched the phone while it was playing: finish what is on screen and hand it over.
  function yieldToVisitor() {
    if (!now.film || now.over) return;
    paused = false;
    now.hurry = true;
    if (sheet && sheet.fill) sheet.fill();
    controls();
  }
  function visitor(job) {
    thread.setAttribute('aria-live', 'polite');
    yieldToVisitor();
    return run(job);
  }
  function say(text) {
    thread.setAttribute('aria-live', 'polite');
    paused = false;
    if (sheet) sheet.close(true);
    $$('.zapp, .viewer', screen).forEach(n => n.remove());
    screen.classList.remove('on-dark');
    shut(false);
    return run(f => answer(f, text), { fresh: true });
  }

  /* ---- controls ---- */
  function controls() {
    phone.classList.toggle('held', !!now.film && !now.over && held());
    if (!control) return;
    const on = !!now.film && !now.over && !now.hurry;
    const [text, i] = on ? (paused ? ['Play', 'i-play'] : ['Pause', 'i-pause']) : ['Play again', 'i-again'];
    if (control.lastElementChild.textContent !== text) {
      control.lastElementChild.textContent = text;
      $('use', control).setAttribute('href', '#' + i);
    }
  }
  function play() {
    paused = false;
    if (sheet) sheet.close(true);
    return run(film, { film: true, fresh: true });
  }
  function typing() { bar.classList.toggle('typing', !!box.value.trim()); }

  box.addEventListener('input', typing);
  box.addEventListener('focus', () => { yieldToVisitor(); if (box.value) box.select(); });
  bar.addEventListener('submit', e => {
    e.preventDefault();
    const text = box.value.trim();
    if (!text) return;
    box.value = '';
    typing();
    say(text);
  });
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-say]');
    if (b) {
      b.classList.add('read');
      show();
      say(b.dataset.say);
      return;
    }
    if (e.target.closest('[data-film]')) { show(); if (calm.matches) say('send 5k to Ada'); else play(); }
  });
  // On a small screen the phone is above the list of messages, so bring it back into view.
  function show() {
    const r = phone.getBoundingClientRect();
    if (r.top < 40 || r.bottom > window.innerHeight + 40) phone.scrollIntoView({ block: 'center', behavior: calm.matches ? 'auto' : 'smooth' });
  }
  if (control) {
    control.addEventListener('click', () => {
      if (now.film && !now.over && !now.hurry) { paused = !paused; controls(); } else play();
    });
  }
  document.addEventListener('visibilitychange', controls);

  // Text boxes are 16px on touch screens (smaller ones make the page zoom) and scaled down to fit.
  if ('ResizeObserver' in window) new ResizeObserver(() => { phone.style.setProperty('--k', String(parseFloat(getComputedStyle(inner).fontSize) / 16)); }).observe(phone);

  /* ---- begin ---- */
  thread.classList.add('live');
  const still = $('.bub-pic', thread);
  if (calm.matches) {
    // No movement: keep the finished conversation that is already in the page, and make it work.
    const p = transfer(PEOPLE.ada, 5000);
    clear();
    put(outgoing('send 5k to Ada')).read();
    waiting = p;
    put(incoming({ head: 'Confirm payment', text: `${p.text}\n\n📲 *Approve with your fingerprint or Face ID*: https://zitch.ng/a/gLRAaz`, foot: available(), approve: from => visitor(g => openApp(g, p, from)), buttons: [{ label: 'Use PIN', icon: 'i-form', tap: from => visitor(g => openSheet(g, pinForm(p), from)) }] }));
    settle(p);
  } else if (still) {
    clear();
    if (control) control.hidden = false;
    let first = true;
    const look = new IntersectionObserver(list => {
      seen = list[list.length - 1].intersectionRatio;
      if (first && seen >= 0.2) { first = false; if (!now.film && !now.fresh) play(); }
      controls();
    }, { threshold: [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1] });
    look.observe(phone);
  }
})();

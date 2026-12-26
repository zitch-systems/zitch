/* zitch.ng: the WhatsApp chat on the home page.
 *
 * It plays one payment, then answers whatever a visitor taps or types.
 *
 * The wording is the real thing. Every reply, form, field and receipt here was
 * recorded from the bot (backend/whatsapp) and must keep matching it. The screen
 * is WhatsApp on Android, drawn to sizes measured on a real phone (home.css).
 * The people, numbers and balance are made up and live in account.js, which the
 * app on this page shares. The plans and prices are the bank's own (see
 * README.md). Nothing typed here leaves the page, and the PIN fills itself: this
 * page never asks anyone for a real PIN.
 */
(function () {
  'use strict';

  const Z = window.Zitch, account = Z && Z.account;
  const phone = document.getElementById('chat');
  if (!account || !phone) return;

  const { money, calm, round2 } = Z;
  const ART = 'assets/landing-v6/';
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => [...(r || document).querySelectorAll(s)];
  const screen = $('.screen', phone), thread = $('.wa-thread', phone);
  const head = $('.wa-head', phone), bar = $('.wa-bar', phone), box = bar.elements.message, sendBtn = $('.wa-send', phone);
  const control = $('[data-play]');
  const mouse = window.matchMedia('(hover: hover) and (pointer: fine)');

  /* ---- what the bot knows here ---- */
  const { people: PEOPLE, nets: NETS, discos: DISCOS, meter: METER, token: TOKEN, billFee: BILL_FEE, netOf, ref, day } = account;
  const ME = account.name, MY_BANK = `${account.bank} · ${account.masked}`, MY_PHONE = account.phone, CARD = '7038452916';
  // The bank's data packages on 23 December 2026, in the bot's order: name|days|price, then where the receipt breaks a long name.
  // To update them: manage.py landing_data_plans (see README.md).
  const PLANS = {
    1: '1GB|30|1000;2GB + 2mins + 2GB Night Streaming + 200MB YTMusic|30|1500|35;2.7GB + 2mins + 2GB Night Streaming + 200MB YTMusic|30|2000|37;3GB|30|2000;3.5GB + 5mins + 2GB Night Streaming + 200MB YTMusic|30|2500|37;6.75GB|30|3000;7GB + 2GB All Night Streaming|30|3500;10GB + 10Mins + 2GB All Night Streaming + 200MB YT Music|30|4500|41;14.5GB|30|5000;36GB|30|11000;65GB|30|16000;75GB|30|18000;150GB + 2GB a day upon exhausting main bundle|30|30000|38;165GB|30|35000;200GB + 5GB YT/MSTeams/Zoom|30|37500;260GB + 2GB a day upon exhausting main bundle|30|45000|38;500MB + 1GB YT Night + 100MB YT Music|7|500|41;500MB|7|500;1.5GB + 1GB YT Night + 100MB YT Music|7|1000|41;3.5GB|7|1500;5GB|7|2000;11GB|7|3500;110MB|1|100;1GB|1|500;2.5GB|1|750;2.5GB|2|900;3.2GB|2|1000;3.5GB|1|1000;7GB|2|1800;150GB|60|40000;480GB|90|90000;1.5TB|365|225000',
    2: '5GB (2GB + 3GB Night)|30|1500;6.15GB (3.15GB + 3GB Night)|30|2000;7.25GB (4.25GB + 3GB Night)|30|2500;10GB (8GB + 2GB Night)|30|3000;12.5GB (10.5GB + 2GB Night)|30|4000;16GB (13.5GB + 2.5GB Night)|30|5000;28GB (26GB + 2GB Night)|30|8000;38GB (36GB + 2GB Night)|30|10000;64GB (62GB + 2GB Night)|30|15000;107GB (105GB + 2GB Night)|30|20000;165GB (Mega Plan)|30|30000;220GB (Mega Plan)|30|40000;1.5GB (500MB + 1GB Night)|7|500;1.1GB|14|750;105MB (100MB + 5MB Night)|1|100;200MB|1|100;235MB (210MB + 25MB Night)|2|200;475GB (Mega Plan)|90|75000',
    3: '3GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|30|2000|36;4GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|30|2500|36;10GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|30|4000|37;13GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|30|5000|37;35GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|30|10000|37;60GB + 2GB YT Night + 200MB (IG & Tiktok)|30|15000|41;100GB + 2GB YT Night + 200MB (IG & Tiktok)|30|20000|34;160GB|30|30000;210GB|30|40000;500MB|7|500;75MB|1|75;100MB|1|100;5GB + 2GB YT Night + 200MB (YT, IG & Tiktok)|2|1500|36;350GB|120|60000;650GB|365|100000',
    4: '2GB|30|1000;2.3GB|30|1200;4.5GB|30|2000;5.2GB|30|2500;6.2GB|30|3000;8.4GB|30|4000;11.4GB|30|5000;650MB + 100MB Socials|7|500;3.4GB (Special)|7|1500;40MB|1|50;83MB + 50MB|1|100;150MB + 100MB Night data|1|150;250MB|1|200'
  };
  const inMb = s => { const m = s.match(/([\d.]+)\s*([mgt])b\b/i); return m ? parseFloat(m[1]) * { m: 1, g: 1e3, t: 1e6 }[m[2].toLowerCase()] : 0; };
  const plansOf = net => PLANS[net].split(';').map(row => {
    const [name, days, price, cut] = row.split('|'), size = name.split(/ \+ | \(/)[0], rest = name.slice(size.length).trim();
    const lasts = `${days} day${days === '1' ? '' : 's'}`, more = rest.startsWith('+') ? `plus ${rest.slice(1).trim()}` : rest.replace(/[()]/g, '');
    return { name, days: Number(days), price: Number(price), cut: Number(cut) || 0, mb: inMb(size), full: `${name} · ${lasts}`, title: `${size} · ${lasts}`, line: money(Number(price)) + (more ? ` · ${more}` : '') };
  });
  // The few a list has room for: half of them for 30 days, then weekly and daily ones, the cheapest first and one for each price.
  function shortList(plans, room) {
    if (plans.length <= room) return plans;
    const groups = [[], [], [], []], share = [room / 2, room / 4, room / 4, 0];
    plans.forEach(p => {
      const g = groups[p.days > 31 ? 3 : p.days > 14 ? 0 : p.days > 3 ? 1 : 2], i = g.findIndex(o => o.price === p.price);
      if (i < 0) g.push(p); else if (p.mb > g[i].mb) g[i] = p;
    });
    const chosen = groups.flatMap((g, i) => g.slice(0, share[i])).concat(groups.flatMap((g, i) => g.slice(share[i]))).slice(0, room);
    return plans.filter(p => chosen.includes(p));
  }
  const TV = {
    1: { name: 'GOtv', packs: [['GOtv Easy', 4000], ['GOtv Starter', 6000], ['GOtv Select', 11000], ['GOtv Sports', 21000]] },
    2: { name: 'DStv', packs: [['DStv Starter', 6000], ['DStv Select', 11000], ['DStv Sports', 21000], ['DStv Premium', 44500]] },
    3: { name: 'StarTimes', packs: [['StarTimes Nova (Antenna)', 1900], ['StarTimes Nova (Dish)', 1900], ['StarTimes Basic (Antenna)', 3700], ['StarTimes Basic (Dish)', 5100], ['StarTimes Classic (Antenna)', 5500], ['StarTimes Classic (Dish)', 6800], ['StarTimes Super (Antenna)', 8800], ['StarTimes Super (Dish)', 9000]] }
  };
  const MENU = [
    ['💰', 'Check balance', 'Your Zitch balance'], ['💸', 'Send money', 'Opens the send form'], ['📱', 'Airtime / Data', 'Opens the airtime and data form'],
    ['💡', 'Pay a bill', 'Electricity and cable TV'], ['🎓', 'Exam PIN', 'WAEC, NECO, JAMB'], ['🏦', 'Add money', 'Your account number'],
    ['🧾', 'My account details', 'Name, account number and email'], ['✅', 'Verify my identity', 'Upgrade your tier'], ['📜', 'Transaction history', 'Your recent payments'],
    ['📷', 'Scan a QR code', 'Pay with a QR code'], ['⭐', 'My saved people', 'People you send to often'],
    ['🔐', 'Reset PIN', 'Forgot your PIN? Choose a new one']
  ];
  const HELP = '🌐 More information: https://zitch.ng\n💬 Chat with our customer support 24/7: https://wa.me/2349062831750';
  const UPGRADE = `Reply *8* to review your verification status. Contact Zitch Support for help with higher limits.\n\n${HELP}`;
  const MENU_TEXT = '💚 *Zitch* - what would you like to do?\n\n' + MENU.map((m, i) => `*${i + 1}.*  ${m[0]}  ${m[1]}`).join('\n') +
    '\n\nOr just type what you want - "send 5k to Ada", "2k airtime".\nReply "cancel" anytime.\n\n' + HELP;

  const MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(' ');
  const short = d => `${String(d.getDate()).padStart(2, '0')} ${MONTHS[d.getMonth()]}`;
  const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const stamp = () => `${short(day(0))} ${day(0).getFullYear()}, 09:41`;
  const mine = n => (n === MY_PHONE ? n + ' (you)' : n);
  // What is still open: a payment on its card, a list of data plans to choose from, or the card of a form with what was answered so far.
  let waiting = null, picking = null, asked = null;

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
  // WhatsApp draws emoji itself, so they look the same on every phone. These are the cells of emoji.webp, in order.
  const EMOJI = ['💰', '✅', '⚠️', '💸', '📱', '💡', '🎓', '🏦', '🧾', '📜', '📷', '⭐', '🌐', '📲', '💬', '💚', '🔑', '❌', '👤', '🔢', '🏛️', '📧', '📌', '🪪', '⬜', '👍', '🔐'];
  const MARKS = new RegExp(`(${EMOJI.join('|')})|(^|[^\\d,.₦*])(\\d{10,11})(?![\\d*])`, 'gu');
  // Text with its emoji drawn. In a chat, phone and account numbers are underlined too.
  function words(text, inChat) {
    const out = document.createDocumentFragment();
    let at = 0;
    text.replace(MARKS, (all, emoji, before, number, i) => {
      if (!emoji && !inChat) return '';
      out.append(text.slice(at, i) + (before || ''), el('span', emoji ? 'em' : 'num', emoji || number));
      if (emoji) out.lastChild.style.setProperty('--i', EMOJI.indexOf(emoji));
      at = i + all.length;
      return '';
    });
    out.append(text.slice(at));
    return out;
  }
  // WhatsApp's own formatting: *bold*, _italic_, links. In a quote, numbers are left as they are.
  const LINKS = new Map([['https://zitch.ng', '#top'], ['https://wa.me/2349062831750', 'https://wa.me/2349062831750']]); // the bot's own, and where they go from here
  function rich(text, quoted) {
    const out = document.createDocumentFragment();
    text.split(/(\*[^*\n]+\*|_[^_\n]+_|https:\/\/[^\s]+|\n)/).forEach(p => {
      if (!p) return;
      if (p === '\n') out.append(el('br'));
      else if (/^\*.+\*$/.test(p)) out.append(el('b', '', words(p.slice(1, -1), !quoted)));
      else if (/^_.+_$/.test(p)) out.append(el('i', '', rich(p.slice(1, -1), quoted)));
      else if (!LINKS.has(p)) out.append(words(p, !quoted));
      else {
        const a = el('a', 'lnk', p);
        a.href = LINKS.get(p);
        out.append(a);
      }
    });
    return out;
  }

  /* ---- timing. One exchange runs at a time. A new one lets the last reply land first. ---- */
  const STOP = {};
  let now = { done: Promise.resolve() }, paused = false, seen = 0, filmed; // the payment the film makes
  const nap = ms => new Promise(r => setTimeout(r, ms));
  // The film stands still while nobody can see it: paused, scrolled away, or behind one of the videos.
  const held = () => paused || document.hidden || seen < (now.need || 0.2) || !!document.querySelector('.vid[open]');

  async function wait(f, ms) {
    if (calm.matches) ms = Math.min(ms, 30);
    let last = performance.now();
    while (ms > 0 && !f.hurry) {
      await nap(f.film && held() ? 250 : Math.min(ms, 40));
      if (f.dead) throw STOP;
      const t = performance.now();
      if (!(f.film && held())) ms -= t - last;
      last = t;
    }
    if (f.dead) throw STOP;
  }
  function run(job, opt) {
    const before = now, f = Object.assign({ film: false, hurry: false, dead: false, over: false }, opt);
    const cut = f.fresh && before.film && (!before.over || before.halfway);
    if (cut) before.dead = true; else before.hurry = true;
    now = f;
    f.done = before.done.catch(() => {}).then(async () => { // an error in one answer must not silence all the next ones
      if (cut) { clear(); account.undo(filmed); } // its own payment only: the app phone may have made others
      try { await job(f); } catch (e) { if (e !== STOP) throw e; f.halfway = true; } finally { f.over = true; controls(); }
    });
    controls();
    return f.done;
  }

  /* ---- the thread ---- */
  let going = 0;
  function toEnd() {
    going = performance.now() + 450;
    thread.scrollTo({ top: thread.scrollHeight, behavior: calm.matches ? 'auto' : 'smooth' });
  }
  // The way back down, once a visitor has scrolled the chat up.
  const below = button('wa-down', 'Go to the last message', shape('svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' },
    shape('path', { d: 'M7.700 7.200 12 11.500 16.300 7.200M7.700 13 12 17.300 16.300 13', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.65, 'stroke-linecap': 'round' })));
  let was = 0;
  thread.addEventListener('scroll', () => {
    const at = thread.scrollTop, left = thread.scrollHeight - thread.clientHeight - at;
    if (left < 60 * screen.clientWidth / 360) below.classList.remove('on'); else if (at < was - 1) below.classList.add('on');
    was = at;
  }, { passive: true });
  below.addEventListener('click', () => { thread.focus({ preventScroll: true }); toEnd(); });
  bar.append(below);
  // The keyboard pushes the message bar and the messages up. They slide as layers, and are only laid out anew at rest,
  // so nothing counts as jumping and a slow phone keeps up.
  let rest = null;
  function raise(up) {
    if (rest) rest();
    if (screen.classList.contains('raised') === up) return;
    const rise = 248 * screen.clientWidth / 360, from = thread.scrollTop, still = calm.matches || !thread.animate;
    screen.classList.toggle('raised', up);
    const most = thread.scrollHeight - thread.clientHeight, ending = performance.now() < going;
    const to = up ? Math.min(from + rise, most) : ending ? most : Math.max(0, Math.min(from - rise, most)), by = Math.max(0, up ? to - from : from - to);
    if (still) { thread.scrollTop = to; return; }
    if (up) screen.classList.remove('raised'); // the list keeps its full size until the slide is over
    thread.scrollTop = up ? from : to;
    const how = up ? { duration: 270, easing: 'cubic-bezier(.05, .7, .1, 1)', fill: 'both' } : { duration: 200, easing: 'cubic-bezier(.33, 1, .68, 1)', fill: 'both' };
    const go = (node, a, b) => node.animate(up ? [a, b] : [b, a], how);
    const all = [$('.wa-bar', phone), $('.wa-under', phone)].map(n => go(n, { transform: 'none' }, { transform: `translateY(${-rise}px)` }));
    all.push(go(thread, { transform: 'none', clipPath: 'inset(0 0 0 0)' }, { transform: `translateY(${-by}px)`, clipPath: `inset(0 0 ${rise - by}px 0)` }));
    all[0].onfinish = rest = () => {
      rest = null;
      if (up) {
        const at = thread.scrollTop + by;
        screen.classList.add('raised');
        thread.scrollTop = performance.now() < going ? thread.scrollHeight : at;
      }
      all.forEach(a => a.cancel());
    };
  }
  function put(node) {
    node.classList.add('new');
    thread.append(node);
    const all = $$('.msg, .wa-note.tip', thread);
    all.slice(0, Math.max(0, all.length - 40)).forEach(n => n.remove());
    toEnd();
    return node;
  }
  // Back to how the day started: the messages that come with the page, and nothing open.
  function clear() {
    if (sheet) sheet.close(true);
    $$('.msg:not(.old), .wa-note.tip', thread).forEach(n => n.remove());
    $$('.viewer, .finger', screen).forEach(n => n.remove());
    screen.classList.remove('on-dark');
    shut(false);
    lift('');
    box.value = '';
    typing();
    waiting = picking = asked = null;
  }
  const clock = kids => el('span', 't', '9:41 AM', kids);
  // A message of the visitor's own. ticks(1) is sent, 2 delivered, 3 read.
  function mark(bubble, tick) {
    const m = el('div', 'msg out', el('span', 'sr', 'You: '), bubble);
    m.ticks = n => { tick.firstChild.setAttribute('href', n > 1 ? '#i-ticks' : '#i-tick'); tick.classList.toggle('read', n > 2); return m; };
    return m;
  }
  function outgoing(text, answers) {
    const tick = icon('i-tick', 'tk');
    const quote = answers ? el('span', 'q', el('em', '', 'Zitch Banking'), el('span', '', rich(answers, true))) : null;
    const said = el('span', 'tx', typeof text === 'string' ? words(text, true) : text);
    said.dir = 'auto'; // Arabic and Hebrew run from the right
    return mark(el('div', 'bub', el('div', 'body', quote, said, clock(tick))), tick);
  }
  // What WhatsApp leaves in the chat when a form has been sent. It opens the last page of the form again.
  function response(label, page) {
    const tick = icon('i-tick', 'tk'), again = button('bub-view', '', 'View response');
    again.addEventListener('click', () => visitor(g => openSheet(g, page, again)));
    return mark(el('div', 'bub bub-sent', el('div', 'sent', el('span', 'sent-ic', icon('i-form')), el('span', 'sent-w', el('b', '', label), 'Response sent'), clock(tick)), again), tick);
  }
  async function send(f, node) {
    put(node);
    await wait(f, 280);
    node.ticks(2);
    await wait(f, 260);
    return node;
  }
  function incoming(m) {
    const b = el('div', 'bub' + (m.pic ? ' bub-pic' : m.doc ? ' bub-doc' : m.buttons ? ' bub-card' : ''), m.pic);
    b.append(el('div', 'body',
      m.doc ? el('div', 'doc', el('span', 'doc-ic', 'PDF'), el('span', 'doc-n', el('span', '', m.doc), el('small', '', '1 page · PDF'))) : null,
      m.head ? el('b', 'bub-h', m.head) : null, el('span', 'tx', rich(m.text)), m.foot ? el('span', 'bub-f', m.foot) : null, clock()));
    const node = el('div', 'msg in', el('span', 'sr', 'Zitch: '), b, m.pic ? el('span', 'fwd', icon('i-fwd')) : null);
    node.buttons = (m.buttons || []).map(o => {
      const k = button('bub-btn', '', o.icon ? icon(o.icon) : null, o.label);
      k.addEventListener('click', () => {
        if (used(k)) return;
        if (o.icon === 'i-reply') k.setAttribute('aria-disabled', 'true');
        o.tap(k);
      });
      b.append(k);
      return k;
    });
    return node;
  }
  const used = k => k.getAttribute('aria-disabled') === 'true';
  async function reply(f, m, ms) {
    // The bot marks a message as read when it starts to write, and with it all those before.
    $$('.msg.out', thread).forEach(m => { if (m.ticks) m.ticks(3); });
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
    data2: [1498, BIG, WHEN, row(583), sub(621), row(697), row(773), row(815), row(891), row(967)],
    cable: [1608, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849), row(925), row(1001), row(1077)],
    electricity: [1834, BIG, WHEN, [135, 654.5, 40.5, 800, '#000', 'left'], row(733), sub(771), row(847), row(923), row(999), row(1075), row(1151), row(1227), row(1303)],
    postpaid: [1684, BIG, WHEN, row(583), sub(621), row(697), row(773), row(849), row(925), row(1001), row(1077), row(1153)]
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
  // Drawn at twice the size it is shown at (wide, in dp): a picture shrunk by more than half loses its small print.
  function draw(canvas, kind, values, wide) {
    const [h, ...spots] = RECEIPT[kind], k = Math.min(1, 2 * wide * screen.clientWidth / 360 * devicePixelRatio / 1107);
    canvas.width = Math.round(1107 * k);
    canvas.height = Math.round(h * k);
    return Promise.all([blank(kind), document.fonts.load('700 30px "Zitch Receipt"'), document.fonts.load('800 80px "Zitch Receipt"')]).then(([img]) => {
      const c = canvas.getContext('2d');
      c.scale(k, k);
      c.imageSmoothingQuality = 'high';
      c.drawImage(img, 0, 0, 1107, h);
      spots.forEach((s, i) => write(c, values[i], s));
      canvas.dataset.ready = '1';
    }).catch(() => { canvas.dataset.ready = 'failed'; });
  }
  function picture(p) {
    const canvas = el('canvas');
    draw(canvas, p.kind, p.receipt, 276);
    const b = button('pic', `${p.title} for ${money(p.amount)}, successful. Open the picture`, canvas, icon('i-hd'));
    b.addEventListener('click', () => {
      yieldToVisitor();
      const big = el('canvas');
      draw(big, p.kind, p.receipt, 360);
      view(big, b);
    });
    return b;
  }
  function view(node, from) {
    const x = button('', 'Close picture', icon('i-back'));
    const v = el('div', 'viewer', el('div', 'viewer-top', x, el('b', '', 'Zitch Banking', el('small', '', 'Today, 9:41 AM'))), el('div', 'pic', node));
    v.setAttribute('role', 'dialog');
    v.setAttribute('aria-label', 'Receipt');
    v.tabIndex = -1;
    const close = () => { v.remove(); screen.classList.remove('on-dark'); shut(false); from.focus({ preventScroll: true }); };
    x.addEventListener('click', close);
    v.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });
    lift('');
    shut(true);
    screen.classList.add('on-dark');
    screen.append(v);
    x.focus({ preventScroll: true });
  }

  /* ---- payments ---- */
  const sentOn = '. Receipt sent to your chat.';
  function transfer(to, amount, note) {
    const fee = Z.fee(amount).total, total = round2(amount + fee);
    return {
      kind: 'transfer', title: 'Transfer receipt', amount, total,
      text: `Send ${money(amount)} to\n${to.name}\n${to.bank} ${to.acct}${fee ? `\nBank fee ${money(fee)}` : ''}`,
      who: `To: ${to.name}`, details: `Account: ${to.bank} · ${to.acct}\n${fee ? `Bank fee: ${money(fee)}\n` : ''}Total: ${money(total)}`, note, cta: 'Send',
      result: `${money(amount)} sent to ${to.name} · ${to.bank} ${to.acct}${sentOn}`,
      caption: `*Transfer receipt*\n${money(amount)} to ${to.name}`,
      receipt: [money(amount), stamp(), to.name, `${to.bank} · ${to.acct}`, ME, MY_BANK, money(fee), money(total), ref()],
      lines: [[amount, `Transfer to ${to.name}`]].concat(fee ? [[fee, 'Transfer fee']] : [])
    };
  }
  function airtime(amount, to, net) {
    const n = NETS[net].name, what = `${money(amount)} ${n} airtime`;
    return {
      kind: 'airtime', title: 'Airtime receipt', amount, total: amount, text: `${what}\n${mine(to)}`,
      who: `Airtime: ${n}`, details: `Phone: ${mine(to)}\nTotal (no fee): ${money(amount)}`, cta: 'Pay',
      result: `${what} sent to ${to}${sentOn}`, caption: `*Airtime receipt*\n${what}`,
      after: `✅ *Airtime sent*\n\n${what} to ${to}`, receipt: [money(amount), stamp(), ME, MY_BANK, n, to, ref()], lines: [[amount, `Airtime - ${n}`]]
    };
  }
  function data(plan, to, net) {
    const n = NETS[net].name, full = plan.full, on = plan.cut ? [full.slice(0, plan.cut), full.slice(plan.cut + 1)] : [full];
    return {
      kind: plan.cut ? 'data2' : 'data', title: 'Data receipt', amount: plan.price, total: plan.price, text: `${full} (${n})\n${mine(to)}\n${money(plan.price)}`,
      who: `Plan: ${full}`, details: `Network: ${n}\nPhone: ${mine(to)}\nTotal (no fee): ${money(plan.price)}`, cta: 'Pay',
      result: `${plan.name} (${n}) sent to ${to} · ${money(plan.price)}${sentOn}`, caption: `*Data receipt*\n${full} (${n})`,
      after: `✅ *Data sent*\n\n${full} (${n}) to ${to} · ${money(plan.price)}`, receipt: [money(plan.price), stamp(), ME, MY_BANK, n, ...on, to, ref()], lines: [[plan.price, `Data - ${n} ${plan.name}`]]
    };
  }
  const withFee = total => `Bank fee: ${money(BILL_FEE)}\nTotal: ${money(total)}`;
  function electricity(amount, disco, meter, prepaid) {
    const long = disco.replace(/ \(.+\)$/, ''), brief = long.replace(/ Electric$/, ''), type = prepaid ? 'Prepaid' : 'Postpaid', total = amount + BILL_FEE;
    return {
      kind: prepaid ? 'electricity' : 'postpaid', title: 'Electricity receipt', amount, total,
      who: `Biller: ${long} · ${type}`, details: `Meter: ${meter} · ${METER.name}\nAddress: ${METER.address}\n${withFee(total)}`, cta: 'Pay',
      result: `${money(amount)} paid to ${long} for meter ${meter}${prepaid ? `.\n\nYour token: ${TOKEN}` : ''}${sentOn}`, caption: `*Electricity receipt*\n${money(amount)} · ${long}`,
      after: `✅ *Electricity paid*\n\n${money(amount)} · ${long} · Meter ${meter}${prepaid ? `\n\n🔑 *Token:* ${TOKEN}` : ''}`,
      receipt: [money(amount), stamp()].concat(prepaid ? [TOKEN] : [], [ME, MY_BANK, brief, `${meter} (${type.toLowerCase()})`, METER.name, METER.address, money(BILL_FEE), money(total), ref()]), lines: [[total, `Electricity - ${brief}`]]
    };
  }
  function cable(tv, pack, card) {
    const total = pack[1] + BILL_FEE;
    return {
      kind: 'cable', title: 'Cable receipt', amount: pack[1], total,
      who: `Package: ${pack[0]}`, details: `Smartcard: ${card} · ${METER.name}\n${withFee(total)}`, cta: 'Pay',
      result: `${money(pack[1])} paid to ${pack[0]} for smartcard ${card}${sentOn}`, caption: `*Cable receipt*\n${money(pack[1])} · ${pack[0]}`,
      after: `✅ *Subscription paid*\n\n${money(pack[1])} · ${pack[0]} · Smartcard ${card}`, receipt: [money(pack[1]), stamp(), ME, MY_BANK, tv, pack[0], card, money(BILL_FEE), money(total), ref()], lines: [[total, `Cable - ${pack[0]}`]]
    };
  }
  const available = () => `Available balance ${money(account.balance)}`;

  // The confirm card, whose one button opens the PIN form for as long as the payment is open.
  const ended = () => result('Done', 'This request has ended. Check the chat for its outcome, or start again there.');
  const card = p => ({ head: 'Confirm payment', text: p.text, foot: available(), buttons: [{ label: 'Use PIN', tap: from => visitor(g => openSheet(g, waiting === p || p.left !== undefined ? pinForm(p) : ended(), from)) }] });
  async function offer(f, p) {
    const no = account.stop(p);
    if (no) return reply(f, `${no}\n\n${UPGRADE}`);
    waiting = p;
    asked = null;
    blank(p.kind).catch(() => {});
    return reply(f, card(p), 1100);
  }
  // The money moves when the PIN is accepted, so the app on this page shows it at once.
  function settle(p) {
    if (waiting === p) waiting = null;
    asked = null;
    account.pay(p);
    p.left = account.balance;
  }
  // Then the chat gets the receipt, what was bought, and the new balance, one after the other.
  async function deliver(f, p) {
    if (!p || p.told) return;
    p.told = true;
    for (const m of [{ pic: picture(p), text: p.caption }, p.after && { text: p.after }, { text: `💰 Your Zitch balance is now ${money(p.left)}.` }]) {
      if (m) { await wait(f, 700); put(incoming(m)); }
    }
  }

  /* ---- the form that opens over the chat ---- */
  let sheet = null, ids = 0;
  // While a form is open, the chat behind it is out of reach, as on a phone.
  function shut(on) { [thread, head, bar].forEach(n => { n.inert = on; }); }

  function field(control, o) {
    const label = el('label', 'lab', o.label), help = o.help ? el('span', 'help', o.help) : null;
    control.name = o.name;
    control.id = label.htmlFor = 'zf' + (++ids);
    if (help) { help.id = control.id + 'h'; control.setAttribute('aria-describedby', help.id); }
    return el('div', 'f', el('div', 'f-in', control, label, o.options ? icon('i-down') : null), help);
  }
  const group = (cls, o, options) => {
    const g = el('div', cls, ...options);
    g.setAttribute('role', 'radiogroup');
    g.setAttribute('aria-label', o.label);
    return el('div', 'f', el('span', 'lab', o.label), g);
  };
  const choice = (name, value, on) => { const r = el('input'); r.type = 'radio'; r.name = name; r.value = value; r.checked = !!on; return r; };
  const part = {
    logo: () => { const i = el('img', 'sheet-logo'); i.src = 'assets/landing-v2/ribbon-s.webp?v=coil'; i.alt = 'Zitch'; i.width = 87; i.height = 120; return i; },
    h: t => el('h3', '', words(t)),
    cap: t => el('p', 'cap', t),
    txt: t => el('p', 'txt', words(t)),
    learn: () => { const a = el('a', 'learn', icon('i-open'), 'Learn more'); a.href = '/partnership'; return a; },
    text: o => {
      const i = el('input');
      i.type = 'text'; i.value = o.value || ''; i.maxLength = o.max || 40; i.autocomplete = 'off'; i.placeholder = ' ';
      if (o.digits) i.inputMode = o.digits === 'decimal' ? 'decimal' : 'numeric';
      return field(i, o);
    },
    pick: o => { const s = el('select'); o.options.forEach(([v, t]) => { const n = el('option', '', t); n.value = v; n.selected = v === o.value; s.append(n); }); return field(s, o); },
    radio: o => group('opts', o, o.options.map(([v, t, d], i) => el('label', 'opt', choice(o.name, v, o.value ? v === o.value : !i), el('span', '', words(t)), d ? el('small', '', d) : null, el('i')))),
    chips: o => group('chips', o, o.options.map(([v, t]) => el('label', '', choice(o.name, v), t))),
    pin: () => {
      const d = el('div', 'f-in pin', ...Array.from({ length: 6 }, () => el('i')), el('span', 'lab', 'PIN'));
      d.setAttribute('role', 'img'); d.setAttribute('aria-label', 'PIN: six digits, filled in for you');
      return el('div', 'f', d, el('span', 'help', 'Your 6-digit PIN'));
    }
  };

  async function openSheet(f, def, from) {
    if (sheet) sheet.close(true);
    lift('');
    const veil = el('div', 'veil'), form = el('form', 'sheet');
    form.noValidate = true;
    form.tabIndex = -1;
    form.setAttribute('role', 'dialog');
    const title = el('b'), x = button('', ''), cta = el('button', 'cta'), line = el('i'), pages = el('div', 'sheet-pages'), face = $('.wa-head img', phone).cloneNode();
    cta.type = 'submit';
    form.append(el('i', 'grab'), el('div', 'sheet-top', x, title, icon('i-dots')), el('div', 'sheet-pr', line, el('i')), pages,
      el('div', 'sheet-foot', cta, el('p', 'sheet-by', face, 'Managed by Zitch.', el('span', '', 'Learn more'))));
    // trail: the pages so far, the open one last. owes: a payment whose messages the chat still has to get.
    const trail = [], s = sheet = { cta, x, open: true, owes: null }, top = () => trail[trail.length - 1];
    const ready = on => { if (on) cta.removeAttribute('aria-disabled'); else cta.setAttribute('aria-disabled', 'true'); };
    s.close = quick => {
      if (!s.open) return;
      s.open = false;
      if (sheet === s) sheet = null;
      shut(false);
      lift('');
      screen.classList.remove('form-up');
      if (quick || calm.matches) { veil.remove(); form.remove(); } else {
        veil.classList.add('bye'); form.classList.add('bye');
        setTimeout(() => { veil.remove(); form.remove(); }, 240);
      }
      if (s.byVisitor && !quick) (from && from.isConnected ? from : thread).focus({ preventScroll: true });
      toEnd();
    };
    s.fail = text => {
      const body = top().body;
      let e = $('.err', body);
      if (!e) { e = el('p', 'txt err'); e.setAttribute('role', 'alert'); const h = $('h3', body); if (h) h.after(e); else body.prepend(e); }
      e.replaceChildren(words(text));
      body.scrollTop = 0;
    };
    // Shows the last page of the trail. It slides in from the right, or from the left on the way back.
    function turn(old, back) {
      const { d, body } = top();
      if (old) {
        old.disabled = true;
        if (calm.matches) old.remove(); else {
          old.className = `sheet-body bye${back ? ' gone' : ''}`;
          setTimeout(() => { if (old.classList.contains('bye')) old.remove(); }, 300);
        }
      }
      body.disabled = false;
      body.className = 'sheet-body' + (old ? (back ? ' prev' : ' next') : '');
      pages.append(body);
      title.textContent = d.title;
      form.setAttribute('aria-label', d.title);
      form.classList.toggle('plain', !!d.plain);
      x.replaceChildren(icon(trail.length > 1 ? 'i-back' : 'i-close'));
      x.setAttribute('aria-label', trail.length > 1 && !d.done ? 'Back' : 'Close the form');
      line.style.setProperty('--at', d.done ? 0.646 : [0.32, 0.5, 0.6, 0.62][Math.min(trail.length, 4) - 1]);
      cta.textContent = d.cta;
      if (s.byVisitor) form.focus({ preventScroll: true });
    }
    s.show = async (g, d) => {
      const old = trail.length ? top().body : null;
      trail.push({ d, body: el('fieldset', 'sheet-body', d.plain ? null : part.logo(), ...d.parts.filter(Boolean).map(([k, v]) => part[k](v))) });
      if (!g.film) s.byVisitor = true;
      turn(old);
      const body = top().body, dots = $$('.pin i', body), here = () => s.open && s.fill && top().body === body;
      ready(!dots.length);
      if (!dots.length) return;
      // The PIN fills itself, on the number pad.
      s.fill = () => { s.fill = null; dots.forEach(i => i.classList.add('on')); ready(true); if (lifted === 'num') lift(''); };
      if (calm.matches) { s.fill(); return; }
      try {
        await wait(g, old ? 480 : 640);
        if (here()) lift('num');
        await wait(g, 420);
        for (const [i, dot] of dots.entries()) {
          if (!here()) break;
          press('num', '482915'[i]);
          dot.classList.add('on');
          dot.parentNode.style.setProperty('--n', i + 1);
          await wait(g, 130);
        }
        await wait(g, 160);
      } finally { if (here()) s.fill(); }
    };
    // The corner button: the page before, or out of the form. After a payment there is no page to go back to.
    s.back = () => {
      yieldToVisitor();
      s.byVisitor = true;
      if (trail.length < 2 || top().d.done) { s.leave(); return; }
      s.fill = null;
      lift('');
      turn(trail.pop().body, true);
      ready(true);
    };
    s.leave = () => {
      const p = s.owes;
      s.owes = null;
      s.close();
      if (p) visitor(g => deliver(g, p));
    };
    s.submit = async g => {
      if (!s.open || s.busy || used(cta)) return;
      const d = top().d, v = Object.fromEntries(new FormData(form)), at = trail.length;
      let next = null;
      if (d.submit) {
        s.busy = true;
        cta.classList.add('busy');
        try { await wait(g, 620); } finally { s.busy = false; cta.classList.remove('busy'); }
        if (!s.open || trail.length !== at) return;
        next = d.submit(v, s);
      }
      if (typeof next === 'string') s.fail(next);
      else if (next && next.parts) await s.show(g, next);
      else {
        const p = s.owes, label = from ? from.textContent.trim() : d.title;
        s.owes = null;
        s.close();
        if (from && !d.plain && !d.seen) {
          from.setAttribute('aria-disabled', 'true');
          await wait(g, 160);
          const page = d.done ? d : { title: d.title, parts: [['h', d.title], ['txt', d.said(v)]], cta: 'Done', done: true };
          await send(g, response(label, { ...page, seen: true }));
        }
        await deliver(g, p);
        if (typeof next === 'function') await next(g);
      }
    };
    // A press is meant for the page it is made on. The second press of a double tap lands on the page after it, so it does not count.
    let pressed = performance.now();
    form.addEventListener('submit', e => {
      e.preventDefault();
      const t = performance.now(), idle = t - pressed < 400 || s.busy || used(cta);
      pressed = t;
      yieldToVisitor();
      if (!idle) visitor(g => s.submit(g));
    });
    x.addEventListener('click', () => s.back());
    form.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); yieldToVisitor(); s.byVisitor = true; s.leave(); } });
    // Picking a quick amount fills the box above it, and typing one marks it. An account number brings its bank.
    form.addEventListener('input', ({ target: t }) => {
      const { amount, quick, bank } = form.elements;
      if (t.name === 'quick') amount.value = t.value;
      else if (t === amount && quick) quick.forEach(q => { q.checked = q.value === t.value; });
      else if (t.name === 'account') bank.value = (holder(t.value) || { bank: '' }).bank;
    });
    // The number pad covers the bottom of the form, so the page moves up: just enough to show the PIN, and to a whole line.
    s.reveal = () => {
      const b = top().body, dp = b.clientWidth / 360, pin = $('.pin', b).parentNode, least = pin.offsetTop + pin.offsetHeight + 2 * dp - (b.clientHeight - 248 * dp);
      const first = [...b.children].find(n => n.offsetTop - 10 * dp >= least);
      b.scrollTo({ top: first ? first.offsetTop - 10 * dp : 1e4, behavior: calm.matches ? 'auto' : 'smooth' });
    };
    shut(true);
    screen.classList.add('form-up');
    screen.append(veil, form);
    await s.show(f, def);
    return s;
  }

  const result = (status, message) => ({ title: 'Request status', done: true, parts: [['h', status], ['txt', message], ['cap', 'Zitch is in partnership with a CBN-licensed bank to provide secure banking services, with deposits insured by the NDIC. All data is collected in line with NDPC guidelines.'], ['learn']], cta: 'Done' });
  function pinForm(p) {
    if (p.left !== undefined) return result('✅ Successful', p.result);
    return {
      title: 'Confirm payment', cta: p.cta,
      parts: [['cap', available()], ['h', money(p.amount)], ['txt', p.who], ['txt', p.details], p.note ? ['txt', `Note: ${p.note}`] : null, ['pin']],
      submit: (v, s) => {
        const no = account.stop(p);
        if (no) return refused(no);
        settle(p);
        s.owes = p;
        return result('✅ Successful', p.result);
      }
    };
  }
  const refused = why => result('❌ Not completed', why);
  // A bill over a limit ends the form. A transfer over one can be corrected in it.
  const payBill = p => { const no = account.stop(p); return no ? refused(no) : pinForm(p); };
  const digits = v => String(v || '').replace(/\D/g, '');
  // As the backend reads an amount: naira with at most two digits of kobo, and no number at all for "5k". Commas are fine here.
  const sum = v => { const t = v.replace(/[₦,\s]/g, ''); return /^\d+(\.\d*)?$/.test(t) ? Math.floor(Math.round(t * 1000) / 10) / 100 : 0; };
  const holder = number => Object.values(PEOPLE).find(p => p.acct === digits(number)); // whose account it is
  const KNOWN = `This page knows four accounts, for example ${PEOPLE.ada.acct} (Ada) and ${PEOPLE.chinedu.acct} (Chinedu).`;
  const sendForm = () => ({
    title: 'Send money', cta: 'Continue',
    parts: [['h', 'Send money'], ['text', { name: 'account', label: 'Account number', help: '10 digits', value: PEOPLE.ada.acct, digits: true, max: 10 }],
      ['text', { name: 'bank', label: 'Bank', help: 'Detected from the account or type to search', value: PEOPLE.ada.bank }],
      ['text', { name: 'amount', label: 'Amount (₦)', help: available(), value: '5000', digits: 'decimal', max: 12 }], ['text', { name: 'note', label: 'Note', help: 'Shows on your receipt', max: 60 }]],
    submit: v => {
      const to = holder(v.account), n = sum(v.amount);
      if (!n) return '⚠️ Enter the amount as a number, e.g. 5000.';
      if (digits(v.account).length !== 10) return '⚠️ The account number should be exactly 10 digits.';
      if (n < 50) return '⚠️ Minimum transfer is NGN 50.';
      if (!to) return KNOWN;
      const p = transfer(to, n, v.note.trim()), no = account.stop(p);
      return no ? `⚠️ ${no}` : pinForm(p);
    }
  });
  const airtimeForm = kind => ({
    title: 'Airtime / Data', cta: 'Continue',
    parts: [['h', 'Airtime or data?'], ['radio', { name: 'kind', label: 'Choose one', options: [['airtime', 'Airtime'], ['data', 'Data']], value: kind }],
      ['text', { name: 'phone', label: 'Phone number', help: 'Change it to buy for someone else', value: MY_PHONE, digits: true, max: 14 }],
      ['pick', { name: 'net', label: 'Network', options: Object.keys(NETS).map(k => [k, NETS[k].name]), value: netOf(MY_PHONE), help: 'Detected from the number' }],
      ['text', { name: 'amount', label: 'Enter amount (₦)', help: `${available()} · Minimum ₦50`, digits: 'decimal', max: 12 }],
      ['chips', { name: 'quick', label: 'Or pick one', options: [['500', '₦500'], ['1000', '₦1,000'], ['2000', '₦2,000'], ['5000', '₦5,000']] }],
      ['cap', 'For data, leave the amount blank - you\'ll choose a plan next.']],
    submit: (v, s) => {
      const to = phoneIn(v.phone), n = sum(v.amount), own = netOf(to), pair = to + v.net;
      if (!to) return '⚠️ Enter a valid phone number, e.g. 08031234567.';
      // Asked once: a number can have moved to another network and kept its first digits.
      if (own !== v.net && s.kept !== pair && NETS[own].at.includes(to.slice(0, 4))) {
        s.kept = pair;
        return `⚠️ ${to} looks like a${/^[AM]/.test(NETS[own].name) ? 'n' : ''} ${NETS[own].name} number, but ${NETS[v.net].name} is selected. Change the network, or tap Continue again to keep ${NETS[v.net].name}.`;
      }
      if (v.kind === 'data') return planForm(to, v.net);
      if (n < 50) return `⚠️ ${n ? 'Minimum airtime is NGN 50.' : v.amount.trim() ? 'Enter the amount as a number, e.g. 500.' : 'Enter the airtime amount, e.g. 500.'}`;
      return payBill(airtime(n, to, v.net));
    }
  });
  const planRows = plans => ['radio', { name: 'plan', label: 'Plan', options: plans.map((p, i) => [String(i), p.title, p.line]) }];
  function planForm(to, net) {
    const plans = shortList(plansOf(net), 20);
    return {
      title: 'Choose a plan', cta: 'Continue', parts: [['h', `${NETS[net].name} data plans`], planRows(plans)],
      submit: v => payBill(data(plans[Number(v.plan)], to, net))
    };
  }

  /* ---- choosing a data plan in the chat ---- */
  // Up to three plans come as buttons, more as a list. A typed size finds the ones the list has no room for.
  function offerPlans(f, to, net, plans, ask) {
    const text = `${NETS[net].name} · ${to}\n${ask}`;
    // What was tapped comes back as a message of your own, quoting the question.
    const tapped = (p, said) => async g => {
      await send(g, outgoing(rich(said), text));
      return takePlan(g, p, to, net);
    };
    picking = { to, net, plans };
    if (plans.length < 4) return reply(f, { text: `${text}\n\n${plans.map(p => `${p.title} - ${p.line}`).join('\n')}`, buttons: plans.map(p => ({ label: p.title, icon: 'i-reply', tap: () => visitor(tapped(p, p.title)) })) });
    const list = { title: 'Choose a plan', cta: 'Send', plain: true, parts: [planRows(plans)], submit: v => { const p = plans[Number(v.plan)]; return tapped(p, `${p.title}\n${p.line}`); } };
    return reply(f, { text, buttons: [{ label: 'Choose a plan', icon: 'i-list', tap: from => visitor(g => openSheet(g, list, from)) }] });
  }
  function takePlan(f, plan, to, net) {
    picking = null;
    return offer(f, data(plan, to, net));
  }
  // While a list is open: a number from it, or a size ("3GB", "1GB for 30 days"). Anything else gives null.
  function typedPlan(f, low) {
    const { to, net, plans } = picking, mb = inMb(low);
    if (/^\d$/.test(low) && plans[low - 1]) return takePlan(f, plans[low - 1], to, net);
    if (!mb) return null;
    const m = low.match(/(\d+)\s*(day|week|month)/), days = m ? m[1] * { day: 1, week: 7, month: 30 }[m[2]] : 0;
    const size = plansOf(net).filter(p => p.mb === mb), exact = size.filter(p => p.days === days), found = exact.length ? exact : size;
    if (!found.length) return null;
    return found.length === 1 && (!days || exact.length) ? takePlan(f, found[0], to, net) : offerPlans(f, to, net, found, 'Which of these?');
  }
  // "The cheapest", or "the 1k one". Null unless it can only be one plan.
  function describedPlan(f, low) {
    const { to, net } = picking, all = plansOf(net), end = /\b(cheap(est|er)?|lowest|least|smallest|min(imum)?|budget)\b/.test(low) ? Math.min : /\b(biggest|largest|highest|most expensive|max(imum)?)\b/.test(low) ? Math.max : null;
    const price = end ? end(...all.map(p => p.price)) : /[a-z]/.test(low) ? amountIn(low) : 0, found = all.filter(p => p.price === price);
    return found.length === 1 ? takePlan(f, found[0], to, net) : null;
  }
  const billForm = kind => ({
    title: 'Pay a bill', cta: 'Continue',
    parts: [['h', 'Which bill?'], ['radio', { name: 'bill', label: 'Choose the bill', options: [['electricity', 'Electricity', 'Prepaid or postpaid meter'], ['cable', 'Cable TV', 'DStv, GOtv, StarTimes']], value: kind }]],
    submit: v => (v.bill === 'cable' ? decoderForm() : meterForm())
  });
  const meterForm = () => ({
    title: 'Electricity', cta: 'Continue',
    parts: [['h', 'Your meter'], ['pick', { name: 'disco', label: 'Disco', options: DISCOS.map(d => [d, d]), value: DISCOS[0] }],
      ['radio', { name: 'type', label: 'Meter type', options: [['prepaid', 'Prepaid'], ['postpaid', 'Postpaid']] }],
      ['text', { name: 'meter', label: 'Meter number', help: '11–13 digits', value: METER.number, digits: true, max: 13 }]],
    submit: v => {
      const m = digits(v.meter);
      if (m.length < 11) return '⚠️ Enter a valid meter number.';
      if (m !== METER.number) return `This page only has the meter ${METER.number}.`;
      return {
        title: 'Electricity', cta: 'Continue',
        parts: [['txt', `✓ Meter verified · ${METER.name}`], ['txt', METER.address], ['h', 'How much?'], ['text', { name: 'amount', label: 'Amount (₦)', help: available(), value: '5000', digits: 'decimal', max: 12 }]],
        submit: a => {
          const n = sum(a.amount);
          return n < 1000 ? '⚠️ Enter a valid amount, at least ₦1,000.' : payBill(electricity(n, v.disco, m, v.type === 'prepaid'));
        }
      };
    }
  });
  const decoderForm = () => ({
    title: 'Cable TV', cta: 'Continue',
    parts: [['h', 'Your decoder'], ['pick', { name: 'tv', label: 'Provider', options: Object.keys(TV).map(k => [k, TV[k].name]), value: '2' }],
      ['text', { name: 'card', label: 'Smartcard / IUC number', help: 'On your decoder or the back of the smartcard', value: CARD, digits: true, max: 12 }]],
    submit: v => {
      const c = digits(v.card), tv = TV[v.tv];
      if (c.length < 6) return '⚠️ Enter a valid smartcard / IUC number.';
      if (c !== CARD) return `This page only has the smartcard ${CARD}.`;
      return {
        title: 'Cable TV', cta: 'Continue',
        parts: [['h', `✓ Smartcard verified · ${METER.name}`], ['txt', `${tv.name} · Smartcard ${c}`], ['cap', available()], ['radio', { name: 'pack', label: 'Package', options: tv.packs.map((p, i) => [String(i), p[0], money(p[1])]) }]],
        submit: a => payBill(cable(tv.name, tv.packs[Number(a.pack)], c))
      };
    }
  });
  const menuForm = () => ({
    title: 'Menu', cta: 'Continue',
    parts: [['h', 'What would you like to do?'], ['radio', { name: 'item', label: 'Choose one', options: MENU.map((m, i) => [String(i + 1), `${m[0]} ${m[1]}`, m[2]]) }]],
    said: v => MENU[v.item - 1].slice(0, 2).join(' '),
    submit: v => ({
      1: () => result('💰 Your balance', `💰 Your Zitch balance is ${money(account.balance)}.`), 2: sendForm, 3: () => airtimeForm(), 4: () => billForm(),
      7: () => result('🧾 My account details', DETAILS.replace(/[*_]/g, ''))
    }[v.item] || (() => g => choose(g, v.item)))()
  });
  const DETAILS = `👤 William Adeyemi\n🔢 *${account.number}*\n🏛️ ${account.bank}\n📱 ${MY_PHONE}\n📧 william@example.com\n\n📌 _To keep this handy, press and hold this message and tap *Pin*._`;

  /* ---- understanding a message ---- */
  const PHONE = /(?:\+?234|0)([789][01]\d{8})(?!\d)/;
  function phoneIn(t) { const m = String(t).replace(/[\s-]/g, '').match(PHONE); return m ? '0' + m[1] : ''; }
  function amountIn(t) {
    const m = t.replace(/(?:\+?234|0)[789][01][\d\s-]{8,11}/g, ' ').replace(/\b\d{10}\b/g, ' ').match(/(\d[\d,]*(?:\.\d{1,2})?)\s*(k|m|thousand|million)?(?![a-z\d])/i);
    if (!m) return 0;
    return round2(Number(m[1].replace(/,/g, '')) * ({ k: 1e3, thousand: 1e3, m: 1e6, million: 1e6 }[(m[2] || '').toLowerCase()] || 1));
  }
  const formCard = (text, label, form) => ({ text, buttons: [{ label, tap: from => visitor(g => openSheet(g, form(), from)) }] });
  const SUPPORT = `💬 *Zitch help & information*\n\n${HELP}\n\nOr just type your question here - reply "menu" for options.`;
  const menuCard = () => formCard(MENU_TEXT, 'Menu', menuForm);
  const lost = f => reply(f, `Sorry, I didn't get that.\n\n${MENU_TEXT}`);
  const only = text => () => visitor(async () => { tip(text); });
  // A button that answers for the visitor: its words are sent as a message that quotes the one it stands under.
  const says = (label, card, then) => ({ label, icon: 'i-reply', tap: () => visitor(async g => { await send(g, outgoing(label, card)); return then(g); }) });
  const TIERS = '🪪 *Your verification*\n\n✅ Tier 1 · Phone number and BVN or NIN\n      _Verified · up to ₦30,000.00 a day_\n⬜ Tier 2 · BVN, NIN and face check\n      _Not started · up to ₦100,000.00 a day_\n⬜ Tier 3 · Address\n      _Not started · up to ₦5,000,000.00 a day_\n\n*Upgrade to Tier 2*\nEnter your BVN and NIN and take a quick selfie. Your bank checks them together.';

  function choose(f, item, kind) {
    switch (String(item)) {
      case '1': return reply(f, `💰 Your Zitch balance is ${money(account.balance)}.`, 600);
      case '2': asked = { of: 'send', said: '' }; return reply(f, formCard('💸 *Send money*\n\nTap *Send money* to use the secure form, or type it here - "send 5k to Ada" or "3k to opay 8166938327".', 'Send money', sendForm));
      case '3': asked = { of: 'airtime', said: '' }; return reply(f, formCard('📱 *Airtime / Data*\n\nTap *Buy airtime or data* to use the secure form, or type it here - "1k airtime" or "data for 08166938327".', 'Buy airtime or data', () => airtimeForm(kind)));
      case '4': asked = { of: 'bill', said: '' }; return reply(f, formCard('💡 *Pay a bill*\n\nTap *Pay a bill* to use the secure form, or type *electricity* or *cable* to carry on here in the chat.', 'Pay a bill', () => billForm(kind)));
      case '5': return reply(f, 'Exam PINs are not available right now. Your wallet has not been debited.');
      case '6': return reply(f, `🏦 *Add money to your wallet*\n\nTransfer to your dedicated Zitch account from any bank. Your wallet is credited automatically once the transfer arrives.\n\n🔢 *${account.number}*\n🏛️ ${account.bank}\n👤 ${ME}\n\nSend money to it whenever you're ready, then reply *1* to see your balance.`).then(() => reply(f, account.number, 500));
      case '7': return reply(f, `🧾 *My account details*\n\n${DETAILS}`);
      case '8': return reply(f, {
        text: TIERS, buttons: [says('Upgrade to Tier 2', TIERS, () => tip('Verification isn’t on this page. Start a real chat to verify your account.')), says('Later', TIERS, g => reply(g, 'No problem. Reply *8* whenever you want to continue upgrading.', 600))]
      });
      case '9': return reply(f, {
        doc: `Zitch-Statement-${iso(day(30))}_${iso(day(0))}.pdf`,
        text: `🧾 *Your last ${Math.min(8, account.past.length)} transactions*\n\n${account.past.slice(0, 8).map(l => `✅ ${l.out ? '－' : '＋'}${money(l.amount)}  ·  ${l.what}\n     _${short(day(l.back))}, ${l.at}_`).join('\n')}\n\nBalance: ${money(account.balance)}`
      }, 1100);
      case '10': return reply(f, {
        text: '📷 *Scan a payment code*\n\nTap below to open your camera and point it at any bank\'s QR code. I\'ll read the account and amount off it.\n\n*Or just take a photo of the code here in the chat* and send it - I\'ll read that too.\n\n_The link works for 15 minutes._',
        foot: 'Zitch secure scanner', buttons: [{ label: 'Open camera', icon: 'i-open', tap: only('In a real chat, this opens your phone’s camera.') }]
      });
      case '11': asked = { of: 'people', said: '' }; return reply(f, `⭐ *My saved people*\n\n${Object.values(PEOPLE).map((p, i) => `${i + 1}. *${p.name}* - ${p.bank} ${p.acct}`).join('\n')}\n\nReply with a number to rename or remove someone, or just say "send 5k to ada obi".`);
      case '12': return reply(f, {
        head: 'Reset your PIN', text: 'Confirm it\'s you, then choose your new PIN - all on the secure screen.',
        buttons: [{ label: 'Reset PIN', tap: only('In a real chat, this opens a secure screen for your new PIN.') }]
      });
      default: return lost(f);
    }
  }

  const CODE = '⚠️ That looks like a *PIN or code*, and nothing here was waiting for one.\n\nWe never ask for your PIN in this chat - please delete that message (press and hold -> Delete -> *Delete for everyone*).\n\n💡 Tip: turn on *disappearing messages* for this chat (tap our name -> Disappearing messages -> 24 hours) so anything sent here expires on its own.\n\nReply "menu" for options.';
  const WAITS = '🔐 Your payment is still waiting. Tap *Use PIN* on the secure screen I sent to enter your PIN - it stays private and never appears in this chat.\n\nReply "cancel" to drop it, or send different account details to pay someone else.';
  // Four words at most, all of them only yes or thanks. An emoji alone counts too.
  const YES = new Set('ok okay okey oki okk k kk yes yeah yea yep yup ya sure done alright all right fine thanks thank you thx cool great noted got it good nice seen sharp'.split(' '));
  function agrees(low) { const w = low.replace(/[^a-z\d]+/g, ' ').trim().split(' ').filter(Boolean); return w.length < 5 && w.every(x => YES.has(x)); }

  // The bot's own order: the words that always work, then what is still open, then small talk, then requests.
  async function answer(f, raw) {
    await send(f, outgoing(raw));
    const low = raw.toLowerCase().replace(/\s+/g, ' ').trim(), letters = /\p{L}/u.test(low);
    const drop = () => { waiting = picking = asked = null; }, leave = text => reply(f, `Okay - leaving that${text}`, 500);
    if (/^(stop|unsubscribe|stop promotions)$/.test(low)) return reply(f, 'Done - you\'re unsubscribed from Zitch promotions. Reply "menu" to keep banking.', 600);
    if (/^(cancel|quit)$/.test(low)) { drop(); return reply(f, 'Okay, cancelled. Reply "menu" for options.', 600); }
    if (low === 'help') { drop(); return reply(f, SUPPORT); }
    if (/^(menu|hi|hello|start)$/.test(low)) { drop(); return reply(f, menuCard()); }
    if (waiting) {
      if (!/\d/.test(low)) {
        if (/\b(cancel|abort|don'?t|never ?mind|wrong|mistake|error|incorrect|no+|nope)\b/.test(low)) { drop(); return reply(f, 'Okay - I\'ve cancelled that payment. Nothing was sent.', 600); }
        if (/\b(send|pay|proceed|continue|go ahead|process|complete|finish|approve|confirm|transfer|do it)\b/.test(low) && !/\bto (?!it|them|him|her|that|this)\w/.test(low)) return offer(f, waiting);
      }
      if (agrees(low) || !letters) return reply(f, WAITS);
      drop();
      await leave(' payment unconfirmed.');
    }
    if (picking) {
      const plan = typedPlan(f, low);
      if (plan) return plan;
      const next = /^\d+$/.test(low) || agrees(low) ? null : asks(f, low);
      if (!next) return describedPlan(f, low) || reply(f, 'Reply with a plan number from the list, or "cancel".');
      picking = null;
      await leave('. Starting the new one.');
      return next();
    }
    if (asked) {
      // A number, an account or "ok" is a piece of the answer. Anything else leaves the card.
      const { of } = asked, all = `${asked.said} ${low}`, n = amountIn(all), who = Object.values(PEOPLE).find(p => all.includes(p.acct)), to = phoneIn(all);
      const piece = agrees(low) || !/[a-z]/.test(low.replace(/\dk\b/g, ''));
      if (of === 'send' && who && n) return offer(f, transfer(who, n));
      if (of === 'airtime' && (piece || to) && n >= 50 && n <= 50000) return offer(f, airtime(n, to || MY_PHONE, netOf(to || MY_PHONE)));
      if (piece) {
        if (of === 'people') return /^[1-4]$/.test(low) ? tip('In a real chat, this renames or removes someone.') : reply(f, 'Reply with a number from the list above.');
        if (of === 'bill') return tip('On this page, it carries on in the form. Tap Pay a bill.');
        asked.said = all;
        if (of === 'airtime') return reply(f, '📱 Got it. Tell me the amount and the phone number (or "me") - e.g. "500 for me" - or use the secure *Airtime & data* form above. Reply "cancel" to stop.');
        return reply(f, `💸 Got it. Now send ${[who ? '' : 'the 10-digit account number', n ? '' : 'the amount'].filter(Boolean).join(' and ')} - e.g. "5000 to 0123456789 GTBank" - or fill the secure *Send money* form above. Reply "cancel" to stop.`);
      }
      const same = { send: /\b(send|transfer|pay)\b/, airtime: /air ?ti?me|recharge|\bdata\b/, bill: /bill|electric|light|nepa|meter|cable|tv|startimes/, people: /^$/ }[of].test(low);
      asked = null;
      if (!same) await leave(of === 'people' ? '. Starting the new one.' : ` ${{ send: 'transfer', airtime: 'purchase', bill: 'bill' }[of]}.`);
    }
    if (agrees(low)) return reply(f, '👍 Reply "menu" whenever you need anything.', 600);
    if (/^(hi+|hello+|hey+|hiya|good (morning|afternoon|evening|day))( (there|zitch|team|guys|sir|ma))?[\s!.,]*$/.test(low)) return reply(f, menuCard());
    if (!letters && /^\D*\d(\s?\d){3,5}\D*$/.test(low) && !/[₦$£]/.test(low)) return reply(f, CODE);
    const next = asks(f, low);
    if (next) return next();
    return /\b(help|support|customer care|human|agent)\b/.test(low) ? reply(f, SUPPORT) : lost(f);
  }
  // What a message asks for, as something to run. Null when it isn't clear.
  function asks(f, low) {
    const show = (item, kind) => () => choose(f, item, kind);
    const n = amountIn(low), to = phoneIn(low), num = to || MY_PHONE, net = netOf(num), account = /\b\d{10}\b/.test(low);
    const isAir = /air ?ti?me|recharge/.test(low), isLight = /electric|\blight\b|nepa|meter|prepaid|postpaid/.test(low), isTv = /cable|ds ?tv|go ?tv|startimes|\btv\b/.test(low);

    if (/^([1-9]|1[0-2])$/.test(low)) return show(low);
    if (/^bal$|balance|how much do i have/.test(low)) return show(1);
    if (/history|transactions?|statement/.test(low)) return show(9);
    if (/^(add money|add cash|fund|top ?up|deposit)\b/.test(low) && !isAir) return show(6);
    if (/saved people|beneficiar|my people/.test(low)) return show(11);
    if (/^account( number)?$/.test(low)) return show(6);
    if (/^(my )?account (details|number)$|^my account$|\b(show|what'?s|what is|see|get) my account\b/.test(low)) return show(7);
    if (/verif|\btier\b|\bkyc\b|\blimits?\b|\bupgrade\b/.test(low)) return show(8);
    if (/\bpin\b/.test(low) && !/\b(exam|waec|neco|jamb|card|atm|don'?t (reset|change))\b/.test(low)
      && (low === 'pin' || /\b(set|change|reset|rest|forgot|forget|forgotten|new|lost|locked|blocked|remember)\b/.test(low))) return show(12);
    if (/\bscan\b|\bqr\b/.test(low)) return show(10);
    if (/\b(exams?|waec|neco|jamb)\b/.test(low)) return show(5);
    if (low === 'data') return show(3, 'data');
    if (/\bdata\b/.test(low)) return () => offerPlans(f, num, net, shortList(plansOf(net), 8), 'Which plan? For more, type a size, for example *3GB*.');
    if (isAir) {
      if (!n) return show(3);
      return () => (n < 50 ? reply(f, 'Minimum airtime is ₦50.') : offer(f, airtime(n, num, net)));
    }
    if (isLight || isTv) return async () => { await choose(f, 4, isLight ? 'electricity' : 'cable'); tip('On this page, it carries on in the form. Tap Pay a bill.'); };
    if (/\bbills?\b/.test(low)) return show(4);
    if (/\b(send|transfer|pay)\b/.test(low) || (n && (account || /\bto [a-z]/.test(low)))) {
      const all = Object.values(PEOPLE).filter(p => p.name.toLowerCase().split(' ').some(w => low.split(/[^a-z\d]+/).includes(w)) || low.includes(p.acct)), who = all[0];
      if (!n) return show(2);
      if (all.length > 1) return () => tip('One person at a time on this page.');
      return () => (!who ? tip(account ? KNOWN : 'This page knows four people: Ada, Chinedu, Kemi and Tunde. Try “3k to Kemi”.') : n < 50 ? reply(f, 'Minimum transfer is ₦50.') : offer(f, transfer(who, n)));
    }
    return null;
  }

  /* ---- the phone's keyboard ----
     The chat types on it when it plays by itself, and it opens for a visitor with a mouse. A real phone brings its own.
     It is only drawn: typing goes to the message box, so screen readers and the Tab key pass it by. */
  const FACES = {
    grid: ['M-6.3-7.9h3.6q1.6 0 1.6 1.6v3.6q0 1.6-1.6 1.6h-3.6q-1.6 0-1.6-1.6v-3.6q0-1.6 1.6-1.6zM2.7-7.9h3.6q1.6 0 1.6 1.6v3.6q0 1.6-1.6 1.6H2.7q-1.6 0-1.6-1.6v-3.6q0-1.6 1.6-1.6zM-6.3 1.1h3.6q1.6 0 1.6 1.6v3.6q0 1.6-1.6 1.6h-3.6q-1.6 0-1.6-1.6V2.7q0-1.6 1.6-1.6zM2.7 1.1h3.6q1.6 0 1.6 1.6v3.6q0 1.6-1.6 1.6H2.7q-1.6 0-1.6-1.6V2.7q0-1.6 1.6-1.6z'],
    sticker: ['M1.5 8H-3.8C-6.2 8-8 6.200-8 3.800V-3.800C-8-6.200-6.200-8-3.800-8H3.800C6.200-8 8-6.200 8-3.800V1.500M1.500 8c.5 0 1-.2 1.400-.6L7.400 2.900c.4-.4.6-.9.6-1.400M1.500 8V4.800c0-2 1.300-3.300 3.300-3.300H8M-3.300-2.800h.01M3-2.800h.01M-3.200.3c.8 1.200 1.800 1.700 3 1.700', 1.75],
    clip: ['M-3-7.500H-5.300c-.7 0-1.200.5-1.200 1.200V6.800c0 .7.5 1.200 1.200 1.200H5.300c.7 0 1.200-.5 1.200-1.200V-6.300c0-.7-.5-1.200-1.200-1.200H3M-3-8.500h6v3H-3ZM-3.200-1H3.200M-3.200 2.500H3.200', 1.7],
    shift: ['M0-7.600 8.300.6H4.150V7.600H-4.150V.6H-8.300Z', 1.4, 'currentColor'],
    del: ['M-9 0-4.300-7.200H9V7.200H-4.300ZM-1.150-2.900 4.650 2.900M4.650-2.900-1.150 2.900', 1.75],
    smile: ['M0-9.100a9.100 9.100 0 1 0 0 18.200A9.100 9.100 0 0 0 0-9.100ZM-3.500-2.700h.01M3.500-2.700h.01M-4.300 2.200C-3.300 4.200-1.800 5.100 0 5.100s3.300-.9 4.300-2.900', 1.9],
    ok: ['M-3.200-5-8.200 0-3.200 5M-8.200 0H6.700A1.600 1.600 0 0 0 8.300-1.600V-4.600', 1.75],
    space: ['M-7-2V2.500H7V-2', 2]
  };
  const drawn = k => {
    const [d, line, fill] = FACES[k];
    return shape('svg', { viewBox: '-12 -12 24 24' }, shape('path', line ? { d, fill: fill || 'none', stroke: 'currentColor', 'stroke-width': line, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' } : { d, fill: 'currentColor' }));
  };
  const place = (n, spot) => { ['x', 'y', 'w', 'h'].forEach((k, i) => { if (spot[i] !== undefined) n.style.setProperty('--' + k, spot[i]); }); return n; };
  function board(kind) {
    const b = el('div', 'kb', el('div', 'tools', el('i', '', drawn('grid')), el('i', '', drawn('sticker')), el('i', '', 'GIF'), el('i', '', drawn('clip')), el('i', '', icon('i-mic'))));
    const key = (c, x, y, w, h, cls, face) => { const n = place(el('i', 'k ' + cls, face || c), [x, y, w, h]); n.dataset.k = c; b.append(n); };
    b.dataset.kb = kind;
    b.setAttribute('aria-hidden', 'true');
    if (kind === 'num') {
      [['1', '2', '3', '-'], ['4', '5', '6', ' '], ['7', '8', '9', 'del'], [',', '0', '.', 'ok']].forEach((r, j) => r.forEach((c, i) => key(c, 4 + i * 89.5, 42 + j * 51, 83.5, 45,
        c === 'ok' ? 's go' : /\d/.test(c) ? '' : 's', c === '-' ? '−' : c === ' ' ? drawn('space') : FACES[c] ? drawn(c) : c)));
      return b;
    }
    [['1234567890', 40, 31], ['qwertyuiop', 77, 37], ['asdfghjkl', 120, 37], ['zxcvbnm', 163, 37]].forEach(([row, y, h]) => {
      const x = (360 - row.length * 35.7 + 5) / 2;
      [...row].forEach((c, i) => key(c, x + i * 35.7, y, 30.7, h, /\d/.test(c) ? 'n' : 'l'));
    });
    key('shift', 4, 163, 48.55, 37, 's sh', drawn('shift'));
    key('del', 307.45, 163, 48.55, 37, 's', drawn('del'));
    key('sym', 4, 206, 48.55, 37, 's r', '?123');
    key(',', 57.55, 206, 30.7, 37, 's');
    key('emoji', 93.25, 206, 30.7, 37, '', drawn('smile'));
    key(' ', 128.95, 206, 137.8, 37, 'sp', 'English');
    key('.', 271.75, 206, 30.7, 37, 's');
    key('ok', 307.45, 206, 48.55, 37, 's go', drawn('ok'));
    b.append(el('div', 'words'), el('i', 'pop'));
    return b;
  }
  const boards = { abc: board('abc'), num: board('num') }, strip = $('.words', boards.abc), pop = $('.pop', boards.abc);
  screen.append(boards.abc, boards.num);
  let lifted = '', lit = null, dark = 0, later = 0;
  // Which keyboard is up: 'abc', 'num' or none.
  function lift(kind) {
    clearTimeout(later);
    if (lifted === kind) return;
    lifted = kind;
    ['abc', 'num'].forEach(k => screen.classList.toggle(k + '-up', k === kind));
    raise(kind === 'abc');
    if (kind === 'num' && sheet) sheet.reveal();
    unlight();
  }
  // Lights a key. A held key stays lit until it is let go.
  function press(kind, c, hold) {
    unlight();
    lit = $$('.k', boards[kind]).find(n => n.dataset.k === c.toLowerCase());
    if (!lit) return;
    lit.classList.add('dn');
    if (kind === 'abc' && /^[a-z]$/i.test(c)) {
      const x = parseFloat(lit.style.getPropertyValue('--x')), y = parseFloat(lit.style.getPropertyValue('--y'));
      pop.textContent = c;
      place(pop, [Math.min(Math.max(x - 5, 2), 317.3), y - 46]).classList.add('on');
    }
    if (!hold) dark = setTimeout(unlight, 110);
  }
  function unlight() {
    clearTimeout(dark);
    if (lit) lit.classList.remove('dn');
    pop.classList.remove('on');
    lit = null;
  }
  // The strip above the keys: words while the chat types by itself, messages it understands for a visitor.
  const FILM = 'Send 5k to Ada', GUESS = '|So She See|See Send Set|Sent Send Senior|Sends Send Sending|me the it|||to for and|the to this|too to today|the my you|And Ada Are|Ada Add Ad|Ada Adam Adaeze'.split('|');
  const TRY = ['2k airtime', 'bill', 'balance', 'send 5k to Ada', '3k to Chinedu', 'data', 'history', 'menu', 'help', 'add money', 'account details', 'cancel'];
  function suggest() {
    const typed = box.value.toLowerCase().trimStart(), own = now.film && !now.over && !now.hurry;
    const list = own ? (GUESS[box.value.length] || '').split(' ').filter(Boolean) : TRY.filter(t => t.toLowerCase().startsWith(typed) && t.toLowerCase() !== typed).slice(0, 3);
    strip.replaceChildren(...list.map(t => el('i', '', t)));
    boards.abc.classList.toggle('say', !!list.length);
    boards.abc.classList.toggle('caps', !box.value); // a message starts with a capital letter
  }
  function hit(c) {
    if (c === 'ok') { bar.requestSubmit(); return; }
    if (c === 'shift') { boards.abc.classList.toggle('caps'); return; }
    if (c === 'sym' || c === 'emoji') return;
    const caps = boards.abc.classList.contains('caps'), from = box.selectionStart, to = box.selectionEnd;
    if (c === 'del') box.setRangeText('', from === to ? Math.max(0, from - 1) : from, to, 'end');
    else if (box.value.length < box.maxLength) box.setRangeText(caps ? c.toUpperCase() : c, from, to, 'end');
    box.dispatchEvent(new Event('input'));
  }
  boards.abc.addEventListener('mousedown', e => {
    e.preventDefault(); // the message box keeps the cursor
    const word = e.target.closest('.words i'), key = e.target.closest('.k');
    if (document.activeElement !== box) box.focus({ preventScroll: true });
    if (word) { box.value = word.textContent; box.dispatchEvent(new Event('input')); } else if (key) { if (mouse.matches) press('abc', boards.abc.classList.contains('caps') ? key.dataset.k.toUpperCase() : key.dataset.k); hit(key.dataset.k); }
  });

  /* ---- playing by itself ---- */
  async function tapAt(f, node) {
    if (f.hurry) throw STOP;
    const a = node.getBoundingClientRect(), b = screen.getBoundingClientRect(), dot = el('span', 'finger');
    dot.style.left = `${a.left - b.left + a.width / 2}px`;
    dot.style.top = `${a.top - b.top + a.height / 2}px`;
    screen.append(dot);
    try {
      await wait(f, 260);
      node.classList.add('down');
      await wait(f, 160);
    } finally {
      node.classList.remove('down');
      setTimeout(() => dot.remove(), 220);
    }
    if (f.hurry) throw STOP;
  }
  // The cursor in the message box, which a browser only shows to someone who is typing.
  const ruler = document.createElement('canvas').getContext('2d');
  function cursor() {
    ruler.font = '400 18px "Zitch Chat", Roboto, sans-serif';
    bar.style.setProperty('--x', ruler.measureText(box.value).width);
  }
  async function film(f) {
    const p = transfer(PEOPLE.ada, 5000);
    clear();
    account.undo(filmed);
    filmed = p;
    if (f.again && account.stop(p)) account.reset(); // Play again was pressed, and the day's limit has no room for it
    // Until its message is sent, it stops where it is when a visitor touches the phone.
    const beat = async ms => { await wait(f, ms); if (f.hurry) throw STOP; };
    try {
      await beat(700);
      cursor();
      bar.classList.add('playing');
      lift('abc');
      suggest();
      await beat(520);
      for (const c of FILM) {
        press('abc', c);
        box.value += c;
        cursor(); typing();
        await beat(c === ' ' ? 120 : 78);
      }
      await beat(380);
      await tapAt(f, sendBtn);
    } finally { letGo(); }
    await send(f, outgoing(FILM));
    lift('');
    const asked = await offer(f, p);
    if (!asked.buttons.length) return; // the app phone has used up the day's limit, and the answer says so
    // The first message shows as soon as the phone peeks into view. The form waits until most of it is on screen.
    f.need = Math.min(0.5, 0.8 * innerHeight / phone.offsetHeight);
    await wait(f, 1900);
    await tapAt(f, asked.buttons[0]);
    const s = await openSheet(f, pinForm(p), asked.buttons[0]);
    await wait(f, 700);
    await tapAt(f, s.cta);
    await s.submit(f);
    await wait(f, 1900);
    await tapAt(f, s.cta);
    await s.submit(f);
  }
  // The film's own words leave the message box, at once when a visitor wants it.
  function letGo() {
    if (!bar.classList.contains('playing')) return;
    bar.classList.remove('playing');
    box.value = '';
    typing();
  }
  // Someone touched the phone while it was playing: finish what is on screen and hand it over.
  function yieldToVisitor() {
    if (!now.film || now.over) return;
    paused = false;
    now.hurry = true;
    letGo();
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
    const owed = sheet && sheet.owes;
    if (sheet) sheet.close(true);
    $$('.viewer', screen).forEach(n => n.remove());
    screen.classList.remove('on-dark');
    shut(false);
    return run(async f => { await deliver({ hurry: true }, owed); return answer(f, text); }, { fresh: true });
  }

  /* ---- controls ---- */
  function controls() {
    phone.classList.toggle('held', !!now.film && !now.over && held());
    if (!control) return;
    const on = !!now.film && !now.over && !now.hurry;
    const [text, i] = on ? (paused ? ['Play', 'i-play'] : ['Pause', 'i-pause']) : played ? ['Play again', 'i-again'] : ['Play', 'i-play'];
    if (control.lastElementChild.textContent !== text) {
      control.lastElementChild.textContent = control.title = text;
      $('use', control).setAttribute('href', '#' + i);
    }
  }
  let played = false;
  function play(again) {
    paused = false;
    played = true;
    if (sheet) sheet.close(true);
    return run(film, { film: true, fresh: true, again });
  }
  function typing() {
    const some = !!box.value.trim();
    bar.classList.toggle('typing', some);
    sendBtn.disabled = !some;
    if (lifted === 'abc') suggest();
  }

  // The drawn keyboard opens with the message box for a visitor with a mouse, shows the keys they press, and goes away after sending.
  const KEYS = { Backspace: 'del', Enter: 'ok' };
  let down = false;
  box.addEventListener('input', typing);
  box.addEventListener('focus', () => {
    yieldToVisitor();
    if (box.value) box.select();
    lift(mouse.matches ? 'abc' : '');
    suggest();
  });
  box.addEventListener('click', () => { if (mouse.matches) { lift('abc'); suggest(); } });
  box.addEventListener('keydown', e => {
    if (!mouse.matches || e.ctrlKey || e.metaKey || e.altKey || !(KEYS[e.key] || e.key.length === 1)) return;
    lift('abc');
    suggest();
    press('abc', KEYS[e.key] || e.key, true);
  });
  box.addEventListener('keyup', () => { if (lit) dark = setTimeout(unlight, 60); });
  document.addEventListener('pointerdown', () => { down = true; }, true);
  ['pointerup', 'pointercancel'].forEach(t => document.addEventListener(t, () => { down = false; }, true));
  // It waits for the click that took the cursor away, so nothing moves from under the pointer.
  box.addEventListener('blur', () => {
    const away = () => { if (lifted === 'abc' && document.activeElement !== box) lift(''); };
    if (down) document.addEventListener('pointerup', () => setTimeout(away), { once: true }); else away();
  });
  bar.addEventListener('submit', e => {
    e.preventDefault();
    const text = box.value.trim();
    if (!text) return;
    box.value = '';
    typing();
    clearTimeout(later);
    later = setTimeout(() => { if (lifted === 'abc') lift(''); }, 800);
    say(text);
  });
  if (control) {
    control.addEventListener('click', () => {
      if (now.film && !now.over && !now.hurry) { paused = !paused; controls(); } else play(true);
    });
  }
  document.addEventListener('visibilitychange', controls);

  // Text boxes are 16px on touch screens (smaller ones make the page zoom) and scaled to the size they should have.
  // Somebody who reads further up keeps their place when the phone is turned.
  let scale = 0;
  if ('ResizeObserver' in window) new ResizeObserver(() => {
    const k = screen.clientWidth / 360;
    phone.style.setProperty('--k', String(k));
    thread.scrollTop = scale && below.classList.contains('on') ? was * k / scale : thread.scrollHeight;
    scale = k;
  }).observe(screen);

  /* ---- begin ---- */
  thread.classList.add('live');
  const early = box.value;
  clear();
  if (early) { box.value = early; typing(); }
  if (calm.matches) {
    // No movement: the finished conversation is there from the start, and works.
    const p = transfer(PEOPLE.ada, 5000);
    put(outgoing(FILM)).ticks(3);
    const asked = put(incoming(card(p))).buttons[0];
    settle(p);
    asked.setAttribute('aria-disabled', 'true');
    put(response('Use PIN', { ...pinForm(p), seen: true })).ticks(2);
    deliver({ hurry: true }, p);
  } else {
    if (control) control.hidden = false;
    let first = true;
    const look = new IntersectionObserver(list => {
      seen = list[list.length - 1].intersectionRatio;
      if (first && seen >= 0.2) { first = false; if (!now.film && !now.fresh && document.activeElement !== box) play(); }
      controls();
    }, { threshold: [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1] });
    look.observe(phone);
  }
})();

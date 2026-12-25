/* zitch.ng: the app phone on the home page (#app).
 *
 * This is the Zitch app drawn by the page itself: Home, Send money, Airtime, Electricity,
 * the confirm and PIN sheets, the receipt, History and Add money, in the app's own words and
 * sizes (app.css). The money is Zitch.account (account.js), which the WhatsApp phone uses too.
 * Home is already in index.html, so it shows before this file arrives.
 *
 * `stack` holds the open screens, Home first. open() lays one on top and back() takes it off.
 * After every change refresh() lights the control to press next and marks the current step.
 *
 * Nothing typed here is stored or sent, and the PIN sheet only counts taps.
 */
(() => {
  'use strict';

  const Z = window.Zitch, A = Z && Z.account, app = document.getElementById('app');
  if (!A || !app) return;
  const za = app.querySelector('.za'), home = za.querySelector('.za-home'), bal = home.querySelector('.za-bal');
  const people = Object.values(A.people), calm = () => Z.calm.matches;

  /* ---------- small tools ---------- */

  /* make('button.za-btn', { onclick: pay }, 'Pay'): an element, its properties and what goes in it. */
  function make(what, ...inside) {
    const [tag, ...names] = what.split('.'), e = document.createElement(tag || 'div');
    if (names[0]) e.className = names.join(' ');
    if (tag === 'button') e.type = 'button';
    for (const x of inside.flat(2)) {
      if (x == null || x === false) continue;
      if (x.constructor !== Object) e.append(x);
      else for (const k in x) k in e ? (e[k] = x[k]) : e.setAttribute(k, x[k]);
    }
    return e;
  }
  /* One of the app's icons (the z- symbols in index.html), in dp. */
  function icon(name, size, stroke) {
    const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), u = document.createElementNS(s.namespaceURI, 'use');
    for (const side of ['width', 'height']) s.setAttribute(side, size / 16 + 'em');
    if (stroke) s.setAttribute('stroke-width', stroke);
    u.setAttribute('href', name[0] === '#' ? name : '#z-' + name);
    s.append(u);
    return s;
  }
  /* The app's round tick, size dp across. */
  function tick(size, stroke = 3.2, mark = Math.round(size * .62)) {
    const e = make('span.za-mid.za-tick', icon('check', mark, stroke));
    e.style.setProperty('--s', size / 16 + 'em');
    return e;
  }
  const naira = n => '₦' + Z.whole(Number.isInteger(n) ? n : n.toFixed(2));
  const grouped = v => v.replace(/^\d+/, d => Z.whole(Number(d)));
  /* A bank or a disco as a coloured square (size dp) with two letters (type dp), which is what the app shows without a logo. */
  function logo(name, size = 38, type = size * .36) {
    const e = make('span.za-mid.za-logo', { 'aria-hidden': 'true' }, (/\((\w\w)/.exec(name) || /^(\w)\w* (\w)/.exec(name) || [0, name.slice(0, 2)]).slice(1).join('').toUpperCase());
    e.style.fontSize = type / 16 + 'em';
    e.style.setProperty('--s', size / type + 'em');
    e.style.background = DISCOS[name];
    return e;
  }
  /* A bank's own logo on a white tile (size dp), as the app shows it. */
  function bankLogo(name, size) {
    const e = make('span.za-mid.za-own', make('img', { src: `assets/banks/${BANKS[name]}.png`, alt: '' }));
    e.style.setProperty('--s', size / 16 + 'em');
    return e;
  }
  const button = (text, press, extra) => make('button.za-mid.za-btn', { onclick: press }, extra, text);

  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const day = d => d.getDate() + ' ' + MONTHS[d.getMonth()];
  const clock = p => p.at.replace(/^0/, '').replace(' ', '').toLowerCase();
  const when = p => (['Today', 'Yesterday'][p.back] || day(A.day(p.back))) + ' · ' + clock(p);

  const BANKS = { 'Access Bank': 'access-bank', GTBank: 'guaranty-trust-bank', 'Zenith Bank': 'zenith-bank', UBA: 'united-bank-for-africa', 'First Bank': 'first-bank-of-nigeria', FCMB: 'first-city-monument-bank', 'Fidelity Bank': 'fidelity-bank', 'Wema Bank': 'wema-bank', OPay: 'paycom', PalmPay: 'palmpay', Kuda: 'kuda-bank', 'Moniepoint MFB': 'moniepoint-mfb-ng', 'Sterling Bank': 'sterling-bank', 'Union Bank': 'union-bank-of-nigeria', 'Stanbic IBTC': 'stanbic-ibtc-bank', Ecobank: 'ecobank-nigeria' };
  const DISCOS = { 'Ikeja (IKEDC)': '#e08a00', 'Eko (EKEDC)': '#1e5bb8', 'Abuja (AEDC)': '#0b7a3b', 'Kano (KEDCO)': '#7a1fa2', 'P/H (PHED)': '#c0392b', 'Jos (JED)': '#16667e', Kaduna: '#0b4da2', 'Enugu (EEDC)': '#1a8e5f', 'Ibadan (IBEDC)': '#6c2fb3' };
  /* The icon and colour of a payment, from its name. */
  const LOOKS = [[/airtime/i, 'airtime', 'teal'], [/data/i, 'data', 'blue'], [/cable|tv/i, 'tv', 'violet'], [/elect/i, 'bills', 'gold'], [/transfer/i, 'send', 'teal'], [/fund/i, 'deposit', 'leaf'], [/./, 'wallet', 'leaf']];

  /* ---------- screens, and going back ---------- */

  const stack = [{ el: home, step: () => 0, next: () => tile({ send: 'Transfer', airtime: 'Airtime', light: 'Electricity' }[flow]) }];
  const top = () => stack[stack.length - 1];
  const tabs = [...app.querySelectorAll('[role="tab"]')];
  let flow = 'send';

  /* Light the control to press next, and mark the step the visitor has reached. */
  function refresh() {
    const s = top(), lit = s.next && s.next(), steps = document.querySelectorAll(`#flow-${flow} li`);
    const at = [...stack].reverse().find(x => x.step).step(steps.length);
    for (const e of za.querySelectorAll('.za-next')) if (e !== lit) e.classList.remove('za-next');
    if (lit && !lit.classList.contains('za-next')) {
      lit.classList.add('za-next');
      const line = lit.closest('.za-side'); // a row that scrolls sideways: show all of it
      if (line) line.scrollLeft = lit.offsetLeft - line.offsetLeft + lit.offsetWidth + 9 - line.clientWidth;
    }
    steps.forEach((li, i) => (i === at ? li.setAttribute('aria-current', 'step') : li.removeAttribute('aria-current')));
  }
  function pick(name) {
    flow = name;
    for (const t of tabs) {
      const on = t.id === 'tab-' + name;
      t.setAttribute('aria-selected', on);
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
    }
  }

  /* A page comes in from the right and a sheet from below. Nothing moves for people who asked for less movement. */
  function slide(el, out) {
    if (calm()) return;
    const sheet = el.querySelector('.za-sheet'), far = sheet ? 'translateY(100%)' : 'translateX(28%)';
    const how = { duration: out ? 170 : 280, easing: 'cubic-bezier(.2,.8,.2,1)', fill: out ? 'forwards' : 'backwards' }; // or it stands in its place for a moment before it comes in
    const go = (what, frames) => what.animate(out ? frames.reverse() : frames, how);
    if (sheet) go(el.firstChild, [{ opacity: 0 }, { opacity: 1 }]);
    return go(sheet || el, sheet ? [{ transform: far }, { transform: 'none' }] : [{ transform: far, opacity: 0 }, { transform: 'none', opacity: 1 }]);
  }
  function drop(s, quick) {
    clearTimeout(s.timer);
    s.el.inert = true;
    const going = !quick && slide(s.el, true);
    if (going) going.onfinish = () => s.el.remove();
    else s.el.remove();
  }
  const focus = e => e && e.focus({ preventScroll: true });
  /* A press is meant for the screen it is made on. For a moment after a change nothing takes one, or a double tap would also press what has just come under the finger. */
  let resting;
  function rest() {
    za.classList.add('za-rest');
    clearTimeout(resting);
    resting = setTimeout(() => za.classList.remove('za-rest'), 350);
  }
  za.addEventListener('mousedown', e => { if (e.target === za) e.preventDefault(); }); // nor may that press take the cursor out of a box

  /* s: { el, step(steps), next(), draw(), busy } */
  function open(s) {
    rest();
    shutPad();
    s.from = document.activeElement;
    top().el.inert = true;
    stack.push(s);
    za.append(s.el);
    slide(s.el);
    focus(s.el.querySelector('.za-title'));
    refresh();
  }
  function back() {
    if (stack.length < 2 || top().busy) return;
    rest();
    shutPad();
    const s = stack.pop(), now = top();
    drop(s);
    now.el.inert = false;
    if (now.away) now.away(false);
    if (now.el === home && A.past.some(p => !seen.has(p))) drawHome(); // only for new payments: a row that was pressed keeps the focus
    focus(s.from && s.from.isConnected && now.el.contains(s.from) && !s.from.disabled ? s.from : now.el.querySelector('.za-title'));
    refresh();
  }
  /* Straight to Home, from wherever the visitor is. After a payment its new rows come into view, under the new balance. */
  function goHome(paid) {
    const inside = stack.length > 1 && za.contains(document.activeElement); // pressed in the phone, and not on a tab beside it
    rest();
    shutPad();
    while (stack.length > 1) drop(stack.pop(), stack.length > 1);
    home.inert = false;
    drawHome();
    refresh();
    const fresh = paid === true && [...home.querySelectorAll('.za-new')].pop();
    roll.scrollTo({ top: fresh ? roll.scrollTop + fresh.getBoundingClientRect().bottom - roll.getBoundingClientRect().bottom + 14 : 0, behavior: calm() ? 'auto' : 'smooth' });
    if (inside) focus(home.querySelector('.za-title'));
  }

  const title = text => make('h3.za-title', { tabIndex: -1 }, text);
  const page = (name, text, right, ...inside) => make('.za-page', { 'data-screen': name },
    make('.za-fill.za-body', make('.za-row.za-head', make('button.za-mid.za-ib', { 'aria-label': 'Go back', onclick: back }, icon('left', 20)), title(text), right), inside));
  /* A sheet over the screen. A tap on the dark area closes it, as its button does. */
  const sheet = (name, text, ...inside) => make('.za-over', { 'data-screen': name, role: 'dialog', 'aria-label': text },
    make('.za-veil', { onclick: back }),
    make('.za-sheet', make('.za-row.za-head', title(text), make('button.za-mid.za-shut', { 'aria-label': 'Close', onclick: back }, icon('x', 20))), inside));

  /* The short line inside the phone for what only the app itself can do: a name, or a sentence of its own. */
  const toast = make('p.za-toast', { role: 'status' });
  let hush;
  function say(name) {
    toast.textContent = name.endsWith('.') ? name : `${name} ${/[^i]s$/.test(name) ? 'open' : 'opens'} in the app.`;
    clearTimeout(hush);
    hush = setTimeout(() => { toast.textContent = ''; }, 2400);
  }
  /* The app's own notice: a sheet with OK, or a short one that goes by itself. */
  function note(head, text, short) {
    const bad = head === 'Error', ok = !short && button('OK', back);
    const s = { el: make('.za-over', { 'data-screen': 'note', role: 'alertdialog', 'aria-label': head }, make('.za-veil', { onclick: back }),
      make('.za-sheet.za-pop', make(`span.za-mid.za-i${bad ? '.za-bad' : ''}`, make('span.za-mid', icon(bad ? 'x' : 'bell', 26, 2.8))), title(head), make('p', text), ok)), next: () => ok };
    open(s);
    if (short) s.timer = setTimeout(back, 1600);
  }

  /* ---------- boxes to type in ---------- */

  /* clean(text) gives what may stay, or null to keep what was there. The box shows group(value) while nobody types in it. */
  function box(label, hint, clean, changed, group) {
    const show = () => { e.value = group && document.activeElement !== e ? group(e.raw) : e.raw; };
    const e = make('input', { type: 'text', 'aria-label': label, placeholder: hint, autocomplete: 'off', spellcheck: false, onfocus: show, onblur: show });
    e.raw = '';
    e.put = v => { e.raw = v; show(); };
    e.oninput = () => {
      const kept = clean(e.value), after = e.value.length - e.selectionEnd;
      if (kept !== null) e.raw = kept;
      if (e.value !== e.raw) {
        e.value = e.raw;
        const at = Math.max(0, e.raw.length - after);
        e.setSelectionRange(at, at);
      }
      changed();
    };
    return e;
  }
  /* The same for numbers: the phone's number pad comes up instead of the visitor's own keyboard. */
  const number = (...of) => Object.assign(box(...of), { inputMode: 'none', pad: true });
  const digits = max => v => v.replace(/\D/g, '').slice(0, max);
  /* A phone number, also one that comes as +234 906 283 1750, the way the app takes it. */
  const cell = v => v.replace(/\D/g, '').replace(/^(2340?)?(?=[789]\d{9}$)/, '0').slice(0, v.replace(/\D/g, '')[0] === '2' ? 14 : 11);
  /* An amount as the app takes it: 5000, 5,000 or 50.25, and never a zero in front. */
  const amount = t => {
    const v = t.trim().replace(/^(₦|NGN|N)\s*/i, '');
    return !v ? '' : v.replace(/,/g, '').length < 13 && /^(\d+(\.\d{0,2})?|\.\d{0,2}|\d{1,3}(,\d{3})+(\.\d{0,2})?)$/.test(v) ? v.replace(/,/g, '').replace(/^0+(?=\d)/, '') : null;
  };
  /* Fill a line anew only when it says something else: a button in it that is being pressed, or has the focus, has to stay the one it is. */
  function renew(line, ...inside) {
    const next = make('p', ...inside);
    if (next.innerHTML !== line.innerHTML) line.replaceChildren(...next.childNodes);
  }
  const typed = input => make('span.za-type', input);
  /* A label, and how far (dp) it stands below what comes before it. */
  function label(text, gap = 0) {
    const e = make('p.za-lab', text);
    e.style.marginTop = gap / 13 + 'em';
    return e;
  }
  const field = (input, before, after) => make('label.za-f' + (input.withGo ? '.za-sum' : ''), label(input.ariaLabel || input.getAttribute('aria-label')), make('span.za-row.za-box', before, typed(input), after));

  const finder = input => make('label.za-row.za-box', icon('search', 18), typed(input));

  /* The line under an amount: the balance, or what is wrong. */
  function hint(line, sum, least, total = sum) {
    const low = sum > 0 && sum < least, over = !low && total > A.balance;
    line.className = 'za-hint' + (low || over ? ' za-no' : '');
    renew(line, ...low ? ['Minimum amount is ', make('b', naira(least))]
      : over ? ['Insufficient balance', make('button.za-link', { 'aria-label': 'Add money', onclick: addMoney }, '+ Add money')]
        : ['Balance: ', make('b', naira(A.balance))]);
    return sum >= least && !over;
  }
  /* Two choices side by side. */
  function either(what, kind, names, chosen) {
    const all = names.map((n, i) => make('button.za-mid', { role: 'radio', 'aria-checked': String(!i), onclick: () => { all.forEach((b, j) => b.setAttribute('aria-checked', i === j)); chosen(i); } }, n));
    return make('.za-seg' + kind, { role: 'radiogroup', 'aria-label': what }, all);
  }
  /* A bordered row of someone or something to pick. */
  const choice = (mark, name, sub, press, end) => make('button.za-row', { onclick: press }, mark, make('span.za-fill', make('b', name), sub && make('small', sub)), end);
  const face = name => make('span.za-mid.za-av', { 'aria-hidden': 'true' }, name.split(' ').map(w => w[0]).join(''));

  /* ---------- the phone's own number pad ---------- */

  let pad = null, padFor = null, held = false;
  function openPad(input) {
    padFor = input;
    if (!pad) {
      const key = k => {
        const [name, mark] = { '-': ['Hyphen', '–'], ' ': ['Space', icon('gap', 22)], del: ['Delete', icon('del', 22, 1.6)], ',': ['Comma', ','], done: ['Done', icon('check', 22, 2.2)] }[k] || [k, k];
        return make('button.za-mid' + (k === 'done' ? '.za-enter' : name === k && k !== '.' ? '' : '.za-odd'), { 'aria-label': name, tabIndex: -1, onclick: () => type(k) }, typeof mark === 'string' ? make('b', mark) : mark);
      };
      pad = make('.za-pad', { role: 'group', 'aria-label': 'Number pad', onmousedown: e => e.preventDefault() }, [...'123- '.slice(0, 4), ...'456 ', ...'789', 'del', ',', '0', '.', 'done'].map(key));
      za.append(pad);
      rest();
      if (!calm()) pad.animate([{ transform: 'translateY(100%)' }, { transform: 'none' }], { duration: 200, easing: 'cubic-bezier(.2,.8,.2,1)', fill: 'backwards' });
    }
    // Bring the box above the pad, and the Continue button with it when both fit.
    const layer = top().el, room = layer.querySelector('.za-body'), low = pad.offsetHeight ? za.getBoundingClientRect().bottom - pad.offsetHeight : 0;
    layer.classList.add('za-typing');
    const line = input.closest('.za-box').getBoundingClientRect(), go = input.withGo && layer.querySelector('.za-btn').getBoundingClientRect();
    const end = go && go.bottom - line.top < low - room.getBoundingClientRect().top - 24 ? go.bottom : line.bottom;
    if (end > low - 12) room.scrollTo({ top: room.scrollTop + end - low + 12, behavior: calm() ? 'auto' : 'smooth' });
  }
  function shutPad() {
    if (!pad) return;
    const gone = pad;
    pad = padFor = null;
    for (const e of za.querySelectorAll('.za-typing')) e.classList.remove('za-typing');
    const going = !calm() && gone.animate([{ transform: 'none' }, { transform: 'translateY(100%)' }], { duration: 150, fill: 'forwards' });
    gone.inert = true;
    if (going) going.onfinish = () => gone.remove();
    else gone.remove();
  }
  function type(k) {
    const e = padFor;
    if (k === 'done') return leave();
    let from = e.selectionStart;
    if (k === 'del' && from === e.selectionEnd && from > 0) from--;
    e.setRangeText(k === 'del' ? '' : k, from, e.selectionEnd, 'end');
    e.oninput();
  }
  /* Done: the pad goes, and Continue is the next thing a keyboard reaches. */
  function leave() {
    const go = top().el.querySelector('.za-btn');
    if (go && !go.disabled) focus(go); // or the box keeps it, and a press on the box brings the pad back
    rest();
    shutPad();
  }
  // The pad stays until a press is over, or the button under the finger would move away before the click.
  za.addEventListener('focusin', e => { if (e.target.pad) openPad(e.target); else if (!held) shutPad(); });
  za.addEventListener('click', e => { if (!pad && e.target.pad && e.target === document.activeElement) openPad(e.target); });
  document.addEventListener('pointerdown', () => { held = true; }, true);
  document.addEventListener('click', () => { held = false; if (pad && document.activeElement !== padFor) shutPad(); });
  document.addEventListener('keydown', () => { held = false; }, true);

  /* ---------- Home ---------- */

  let hidden = false, started = false, copying;
  const roll = home.querySelector('.za-roll'), seen = new WeakSet(), refs = new WeakMap(), kept = new WeakMap(); // kept: the receipts of what was paid here
  const named = b => b.getAttribute('aria-label') || b.textContent.trim();
  const tile = name => [...home.querySelectorAll('button')].find(b => named(b) === name);

  /* The payments, newest first. The account keeps a fee above its transfer; here the transfer stands first, whichever phone paid it. */
  const FEE = 'Transfer fee', past = () => A.past.map((p, i, all) => (p.what === FEE ? all[i + 1] : i && all[i - 1].what === FEE ? all[i - 1] : p));
  function row(p, end) {
    const [, name, color] = LOOKS.find(([re]) => re.test(p.what));
    return make('button.za-row.za-txn', { onclick: () => receipt(old(p)) }, make('span.za-mid.za-i.za-' + color, icon(name, end ? 17 : 20, 2)),
      make('span.za-fill', make('b', p.what), make('small', when(p))),
      make('span.za-end', make('b' + (p.out ? '' : '.za-lime'), (p.out ? '-' : '+') + naira(p.amount)), make('small', 'Successful')), end);
  }
  function drawHome() {
    const [whole, part] = Z.money(A.balance).split('.');
    bal.replaceChildren(...hidden ? ['₦ ••••••'] : [whole, make('span', '.' + part)]);
    const all = past(), rows = all.slice(0, 4).map(p => row(p, icon('right', 15)));
    home.querySelector('.za-act').replaceChildren(...rows);
    if (top().el !== home) return; // a payment lights its rows when Home is back
    all.forEach((p, i) => { if (!seen.has(p) && !p.back && rows[i] && started) rows[i].classList.add('za-new'); seen.add(p); });
  }
  function copied() {
    if (copying) return;
    copying = make('span.za-row.za-copied', { role: 'status' }, icon('check', 12, 2.6), make('b', 'Account number copied'));
    home.querySelector('.za-acct').after(copying);
    setTimeout(() => { copying.remove(); copying = null; }, 1300);
  }
  function eye() {
    hidden = !hidden;
    const b = home.querySelector('.za-eye');
    b.setAttribute('aria-label', hidden ? 'Show balance' : 'Hide balance');
    b.replaceChildren(icon(hidden ? 'eyeoff' : 'eye', 16));
    drawHome();
  }
  /* The buttons on Home and in the bar under it. What only the app itself can do gets the short line. */
  function tap(e) {
    const b = e.target.closest('button');
    if (!b || b.classList.contains('za-txn')) return;
    const name = named(b), go = { Transfer: send, 'Add Money': addMoney, History: history, 'Recent activity: See all': history, Airtime: airtime, Electricity: electricity,
      Home: goHome, 'Hide balance': eye, 'Show balance': eye }[name] || (b.matches('.za-acct') && copied);
    if (go) go();
    else say(b.dataset.say || name);
  }
  home.onclick = tap;

  /* ---------- Send money ---------- */

  function send() {
    const LOADING = 'Loading bank…';
    let zitch = false, to = null, picked = false, bank = '', said = '', saved = false;
    const s = { step: () => (to ? 2 : 1) };
    const acct = number('Account number', 'Enter 10-digit account number', digits(10), () => check(''));
    const bankBox = box('Bank', '', v => v.slice(0, 30), () => { suggest(); draw(); }, () => bank);
    const tag = box('Zitch tag or phone', '@username / 0801…', v => v.replace(/[^\w@.+-]/g, '').slice(0, 40), () => { to = null; draw(); });
    const sum = Object.assign(number('Amount', 'Enter amount', amount, draw, grouped), { withGo: true }), n = () => Number(sum.raw) || 0;
    const words = box('Note (optional)', "What's it for?", v => v.slice(0, 40), () => {}), search = box('Search by name or account', 'Search by name or account', v => v, listed);

    const mark = make('span'), ideas = make('.za-list.za-sug', { onmousedown: e => e.preventDefault() }), status = make('p', { 'aria-live': 'polite' });
    const all = make('button.za-mid.za-mini', { 'aria-label': 'Select bank', onclick: () => banks(bank, check) }, icon('down', 16));
    const toBank = make('.za-gap', field(acct, icon('bank', 18)), field(bankBox, mark, all), ideas, status);
    const sure = make('button.za-mid.za-sure', { onclick: confirmed }, 'Confirm recipient'), found = make('p.za-status', { 'aria-live': 'polite' }), toZitch = make('.', field(tag, icon('user', 18)), sure, found);
    const card = make('.za-row.za-who', { tabIndex: -1 }), line = make('p'), notes = field(words), go = button('Continue', next);
    const addNote = make('button.za-row.za-link', { onclick: () => { notes.hidden = false; addNote.hidden = true; focus(words); refresh(); } }, icon('plus', 18.5, 2.4), 'Add a note');
    const list = make('.'), find = finder(search), glass = make('button.za-mid.za-ib', { 'aria-label': 'Search by name or account', onclick: () => {
      find.hidden = !find.hidden;
      glass.replaceChildren(icon(find.hidden ? 'search' : 'x', 19));
      search.put('');
      listed();
      if (!find.hidden) focus(search);
    } }, icon('search', 19));
    const book = make('.', make('.za-row.za-book', either('People to pay', '.za-fill', ['Recent transfers', 'Saved beneficiaries'], i => { saved = !!i; listed(); }), glass), find, list);
    notes.hidden = find.hidden = true;

    /* Ask for the name on the account, as the app does at ten digits: at every bank, or at the one chosen. */
    function check(name) {
      clearTimeout(s.timer);
      bank = name;
      to = null;
      said = acct.raw.length === 10 ? LOADING : '';
      if (said) s.timer = setTimeout(() => {
        to = people.find(p => p.acct === acct.raw && (!bank || p.bank === bank)) || null;
        said = to ? '' : bank ? "Couldn't verify this account at that bank." : "Couldn't detect the bank — tap “Bank” to pick it.";
        if (to) bank = to.bank;
        draw();
      }, 900);
      draw();
    }
    function confirmed() {
      if (tag.raw.length < 4) return note('Error', 'Enter the recipient phone number.');
      const name = tag.raw.toLowerCase().replace('@', '');
      to = Object.keys(A.people).includes(name) ? A.people[name] : null;
      if (!to) note('Not found', 'No Zitch user with that detail.');
      draw();
    }
    function choose(p) {
      clearTimeout(s.timer); // or the name of a number typed just before would take this one's place
      to = p;
      picked = !!p;
      if (p) {
        if (!sum.raw) sum.put('5000');
        card.replaceChildren(face(p.name), make('span.za-fill', make('b', p.name), make('small', p.acct + ' · ' + p.bank)), make('button.za-link', { onclick: () => choose(null) }, 'Change'));
      } else check('');
      draw();
      focus(p ? card : s.el.querySelector('.za-title'));
    }
    /* The banks that match what is typed in the Bank box, and the people paid before. */
    function suggest() {
      const text = bankBox.raw.trim(), near = banksLike(text).slice(0, 6);
      ideas.replaceChildren(...near.length ? near.map(b => choice(bankLogo(b, 32), b, '', () => { bankBox.put(''); check(b); focus(all); })) : [make('p.za-none', `No bank matches “${text}”.`)]);
    }
    function listed() {
      const few = saved ? [] : people.filter(p => (p.name + ' ' + p.acct).toLowerCase().includes(search.raw.trim().toLowerCase()));
      list.className = few.length ? 'za-list' : '';
      list.replaceChildren(...few.length ? few.map(p => choice(face(p.name), p.name, p.bank + ' · ' + p.acct, () => choose(p), icon('right', 16))) : [make('p.za-none', saved ? 'No saved beneficiaries yet' : 'No matching recipient')]);
      refresh();
    }
    function draw() {
      const now = document.activeElement, typing = now === bankBox || (!!bankBox.raw && (now === all || ideas.contains(now))), name = to ? [make('b', '✓ ' + to.name)] : [];
      toBank.hidden = zitch || picked;
      toZitch.hidden = !zitch || picked;
      card.hidden = !picked;
      book.hidden = picked;
      if (!typing) bankBox.put('');
      bankBox.placeholder = said === LOADING ? said : !typing ? 'Select bank' : bank ? bank + ' · type to change' : 'Type a bank name';
      renew(mark, bank && !typing ? bankLogo(bank, 26) : icon(typing ? 'search' : 'bank', 18));
      ideas.hidden = !typing || !bankBox.raw.trim();
      status.className = 'za-status' + (said && said !== LOADING ? ' za-row za-no' : '');
      renew(status, ...said ? [make('span.za-fill', said), ...said === LOADING ? [] : [make('button.za-link', { onclick: () => { focus(za); check(bank); } }, 'Try again')]] : zitch ? [] : name);
      sure.hidden = !!to;
      found.replaceChildren(...zitch ? name : []);
      go.disabled = !hint(line, n(), 50) || !to;
      refresh();
    }
    function next() {
      const own = zitch && !picked, fee = own ? 0 : Z.fee(n()).total, total = Z.round2(n() + fee), more = words.raw.trim(), at = own ? [tag.raw, 'Zitch'] : [to.acct, to.bank];
      if (total > A.balance) return note('Error', `You need ${naira(total)} for this transfer: ${naira(n())} plus the ${naira(fee)} bank fee. Your balance is ${naira(A.balance)}.`);
      confirm({ kind: 'transfer', amount: n(), total, lines: [[n(), 'Transfer to ' + to.name], ...fee ? [[fee, FEE]] : []],
        title: 'Confirm transfer', rows: [['To', to.name], ['Account', at[0]], ['Bank', at[1]], ...own ? [] : [['Amount', naira(n())], ['Bank fee', naira(fee)]]],
        pin: `Confirm transfer of ${naira(n())}${fee ? ` + ${naira(fee)} bank fee` : ''}`, wait: 'Sending…', head: 'Money sent', text: `${naira(n())} sent to ${to.name}.`,
        tell: [['Recipient', to.name, at[1] + ' · ' + at[0]], SENDER(), ...more ? [['Note', more]] : [], ...own ? [] : [['Bank fee', naira(fee)], ['Total debited', naira(total)]]] });
    }
    s.el = page('send', 'Send money', null, either('Send to', '', ['To Bank', 'To Zitch'], i => { zitch = !!i; picked = false; acct.put(''); tag.put(''); check(''); }), toBank, toZitch, card,
      field(sum, make('b', '₦')), make('.za-note', addNote, line), notes, go, book);
    for (const e of ['focusin', 'focusout']) toBank.addEventListener(e, () => setTimeout(draw));
    s.draw = draw;
    s.next = () => (!to ? (zitch ? tag.closest('.za-box') : said === LOADING ? null : acct.raw || bank ? acct.closest('.za-box') : list.querySelector('button')) : go.disabled || s.refused === sum.raw ? sum.closest('.za-box') : go);
    pick('send');
    listed();
    draw();
    open(s);
  }

  /* The app's own bank search. Capitals, spaces and dots don't count; a name that starts with it comes first, then a word or an official name that does. */
  function banksLike(typed) {
    const plain = t => t.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim(), t = plain(typed), tight = t.replace(/ /g, '');
    const rank = b => (plain(b).replace(/ /g, '').startsWith(tight) ? 0 : ` ${plain(b)}`.includes(' ' + t) || plain(BANKS[b]).startsWith(t) ? 1 : plain(b).includes(t) ? 2 : 3);
    return Object.keys(BANKS).filter(b => rank(b) < 3).sort((a, b) => rank(a) - rank(b));
  }

  /* Every bank, with a box to search them. */
  function banks(now, chosen) {
    const list = make('.za-pick'), search = box('Search banks', 'Search banks', v => v, draw);
    function draw() {
      const few = banksLike(search.raw);
      list.replaceChildren(...few.length ? few.map(b => make('button.za-row', { onclick: () => { back(); chosen(b); } }, bankLogo(b, 36), make('b.za-fill', b), b === now && icon('check', 18))) : [make('p.za-none', `No bank matches “${search.raw}”.`)]);
    }
    draw();
    open({ el: sheet('banks', 'Select bank', finder(search), list), next: () => list.querySelector('button') });
  }

  /* ---------- Airtime and Electricity ---------- */

  const SENDER = () => ['Sender', A.name, A.bank + ' · ' + A.masked];
  const net = (id, size, name = 'span.za-mid.za-dot') => make(name, icon('net' + id, size));

  /* The app's box for a number paid before: a tag, a list of the last ones, and for phones the contacts. */
  function recent(input, tag, before, menu, contacts) {
    const down = make('button.za-mid.za-mini', { 'aria-label': 'Recent numbers', 'aria-expanded': 'false', onclick: () => toggle(list.hidden) }, icon('down', 20));
    const line = make('span.za-row.za-box.za-rec' + (before ? '.za-pre' : ''), before, typed(input), down, contacts && make('button.za-mid.za-mini', { 'aria-label': 'Choose from contacts', onclick: () => say('Your contacts') }, icon('contacts', 20)));
    const list = make('.za-menu', { hidden: true }, make('p', menu.title), choice(menu.mark, menu.name, menu.sub, () => { toggle(false); menu.pick(); focus(down); }, tick(20)), make('hr'), make('button.za-row.za-link', { onclick: () => { toggle(false); input.put(''); input.oninput(); focus(input); } }, icon('plus', 20.6), menu.other));
    function toggle(on) {
      list.hidden = !on;
      line.classList.toggle('za-open', on);
      down.setAttribute('aria-expanded', on);
      down.replaceChildren(icon(on ? 'up' : 'down', 20));
    }
    input.addEventListener('focus', () => toggle(false));
    list.querySelector('button').classList.add('za-on');
    return make('.za-f', make('.za-row.za-overline', label(input.getAttribute('aria-label')), tag), make('label', line), list);
  }

  function airtime() {
    const spaced = v => v.replace(/^(\d{4})(\d{3})(\d+)$/, '$1 $2 $3'), own = A.netOf(A.phone);
    let id = own, chosen = false;
    const s = { step: () => 1 };
    const phone = number('Phone number', '0801 234 5678', cell, () => { if (!chosen && phone.raw.length > 3) id = A.netOf(phone.raw); draw(); }, spaced);
    const sum = Object.assign(number('Or enter amount', 'Enter amount', amount, draw), { withGo: true }), n = () => Number(sum.raw) || 0;
    const tag = make('span.za-tag', 'My number'), dot = make('span'), line = make('p'), wrong = make('p.za-moved', { role: 'status' }), go = button('Continue', next);
    const nets = Object.keys(A.nets).map(k => make('button', { role: 'radio', onclick: () => { id = k; chosen = true; draw(); } }, net(k, k === '2' ? 34 : 40, 'span.za-mid'), make('b', k === '2' ? 'Glo' : A.nets[k].name)));
    nets.forEach(b => b.firstChild.append(tick(19)));
    const sums = [100, 200, 500, 1000, 2000, 5000].map(v => make('button.za-mid', { onclick: () => { sum.put(String(v)); draw(); } }, naira(v)));

    function draw() {
      const good = /^0[789]\d{9}$/.test(phone.raw), meant = A.netOf(phone.raw);
      nets.forEach((b, i) => b.setAttribute('aria-checked', String(i + 1) === id));
      renew(dot, net(id, id < 3 ? 30 : 24));
      tag.hidden = phone.raw !== A.phone || document.activeElement === phone;
      wrong.hidden = !good || meant === id;
      wrong.textContent = `Check the network. This number suggests ${A.nets[meant].name}. Keep ${A.nets[id].name} if the number was ported.`;
      sums.forEach(b => b.classList.toggle('za-on', b.textContent === naira(n())));
      go.disabled = !hint(line, n(), 50) || !good;
      refresh();
    }
    function next() {
      const name = A.nets[id].name, sender = SENDER();
      confirm({ kind: 'airtime', amount: n(), total: n(), lines: [[n(), 'Airtime - ' + name]], title: 'Confirm airtime', mark: net(id, 15),
        rows: [['Network', name], ['Phone', phone.raw], ['Amount', naira(n())]], pin: `Confirm payment of ${naira(n())}`, wait: 'Authorizing payment…', head: 'Successful',
        text: `Your airtime purchase to ${phone.raw} was successful.`, tell: [sender, ['Type', 'Airtime top-up'], ['Network', name], ['Phone', phone.raw], ['Fee', '₦0']] });
    }
    phone.raw = A.phone;
    phone.onblur();
    s.el = page('airtime', 'Airtime', null, label('Select network'), make('.za-nets', { role: 'radiogroup', 'aria-label': 'Network' }, nets),
      recent(phone, tag, dot, { title: "Numbers you've topped up", mark: net(own, 34), name: spaced(A.phone), sub: A.nets[own].name + ' · My number', other: 'Use another number', pick: () => { phone.put(A.phone); id = own; draw(); } }, true), wrong,
      label('Amount', 26), make('.za-sums', sums), make('.za-soft', field(sum, make('b', '₦'))), line, go);
    for (const e of ['focus', 'blur']) phone.addEventListener(e, () => draw());
    s.draw = draw;
    s.next = () => (!go.disabled && s.refused !== sum.raw ? go : !/^0[789]\d{9}$/.test(phone.raw) ? phone.closest('.za-box') : n() ? sum.closest('.za-box') : sums[4]);
    pick('airtime');
    draw();
    open(s);
  }

  function electricity() {
    const first = Object.keys(DISCOS)[0];
    let disco = first, post = false, who = null, busy = false, failed = false;
    const s = { step: () => (who ? 2 : 1) }, FEE = A.billFee;
    const meter = number('Meter number', 'Enter meter number', digits(13), look), tag = make('span.za-tag', 'Last used');
    const sum = Object.assign(number('Amount', 'Enter amount (min 1,000)', amount, draw, grouped), { withGo: true }), n = () => Number(sum.raw) || 0;
    const known = make('div', { 'aria-live': 'polite' }), fee = make('p.za-fee'), line = make('p'), go = button('Continue', next);
    const tiles = Object.keys(DISCOS).map(d => make('button', { role: 'radio', onclick: () => { disco = d; meter.put(d === first ? A.meter.number : ''); look(); } }, logo(d, 42, 14), make('small', d), tick(16)));
    const side = make('.za-side', { role: 'radiogroup', 'aria-label': 'Disco' }, tiles);
    const more = make('.za-fade', make('button.za-mid', { 'aria-label': 'Scroll to see more discos', onclick: () => side.scrollBy({ left: side.clientWidth * .66, behavior: calm() ? 'auto' : 'smooth' }) }, icon('right', 18, 2.4)));
    side.onscroll = () => { more.hidden = side.scrollLeft + side.clientWidth > side.scrollWidth - 8; };
    const sums = [1000, 2000, 5000, 10000, 20000, 50000].map(v => make('button', { onclick: () => { sum.put(String(v)); draw(); } }, naira(v)));

    /* Ask whose meter it is: at once from ten digits, and after a pause from eight. */
    function look() {
      clearTimeout(s.timer);
      who = null;
      failed = false;
      busy = !!disco && meter.raw.length > 7;
      if (busy) s.timer = setTimeout(() => {
        busy = false;
        if (disco === first && meter.raw === A.meter.number) who = A.meter;
        failed = !who;
        draw();
        if (failed && top() === s) note('Error', 'Could not verify meter number.');
      }, meter.raw.length > 9 ? 900 : 1600);
      draw();
    }
    function draw() {
      tiles.forEach(b => b.setAttribute('aria-checked', b.querySelector('small').textContent === disco));
      tag.hidden = meter.raw !== A.meter.number || document.activeElement === meter;
      renew(known, ...who ? [make('.za-row.za-known', tick(18), make('span.za-fill', make('b', who.name), make('small', who.address)))] : busy ? [make('p.za-status', 'Checking…')] : failed ? [make('button.za-link', { onclick: () => { focus(za); look(); } }, 'Try again')] : []);
      sums.forEach(b => b.classList.toggle('za-on', b.textContent === naira(n())));
      fee.hidden = !n();
      fee.textContent = `Bank fee ${naira(FEE)} · Total ${naira(n() + FEE)}`;
      go.disabled = !hint(line, n(), 1000, n() + (n() && FEE)) || !who;
      refresh();
    }
    function next() {
      const total = n() + FEE, kind = post ? 'Postpaid' : 'Prepaid';
      confirm({ kind: 'electricity', amount: n(), total, lines: [[total, 'Electricity - ' + disco.split(' ')[0]]], title: 'Confirm payment',
        rows: [['Customer', who.name], ['Disco', disco], ['Meter', meter.raw], ['Type', kind], ['Amount', naira(n())], ['Bank fee', naira(FEE)]],
        pin: `Confirm payment of ${naira(total)}`, wait: 'Authorizing payment…', head: post ? 'Payment successful' : 'Token generated', text: `Your ${disco} ${kind.toLowerCase()} purchase was successful.`, token: post ? '' : A.token,
        tell: [SENDER(), ['Customer', who.name], ['Disco', disco], ['Meter', meter.raw], ['Type', kind], ['Bank fee', naira(FEE)], ['Total', naira(total), '', true]] });
    }
    meter.raw = A.meter.number;
    meter.onblur();
    s.el = page('light', 'Electricity', null, label('Select disco', 6), make('.za-discos', side, more), either('Meter type', '', ['Prepaid', 'Postpaid'], i => { post = !!i; look(); }),
      recent(meter, tag, null, { title: 'Recent meter numbers', mark: logo(first, 34, 12), name: A.meter.number, sub: 'Ikeja Electric · ' + A.meter.name, other: 'Use another meter number', pick: () => { meter.put(A.meter.number); disco = first; look(); } }),
      known, label('Amount', 19), make('.za-side.za-sumline', sums), make('.za-soft.za-bare', field(sum, make('b', '₦'))), fee, line, go);
    for (const e of ['focus', 'blur']) meter.addEventListener(e, () => draw());
    s.draw = draw;
    s.next = () => (!disco ? tiles[0] : busy ? null : !who ? meter.closest('.za-box') : !go.disabled && s.refused !== sum.raw ? go : n() ? sum.closest('.za-box') : sums[3]);
    pick('light');
    look();
    open(s);
  }

  /* ---------- confirm, PIN and the payment itself ---------- */

  /* job: the payment for account.pay() and account.stop(), and the words for the sheets and the receipt */
  function confirm(job) {
    const form = top();
    function refuse(why) {
      back();
      form.refused = String(job.amount); // the amount is what has to change
      note('Error', why);
    }
    function pay() {
      const why = A.stop(job);
      if (why) refuse(why);
      else pin(job, s);
    }
    const go = button('Pay ' + naira(job.total), pay, icon('lock', 20, 2.2)), has = make('small');
    const s = { step: n => n - 3, next: () => go, draw: () => { has.textContent = 'Available ' + naira(A.balance); } };
    s.draw();
    s.el = sheet('confirm', job.title,
      make('button.za-mid.za-link.za-usepin', { onclick: pay }, 'Use payment PIN'), make('p.za-big', naira(job.total)),
      make('.za-facts', [...job.rows, ['Total', naira(job.total)]].map(([k, v], i) => make('.za-row', make('p.za-fill', k), !i && job.mark, make('b', v)))),
      label('Payment method'), make('.za-row.za-way', make('span.za-mid.za-i', icon('wallet', 20)), make('span.za-fill', make('b', 'Zitch Wallet'), has), tick(22, 3, 12)), go);
    s.away = on => { s.el.lastChild.hidden = on; };
    s.refuse = refuse;
    open(s);
  }

  /* Only the number of taps is known here, never which keys they were. */
  function pin(job, under) {
    let taps = 0;
    const s = { step: n => n - 2, next: () => (s.busy ? null : keys[4]) };
    const dots = make('.za-dots', { role: 'img', 'aria-label': 'PIN' }, Array.from({ length: 6 }, () => make('i')));
    const key = (name, mark, by) => make('button.za-mid', { 'aria-label': name, onclick: () => tap(by) }, mark);
    const keys = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0].map(d => key('Digit ' + d, make('b', String(d)), 1));
    const under6 = make('.za-keys', keys, key('Delete digit', icon('left', 24), -1)), sub = make('p.za-sub', { 'aria-live': 'polite' }, job.pin);
    function tap(by) {
      if (s.busy || taps + by < 0 || taps + by > 6) return;
      taps += by;
      [...dots.children].forEach((d, i) => d.classList.toggle('za-on', i < taps));
      dots.setAttribute('aria-label', `PIN, ${taps} of 6`);
      if (taps < 6) return;
      s.busy = true;
      refresh();
      s.timer = setTimeout(work, 120);
    }
    /* The Zitch loader turns while the payment goes through. */
    function work() {
      const spin = make('span'), wait = make('.za-busy', spin, make('p', 'Processing…'));
      sub.textContent = job.wait;
      dots.replaceWith(wait);
      under6.remove();
      focus(s.el.querySelector('.za-title'));
      if (window.ZitchLoader) window.ZitchLoader.mount(spin, { height: 70.4 * parseFloat(getComputedStyle(za).fontSize) / 16, decorative: true });
      s.timer = setTimeout(done, calm() ? 700 : 1700);
    }
    function done() {
      const why = A.stop(job); // the WhatsApp phone may have paid while this sheet was open
      if (why) {
        s.busy = false;
        back();
        return under.refuse(why);
      }
      const paid = { ...job, date: new Date(), at: '09:41 AM', ref: A.ref() };
      A.pay(job); // before Home is on top again, so that its new rows wait for the visitor
      kept.set(A.past.find(p => p.what === job.lines[0][1]), paid);
      const gone = stack.splice(1);
      gone.forEach(x => { x.el.inert = true; });
      receipt(paid);
      setTimeout(() => gone.forEach(x => x.el.remove()), calm() ? 0 : 300);
    }
    s.tap = tap;
    s.el = sheet('pin', 'Enter your PIN', sub, dots, under6);
    s.el.classList.add('za-clear');
    under.away(true);
    open(s);
  }

  /* The bar under the app's own pages, with Wallet as the open one. */
  function lowBar() {
    const bar = home.querySelector('.za-foot').cloneNode(true);
    bar.onclick = tap;
    [...bar.querySelectorAll('button')].forEach((b, i) => b.classList.toggle('za-at', i === 1));
    return bar;
  }

  /* ---------- the receipt ---------- */

  /* An earlier payment, with what the list knows about it. */
  function old(p) {
    if (kept.has(p)) return { ...kept.get(p), old: true };
    const to = people.find(x => p.what.endsWith(x.name)), sent = naira(p.amount), fee = to ? Z.fee(p.amount).total : 0;
    const light = /^Electricity/.test(p.what), post = p.kind === 'postpaid';
    if (!refs.has(p)) refs.set(p, p.of && p.of.receipt ? p.of.receipt.slice(-1)[0] : A.ref()); // the chat's own receipt ends with its reference
    return { old: true, amount: p.amount, date: A.day(p.back), at: p.at, ref: refs.get(p), head: !p.out ? 'Money received' : to ? 'Money sent' : 'Payment successful',
      text: to ? `${sent} sent to ${to.name}.` : `${sent} ${p.out ? 'paid' : 'received'} · ${p.what}`,
      token: light && !post && (p.of ? A.token : A.token.split(' ').reverse().join(' ')), // an earlier payment had another token
      tell: [...to ? [['Recipient', to.name, to.bank + ' · ' + to.acct]] : [], ...p.out ? [SENDER()] : [],
        ...to ? [['Fee', naira(fee)], ['Total debited', naira(Z.round2(p.amount + fee))]] : [['Description', p.what]],
        ...light ? [['Meter', A.meter.number], ['Meter type', post ? 'postpaid' : 'prepaid'], ['Customer', A.meter.name], ['Address', A.meter.address]] : []] };
  }
  function receipt(r) {
    const date = day(r.date) + ' ' + r.date.getFullYear();
    const line = ([k, v, more, strong]) => make('.', make('p', k), make('div', make('b' + (strong ? '.za-strong' : ''), v), more && make('small', more)));
    const ticket = make('.za-ticket', make('span.za-tile', icon('coils', 16)),
      make('.za-top', make('p.za-big', naira(r.amount)), make('.za-row.za-ok', tick(20, 3), make('b', 'Successful')), make('p', `${date}, ${r.at}`), make('p', r.text)), make('.za-tear'),
      make('.za-tell', r.token && make('.za-token', make('p', 'TOKEN'), make('b', r.token)), [...r.tell, ['Reference', r.ref]].map(line)));
    const ghost = icon('coil', 16);
    ghost.setAttribute('class', 'za-ghost');
    const paper = make('.za-paper', make('.za-row.za-brand', ghost, make('img.za-logo', { src: 'assets/brand/zitch-whatsapp-teal.png', alt: 'Zitch: Banking on WhatsApp', width: 598, height: 220 }), make('.za-fill'), r.old ? make('p', r.head) : title(r.head)), ticket,
      make('.za-row.za-chat', make('.za-fill', make('.za-row', make('span.za-mid', icon('#i-wa', 12)), make('span', 'ZITCH WHATSAPP BANKING')), make('b', 'Bank wherever you chat'), make('p', 'Send money, buy airtime and check your balance on WhatsApp.'), make('p', make('b', 'zitch.ng'), '\u00a0 · \u00a0+234 906 283 1750')),
        make('.', make('img', { src: 'assets/landing-v3/start-chat-qr.svg', alt: 'Code that opens the Zitch chat', width: 60, height: 60 }), make('small', 'Scan to start'))),
      make('.za-help', make('p', 'Need help? support@zitch.ng'), make('p', 'Keep this receipt for your records.')));
    const act = (name, mark, press) => make('button.za-row', { onclick: press }, icon(mark, 17), make('b', name));
    const done = !r.old && button('Back to home', () => goHome(true));
    const copy = r.old && r.token && button('Copy electricity token', () => note('Copied', 'Electricity token copied.'), icon('copy', 20, 2.2));
    const under = [copy, make('.za-row.za-do', act('Save', 'download', () => say('Save it in the app.')), act('Share', 'share', () => say('Share it in the app.')), act('Copy ref', 'copy', () => note('Copied', 'Reference copied', true))), done && make('.za-done', done)];
    const el = r.old ? page('receipt', 'Transaction receipt', null, paper, under) : make('.za-page.za-slip', { 'data-screen': 'receipt' }, make('.za-fill.za-body', paper), under);
    if (r.old) el.append(lowBar());
    open({ el, step: r.old ? () => 0 : n => n - 1, next: () => done || el.querySelector('.za-ib') });
  }

  /* ---------- History and Add money ---------- */

  function history() {
    const all = make('.');
    const total = (all, out) => naira(Z.round2(all.filter(p => p.out === out).reduce((n, p) => n + p.amount, 0)));
    const month = m => {
      const rows = make('.', m.all.map(p => row(p))), head = make('button.za-row', { 'aria-expanded': 'true', onclick: () => { rows.hidden = !rows.hidden; head.setAttribute('aria-expanded', !rows.hidden); } }, make('b', m.name), icon('down', 16, 2.4));
      return make('.za-month', make('.za-row', make('.za-fill', head, make('p', make('span', 'In: ', make('b', total(m.all, false))), make('span', 'Out: ', make('b', total(m.all, true))))), make('button.za-look', { onclick: () => say('Analysis') }, 'Analysis')), rows);
    };
    const filter = (name, opens) => make('button.za-row', { onclick: () => say(opens) }, make('b.za-fill', name), icon('down', 16, 2.4));
    const s = { step: () => 0, next: () => s.el.querySelector('.za-ib') };
    s.draw = () => {
      const months = {};
      for (const p of past()) {
        const d = A.day(p.back), name = MONTHS[d.getMonth()] + ' ' + d.getFullYear();
        (months[name] = months[name] || { name, all: [] }).all.push(p);
      }
      all.replaceChildren(...Object.values(months).map(month));
    };
    s.draw();
    s.el = page('history', 'Transactions', make('button.za-link', { onclick: () => say('Statement') }, 'Download'), make('.za-row.za-filters', filter('All categories', 'Categories'), filter('All statuses', 'Statuses')), all);
    s.el.append(lowBar());
    open(s);
  }

  function addMoney() {
    const later = (mark, name, text) => make('.za-row.za-later', make('span.za-mid.za-i', icon(mark, 20)), make('span.za-fill', make('b', name), make('small', text)));
    const s = { step: () => 0, next: () => s.el.querySelector('.za-ib') };
    s.el = page('add', 'Add money', null, label('Fund by bank transfer', 6),
      make('.za-fund', make('p', 'Transfer within your account limits from any bank app. Your Zitch balance updates after the payment is confirmed.'), make('hr'), make('small', 'Bank'), make('b', A.bank), make('small', 'Account number'),
        make('b.za-number', A.number.replace(/(\d{3})(\d{3})(\d+)/, '$1 $2 $3')), make('p', A.name), make('button.za-mid.za-btn.za-pale', { onclick: () => note('Copied', 'Account number copied to clipboard') }, icon('copy', 20, 2.2), 'Copy account number')),
      make('.za-row.za-fact', icon('check', 16, 2.6), make('p', 'Use the current account shown here for new bank transfers. Check this page before funding.')),
      label('Other ways to add money', 6), later('bank', 'Cash deposit', 'Coming soon — agent cash deposits are not available yet.'), later('qr', 'Show my QR code', 'Coming soon — use your funding account to receive money.'));
    open(s);
  }

  /* ---------- keys, tabs, and the start ---------- */

  za.addEventListener('keydown', e => {
    const s = top(), typing = e.target.localName === 'input';
    if (typing && (e.key === 'Escape' || e.key === 'Enter')) {
      e.preventDefault(); // or this same Enter would press the button that gets the focus
      leave();
    } else if (e.target.getAttribute('role') === 'radio' && /^Arrow/.test(e.key)) {
      e.preventDefault();
      const all = [...e.target.parentNode.children], to = all[(all.indexOf(e.target) + (/Right|Down/.test(e.key) ? 1 : -1) + all.length) % all.length];
      to.click();
      focus(to);
    } else if (e.key === 'Escape' && stack.length > 1) {
      e.preventDefault();
      back();
    } else if (s.tap && !e.ctrlKey && !e.metaKey && !e.altKey && (/^\d$/.test(e.key) || e.key === 'Backspace')) {
      e.preventDefault();
      s.tap(e.key === 'Backspace' ? -1 : 1);
    }
  });
  tabs.forEach((t, i) => {
    t.onclick = () => { pick(t.id.slice(4)); goHome(); };
    t.onkeydown = e => {
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      const next = tabs[(to + tabs.length) % tabs.length];
      next.click();
      next.focus();
    };
  });
  // Text boxes are 16px, or an iPhone would zoom the page, and are drawn at the phone's scale.
  const scale = () => za.style.setProperty('--k', parseFloat(getComputedStyle(za).fontSize) / 16);
  new ResizeObserver(scale).observe(za);
  scale();
  // What to press next pulses when the phone comes into view.
  new IntersectionObserver(([e]) => za.classList.toggle('za-seen', e.isIntersecting), { threshold: 0.5 }).observe(za);

  za.tabIndex = -1; // a press on an empty spot keeps the keyboard in the phone
  za.append(toast);
  home.inert = false;
  A.watch(() => {
    drawHome();
    for (const s of stack) if (s.draw) s.draw();
  });
  drawHome();
  started = true;
  refresh();
})();

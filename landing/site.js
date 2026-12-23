/* zitch.ng: the header, the app walk-through and the fee calculator.
   chat.js uses Zitch.fee and Zitch.money from here, so load this file first. */
(function () {
  'use strict';

  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var calm = window.matchMedia('(prefers-reduced-motion: reduce)');

  /* ---- money. The same rules as backend/wallet/transfer_fees.py; the site's browser test compares the two. ---- */
  function round2(n) { return Math.round(n * 100) / 100; }
  function money(n) { return '₦' + round2(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function fee(amount) {
    var bank = amount <= 5000 ? 10.75 : amount <= 50000 ? 26.88 : 53.75;
    var duty = amount >= 10000 ? 50 : 0;
    return { bank: bank, duty: duty, total: round2(bank + duty) };
  }
  window.Zitch = { money: money, fee: fee, round2: round2, calm: calm };

  /* ---- header ---- */
  var top = $('.top'), menuBtn = $('.menu-btn'), menu = $('#menu');
  function edge() { if (top) top.classList.toggle('moved', window.scrollY > 4); }
  window.addEventListener('scroll', edge, { passive: true });
  edge();

  function setMenu(open, focus) {
    menu.hidden = !open;
    menuBtn.setAttribute('aria-expanded', String(open));
    menuBtn.textContent = open ? 'Close' : 'Menu';
    top.classList.toggle('open', open);
    if (!open && focus) menuBtn.focus();
  }
  if (menuBtn && menu) {
    menuBtn.addEventListener('click', function () { setMenu(menu.hidden); });
    menu.addEventListener('click', function (e) { if (e.target.closest('a')) setMenu(false); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !menu.hidden) setMenu(false, true); });
    document.addEventListener('click', function (e) { if (!menu.hidden && !top.contains(e.target)) setMenu(false); });
    window.matchMedia('(min-width: 1000px)').addEventListener('change', function (e) { if (e.matches) setMenu(false); });
  }

  // Which section you are reading: in the header on the home page, in the side list on the legal pages.
  var links = $$('.top-nav a[href^="#"], .doc-nav a[href^="#"]');
  if (links.length && 'IntersectionObserver' in window) {
    var seen = {};
    var spy = new IntersectionObserver(function (list) {
      list.forEach(function (e) { seen[e.target.id] = e.isIntersecting; });
      var on = links.filter(function (a) { return seen[a.hash.slice(1)]; }).pop();
      links.forEach(function (a) { if (a === on) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current'); });
    }, { rootMargin: '-45% 0px -50% 0px' });
    links.forEach(function (a) { var t = document.getElementById(a.hash.slice(1)); if (t) spy.observe(t); });
  }

  // The logo's coil turns once when the page opens, and again when you point at it.
  $$('[data-coil]').forEach(function (box) {
    if (!window.ZitchLoader || calm.matches) return;
    try {
      var still = box.firstElementChild;
      box.textContent = '';
      var coil = window.ZitchLoader.mount(box, { height: Number(box.dataset.h) || 36, decorative: true, loops: 1 });
      if (!coil || !box.firstElementChild) { box.replaceChildren(still); return; }
      (box.closest('a') || box).addEventListener('pointerenter', function () { if (coil.replay) coil.replay(1); });
    } catch (e) { /* the picture stays */ }
  });

  /* ---- the app: tap the lit button to move through the real screens ---- */
  var app = $('#app');
  if (app) {
    var tabs = $$('[role="tab"]', app);
    var panels = tabs.map(function (t) { return document.getElementById(t.getAttribute('aria-controls')); });
    var steppers = $$('[data-step]', app);
    var at = panels.map(function () { return 0; });
    var which = 0, steering = 0, arrive;

    var shots = function (i) { return $$('.shot', panels[i]); };
    var strip = function (i) { return $('.strip', panels[i]); };
    var paint = function () {
      var list = shots(which);
      list.forEach(function (s, i) {
        s.classList.toggle('on', i === at[which]);
        if (i === at[which]) s.setAttribute('aria-current', 'step'); else s.removeAttribute('aria-current');
      });
      steppers.forEach(function (b) {
        var to = at[which] + Number(b.dataset.step);
        b.setAttribute('aria-disabled', String(to < 0 || to >= list.length));
      });
    };
    var target = function (i) {
      var s = strip(which), shot = shots(which)[i], pad = parseFloat(getComputedStyle(s).paddingLeft);
      var x = shot.offsetLeft - s.offsetLeft - pad;
      if (window.innerWidth < 700) x = shot.offsetLeft - s.offsetLeft - (s.clientWidth - shot.offsetWidth) / 2;
      return Math.max(0, Math.min(x, s.scrollWidth - s.clientWidth));
    };
    // Light the step nearest to where the strip stands.
    var settle = function (i) {
      if (i !== which || Date.now() < steering) return;
      var s = strip(i), best = 0, gap = Infinity;
      shots(i).forEach(function (_, k) { var d = Math.abs(target(k) - s.scrollLeft); if (d < gap - 1) { gap = d; best = k; } });
      if (best !== at[i] && !(at[i] > best && target(at[i]) === target(best))) { at[i] = best; paint(); }
    };
    // Bring the lit step into view. A move that is cut short is finished, unless the visitor took hold of the strip.
    var steer = function (tries) {
      var i = which, s = strip(i);
      steering = Date.now() + (calm.matches ? 60 : 700);
      s.scrollTo({ left: target(at[i]), behavior: calm.matches ? 'auto' : 'smooth' });
      clearTimeout(arrive);
      arrive = setTimeout(function () {
        if (i !== which || Math.abs(s.scrollLeft - target(at[i])) <= 2) return;
        if (steering && tries) steer(tries - 1); else { steering = 0; settle(i); }
      }, calm.matches ? 80 : 750);
    };
    var go = function (i, focus) {
      var list = shots(which);
      if (i < 0 || i >= list.length) return;
      at[which] = i;
      paint();
      steer(3);
      if (focus) { var hot = $('.hot', list[i]); if (hot) hot.focus({ preventScroll: true }); }
    };
    var choose = function (i, focus) {
      which = i;
      tabs.forEach(function (t, k) {
        t.setAttribute('aria-selected', String(k === i));
        t.tabIndex = k === i ? 0 : -1;
        panels[k].hidden = k !== i;
      });
      if (focus) tabs[i].focus();
      at[i] = 0;
      strip(i).scrollLeft = 0;
      paint();
    };

    tabs.forEach(function (t, i) {
      t.addEventListener('click', function () { choose(i); });
      t.addEventListener('keydown', function (e) {
        var to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
        if (to === undefined) return;
        e.preventDefault();
        choose((to + tabs.length) % tabs.length, true);
      });
    });
    panels.forEach(function (p, i) {
      p.addEventListener('click', function (e) {
        var hot = e.target.closest('.hot'), shot = e.target.closest('.shot');
        if (!shot) return;
        var n = shots(i).indexOf(shot);
        // e.detail is 0 when the button was pressed with a keyboard: keep the focus moving with the steps.
        if (hot) go(n + 1 < shots(i).length ? n + 1 : 0, e.detail === 0);
        else if (n !== at[i]) go(n);
      });
      // Swiping the strip moves the step too.
      var tick, hold = function (e) { if (e.type !== 'wheel' || e.deltaX) steering = 0; };
      strip(i).addEventListener('pointerdown', hold, { passive: true });
      strip(i).addEventListener('wheel', hold, { passive: true });
      strip(i).addEventListener('scroll', function () {
        if (i !== which || Date.now() < steering) return;
        clearTimeout(tick);
        tick = setTimeout(settle, 90, i);
      }, { passive: true });
      strip(i).addEventListener('keydown', function (e) {
        if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') { e.preventDefault(); go(at[i] + (e.key === 'ArrowRight' ? 1 : -1), document.activeElement.classList.contains('hot')); }
      });
    });
    steppers.forEach(function (b) {
      b.addEventListener('click', function () { if (b.getAttribute('aria-disabled') !== 'true') go(at[which] + Number(b.dataset.step)); });
    });
    choose(0);
  }

  /* ---- fees ---- */
  var form = $('#fee');
  if (form) {
    var MIN = 50, MAX = 5000000;
    var amt = form.elements.amount, range = $('.ticket-range', form), err = $('.ticket-err', form);
    var out = function (k, v) { $('[data-fee="' + k + '"]', form).textContent = v; };
    var whole = function (n) { return n.toLocaleString('en-US'); };
    var toAmount = function (p) {
      var raw = MIN * Math.pow(MAX / MIN, p / 100), step = Math.pow(10, Math.floor(Math.log10(raw))) / 2;
      return Math.min(MAX, Math.max(MIN, Math.round(raw / step) * step));
    };
    var toRange = function (n) { return 100 * Math.log(Math.min(MAX, Math.max(MIN, n)) / MIN) / Math.log(MAX / MIN); };
    var show = function (from) {
      var n = Number(amt.value.replace(/[^\d]/g, '')) || 0;
      var note = n > MAX ? 'The most you can send in a day is ₦5,000,000.' : n && n < MIN ? 'The smallest transfer is ₦50.' : '';
      if (err.textContent !== note) err.textContent = note;
      amt.setAttribute('aria-invalid', String(!!note));
      var ok = n && !note;
      var f = form.elements.to.value === 'bank' ? fee(n) : { bank: 0, duty: 0, total: 0 };
      out('get', ok ? money(n) : '₦0.00');
      out('nip', ok ? money(f.bank) : '₦0.00');
      out('duty', ok ? money(f.duty) : '₦0.00');
      out('total', ok ? money(n + f.total) : '₦0.00');
      if (from !== 'range') range.value = toRange(n || MIN);
      range.style.setProperty('--at', range.value + '%');
      range.setAttribute('aria-valuetext', '₦' + whole(n));
    };
    amt.addEventListener('input', function () {
      // Keep the thousands separators, and the cursor beside the digit it was next to.
      var left = amt.value.slice(0, amt.selectionStart).replace(/\D/g, '').length;
      var digits = amt.value.replace(/\D/g, '').replace(/^0+/, '').slice(0, 9);
      amt.value = digits ? whole(Number(digits)) : '';
      var pos = 0;
      while (left > 0 && pos < amt.value.length) { if (/\d/.test(amt.value[pos])) left--; pos++; }
      amt.setSelectionRange(pos, pos);
      show('text');
    });
    amt.addEventListener('blur', function () { if (!amt.value) { amt.value = whole(MIN); show('text'); } });
    range.addEventListener('input', function () { amt.value = whole(toAmount(Number(range.value))); show('range'); });
    form.addEventListener('change', function (e) { if (e.target.name === 'to') show('to'); });
    form.addEventListener('submit', function (e) { e.preventDefault(); });
    show('text');
  }

  // Closing an answer when another opens is native (details[name]); older browsers get it here.
  var qas = $$('.qa');
  if (qas.length && !('name' in document.createElement('details'))) {
    qas.forEach(function (d) { d.addEventListener('toggle', function () { if (d.open) qas.forEach(function (o) { if (o !== d) o.open = false; }); }); });
  }
  // A link straight to one question opens it.
  function openTarget() {
    var t = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (t && t.tagName === 'DETAILS') t.open = true;
  }
  window.addEventListener('hashchange', openTarget);
  openTarget();
})();

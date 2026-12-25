/* zitch.ng: the header, the fee calculator and what the two phones share.
   The two phones use Zitch.fee and Zitch.money from here, so load this file first. */
(function () {
  'use strict';

  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var calm = window.matchMedia('(prefers-reduced-motion: reduce)');

  /* ---- money. The same rules as backend/wallet/transfer_fees.py; the site's browser test compares the two. ---- */
  function round2(n) { return Math.round(n * 100) / 100; }
  // 12,345.6, by hand: a slow phone needs a millisecond for each toLocaleString.
  function whole(n) { return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ','); }
  function money(n) { return '₦' + whole(round2(n).toFixed(2)); }
  function fee(amount) {
    var bank = amount <= 5000 ? 10.75 : amount <= 50000 ? 26.88 : 53.75;
    var duty = amount >= 10000 ? 50 : 0;
    return { bank: bank, duty: duty, total: round2(bank + duty) };
  }
  window.Zitch = { money: money, whole: whole, fee: fee, round2: round2, calm: calm };

  /* ---- the app phone. If its script cannot be had, its section reads as it does without JavaScript. ---- */
  $$('script[src^="account.js"], script[src^="app.js"]').forEach(function (s) {
    s.addEventListener('error', function () {
      $$('link[href^="app.css"]').forEach(function (link) {
        Array.prototype.forEach.call(link.sheet.cssRules, function (r) {
          if (r.media && /scripting/.test(r.media.mediaText)) r.media.mediaText = /none/.test(r.media.mediaText) ? 'all' : 'not all';
        });
      });
    });
  });

  /* ---- both phones. Tab takes the page to where the next button is at that moment, so what still slides arrives first. ---- */
  $$('.screen').forEach(function (phone) {
    phone.addEventListener('keydown', function (e) {
      if (e.key !== 'Tab' || !phone.getAnimations) return;
      phone.getAnimations({ subtree: true }).forEach(function (a) { if (a.effect.getComputedTiming().endTime < Infinity) a.finish(); });
    }, true);
  });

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
      var coil = window.ZitchLoader.mount(box, { height: Number(box.dataset.h) || 36, decorative: true, loops: 1, fps: 30 });
      if (!coil || !box.firstElementChild) { box.replaceChildren(still); return; }
      (box.closest('a') || box).addEventListener('pointerenter', function () { if (coil.replay) coil.replay(1); });
    } catch (e) { /* the picture stays */ }
  });

  /* ---- fees ---- */
  var form = $('#fee');
  if (form) {
    var MIN = 50, MAX = 5000000;
    var amt = form.elements.amount, range = $('.ticket-range', form), err = $('.ticket-err', form);
    var out = function (k, v) { $('[data-fee="' + k + '"]', form).textContent = v; };
    var toAmount = function (p) {
      var raw = MIN * Math.pow(MAX / MIN, p / 100), step = Math.pow(10, Math.floor(Math.log10(raw))) / 2;
      return Math.min(MAX, Math.max(MIN, Math.round(raw / step) * step));
    };
    var toRange = function (n) { return 100 * Math.log(Math.min(MAX, Math.max(MIN, n)) / MIN) / Math.log(MAX / MIN); };
    var show = function (from) {
      var n = Number(amt.value.replace(/[^\d.]/g, '')) || 0;
      var note = n > MAX ? 'The most a fully verified account can send in a day is ₦5,000,000.' : n && n < MIN ? 'The smallest transfer is ₦50.' : '';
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
      range.setAttribute('aria-valuetext', '₦' + (amt.value || 0));
    };
    amt.addEventListener('input', function () {
      // Keep the thousands separators, two digits of kobo, and the cursor beside the digit it was next to.
      var left = amt.value.slice(0, amt.selectionStart).replace(/[^\d.]/g, '').length;
      var parts = /^(\d*)(\.\d{0,2})?/.exec(amt.value.replace(/[^\d.]/g, ''));
      var digits = parts[1].replace(/^0+/, '').slice(0, 9);
      amt.value = digits ? whole(Number(digits)) + (parts[2] || '') : '';
      var pos = 0;
      while (left > 0 && pos < amt.value.length) { if (/[\d.]/.test(amt.value[pos])) left--; pos++; }
      amt.setSelectionRange(pos, pos);
      show('text');
    });
    amt.addEventListener('blur', function () { if (!amt.value) { amt.value = whole(MIN); show('text'); } });
    range.addEventListener('input', function () { amt.value = whole(toAmount(Number(range.value))); show('range'); });
    form.addEventListener('change', function (e) { if (e.target.name === 'to') show('to'); });
    form.addEventListener('submit', function (e) { e.preventDefault(); });
    show('text');
  }
})();

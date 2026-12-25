/* zitch.ng: the header and what the two phones share.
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

  /* ---- the logo moves: its coil turns the way the app's does (assets/zitch-loader.v1.js), rests as in the picture, and turns again. With every third
     turn its message is sent anew, and until the next one its blue ticks are drawn three times. ----
     The ribbon runs from t = 0 to 3π. Its front is where sin(t + turn) > 0. Lengths are those of the picture's coil, 818 × 1052.5. */
  var PI = Math.PI, END = 3 * PI, WIDE = 192, ROUND = 2800, SENT = 2050, TICKS = (3 * ROUND - SENT) / 3;
  var FRONT = [[0, '#14b9cc'], [.2, '#3ce8ec'], [.45, '#24d8e6'], [.78, '#12b0c4'], [1, '#0a869b']];
  var EDGE = [[0, 'rgba(255,255,255,.5)'], [.3, 'rgba(255,255,255,0)'], [.62, 'rgba(4,82,95,0)'], [1, 'rgba(4,82,95,.34)']];
  // The app's own movement: it gathers itself, makes one full turn, overshoots a little, and rests.
  var SPRING = [[0, 1], [.14, .86], [.46, 1.1], [.76, .95], [.88, 1.02], [1, 1]];
  function springAt(p) {
    var i = 1, a, b;
    while (i < SPRING.length - 1 && p > SPRING[i][0]) i++;
    a = SPRING[i - 1]; b = SPRING[i];
    return a[1] + (b[1] - a[1]) * (1 - Math.cos(PI * (p - a[0]) / (b[0] - a[0]))) / 2;
  }
  function spinAt(p) { // cubic-bezier(.68, 0, .2, 1), over the first 78 hundredths
    var x = p / .78, low = 0, high = 1, t = .5, i;
    if (x >= 1) return 1;
    for (i = 0; i < 24; i++) { if ((2.04 * (1 - t) + .6 * t) * t * (1 - t) + t * t * t < x) low = t; else high = t; t = (low + high) / 2; }
    return t * t * (3 - 2 * t);
  }
  function radius(t) { return 32 + (t - PI / 2) * 9.2; }

  function drawCoil(c, turn, dark) {
    var BACK = dark ? [[0, '#0a5b63'], [.45, '#10777d'], [1, '#07494f']] : [[0, '#06434b'], [.45, '#0b5963'], [1, '#032a31']];
    var SHADE = [[0, 'rgba(1,28,33,' + (dark ? .3 : .5) + ')'], [1, 'rgba(1,28,33,0)']];
    function fill(x1, y1, x2, y2, stops) {
      var g = c.createLinearGradient(x1, y1, x2, y2);
      stops.forEach(function (s) { g.addColorStop(s[0], s[1]); });
      c.fillStyle = g; c.fill();
    }
    function band(k) { // half a turn of the ribbon, as far as there is ribbon
      var a = Math.max(0, k * PI - turn), b = Math.min(END, (k + 1) * PI - turn), i, t;
      if (b - a < 1e-4) return false;
      c.beginPath();
      for (i = 0; i <= 80; i++) {
        t = i <= 40 ? a + (b - a) * i / 40 : b - (b - a) * (i - 41) / 39;
        c.lineTo(409 - 409 * Math.cos(t + turn), 91 * t + radius(t) * Math.sin(t + turn) + (i > 40 ? WIDE : 0));
      }
      c.closePath();
      return true;
    }
    var first = Math.floor(turn / PI), last = Math.ceil((END + turn) / PI), k, m, y;
    for (k = first; k < last; k++) if (k % 2 && band(k)) {
      y = 81.8 * ((k + .5) * PI - turn - 1.5 * PI);
      fill(0, 590 + y, 818, 430 + y, BACK);
      fill(470, 395 + y, 440, 520 + y, SHADE);
    }
    for (k = first; k < last; k++) if (k % 2 === 0 && band(k)) {
      m = ((k + .5) * PI - turn - PI / 2) / (2 * PI); // 0 for the upper band at rest, 1 for the lower one
      fill(0, 0, 818, 0, FRONT);
      fill(455 + 15 * m, 125 + 617 * m, 398 + 7 * m, 372 + 640 * m, EDGE);
    }
  }

  // The message, in the picture's own lengths (598 × 220): the bubble, its words as far as they are typed, and the ticks.
  var LETTERS = [224.9, 242.7, 261.8, 279.6, 288, 307.1, 327.4, 335.2, 354.9, 374, 381.9, 415.3, 434.4, 452.2, 465.5, 481.2, 505.2, 525.4, 547]; // where each one ends
  var TICK = [[[2, 13.5], [9.5, 21], [25, 3]], [[17.5, 19.5], [19, 21], [37.5, 3]]];
  function smooth(x) { x = Math.min(1, Math.max(0, x)); return x * x * (3 - 2 * x); }
  function drawTick(c, p, part) { // as far as the pen has come
    var one = Math.hypot(p[1][0] - p[0][0], p[1][1] - p[0][1]), two = Math.hypot(p[2][0] - p[1][0], p[2][1] - p[1][1]), way = part * (one + two), a = Math.min(1, way / one), b = (way - one) / two;
    if (part <= 0) return;
    c.beginPath(); c.moveTo(p[0][0], p[0][1]);
    c.lineTo(p[0][0] + (p[1][0] - p[0][0]) * a, p[0][1] + (p[1][1] - p[0][1]) * a);
    if (b > 0) c.lineTo(p[1][0] + (p[2][0] - p[1][0]) * b, p[1][1] + (p[2][1] - p[1][1]) * b);
    c.stroke();
  }
  function drawMessage(c, img, at, dark) {
    var n, size, u;
    size = at < 200 ? 1 - at / 200 : 1 - Math.pow(1 - Math.min(1, (at - 200) / 260), 3); // the one before goes, the next one comes
    if (size < .02) return;
    c.save();
    c.translate(179, 150.3); c.scale(size, size); c.translate(-179, -150.3); // from the tip of its tail
    c.fillStyle = dark ? '#005c4b' : '#d9fdd3';
    c.beginPath(); // the tail, and the bubble with three round corners
    c.moveTo(182.5, 150.3); c.lineTo(576.8, 150.3); c.arc(576.8, 171.3, 21, -PI / 2, 0); c.arc(576.8, 199, 21, 0, PI / 2); c.arc(212.8, 199, 21, PI / 2, PI);
    c.lineTo(191.8, 165.9); c.lineTo(180.1, 155.8); c.quadraticCurveTo(177, 150.3, 182.5, 150.3);
    c.fill();
    n = at < 200 ? LETTERS.length : Math.floor((at - 480) / 75);
    if (n > 0) { n = LETTERS[Math.min(n, LETTERS.length) - 1] - 202; c.drawImage(img, 202, 160, n, 52, 202, 160, n, 52); }
    if (at < 200 || at >= SENT) {
      u = at < 200 ? .5 : (at - SENT) % TICKS / TICKS;
      c.translate(554.7, 178.3); c.scale(.7074, .7074);
      c.strokeStyle = dark ? '#53bdeb' : '#1f9bd1'; c.lineWidth = 3.8; c.lineCap = c.lineJoin = 'round';
      if (u > .94 && at < SENT + 2 * TICKS) c.globalAlpha = (1 - u) / .06; // gone before they are drawn again; the last ones go with the message
      drawTick(c, TICK[0], smooth(u / .16)); drawTick(c, TICK[1], smooth((u - .14) / .16));
    }
    c.restore();
  }

  $$('.logo').forEach(function (logo) {
    var img = logo.querySelector('img'), canvas = document.createElement('canvas'), c = canvas.getContext && canvas.getContext('2d');
    if (!img || !c || !window.IntersectionObserver) return; // the picture stays as it is
    var dark = !!logo.closest('.foot'), seen = false, busy = false, start = 0;
    canvas.setAttribute('aria-hidden', 'true');
    function paint(p, at) {
      var w = canvas.clientWidth, h = canvas.clientHeight, d = Math.min(4, Math.max(2, window.devicePixelRatio || 1) * 1.5), k, y;
      if (canvas.width !== Math.round(w * d) || canvas.height !== Math.round(h * d)) { canvas.width = Math.round(w * d); canvas.height = Math.round(h * d); }
      c.setTransform(1, 0, 0, 1, 0, 0);
      c.clearRect(0, 0, canvas.width, canvas.height);
      k = canvas.width / 598; y = springAt(p);
      c.setTransform(k * 158.4 / 818, 0, 0, y * k * 208 / 1052.5, 0, k * (32 + 104 * (1 - y))); // it stretches from its middle
      drawCoil(c, -2 * PI * spinAt(p) % (2 * PI), dark);
      c.setTransform(k, 0, 0, k, 0, k * 20);
      drawMessage(c, img, at, dark);
    }
    function step(now) {
      if (!seen || calm.matches) { busy = false; go(); return; } // nothing moves that nobody can see, or for someone who wants it still
      if (!start) start = now;
      var at = (now - start) % (3 * ROUND);
      paint(at % ROUND / ROUND, at);
      requestAnimationFrame(step);
    }
    function go() {
      if (calm.matches && canvas.parentNode) { logo.removeChild(canvas); logo.classList.remove('moves'); }
      if (busy || !seen || calm.matches || !img.naturalWidth) return;
      if (!canvas.parentNode) { logo.appendChild(canvas); logo.classList.add('moves'); }
      busy = true; start = 0;
      requestAnimationFrame(step);
    }
    img.addEventListener('load', go);
    new IntersectionObserver(function (list) { seen = list[list.length - 1].isIntersecting; go(); }).observe(logo);
    if (calm.addEventListener) calm.addEventListener('change', go);
  });
})();

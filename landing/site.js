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

  /* ---- the logo moves: its coil turns, rests as in the picture, and turns again; with every third turn its message is sent anew. The blue ticks bounce all the time. ----
     The ribbon runs from t = 0 to 3π. Its front is where sin(t + turn) > 0. Lengths are those of the picture's coil, 818 × 1052.5. */
  var PI = Math.PI, END = 3 * PI, WIDE = 192, TURN = 2600, ROUND = 3600, BEAT = 600;
  var FRONT = [[0, '#14b9cc'], [.2, '#3ce8ec'], [.45, '#24d8e6'], [.78, '#12b0c4'], [1, '#0a869b']];
  var EDGE = [[0, 'rgba(255,255,255,.5)'], [.3, 'rgba(255,255,255,0)'], [.62, 'rgba(4,82,95,0)'], [1, 'rgba(4,82,95,.34)']];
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

  // The message, in the picture's own lengths (586 × 218): the bubble, its words as far as they are typed, and the ticks.
  var LETTERS = [228, 245, 263.3, 280.3, 288.4, 306.6, 326, 333.5, 352.3, 370.6, 378, 410, 428.3, 445.3, 458, 473, 496, 515.3, 537]; // where each one ends
  function drawMessage(c, img, at, dark, beat) {
    var blue = dark ? '#53bdeb' : '#1f9bd1', grey = dark ? '#8fb0a8' : '#8a9a93', n, size;
    size = at < 200 ? 1 - at / 200 : 1 - Math.pow(1 - Math.min(1, (at - 200) / 260), 3); // the one before goes, the next one comes
    if (size < .02) return;
    c.save();
    c.translate(180, 142.5); c.scale(size, size); c.translate(-180, -142.5); // from the tip of its tail
    c.fillStyle = dark ? '#005c4b' : '#d9fdd3';
    c.beginPath(); // the tail, and the bubble with three round corners
    c.moveTo(183.7, 142.5); c.lineTo(566, 142.5); c.arc(566, 162.5, 20, -PI / 2, 0); c.arc(566, 188.5, 20, 0, PI / 2); c.arc(213, 188.5, 20, PI / 2, PI);
    c.lineTo(193, 159.2); c.lineTo(181.3, 148); c.quadraticCurveTo(178.2, 142.5, 183.7, 142.5);
    c.fill();
    n = at < 200 ? LETTERS.length : Math.floor((at - 480) / 75);
    if (n > 0) { n = LETTERS[Math.min(n, LETTERS.length) - 1] - 205; c.drawImage(img, 205, 149.5, n, 52, 205, 149.5, n, 52); }
    n = at < 200 ? 3 : at < 2050 ? 0 : at < 2250 ? 1 : at < 2600 ? 2 : 3; // sent, delivered, read
    if (n) {
      c.translate(543.77, 167 - (n === 3 ? 9 * Math.abs(Math.sin(PI * (beat + 400) / BEAT)) : 0)); // on the ground when they turn blue, at 2600 c.scale(.675, .675);
      c.strokeStyle = n === 3 ? blue : grey; c.lineWidth = 3.8; c.lineCap = c.lineJoin = 'round';
      c.beginPath(); c.moveTo(2, 13.5); c.lineTo(9.5, 21); c.lineTo(25, 3);
      if (n > 1) { c.moveTo(17.5, 19.5); c.lineTo(19, 21); c.lineTo(37.5, 3); }
      c.stroke();
    }
    c.restore();
  }

  $$('.logo').forEach(function (logo) {
    var img = logo.querySelector('img'), canvas = document.createElement('canvas'), c = canvas.getContext && canvas.getContext('2d');
    if (!img || !c || !window.IntersectionObserver) return; // the picture stays as it is
    var dark = !!logo.closest('.foot'), seen = false, busy = false, start = 0, turns = 0;
    canvas.setAttribute('aria-hidden', 'true');
    function paint(turn, at, beat) {
      var w = canvas.clientWidth, h = canvas.clientHeight, d = Math.min(4, Math.max(2, window.devicePixelRatio || 1) * 1.5), k;
      if (canvas.width !== Math.round(w * d) || canvas.height !== Math.round(h * d)) { canvas.width = Math.round(w * d); canvas.height = Math.round(h * d); }
      c.setTransform(1, 0, 0, 1, 0, 0);
      c.clearRect(0, 0, canvas.width, canvas.height);
      k = canvas.width / 586;
      c.setTransform(k * 166 / 818, 0, 0, k * 218 / 1052.5, 0, k * 7);
      drawCoil(c, turn, dark);
      c.setTransform(k, 0, 0, k, 0, k * 7);
      drawMessage(c, img, at, dark, beat);
    }
    function step(now) {
      if (!seen || calm.matches) { busy = false; go(); return; } // nothing moves that nobody can see, or for someone who wants it still
      if (!start) start = now;
      var at = now - start, p;
      if (at >= ROUND) { at %= ROUND; start = now - at; turns++; }
      p = Math.min(1, at / TURN);
      paint(p < 1 ? -2 * PI * p * p * (3 - 2 * p) : 0, turns % 3 === 0 ? at : ROUND, at);
      requestAnimationFrame(step);
    }
    function go() {
      if (calm.matches && canvas.parentNode) { logo.removeChild(canvas); logo.classList.remove('moves'); }
      if (busy || !seen || calm.matches || !img.naturalWidth) return;
      if (!canvas.parentNode) { logo.appendChild(canvas); logo.classList.add('moves'); turns = 0; }
      busy = true; start = 0;
      requestAnimationFrame(step);
    }
    img.addEventListener('load', go);
    new IntersectionObserver(function (list) { seen = list[list.length - 1].isIntersecting; go(); }).observe(logo);
    if (calm.addEventListener) calm.addEventListener('change', go);
  });
})();
